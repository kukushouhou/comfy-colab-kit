"""Project storage modes, zero-key-at-rest AES-256-GCM chunked vault, and session unlock manager."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import secrets
import struct
import time
from typing import Any, AsyncIterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .db import normalize_project_name
from .local_auth import LoginAttemptLimiter, hash_password, verify_password
from .storage import ArchiveStore, parse_range_header

PROJECT_MODES = ("open", "passcode", "vault")
DEFAULT_PROJECT_ID = "default"
DEFAULT_PROJECT_NAME = "默认项目"
DEFAULT_UNLOCK_IDLE_TTL_S = 3600.0
VAULT_SID_COOKIE = "kit_vault_sid"
ACTIVE_PROJECT_COOKIE = "kit_active_project"

CHUNK_MAGIC = b"CKITENC1"
HEADER_SIZE = 24  # 8B magic + 4B uint32 chunk_size + 12B base_nonce
GCM_TAG_SIZE = 16
DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1 MiB
ENC_TEXT_PREFIX = "ckit_enc_v1:"
VAULT_KEY = "vault_manager"


class VaultLockedError(PermissionError):
    """Raised when attempting to read or write a locked encrypted project."""


class VaultCorruptError(ValueError):
    """Raised when encrypted vault bytes fail integrity/authentication checks."""


def derive_kek(passphrase: str, salt: bytes) -> bytes:
    pw = (passphrase or "").encode("utf-8")
    if hasattr(hashlib, "scrypt"):
        return hashlib.scrypt(pw, salt=salt, n=16384, r=8, p=1, dklen=32)
    return hashlib.pbkdf2_hmac("sha256", pw, salt, 310_000, dklen=32)


def validate_project_secret(raw: Any, *, min_len: int = 6) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueError("请输入密码或密钥")
    if len(raw) < min_len:
        raise ValueError(f"密码或密钥长度至少 {min_len} 位")
    if len(raw.encode("utf-8")) > 128:
        raise ValueError("密码或密钥过长")
    return raw


def create_passcode_hash(passcode: str) -> str:
    validate_project_secret(passcode, min_len=4)
    return hash_password(passcode)


def verify_passcode_hash(passcode: str, stored_hash: str) -> bool:
    if not passcode or not stored_hash:
        return False
    return verify_password(passcode, stored_hash)


def create_vault_envelope(passphrase: str, project_id: str) -> tuple[str, bytes]:
    """Generate a random 32-byte DEK wrapped with a scrypt-derived KEK.

    Returns (envelope_str, raw_dek). Neither passphrase nor raw_dek is stored in SQLite.
    """
    validate_project_secret(passphrase, min_len=6)
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    dek = secrets.token_bytes(32)
    kek = derive_kek(passphrase, salt)
    aad = f"ckit-project:{project_id}".encode("utf-8")
    wrapped = AESGCM(kek).encrypt(nonce, dek, aad)
    envelope = f"v1${salt.hex()}${nonce.hex()}${wrapped.hex()}"
    return envelope, dek


def unwrap_vault_envelope(passphrase: str, project_id: str, envelope: str) -> bytes | None:
    """Verify passphrase and unwrap the 32-byte DEK in memory, returning None on wrong key."""
    if not passphrase or not envelope:
        return None
    try:
        parts = envelope.split("$")
        if len(parts) != 4 or parts[0] != "v1":
            return None
        salt = bytes.fromhex(parts[1])
        nonce = bytes.fromhex(parts[2])
        wrapped = bytes.fromhex(parts[3])
        if len(salt) != 16 or len(nonce) != 12 or len(wrapped) != 32 + GCM_TAG_SIZE:
            return None
        kek = derive_kek(passphrase, salt)
        aad = f"ckit-project:{project_id}".encode("utf-8")
        return AESGCM(kek).decrypt(nonce, wrapped, aad)
    except (ValueError, InvalidTag):
        return None


def is_encrypted_text(val: Any) -> bool:
    return isinstance(val, str) and val.startswith(ENC_TEXT_PREFIX)


def encrypt_text_field(dek: bytes, plaintext: str, aad: str = "") -> str:
    if not plaintext:
        return ""
    nonce = secrets.token_bytes(12)
    ct = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8") if aad else None)
    b64 = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    return f"{ENC_TEXT_PREFIX}{b64}"


def decrypt_text_field(dek: bytes | None, stored: str, aad: str = "") -> str:
    if not stored:
        return ""
    if not stored.startswith(ENC_TEXT_PREFIX):
        return stored
    if not dek:
        return ""
    raw_b64 = stored[len(ENC_TEXT_PREFIX) :]
    try:
        blob = base64.urlsafe_b64decode(raw_b64.encode("ascii"))
        if len(blob) < 12 + GCM_TAG_SIZE:
            return ""
        nonce, ct = blob[:12], blob[12:]
        pt = AESGCM(dek).decrypt(nonce, ct, aad.encode("utf-8") if aad else None)
        return pt.decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""


def _chunk_nonce(base_nonce: bytes, chunk_idx: int) -> bytes:
    tail = int.from_bytes(base_nonce[4:12], "big") ^ int(chunk_idx)
    return base_nonce[:4] + struct.pack(">Q", tail)


def _chunk_aad(chunk_idx: int, is_final: bool) -> bytes:
    return CHUNK_MAGIC + struct.pack(">QB", int(chunk_idx), 1 if is_final else 0)


def parse_vault_header(header: bytes) -> tuple[int, bytes]:
    if len(header) < HEADER_SIZE or header[:8] != CHUNK_MAGIC:
        raise VaultCorruptError("invalid encrypted blob header")
    (chunk_size,) = struct.unpack(">I", header[8:12])
    if chunk_size <= 0 or chunk_size > 64 * 1024 * 1024:
        raise VaultCorruptError("invalid encrypted chunk_size")
    return int(chunk_size), header[12:24]


def plaintext_size_from_ciphertext_size(cipher_size: int, chunk_size: int = DEFAULT_CHUNK_SIZE) -> int:
    if cipher_size < HEADER_SIZE + GCM_TAG_SIZE:
        raise VaultCorruptError("ciphertext truncated below minimum authenticated frame")
    body = cipher_size - HEADER_SIZE
    if body == GCM_TAG_SIZE:
        return 0
    c_block = chunk_size + GCM_TAG_SIZE
    full, rem = divmod(body, c_block)
    if rem == 0:
        return full * chunk_size
    if rem <= GCM_TAG_SIZE:
        raise VaultCorruptError("ciphertext tail truncated")
    return full * chunk_size + (rem - GCM_TAG_SIZE)


def ciphertext_size_for_plaintext_size(plain_size: int, chunk_size: int = DEFAULT_CHUNK_SIZE) -> int:
    if plain_size <= 0:
        return HEADER_SIZE + GCM_TAG_SIZE
    num_chunks = (plain_size + chunk_size - 1) // chunk_size
    return HEADER_SIZE + plain_size + num_chunks * GCM_TAG_SIZE


def encrypt_bytes(dek: bytes, data: bytes, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> bytes:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    base_nonce = secrets.token_bytes(12)
    aead = AESGCM(dek)
    out = bytearray(CHUNK_MAGIC + struct.pack(">I", chunk_size) + base_nonce)
    if not data:
        ct = aead.encrypt(_chunk_nonce(base_nonce, 0), b"", _chunk_aad(0, True))
        out.extend(ct)
        return bytes(out)

    total = len(data)
    idx = 0
    offset = 0
    while offset < total:
        end = min(total, offset + chunk_size)
        is_final = end >= total
        ct = aead.encrypt(
            _chunk_nonce(base_nonce, idx),
            data[offset:end],
            _chunk_aad(idx, is_final),
        )
        out.extend(ct)
        offset = end
        idx += 1
    return bytes(out)


def decrypt_bytes(dek: bytes, blob: bytes) -> bytes:
    chunk_size, base_nonce = parse_vault_header(blob[:HEADER_SIZE])
    body = memoryview(blob)[HEADER_SIZE:]
    if len(body) < GCM_TAG_SIZE:
        raise VaultCorruptError("ciphertext missing authentication tag")
    aead = AESGCM(dek)
    if len(body) == GCM_TAG_SIZE:
        try:
            return aead.decrypt(_chunk_nonce(base_nonce, 0), bytes(body), _chunk_aad(0, True))
        except InvalidTag as e:
            raise VaultCorruptError("ciphertext authentication failed") from e

    c_block = chunk_size + GCM_TAG_SIZE
    out = bytearray()
    offset = 0
    idx = 0
    total_body = len(body)
    while offset < total_body:
        end = min(total_body, offset + c_block)
        is_final = end >= total_body
        piece = bytes(body[offset:end])
        if len(piece) <= GCM_TAG_SIZE:
            raise VaultCorruptError("truncated final chunk")
        try:
            pt = aead.decrypt(_chunk_nonce(base_nonce, idx), piece, _chunk_aad(idx, is_final))
        except InvalidTag as e:
            raise VaultCorruptError(f"chunk {idx} authentication failed") from e
        out.extend(pt)
        offset = end
        idx += 1
    return bytes(out)


class _ClosableAsyncStream:
    """AsyncIterator wrapper ensuring `close_fn` runs on `aclose()` even if iteration never started."""

    def __init__(self, inner: AsyncIterator[bytes], close_fn) -> None:
        self._inner = inner
        self._close_fn = close_fn
        self._closed = False

    def __aiter__(self) -> "_ClosableAsyncStream":
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._inner.__anext__()
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        inner_close = getattr(self._inner, "aclose", None)
        if callable(inner_close):
            try:
                await inner_close()
            except Exception:
                pass
        if callable(self._close_fn):
            try:
                await self._close_fn()
            except Exception:
                pass


def encrypt_async_stream(
    dek: bytes | bytearray,
    plain_stream: AsyncIterator[bytes],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> tuple[AsyncIterator[bytes], dict[str, Any]]:
    """Wrap an async plaintext stream into an authenticated chunked ciphertext stream.

    Populates `stats["plain_size"]` and `stats["plain_sha256"]` as chunks stream through in RAM.
    """
    stats: dict[str, Any] = {"plain_size": 0, "plain_sha256": ""}

    async def _close_plain() -> None:
        aclose = getattr(plain_stream, "aclose", None)
        if callable(aclose):
            await aclose()

    async def _gen() -> AsyncIterator[bytes]:
        base_nonce = secrets.token_bytes(12)
        aead = AESGCM(dek)
        hasher = hashlib.sha256()
        yield CHUNK_MAGIC + struct.pack(">I", chunk_size) + base_nonce

        buf = bytearray()
        idx = 0
        wrote_any = False

        try:
            async for raw in plain_stream:
                if not raw:
                    continue
                hasher.update(raw)
                stats["plain_size"] += len(raw)
                buf.extend(raw)
                # Keep > chunk_size in buffer before emitting non-final chunk so EOF knows `is_final=True`
                while len(buf) > chunk_size:
                    plain_piece = bytes(buf[:chunk_size])
                    del buf[:chunk_size]
                    yield aead.encrypt(_chunk_nonce(base_nonce, idx), plain_piece, _chunk_aad(idx, False))
                    idx += 1
                    wrote_any = True
                    await asyncio.sleep(0)

            stats["plain_sha256"] = hasher.hexdigest()
            if len(buf) > 0 or not wrote_any:
                yield aead.encrypt(_chunk_nonce(base_nonce, idx), bytes(buf), _chunk_aad(idx, True))
        finally:
            await _close_plain()

    return _ClosableAsyncStream(_gen(), _close_plain), stats


async def _read_exact_range_bytes(
    store: ArchiveStore, storage_key: str, remote_id: str, start: int, end: int
) -> bytes:
    status, _hdrs, stream = await store.open_output_stream(
        storage_key, remote_id, range_header=f"bytes={start}-{end}"
    )
    # Some stores ignore Range. Stop as soon as the requested window is complete,
    # especially for the small header read preceding every encrypted video seek.
    raw = bytearray()
    pos = 0 if status == 200 else start
    try:
        async for ch in stream:
            if pos + len(ch) > start:
                raw.extend(ch[max(0, start - pos):end + 1 - pos])
            pos += len(ch)
            if pos > end:
                break
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:
                pass
    return bytes(raw)


async def open_decrypted_output_stream(
    dek: bytes,
    store: ArchiveStore,
    storage_key: str,
    remote_id: str,
    *,
    plain_total_size: int,
    mime: str,
    range_header: str | None = None,
) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
    """Stream and decrypt only the needed chunks for an HTTP GET / Range media request."""
    hdr_bytes = await _read_exact_range_bytes(store, storage_key, remote_id, 0, HEADER_SIZE - 1)
    chunk_size, base_nonce = parse_vault_header(hdr_bytes)
    cipher_total = ciphertext_size_for_plaintext_size(plain_total_size, chunk_size)

    parsed = parse_range_header(range_header, plain_total_size)
    if parsed == "invalid":
        async def _empty416() -> AsyncIterator[bytes]:
            if False:
                yield b""

        return (
            416,
            {
                "Content-Range": f"bytes */{plain_total_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": "0",
                "Content-Type": mime or "application/octet-stream",
            },
            _empty416(),
        )

    if plain_total_size == 0:
        tag_bytes = await _read_exact_range_bytes(
            store, storage_key, remote_id, HEADER_SIZE, HEADER_SIZE + GCM_TAG_SIZE - 1
        )
        try:
            AESGCM(dek).decrypt(_chunk_nonce(base_nonce, 0), tag_bytes, _chunk_aad(0, True))
        except InvalidTag as e:
            raise VaultCorruptError("empty blob authentication failed") from e

        async def _empty200() -> AsyncIterator[bytes]:
            if False:
                yield b""

        return (
            200,
            {
                "Content-Length": "0",
                "Accept-Ranges": "bytes",
                "Content-Type": mime or "application/octet-stream",
            },
            _empty200(),
        )

    if parsed is None:
        resp_status = 200
        p_start = 0
        p_end = plain_total_size - 1
        resp_headers = {
            "Content-Length": str(plain_total_size),
            "Accept-Ranges": "bytes",
            "Content-Type": mime or "application/octet-stream",
        }
    else:
        resp_status = 206
        p_start, p_end = parsed
        resp_headers = {
            "Content-Range": f"bytes {p_start}-{p_end}/{plain_total_size}",
            "Content-Length": str(p_end - p_start + 1),
            "Accept-Ranges": "bytes",
            "Content-Type": mime or "application/octet-stream",
        }

    total_chunks = (plain_total_size + chunk_size - 1) // chunk_size
    first_chunk = p_start // chunk_size
    last_chunk = p_end // chunk_size
    c_block = chunk_size + GCM_TAG_SIZE
    c_start = HEADER_SIZE + first_chunk * c_block
    if last_chunk == total_chunks - 1:
        c_end = cipher_total - 1
    else:
        c_end = HEADER_SIZE + (last_chunk + 1) * c_block - 1

    st_code, _st_hdrs, cipher_iter = await store.open_output_stream(
        storage_key, remote_id, range_header=f"bytes={c_start}-{c_end}"
    )

    async def _close_cipher_iter() -> None:
        aclose = getattr(cipher_iter, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:
                pass

    hdr_low = {k.lower(): v for k, v in (_st_hdrs or {}).items()}
    if st_code == 416:
        await _close_cipher_iter()
        raise VaultCorruptError("ciphertext truncated before requested chunk")
    cr_val = hdr_low.get("content-range", "")
    if "/" in cr_val:
        tail_total = cr_val.rsplit("/", 1)[1].strip()
        if tail_total.isdigit() and int(tail_total) != cipher_total:
            await _close_cipher_iter()
            raise VaultCorruptError(f"ciphertext size mismatch ({tail_total} != {cipher_total})")
    cl_val = hdr_low.get("content-length", "").strip()
    if cl_val.isdigit():
        expected_cl = (c_end - c_start + 1) if st_code == 206 else cipher_total
        if int(cl_val) != expected_cl:
            await _close_cipher_iter()
            raise VaultCorruptError(f"ciphertext slice truncated ({cl_val} != {expected_cl})")

    async def _decrypt_slice() -> AsyncIterator[bytes]:
        aead = AESGCM(dek)
        buf = bytearray()
        cur_idx = first_chunk
        skip_prefix = c_start if st_code == 200 else 0
        skipped = 0
        max_cipher_needed = c_end - c_start + 1
        consumed_cipher = 0

        def _expected_cipher_len(cidx: int) -> int:
            if cidx < total_chunks - 1:
                return c_block
            rem_plain = plain_total_size - cidx * chunk_size
            return rem_plain + GCM_TAG_SIZE

        def _slice_plain(cidx: int, pt: bytes) -> bytes:
            s = (p_start - cidx * chunk_size) if cidx == first_chunk else 0
            e = (p_end - cidx * chunk_size + 1) if cidx == last_chunk else len(pt)
            return pt[s:e]

        try:
            async for raw in cipher_iter:
                if not raw:
                    continue
                if skipped < skip_prefix:
                    need_skip = skip_prefix - skipped
                    if len(raw) <= need_skip:
                        skipped += len(raw)
                        continue
                    raw = raw[need_skip:]
                    skipped = skip_prefix
                if consumed_cipher >= max_cipher_needed:
                    break
                if consumed_cipher + len(raw) > max_cipher_needed:
                    raw = raw[: max_cipher_needed - consumed_cipher]
                consumed_cipher += len(raw)
                buf.extend(raw)

                while cur_idx <= last_chunk:
                    exp_len = _expected_cipher_len(cur_idx)
                    if len(buf) < exp_len:
                        break
                    c_piece = bytes(buf[:exp_len])
                    del buf[:exp_len]
                    is_final = cur_idx == (total_chunks - 1)
                    try:
                        pt = aead.decrypt(_chunk_nonce(base_nonce, cur_idx), c_piece, _chunk_aad(cur_idx, is_final))
                    except InvalidTag as e:
                        raise VaultCorruptError(f"stream chunk {cur_idx} authentication failed") from e
                    sliced = _slice_plain(cur_idx, pt)
                    cur_idx += 1
                    if sliced:
                        yield sliced
                    await asyncio.sleep(0)

            if cur_idx <= last_chunk:
                raise VaultCorruptError(
                    f"ciphertext stream truncated at chunk {cur_idx} (expected through {last_chunk})"
                )
        finally:
            await _close_cipher_iter()

    return resp_status, resp_headers, _ClosableAsyncStream(_decrypt_slice(), _close_cipher_iter)


class ProjectVaultManager:
    """In-memory per-browser-session project unlock state & zero-key-at-rest DEK custodian.

    Rules:
    - Unlock state is scoped strictly to `session_key` (current browser session).
    - Idle timeout defaults to 60 minutes (`idle_ttl_s=3600`), refreshed on access and held alive
      while the project has in-flight queued/running/archiving jobs.
    - Clicking Lock immediately revokes the browser session's read/submit access and resets active
      project back to `default`.
    - For `vault` projects: if in-flight jobs are still running when locked, the DEK remains in
      write-only archival custody until the final in-flight job completes/fails/cancels, at which
      point the bytearray is overwritten with zeros and removed from memory.
    """

    def __init__(self, idle_ttl_s: float = DEFAULT_UNLOCK_IDLE_TTL_S) -> None:
        self.idle_ttl_s = float(idle_ttl_s)
        self._session_unlocks: dict[tuple[str, str], float] = {}
        self._session_active_project: dict[str, str] = {}
        self._vault_deks: dict[str, bytearray] = {}
        self._inflight_jobs: dict[str, set[str]] = {}
        self._gpu_project_id: str = ""
        self._last_private_gate_pid: str = ""
        self.limiter = LoginAttemptLimiter(max_failures=5, window_s=900.0, lock_s=900.0)
        self.create_lock = asyncio.Lock()

    def _now(self, now: float | None = None) -> float:
        return time.time() if now is None else float(now)

    @staticmethod
    def _zero_and_drop(mapping: dict[str, bytearray], project_id: str) -> None:
        buf = mapping.pop(project_id, None)
        if buf is not None:
            for i in range(len(buf)):
                buf[i] = 0

    def _prune_expired_sessions_for(self, project_id: str, t: float) -> int:
        """Remove expired session unlocks for `project_id` and return remaining active session count."""
        has_inflight = bool(self._inflight_jobs.get(project_id))
        alive = 0
        expired_keys: list[tuple[str, str]] = []
        for (skey, pid), last_ts in list(self._session_unlocks.items()):
            if pid != project_id:
                continue
            if not has_inflight and (t - last_ts) > self.idle_ttl_s:
                expired_keys.append((skey, pid))
            else:
                alive += 1
        for skey, pid in expired_keys:
            self._session_unlocks.pop((skey, pid), None)
            if self._session_active_project.get(skey) == pid:
                self._session_active_project[skey] = DEFAULT_PROJECT_ID
        return alive

    def _maybe_wipe_dek(self, project_id: str, now: float | None = None) -> bool:
        """Wipe in-memory DEK if no unlocked browser sessions AND no in-flight jobs remain."""
        t = self._now(now)
        alive_sessions = self._prune_expired_sessions_for(project_id, t)
        has_inflight = bool(self._inflight_jobs.get(project_id))
        if alive_sessions == 0 and not has_inflight:
            was_present = project_id in self._vault_deks
            self._zero_and_drop(self._vault_deks, project_id)
            return was_present
        return False

    def has_dek_in_memory(self, project_id: str) -> bool:
        return project_id in self._vault_deks

    def mount_created_project(
        self,
        session_key: str,
        project: dict[str, Any],
        *,
        dek: bytes | None = None,
        set_active: bool = True,
        now: float | None = None,
    ) -> None:
        t = self._now(now)
        pid = str(project["id"])
        mode = str(project.get("mode") or "open")
        if mode == "vault" and dek is not None:
            self._zero_and_drop(self._vault_deks, pid)
            self._vault_deks[pid] = bytearray(dek)
        if mode in ("passcode", "vault") and session_key:
            self._session_unlocks[(session_key, pid)] = t
        if set_active and session_key:
            self._session_active_project[session_key] = pid

    def unlock_project(
        self,
        session_key: str,
        project: dict[str, Any],
        secret: str,
        *,
        client_ip: str = "",
        set_active: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str]:
        t = self._now(now)
        pid = str(project["id"])
        mode = str(project.get("mode") or "open")
        if mode == "open":
            if set_active and session_key:
                self._session_active_project[session_key] = pid
            return True, ""

        rate_key = f"proj:{pid}:{client_ip or session_key or 'local'}"
        locked_s = self.limiter.check_locked(rate_key, now=t)
        if locked_s > 0:
            mins = max(1, int(math.ceil(locked_s / 60.0)))
            return False, f"尝试失败次数过多，请 {mins} 分钟后再试"

        if mode == "passcode":
            if not verify_passcode_hash(secret, str(project.get("password_hash") or "")):
                rem, l_s = self.limiter.record_failure(rate_key, now=t)
                if l_s > 0:
                    return False, "密码连续错误过多，已临时锁定 15 分钟"
                return False, f"密码错误（剩余 {rem} 次尝试机会）"
            self.limiter.reset(rate_key)
            if session_key:
                self._session_unlocks[(session_key, pid)] = t
                if set_active:
                    self._session_active_project[session_key] = pid
            return True, ""

        if mode == "vault":
            dek = unwrap_vault_envelope(secret, pid, str(project.get("vault_envelope") or ""))
            if dek is None:
                rem, l_s = self.limiter.record_failure(rate_key, now=t)
                if l_s > 0:
                    return False, "密钥连续错误过多，已临时锁定 15 分钟"
                return False, f"密钥错误（剩余 {rem} 次尝试机会）"
            self.limiter.reset(rate_key)
            if pid not in self._vault_deks:
                self._vault_deks[pid] = bytearray(dek)
            if session_key:
                self._session_unlocks[(session_key, pid)] = t
                if set_active:
                    self._session_active_project[session_key] = pid
            return True, ""

        return False, "未知项目模式"

    def is_project_active_anywhere(
        self,
        project: dict[str, Any] | None,
        *,
        now: float | None = None,
    ) -> bool:
        """Return True if the project is unlocked in any session or still holds in-flight custody."""
        if not project:
            return False
        mode = str(project.get("mode") or "open")
        if mode == "open":
            return True
        pid = str(project.get("id") or "")
        if not pid:
            return False
        t = self._now(now)
        self._maybe_wipe_dek(pid, now=t)
        alive_sessions = self._prune_expired_sessions_for(pid, t)
        if alive_sessions > 0 or bool(self._inflight_jobs.get(pid)):
            return True
        return mode == "vault" and pid in self._vault_deks

    def has_active_sibling_vault(
        self,
        siblings: list[dict[str, Any]],
        *,
        exclude_pid: str = "",
        now: float | None = None,
    ) -> bool:
        """Return True if any other vault in the same-name group is currently active/in-use."""
        t = self._now(now)
        ex = str(exclude_pid or "")
        for p in siblings:
            if str(p.get("mode") or "open") != "vault":
                continue
            pid = str(p.get("id") or "")
            if not pid or pid == ex:
                continue
            if self.is_project_active_anywhere(p, now=t):
                return True
        return False

    @staticmethod
    def vault_group_rate_key(
        group_name: str, *, client_ip: str = "", session_key: str = ""
    ) -> str:
        # Reuse existing client_ip/session_key bucketing (same trust boundary as login & passcode
        # limiters) so trusted reverse proxies isolate real clients without breaking local/test flows.
        norm_name = normalize_project_name(group_name)
        return f"vgrp:{norm_name}:{client_ip or session_key or 'local'}"

    def check_vault_group_secret_collision(
        self,
        group_name: str,
        existing_same_name: list[dict[str, Any]],
        secret: str,
        *,
        client_ip: str = "",
        session_key: str = "",
        now: float | None = None,
    ) -> tuple[bool, int, str]:
        """Check whether `secret` collides with any existing vault in the same-name group.

        Shares the group's `vgrp:` anti-brute-force limiter and evaluates all envelopes without
        short-circuiting so `POST /_gate/projects` cannot act as an unthrottled password oracle.
        Returns `(blocked, http_status, error_message)`.
        """
        t = self._now(now)
        rate_key = self.vault_group_rate_key(group_name, client_ip=client_ip, session_key=session_key)
        create_probe_key = f"vcreate:{normalize_project_name(group_name)}:{client_ip or session_key or 'local'}"
        for key in (rate_key, create_probe_key):
            locked_s = self.limiter.check_locked(key, now=t)
            if locked_s > 0:
                mins = max(1, int(math.ceil(locked_s / 60.0)))
                return True, 429, f"尝试失败次数过多，请 {mins} 分钟后再试"

        collided = False
        for ep in existing_same_name:
            if str(ep.get("mode") or "open") != "vault":
                continue
            if unwrap_vault_envelope(secret, str(ep["id"]), str(ep.get("vault_envelope") or "")) is not None:
                collided = True

        # Throttle repeated same-name vault creation probes so POST /_gate/projects cannot be used
        # as an unthrottled password oracle even when guesses miss (201).
        _c_rem, c_lock_s = self.limiter.record_failure(create_probe_key, now=t)

        if collided:
            _rem, l_s = self.limiter.record_failure(rate_key, now=t)
            if l_s > 0 or c_lock_s > 0:
                return True, 429, "密钥连续错误过多，已临时锁定 15 分钟"
            # Generic duplicate-name error so password collisions do not leak sibling existence.
            return True, 400, "已存在同名项目"

        if c_lock_s > 0:
            return True, 429, "尝试失败次数过多，请 15 分钟后再试"

        return False, 200, ""

    def unlock_vault_group(
        self,
        session_key: str,
        group_name: str,
        candidates: list[dict[str, Any]],
        secret: str,
        *,
        client_ip: str = "",
        set_active: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Unlock a vault from a same-name vault group by matching passphrase.

        Uses one shared rate-limit key for the whole same-name group and enforces mutual
        exclusion across sessions and in-flight jobs without revealing sibling vaults.
        """
        t = self._now(now)
        vault_cands = [p for p in candidates if str(p.get("mode") or "open") == "vault"]
        if not vault_cands:
            return False, "未知项目模式", None

        eff_name = group_name or str(vault_cands[0].get("name") or "")
        rate_key = self.vault_group_rate_key(eff_name, client_ip=client_ip, session_key=session_key)
        locked_s = self.limiter.check_locked(rate_key, now=t)
        if locked_s > 0:
            mins = max(1, int(math.ceil(locked_s / 60.0)))
            return False, f"尝试失败次数过多，请 {mins} 分钟后再试", None

        # Evaluate all candidates to avoid timing side-channels between sibling vaults.
        # Passphrase uniqueness is enforced under `create_lock` (and rename forbids duplicates),
        # so at most one candidate can match in steady state.
        matched_proj: dict[str, Any] | None = None
        matched_dek: bytes | None = None
        for cand in vault_cands:
            cid = str(cand["id"])
            dek = unwrap_vault_envelope(secret, cid, str(cand.get("vault_envelope") or ""))
            if dek is not None and matched_proj is None:
                matched_proj = cand
                matched_dek = dek

        if matched_proj is None or matched_dek is None:
            rem, l_s = self.limiter.record_failure(rate_key, now=t)
            if l_s > 0:
                return False, "密钥连续错误过多，已临时锁定 15 分钟", None
            return False, f"密钥错误（剩余 {rem} 次尝试机会）", None

        pid = str(matched_proj["id"])
        # Same-name vaults cannot be enabled simultaneously; refuse with the same generic
        # wrong-key response and record a failure so remaining-attempt counts do not become an
        # oracle revealing that a sibling vault exists and is currently active.
        if self.has_active_sibling_vault(vault_cands, exclude_pid=pid, now=t):
            rem, l_s = self.limiter.record_failure(rate_key, now=t)
            if l_s > 0:
                return False, "密钥连续错误过多，已临时锁定 15 分钟", None
            return False, f"密钥错误（剩余 {rem} 次尝试机会）", None

        # Preserve standard consecutive-failure semantics on successful unlock (not resetting only
        # when siblings exist would create a side-channel revealing sibling presence).
        self.limiter.reset(rate_key)
        if pid not in self._vault_deks:
            self._vault_deks[pid] = bytearray(matched_dek)
        if session_key:
            self._session_unlocks[(session_key, pid)] = t
            if set_active:
                self._session_active_project[session_key] = pid
        return True, "", matched_proj

    def is_unlocked(
        self,
        session_key: str,
        project: dict[str, Any] | None,
        *,
        touch: bool = True,
        now: float | None = None,
    ) -> bool:
        if not project:
            return False
        mode = str(project.get("mode") or "open")
        if mode == "open":
            return True
        if not session_key:
            return False
        t = self._now(now)
        pid = str(project["id"])
        last_ts = self._session_unlocks.get((session_key, pid))
        if last_ts is None:
            return False
        has_inflight = bool(self._inflight_jobs.get(pid))
        if not has_inflight and (t - last_ts) > self.idle_ttl_s:
            self._session_unlocks.pop((session_key, pid), None)
            if self._session_active_project.get(session_key) == pid:
                self._session_active_project[session_key] = DEFAULT_PROJECT_ID
            self._maybe_wipe_dek(pid, now=t)
            return False
        if mode == "vault" and pid not in self._vault_deks:
            self._session_unlocks.pop((session_key, pid), None)
            if self._session_active_project.get(session_key) == pid:
                self._session_active_project[session_key] = DEFAULT_PROJECT_ID
            return False
        if touch or has_inflight:
            self._session_unlocks[(session_key, pid)] = t
        return True

    def get_read_dek(
        self,
        session_key: str,
        project: dict[str, Any] | None,
        *,
        touch: bool = True,
        now: float | None = None,
    ) -> bytes | None:
        """Return DEK only when the requesting browser session currently holds unlock authorization."""
        if not project or str(project.get("mode") or "open") != "vault":
            return None
        if not self.is_unlocked(session_key, project, touch=touch, now=now):
            return None
        buf = self._vault_deks.get(str(project["id"]))
        return bytes(buf) if buf is not None else None

    def get_archive_write_dek(self, project_id: str) -> bytes | None:
        """Write-only DEK access for background JobManager input rehydration & output archival."""
        buf = self._vault_deks.get(str(project_id))
        return bytes(buf) if buf is not None else None

    def lock_project(
        self,
        session_key: str,
        project_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        t = self._now(now)
        pid = str(project_id)
        if session_key:
            self._session_unlocks.pop((session_key, pid), None)
            if self._session_active_project.get(session_key) == pid:
                self._session_active_project[session_key] = DEFAULT_PROJECT_ID
        wiped = self._maybe_wipe_dek(pid, now=t)
        inflight_cnt = len(self._inflight_jobs.get(pid) or ())
        return {
            "locked": True,
            "project_id": pid,
            "active_project_id": self.get_active_project_id(session_key),
            "key_wiped": wiped,
            "inflight_archiving_jobs": inflight_cnt,
        }

    def force_purge_project(self, project_id: str) -> None:
        """Immediately erase all session unlocks, in-flight refs, and DEK when a project is deleted."""
        pid = str(project_id)
        for skey, p in list(self._session_unlocks.keys()):
            if p == pid:
                self._session_unlocks.pop((skey, p), None)
        for skey, act_p in list(self._session_active_project.items()):
            if act_p == pid:
                self._session_active_project[skey] = DEFAULT_PROJECT_ID
        if self._gpu_project_id == pid:
            self._gpu_project_id = ""
        self._inflight_jobs.pop(pid, None)
        self._zero_and_drop(self._vault_deks, pid)

    def revoke_session(self, session_key: str, *, now: float | None = None) -> None:
        if not session_key:
            return
        t = self._now(now)
        self._session_active_project.pop(session_key, None)
        affected_pids: set[str] = set()
        for skey, pid in list(self._session_unlocks.keys()):
            if skey == session_key:
                self._session_unlocks.pop((skey, pid), None)
                affected_pids.add(pid)
        for pid in affected_pids:
            self._maybe_wipe_dek(pid, now=t)

    def revoke_all_sessions_except(self, keep_session_key: str = "", *, now: float | None = None) -> None:
        t = self._now(now)
        for skey in list(self._session_active_project.keys()):
            if skey != keep_session_key:
                self._session_active_project.pop(skey, None)
        affected_pids: set[str] = set()
        for skey, pid in list(self._session_unlocks.keys()):
            if skey != keep_session_key:
                self._session_unlocks.pop((skey, pid), None)
                affected_pids.add(pid)
        for pid in affected_pids:
            self._maybe_wipe_dek(pid, now=t)

    def release_non_executing_jobs(
        self, keep_job_ids: set[str] | None = None, *, now: float | None = None
    ) -> None:
        t = self._now(now)
        keep = keep_job_ids or set()
        for pid in list(self._inflight_jobs.keys()):
            s = self._inflight_jobs.get(pid)
            if not s:
                self._inflight_jobs.pop(pid, None)
                continue
            s.intersection_update(keep)
            if not s:
                self._inflight_jobs.pop(pid, None)
            self._maybe_wipe_dek(pid, now=t)

    def set_active_project_id(self, session_key: str, project_id: str) -> None:
        if session_key:
            self._session_active_project[session_key] = str(project_id or DEFAULT_PROJECT_ID)

    def get_active_project_id(self, session_key: str) -> str:
        if not session_key:
            return DEFAULT_PROJECT_ID
        return self._session_active_project.get(session_key) or DEFAULT_PROJECT_ID

    def set_gpu_project(self, project_id: str) -> None:
        pid = str(project_id or "").strip()
        self._gpu_project_id = "" if (not pid or pid == DEFAULT_PROJECT_ID) else pid

    def get_gpu_project(self) -> str:
        return self._gpu_project_id

    def has_unlocked_active_session_for(
        self,
        project: dict[str, Any] | None,
        *,
        now: float | None = None,
    ) -> bool:
        if not project:
            return False
        pid = str(project.get("id") or "")
        if not pid or str(project.get("mode") or "open") == "open":
            return False
        t = self._now(now)
        for skey, act_pid in list(self._session_active_project.items()):
            if act_pid == pid and self.is_unlocked(skey, project, touch=False, now=t):
                return True
        return False

    def unlocked_project_ids(
        self,
        session_key: str,
        projects: list[dict[str, Any]],
        *,
        touch: bool = False,
        now: float | None = None,
    ) -> set[str]:
        t = self._now(now)
        allowed: set[str] = set()
        for p in projects:
            if self.is_unlocked(session_key, p, touch=touch, now=t):
                allowed.add(str(p["id"]))
        return allowed

    def register_inflight_job(self, project_id: str, job_id: str) -> None:
        pid = str(project_id or DEFAULT_PROJECT_ID)
        if pid and job_id:
            self._inflight_jobs.setdefault(pid, set()).add(str(job_id))

    def release_inflight_job(self, project_id: str, job_id: str, *, now: float | None = None) -> bool:
        pid = str(project_id or DEFAULT_PROJECT_ID)
        s = self._inflight_jobs.get(pid)
        if s:
            s.discard(str(job_id))
            if not s:
                self._inflight_jobs.pop(pid, None)
        return self._maybe_wipe_dek(pid, now=now)
