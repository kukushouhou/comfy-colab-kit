"""Thin async wrapper around the `colab` CLI (google-colab-cli).

The gate is the only component holding the Colab OAuth token (COLAB_TOKEN_DIR).
Secrets for the VM are sent on stdin of `colab exec` (never on argv) so they
do not show up in process listings.
"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

log = logging.getLogger("gate.colab")

_RICH_BOX_WRAP_RE = re.compile(r"\s*[│┃]\r?\n\s*[│┃]\s*")
_OPT_BOX_WRAP = r"(?:\s*[│┃]\r?\n\s*[│┃]\s*)"
_PROXY_TOKEN_PARAM_RE = re.compile(
    r"((?:colab-runtime-proxy-token|proxy-token|oxy-token|xy-token|access_token|refresh_token)(?:=|%3D))"
    rf"(?:{_OPT_BOX_WRAP})?"
    r"(?!\[REDACTED_SECRET\])"
    rf"([^\s&'\")\]}},;│┃]+(?:{_OPT_BOX_WRAP}[A-Za-z0-9_\-\.=+/~%:]{{6,}})*)",
    re.IGNORECASE,
)
_BEARER_WRAP_CAND_RE = re.compile(
    rf"(\bBearer(?:\s+|{_OPT_BOX_WRAP}))(?!\[REDACTED_SECRET\])"
    rf"([A-Za-z0-9_\-\.+/=~%:]{{6,}}(?:{_OPT_BOX_WRAP}[A-Za-z0-9_\-\.+/=~%:]{{4,}})*)",
    re.IGNORECASE,
)
_WRAPPED_PREFIX_SECRET_RE = re.compile(
    rf"\b((?:ey[A-Za-z0-9_-]{{4,}}|hf_[A-Za-z0-9]{{4,}}|ya29\.[A-Za-z0-9_\-\.]{{4,}}|1//[A-Za-z0-9_\-\.]{{4,}})"
    rf"(?:[A-Za-z0-9_\-\.]|{_OPT_BOX_WRAP}[A-Za-z0-9_\-\.]{{4,}})+)"
)
_NAMED_SECRET_RE = re.compile(
    rf"((?:CF_TUNNEL_TOKEN|HF_TOKEN)['\"\\:=\s]+)(?:{_OPT_BOX_WRAP})?(?!\[REDACTED_SECRET\])"
    rf"([A-Za-z0-9_\-\.]{{8,}}(?:{_OPT_BOX_WRAP}[A-Za-z0-9_\-\.]{{4,}})*)"
)
_JWT_EXACT_RE = re.compile(r"^ey[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}(?:\.[A-Za-z0-9_-]{4,})?$")
_HF_EXACT_RE = re.compile(r"^hf_[A-Za-z0-9]{20,}$")
_YA29_EXACT_RE = re.compile(r"^ya29\.[A-Za-z0-9_\-\.]+$")
_REFRESH_EXACT_RE = re.compile(r"^1//[A-Za-z0-9_\-\.]+$")
_SECRET_PATTERNS = [
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(r"ya29\.[A-Za-z0-9_\-\.]+"),
    re.compile(r"1//[A-Za-z0-9_\-\.]+"),
    re.compile(r"ey[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}(?:\.[A-Za-z0-9_-]{4,})?"),
]
_REDACTED_PLACEHOLDER = "[REDACTED_SECRET]"


def _strip_box_wrap(val: str) -> str:
    return _RICH_BOX_WRAP_RE.sub("", val)


def redact_secrets(text: str) -> str:
    if not text:
        return text
    out = _PROXY_TOKEN_PARAM_RE.sub(lambda m: f"{m.group(1)}{_REDACTED_PLACEHOLDER}", out := text)

    def _sub_bearer(m: re.Match[str]) -> str:
        prefix = "Bearer " if _RICH_BOX_WRAP_RE.search(m.group(1)) else m.group(1)
        return f"{prefix}{_REDACTED_PLACEHOLDER}" if len(_strip_box_wrap(m.group(2))) >= 20 else m.group(0)

    out = _BEARER_WRAP_CAND_RE.sub(_sub_bearer, out)
    out = _NAMED_SECRET_RE.sub(
        lambda m: f"{_strip_box_wrap(m.group(1))}{_REDACTED_PLACEHOLDER}"
        if len(_strip_box_wrap(m.group(2))) >= 20
        else m.group(0),
        out,
    )
    if "│" in out or "┃" in out:
        def _sub_wrapped_tok(m: re.Match[str]) -> str:
            joined = _strip_box_wrap(m.group(1))
            if (
                _JWT_EXACT_RE.match(joined)
                or _HF_EXACT_RE.match(joined)
                or _YA29_EXACT_RE.match(joined)
                or _REFRESH_EXACT_RE.match(joined)
            ):
                return _REDACTED_PLACEHOLDER
            return m.group(0)

        out = _WRAPPED_PREFIX_SECRET_RE.sub(_sub_wrapped_tok, out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(_REDACTED_PLACEHOLDER, out)
    return out


def clip_redacted(text: str, limit: int) -> str:
    """Truncate already-redacted text without slicing `[REDACTED_SECRET]` mid-placeholder."""
    if len(text) <= limit:
        return text
    plen = len(_REDACTED_PLACEHOLDER)
    search_from = max(0, limit - plen)
    idx = text.find(_REDACTED_PLACEHOLDER, search_from)
    if idx != -1 and idx < limit < idx + plen:
        return text[: idx + plen]
    return text[:limit]


class ColabError(RuntimeError):
    pass


class ColabRunner(Protocol):
    async def sessions(self) -> list[str]: ...
    async def session_details(self) -> dict[str, dict[str, str]]: ...
    async def new(self, name: str, accelerator: str, high_mem: bool = False, timeout: float = 180) -> None: ...
    async def upload(self, name: str, src: str, dst: str) -> None: ...
    def exec_stream(self, name: str, code: str, timeout_s: int) -> AsyncIterator[str]: ...
    async def stop(self, name: str) -> None: ...
    async def ccu_info(self) -> float | None: ...
    async def wait_for_kernel(self, name: str, attempts: int = 5) -> bool:
        """Wait until the kernel answers an exec.

        Right after `colab new` + upload the kernel can still be settling; a `colab exec` started
        in that window can hang in the CLI's connect step (the kernel itself is fine - a later exec
        works instantly). Probing with a short timeout keeps a stuck connect from parking the
        whole boot for the full budget.
        """
        for i in range(1, attempts + 1):
            try:
                await self.exec_quick(name, "print('kit-kernel-ready')", timeout_s=45)
                await asyncio.sleep(2)
                return True
            except Exception as e:  # noqa: BLE001
                log.warning("kernel probe %d/%d failed: %s", i, attempts, e)
                await asyncio.sleep(8)
        return False

    async def touch_heartbeat(self, name: str) -> bool: ...
    async def queue_busy(self, name: str) -> bool | None: ...
    async def inspect_runtime_logs(self, name: str, comfy_off: int = 0, wd_off: int = 0) -> dict[str, Any]: ...
    async def adopt_unassigned(
        self,
        name: str,
        candidates: list[str] | None = None,
        allow_any_gpu: bool = True,
        *,
        dry_run: bool = False,
        ignore_target_local: bool = False,
    ) -> dict[str, Any] | None: ...


class ColabCLI:
    def __init__(self, binary: str = "colab", token_dir: str = ""):
        self.binary = binary
        self.env = dict(os.environ)
        if token_dir:
            # google-colab-cli keeps legacy config under XDG_CONFIG_HOME; >=0.8.0 uses keyring
            self.env["XDG_CONFIG_HOME"] = token_dir
            self.env["COLAB_TOKEN_DIR"] = token_dir
        apps_dir = str(Path(__file__).resolve().parent.parent)
        existing_py = self.env.get("PYTHONPATH", "")
        py_parts = [p for p in existing_py.split(os.pathsep) if p]
        if apps_dir not in py_parts:
            self.env["PYTHONPATH"] = os.pathsep.join([apps_dir, *py_parts])
        if self.env.get("PYTHON_KEYRING_BACKEND") == "file_keyring.FileKeyring":
            self.env["PYTHON_KEYRING_BACKEND"] = "gate.file_keyring.FileKeyring"
        if not self.env.get("PYTHON_KEYRING_BACKEND"):
            has_keyring_file = bool(token_dir and (Path(token_dir) / "keyring.json").is_file())
            headless_linux = sys.platform.startswith("linux") and not self.env.get("DBUS_SESSION_BUS_ADDRESS")
            if has_keyring_file or headless_linux:
                self.env["PYTHON_KEYRING_BACKEND"] = "gate.file_keyring.FileKeyring"
        # the CLI is Python: without this its stdout is block-buffered on a pipe and `exec` output
        # (setup progress) would only arrive in 4-8 KB chunks or at the very end
        self.env["PYTHONUNBUFFERED"] = "1"
        # Mitigate google-colab-cli #285 / #279 / #282 / PR #386:
        # 1) Default 10s HTTP/WS timeout causes false failures on cold kernels; raise to 60s.
        # 2) Google's edge drops `POST /tun/m/assign` with HTTP 503/504 after ~30.3s even when the
        #    backend finishes provisioning that exact `notebook_hash` at ~31-36s. Keep 1 bounded
        #    same-hash retry (6s backoff -> `_get_assignment(same_nbh)` reconciliation + 1 retry POST,
        #    fitting cleanly inside `colab_alloc_timeout_s = 95s`) instead of 0 (which threw away the
        #    queue hash) or the upstream default 3 (`10s -> 20s -> 40s`, which exceeded outer timeouts).
        self.env.setdefault("REQUEST_TIMEOUT", "60")
        self.env.setdefault("COLAB_CLI_REQUEST_TIMEOUT", self.env["REQUEST_TIMEOUT"])
        self.env.setdefault("COLAB_CLI_ASSIGN_RETRIES", "1")
        self.env.setdefault("COLAB_CLI_RETRY_BACKOFF", "6")

    async def _run(self, *args: str, stdin: str | None = None, timeout: float = 600) -> str:
        proc = await asyncio.create_subprocess_exec(
            self.binary, *args, env=self.env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin else None), timeout)
        except asyncio.TimeoutError as e:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            raise ColabError(f"colab {args[0]} timed out") from e
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
        text = out.decode(errors="replace")
        if proc.returncode:
            clean = redact_secrets(text).strip()
            raise ColabError(f"colab {args[0]} failed ({proc.returncode}): {clean[-500:]}")
        return text

    async def sessions(self) -> list[str]:
        try:
            out = await self._run("sessions", timeout=60)
        except ColabError as e:
            msg = str(e).lower()
            if "no active session" in msg or "no session" in msg:
                return []
            raise
        return parse_sessions(out)

    async def session_details(self) -> dict[str, dict[str, str]]:
        try:
            out = await self._run("sessions", timeout=60)
        except ColabError as e:
            msg = str(e).lower()
            if "no active session" in msg or "no session" in msg:
                return {}
            raise
        return parse_session_details(out)

    async def new(self, name: str, accelerator: str, high_mem: bool = False, timeout: float = 180) -> None:
        args = ["new", "-s", name, "--gpu", accelerator]
        if high_mem and accelerator in ("A100", "T4", "CPU"):
            args.append("--high-mem")
        await self._run(*args, timeout=timeout)

    async def upload(self, name: str, src: str, dst: str) -> None:
        # Tradeoff: `upload` only transfers lightweight runtime bundles (`kit.tgz`, `fetch-plan.json`,
        # `setup.py`, a few hundred KB—never multi-GB model weights). A 150s per-attempt ceiling avoids
        # parking a wedged proxy socket for 3 × 600s (~30 min) across `_upload_reliably` retries while
        # still giving slow cross-border links 2.5 minutes per attempt.
        await self._run("upload", "-s", name, src, dst, timeout=150)

    async def exec_quick(self, name: str, code: str, timeout_s: int = 60) -> str:
        """One-shot exec with a hard timeout - used to probe whether the kernel is ready."""
        return await self._run("exec", "-s", name, "--timeout", str(timeout_s),
                               stdin=code, timeout=timeout_s + 30)

    async def exec_stream(self, name: str, code: str, timeout_s: int):
        proc = await asyncio.create_subprocess_exec(
            self.binary, "exec", "-s", name, "--timeout", str(timeout_s), env=self.env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        assert proc.stdin and proc.stdout
        proc.stdin.write(code.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=120)
                except asyncio.TimeoutError as e:
                    proc.kill()
                    raise ColabError("colab exec stream stalled (no output for 120s)") from e
                if not raw:
                    break
                line = raw.decode(errors="replace").rstrip("\n")
                yield line
                if line.strip().startswith("RuntimeError: Connection was lost."):
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                    raise ColabError("colab exec connection lost")
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                proc.kill()
                rc = await proc.wait()
            if rc:
                raise ColabError(f"colab exec exited with {rc}")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    async def stop(self, name: str) -> None:
        try:
            await self._run("stop", "-s", name, timeout=180)
        except ColabError as e:
            msg = str(e).lower()
            if any(k in msg for k in ("not found", "no such", "404", "unknown")):
                log.info("colab stop %s: instance already released (%s)", name, e)
                return
            raise

    async def ccu_info(self) -> float | None:
        info = await self.usage_info()
        return info.get("balance")

    async def usage_info(self) -> dict[str, Any]:
        for args in (("usage", "--json"), ("usage",)):
            try:
                out = await self._run(*args, timeout=60)
                return parse_usage_info(out)
            except ColabError as e:
                if "--json" in args and ("unrecognized" in str(e).lower() or "no such option" in str(e).lower() or "usage:" in str(e).lower()):
                    continue
                return {"balance": None, "consumption_rate": None, "eligible_gpus": []}
        return {"balance": None, "consumption_rate": None, "eligible_gpus": []}

    async def wait_for_kernel(self, name: str, attempts: int = 5) -> bool:
        """Wait until the kernel answers an exec.

        Right after `colab new` + upload the kernel can still be settling; a `colab exec` started
        in that window can hang in the CLI's connect step (the kernel itself is fine - a later exec
        works instantly). Probing with a short timeout keeps a stuck connect from parking the
        whole boot for the full budget.
        """
        for i in range(1, attempts + 1):
            try:
                await self.exec_quick(name, "print('kit-kernel-ready')", timeout_s=45)
                await asyncio.sleep(2)
                return True
            except Exception as e:  # noqa: BLE001
                log.warning("kernel probe %d/%d failed: %s", i, attempts, e)
                await asyncio.sleep(8)
        return False

    async def touch_heartbeat(self, name: str) -> bool:
        try:
            code = "import time; open('/content/kit_heartbeat', 'w').write(str(time.time()))\n"
            await self._run("exec", "-s", name, "--timeout", "20", stdin=code, timeout=25)
            return True
        except Exception as e:
            log.warning("touch_heartbeat via colab exec failed: %s", e)
            return False

    async def queue_busy(self, name: str) -> bool | None:
        """Probe inside the VM when the HTTP tunnel cannot report the queue."""
        code = (
            "import json, urllib.request\n"
            "with urllib.request.urlopen('http://127.0.0.1:8188/prompt', timeout=3) as r:\n"
            "    print('KIT_QUEUE', json.load(r)['exec_info']['queue_remaining'])\n"
        )
        try:
            result = await self.exec_quick(name, code, timeout_s=10)
            for line in result.splitlines():
                found = re.fullmatch(r"KIT_QUEUE (\d+)", line.strip())
                if found:
                    return int(found[1]) > 0
        except (ColabError, asyncio.TimeoutError, OSError):
            pass  # Neither a tunnel error nor a kernel timeout proves the queue is empty.
        return None

    def _resolve_colab_python(self) -> str:
        """Locate the Python interpreter backing `self.binary` (supports isolated uv/pipx tool venvs)."""
        bin_path = shutil.which(self.binary) or self.binary
        try:
            p = Path(bin_path)
            if p.is_file():
                raw = p.read_bytes()[:1_048_576]
                shebang_line = ""
                if raw.startswith(b"#!"):
                    shebang_line = raw.splitlines()[0][2:].strip().decode("utf-8", errors="ignore")
                elif raw.startswith(b"MZ"):
                    # Windows distlib / uv / pipx `.exe` console-script launcher embeds `#!<python.exe>`
                    # immediately before the appended `PK\x03\x04` zip archive payload.
                    pk_idx = raw.rfind(b"PK\x03\x04")
                    search_buf = raw[:pk_idx] if pk_idx > 0 else raw
                    sb_idx = search_buf.rfind(b"#!")
                    if sb_idx >= 0:
                        shebang_line = search_buf[sb_idx + 2:].splitlines()[0].strip().decode("utf-8", errors="ignore")
                if shebang_line:
                    parts = [x.strip('"') for x in shlex.split(shebang_line, posix=(os.name != "nt"))]
                    if parts:
                        exe_name = Path(parts[0]).name.lower()
                        if exe_name in ("env", "env.exe"):
                            for tok in parts[1:]:
                                if tok.startswith("-") or "=" in tok:
                                    continue
                                found = shutil.which(tok)
                                if found:
                                    return found
                                break
                        elif Path(parts[0]).is_file():
                            return parts[0]
                resolved = p.resolve()
                venv_dir = resolved.parent
                if (venv_dir / "pyvenv.cfg").is_file() or (venv_dir.parent / "pyvenv.cfg").is_file():
                    for cand_py in ("python.exe", "python3", "python"):
                        sib = venv_dir / cand_py
                        if sib.is_file():
                            return str(sib)
        except OSError:
            pass
        return sys.executable

    async def adopt_unassigned(
        self,
        name: str,
        candidates: list[str] | None = None,
        allow_any_gpu: bool = True,
        *,
        dry_run: bool = False,
        ignore_target_local: bool = False,
    ) -> dict[str, Any] | None:
        """Inspect or claim an active unassigned (`[?]`) Colab GPU runtime (e.g. connected in Colab Web UI
        or orphaned by a late edge timeout) into `colab_cli`'s local `StateStore` under `name`.

        When `dry_run=True`, performs a read-only check without modifying `StateStore` (`sessions.json`).
        When `ignore_target_local=True`, excludes any live endpoint already bound to `name` in `StateStore`
        (used in `State.FAILED` so a failed CLI VM is never misidentified as a newly connected Web GPU).

        Intentional graceful degradation: this is an opportunistic probe alongside standard
        `colab new` hunting; if `colab_cli` internals or transient network calls fail here, we log and
        return `None` so primary allocation hunting and the sleep home page are never blocked.
        """
        payload = json.dumps({
            "name": name,
            "candidates": [str(c).strip().upper() for c in (candidates or []) if str(c).strip()],
            "allow_any_gpu": bool(allow_any_gpu),
            "dry_run": bool(dry_run),
            "ignore_target_local": bool(ignore_target_local),
        })
        script = (
            "import json, sys\n"
            "from colab_cli.common import state\n"
            "from colab_cli.state import SessionState\n"
            "cfg = json.loads(sys.argv[1])\n"
            "target_name = str(cfg['name'])\n"
            "cands = [str(c).strip().upper() for c in (cfg.get('candidates') or []) if str(c).strip()]\n"
            "allow_any = bool(cfg.get('allow_any_gpu', True))\n"
            "dry_run = bool(cfg.get('dry_run', False))\n"
            "ignore_target_local = bool(cfg.get('ignore_target_local', False))\n"
            "local_sessions = state.store.list()\n"
            "assignments = state.client.list_assignments()\n"
            "live_by_ep = {a.endpoint: a for a in assignments}\n"
            "bound_other_eps = {\n"
            "    s.endpoint for s_name, s in local_sessions.items()\n"
            "    if (ignore_target_local or s_name != target_name) and s.endpoint in live_by_ep\n"
            "}\n"
            "gpu_pool = []\n"
            "for a in assignments:\n"
            "    if a.endpoint in bound_other_eps:\n"
            "        continue\n"
            "    info = getattr(a, 'runtime_proxy_info', None)\n"
            "    if not (getattr(a, 'endpoint', '') and info and getattr(info, 'token', '') and getattr(info, 'url', '')):\n"
            "        continue\n"
            "    var_name = getattr(a.variant, 'name', None) or str(a.variant or '')\n"
            "    acc_val = (getattr(a.accelerator, 'value', None) or str(a.accelerator or '')).strip().upper()\n"
            "    if str(var_name).upper() != 'GPU' or acc_val in ('', 'NONE', 'CPU'):\n"
            "        continue\n"
            "    gpu_pool.append((acc_val, a))\n"
            "chosen, chosen_acc = None, ''\n"
            "cur_local = None if ignore_target_local else local_sessions.get(target_name)\n"
            "if cur_local is not None:\n"
            "    for acc_val, a in gpu_pool:\n"
            "        if a.endpoint == cur_local.endpoint:\n"
            "            chosen_acc, chosen = acc_val, a\n"
            "            break\n"
            "if chosen is None and cands:\n"
            "    for want in cands:\n"
            "        for acc_val, a in gpu_pool:\n"
            "            if acc_val == want:\n"
            "                chosen_acc, chosen = acc_val, a\n"
            "                break\n"
            "        if chosen is not None:\n"
            "            break\n"
            "if chosen is None and allow_any and gpu_pool:\n"
            "    chosen_acc, chosen = gpu_pool[0]\n"
            "if chosen is None:\n"
            "    print('KIT_ADOPT_JSON ' + json.dumps({'adopted': False, 'available': False}))\n"
            "    sys.exit(0)\n"
            "shape_name = getattr(chosen.machine_shape, 'name', None) or str(chosen.machine_shape or 'STANDARD')\n"
            "var_name = getattr(chosen.variant, 'name', None) or 'GPU'\n"
            "if not dry_run:\n"
            "    info = chosen.runtime_proxy_info\n"
            "    sess = SessionState(\n"
            "        name=target_name,\n"
            "        token=info.token,\n"
            "        url=info.url,\n"
            "        endpoint=chosen.endpoint,\n"
            "        token_expires_at=info.expires_at() if hasattr(info, 'expires_at') else None,\n"
            "        variant=str(var_name).upper(),\n"
            "        accelerator=chosen_acc,\n"
            "        machine_shape=str(shape_name).upper(),\n"
            "    )\n"
            "    # Intentional trade-off: rely on StateStore's built-in filelock without extra cross-process\n"
            "    # lock coupling against `colab new`; Colab's per-account GPU cap already serializes dual GPU grants.\n"
            "    state.store.add(sess)\n"
            "print('KIT_ADOPT_JSON ' + json.dumps({\n"
            "    'adopted': not dry_run,\n"
            "    'available': True,\n"
            "    'accelerator': chosen_acc,\n"
            "    'high_mem': str(shape_name).upper() == 'HIGH_RAM',\n"
            "    'endpoint': chosen.endpoint,\n"
            "}))\n"
        )
        py_exe = self._resolve_colab_python()
        proc = await asyncio.create_subprocess_exec(
            py_exe, "-c", script, payload,
            env=self.env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=25.0)
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            raise
        except Exception as exc:  # noqa: BLE001
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            log.debug("adopt_unassigned(%s) timed out or errored: %s", name, exc)
            return None
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
        text = out.decode(errors="replace")
        if proc.returncode:
            log.debug("adopt_unassigned(%s) exited %s: %s", name, proc.returncode, text[-300:])
            return None
        for ln in reversed(text.splitlines()):
            s = ln.strip()
            if s.startswith("KIT_ADOPT_JSON "):
                try:
                    parsed = json.loads(s[len("KIT_ADOPT_JSON "):])
                    if isinstance(parsed, dict) and (parsed.get("adopted") or (dry_run and parsed.get("available"))):
                        return parsed
                except ValueError:
                    pass
                return None
        return None

    async def inspect_runtime_logs(self, name: str, comfy_off: int = 0, wd_off: int = 0) -> dict[str, Any]:
        """Fallback kernel inspection used when ComfyUI HTTP (:8188 / tunnel) returns 502 or is unreachable."""
        code = f"""
import json, os, time
alive = os.system("pgrep -f 'main.py --listen' > /dev/null 2>&1") == 0
def _inc(p, off, proc_alive=True):
    if not os.path.isfile(p): return [], 0
    try:
        sz = os.path.getsize(p)
        off = max(0, sz - 16384) if (off < 0 or off > sz) else off
        if off >= sz: return [], sz
        st = max(off, sz - 32768)
        with open(p, 'rb') as f:
            f.seek(st); ch = f.read(sz - st)
    except OSError:
        return [], max(0, off)
    if not ch: return [], st
    nl = ch.rfind(b'\\n')
    if nl < 0:
        if proc_alive and len(ch) < 4096: return [], st
        consumed, next_off = ch, st + len(ch)
    else:
        consumed, next_off = ch[:nl+1], st + nl + 1
    txt = consumed.decode('utf-8', errors='replace')
    return [ln.rstrip('\\r').rsplit('\\r', 1)[-1].rstrip()[:1200] for ln in txt.split('\\n') if ln.strip()][-120:], next_off
c_lines, c_off = _inc('/content/kit_logs/comfyui.log', {int(comfy_off)}, alive)
w_lines, w_off = _inc('/content/kit_logs/watchdog.log', {int(wd_off)}, True)
crash = None
if os.path.isfile('/content/.kit_last_crash.json'):
    try: crash = json.loads(open('/content/.kit_last_crash.json', encoding='utf-8', errors='replace').read())
    except Exception: crash = None
tel = {{}}
try:
    m = {{}}
    for ln in open('/proc/meminfo'):
        ps = ln.split()
        if len(ps) >= 2 and ps[0] in ('MemTotal:', 'MemAvailable:'): m[ps[0][:-1]] = int(ps[1]) * 1024
    if m.get('MemTotal'):
        tel['ram_total_gb'] = round(m['MemTotal'] / (1024**3), 2)
        tel['ram_avail_gb'] = round(m.get('MemAvailable', 0) / (1024**3), 2)
        tel['ram_used_gb'] = round(max(0, m['MemTotal'] - m.get('MemAvailable', 0)) / (1024**3), 2)
except Exception: pass
try: open('/content/kit_heartbeat', 'w').write(str(time.time()))
except Exception: pass
print('KIT_DIAG_JSON ' + json.dumps({{'ok': True, 'comfy_alive': alive, 'comfy_lines': c_lines, 'comfy_off': c_off, 'watchdog_lines': w_lines, 'wd_off': w_off, 'telemetry': tel, 'last_crash': crash}}))
"""
        try:
            out = await self.exec_quick(name, code, timeout_s=20)
            for ln in reversed((out or "").splitlines()):
                s = ln.strip()
                if s.startswith("KIT_DIAG_JSON "):
                    parsed = json.loads(s[len("KIT_DIAG_JSON "):])
                    if isinstance(parsed, dict):
                        return parsed
        except Exception as e:  # noqa: BLE001
            log.warning("inspect_runtime_logs(%s) failed: %s", name, e)
            return {"ok": False, "error": str(e)}
        return {"ok": False, "error": "no_diag_payload"}


_FATAL_AUTH_PHRASES = (
    "re-authenticate",
    "reauthenticate",
    "unauthorized",
    "forbidden",
    "invalid_grant",
    "token expired",
    "token has been expired or revoked",
    "not logged in",
    "login required",
    "suspected abusive activity",
    "blocked from accessing",
)
_FATAL_CLI_USAGE_PHRASES = (
    "invalid accelerator",
    "unrecognized arguments",
    "no such option",
    "invalid value for",
)
_FATAL_HTTP_STATUS_RE = re.compile(
    r"(?:\bhttp[/\s]*\d(?:\.\d)?\s+|\bstatus(?:\s+code)?[\s:=]+|\berror[\s:=]+)(?:401|403)\b"
    r"|\b(?:401|403)\s*:\s*[a-z]"
)
_TRANSIENT_NETWORK_MARKERS = (
    "sslerror",
    "ssleoferror",
    "unexpected_eof",
    "eof occurred",
    "max retries exceeded",
    "httpsconnectionpool",
    "connecttimeout",
    "connectionerror",
    "connectionreset",
    "connection reset",
    "connection aborted",
    "remotedisconnected",
    "remote end closed",
    "brokenpipe",
    "broken pipe",
    "proxyerror",
    "network is unreachable",
    "temporary failure in name resolution",
    "name or service not known",
)
_SESSION_LIMIT_MARKERS = (
    "too many active sessions",
    "too many sessions",
    "maximum number of active sessions",
    "max active sessions",
    "active session limit",
    "maximum concurrent sessions",
    "concurrent session limit",
)
_RETRYABLE_ALLOC_MARKERS = (
    "502",
    "503",
    "504",
    "429",
    "too many requests",
    "rate limit",
    "rate-limit",
    "service unavailable",
    "no gpu",
    "capacity",
    "unavailable",
    "timed out",
    "timeout",
    "readtimeout",
    "assignment",
    "quota",
    *_SESSION_LIMIT_MARKERS,
    *_TRANSIENT_NETWORK_MARKERS,
)
_RATE_LIMIT_MARKERS = (
    "429",
    "too many requests",
    "rate limit",
    "rate-limit",
)
_AMBIGUOUS_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "readtimeout",
    "504",
    "gateway time-out",
)


def _normalize_error_text(err: Exception | str) -> tuple[str, str]:
    """Return `(spaced_lower, joined_lower)` stripping Rich box borders so 80-col wrapped words still match."""
    raw = str(err).lower()
    no_borders = re.sub(r"[│┃╭╮╯╰─━]+", " ", raw)
    spaced = " ".join(no_borders.split())
    # Re-join lines where Rich wrapped a single token/URL across box borders
    compact_lines = "".join(line.strip(" │┃") for line in raw.splitlines())
    return spaced, compact_lines


def is_fatal_alloc_error(err: Exception | str) -> bool:
    """Return True only for genuine OAuth/auth expiration, account anti-abuse blocks, or invalid CLI args."""
    spaced, compact = _normalize_error_text(err)
    if any(p in spaced or p in compact for p in _FATAL_CLI_USAGE_PHRASES):
        return True
    if any(p in spaced or p in compact for p in _FATAL_AUTH_PHRASES):
        return True
    return bool(_FATAL_HTTP_STATUS_RE.search(spaced))


_LOCAL_DETERMINISTIC_ERRNOS = frozenset(
    code
    for name in (
        "ENOENT", "EACCES", "EPERM", "EISDIR", "ENOTDIR", "ENOSPC", "ENOEXEC", "EBADF",
        "EROFS", "EINVAL", "EEXIST", "ENAMETOOLONG", "EMFILE", "ENFILE", "EXDEV",
        "ECHILD", "ESRCH", "EFAULT", "ELOOP",
    )
    if (code := getattr(errno, name, None)) is not None
)
_UPLOAD_TIMEOUT_MARKERS = (
    "colab upload timed out",
    "connecttimeout",
    "readtimeout",
    "writetimeout",
    "pooltimeout",
    "connection timed out",
    "write operation timed out",
    "read operation timed out",
    "gateway time-out",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway",
    "502 server error",
    "503 server error",
    "504 server error",
    "http 502",
    "http 503",
    "http 504",
    "429 too many requests",
    "too many requests",
    "rate limit",
)


def is_transient_network_error(err: Exception | str) -> bool:
    """Return True for proxy/cross-border TLS resets (`SSLError`, `UNEXPECTED_EOF`, `ConnectionError`, etc.)."""
    if isinstance(err, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)):
        return False
    if isinstance(err, OSError) and getattr(err, "errno", None) in _LOCAL_DETERMINISTIC_ERRNOS:
        return False
    if isinstance(err, (ConnectionError, OSError)) and not isinstance(err, (TimeoutError, asyncio.TimeoutError)):
        if not is_fatal_alloc_error(err):
            return True
    spaced, compact = _normalize_error_text(err)
    if is_fatal_alloc_error(err):
        return False
    return any(m in spaced or m in compact for m in _TRANSIENT_NETWORK_MARKERS)


def is_retryable_upload_error(err: Exception | str) -> bool:
    """Return True only for transient transport/proxy resets or explicit upload/gateway timeouts."""
    if isinstance(err, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)):
        return False
    if isinstance(err, OSError) and getattr(err, "errno", None) in _LOCAL_DETERMINISTIC_ERRNOS:
        return False
    if is_fatal_alloc_error(err):
        return False
    if isinstance(err, (TimeoutError, asyncio.TimeoutError)) or is_transient_network_error(err):
        return True
    spaced, compact = _normalize_error_text(err)
    return any(m in spaced or m in compact for m in _UPLOAD_TIMEOUT_MARKERS)


def is_retryable_alloc_error(err: Exception | str) -> bool:
    """Return True for transient Colab allocation or network failures; False for fatal auth or usage errors."""
    if is_fatal_alloc_error(err):
        return False
    if isinstance(err, (TimeoutError, asyncio.TimeoutError)):
        return True
    spaced, compact = _normalize_error_text(err)
    return any(m in spaced or m in compact for m in _RETRYABLE_ALLOC_MARKERS)


def is_session_limit_alloc_error(err: Exception | str) -> bool:
    """Return True when Colab rejects provisioning because the account hit its concurrent active session cap."""
    if is_fatal_alloc_error(err):
        return False
    spaced, compact = _normalize_error_text(err)
    return any(m in spaced or m in compact for m in _SESSION_LIMIT_MARKERS)


def is_rate_limit_alloc_error(err: Exception | str) -> bool:
    """Return True when Colab rejects rapid requests with HTTP 429 / rate-limit errors."""
    if is_fatal_alloc_error(err):
        return False
    spaced, compact = _normalize_error_text(err)
    return any(m in spaced or m in compact for m in _RATE_LIMIT_MARKERS)


def is_ambiguous_timeout_error(err: Exception | str) -> bool:
    """Return True when an allocation request timed out and could have provisioned a VM server-side."""
    if isinstance(err, (TimeoutError, asyncio.TimeoutError)):
        return True
    spaced, compact = _normalize_error_text(err)
    return any(m in spaced or m in compact for m in _AMBIGUOUS_TIMEOUT_MARKERS)


_DYNAMIC_GPU_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9_-]*[0-9][A-Z0-9_-]*$")


def _detect_gpu_tier(hardware: str, endpoint: str = "") -> str:
    hw = (hardware or "").upper()
    for tier in ("G4", "A100", "H100", "L4", "T4"):
        if re.search(rf"\b{tier}\b", hw):
            return tier
    if "RTX PRO" in hw or "BLACKWELL" in hw:
        return "G4"
    # Match future NVIDIA/Colab GPU tiers (e.g. "NVIDIA B200", "NVIDIA H200-SXM", "NVIDIA L40S")
    for tok in re.findall(r"\b([A-Z][A-Z0-9]*[0-9][A-Z0-9]*)\b", hw):
        if tok in ("SXM4", "SXM5", "PCIE", "NVL") or re.fullmatch(r"\d+GB|[A-Z]*\d+GB", tok):
            continue
        if len(tok) <= 12 and _DYNAMIC_GPU_TOKEN_RE.fullmatch(tok):
            return tok
    ep = (endpoint or "").lower()
    for tier in ("g4", "a100", "h100", "l4", "t4"):
        if re.search(rf"(?:^|[-_]){tier}(?:[-_]|$)", ep):
            return tier.upper()
    m_ep = re.search(r"(?:^|[-_])gpu[-_]([a-z][a-z0-9]*[0-9][a-z0-9]*)(?:[-_]|$)", ep)
    if m_ep:
        cand = m_ep.group(1).upper()
        if len(cand) <= 12 and _DYNAMIC_GPU_TOKEN_RE.fullmatch(cand):
            return cand
    return ""


def parse_sessions(text: str) -> list[str]:
    """`colab sessions` (0.7.x) prints one line per server-side assignment:
    `[name] endpoint | Hardware: L4 | Shape: ... | Variant: GPU`; `[?]` = assignment with no local name."""
    return [m.group(1) for line in text.splitlines()
            if " | " in line and (m := re.match(r"^\s*\[([^\]]+)\]\s", line))]


def parse_session_details(text: str) -> dict[str, dict[str, str]]:
    """Parse `colab sessions` output into `{name: {endpoint, hardware, shape, variant, accelerator}}`."""
    details: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        if " | " not in line:
            continue
        m = re.match(r"^\s*\[([^\]]+)\]\s+(.+)$", line)
        if not m:
            continue
        name = m.group(1).strip()
        parts = [p.strip() for p in m.group(2).split("|")]
        if not parts:
            continue
        entry: dict[str, str] = {"endpoint": parts[0]}
        for seg in parts[1:]:
            if ":" in seg:
                k, v = seg.split(":", 1)
                entry[k.strip().lower()] = v.strip()
        accel = _detect_gpu_tier(entry.get("hardware", ""), entry.get("endpoint", ""))
        if accel:
            entry["accelerator"] = accel
        details[name] = entry
    return details


def parse_ccu_balance(text: str) -> float | None:
    """Best effort: accept JSON with a balance-like key or a 'balance: 123.4' line."""
    return parse_usage_info(text).get("balance")


def parse_usage_info(text: str) -> dict[str, Any]:
    """Parse `colab usage` / `ccu-info` output into `{balance, consumption_rate, eligible_gpus}`."""
    balance: float | None = None
    rate: float | None = None
    eligible: list[str] = []

    def _add_gpu(raw_val: Any) -> None:
        cand = str(raw_val or "").strip().upper()
        if not cand or cand in ("CPU", "NONE", "NULL"):
            return
        if cand in ("L4", "G4", "A100", "H100", "T4") or (len(cand) <= 24 and _DYNAMIC_GPU_TOKEN_RE.fullmatch(cand)):
            if cand not in eligible:
                eligible.append(cand)

    try:
        d = json.loads(text)
        if isinstance(d, dict):
            for k in ("currentBalance", "balance", "remaining", "ccu", "paidBalance"):
                if k in d and d[k] is not None:
                    try:
                        balance = float(d[k])
                        break
                    except (TypeError, ValueError):
                        pass
            for k in ("consumptionRate", "consumption_rate", "burnRate", "burn_rate", "hourlyRate"):
                if k in d and d[k] is not None:
                    try:
                        rate = float(d[k])
                        break
                    except (TypeError, ValueError):
                        pass
            for k in ("eligibleGpus", "eligible_gpus", "availableGpus", "gpus"):
                raw_list = d.get(k)
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, dict):
                            _add_gpu(item.get("name") or item.get("id") or item.get("tier"))
                        else:
                            _add_gpu(item)
    except (ValueError, TypeError):
        pass

    if balance is None:
        m = re.search(r"(?:current\s*balance|balance|remaining)[^0-9]*([0-9]+(?:\.[0-9]+)?)", text or "", re.I)
        if m:
            balance = float(m.group(1))
    if rate is None:
        mr = re.search(r"(?:consumption\s*rate|burn\s*rate|rate)[^0-9]*([0-9]+(?:\.[0-9]+)?)", text or "", re.I)
        if mr:
            rate = float(mr.group(1))
    if not eligible:
        mg = re.search(r"(?:eligible|available)\s*gpus?\s*[:=-]\s*([^\r\n]+)", text or "", re.I)
        if mg:
            for part in re.split(r"[,/|;\s]+", mg.group(1).strip()):
                _add_gpu(part.strip("[]()'\""))

    return {"balance": balance, "consumption_rate": rate, "eligible_gpus": eligible}


def parse_nvidia_smi_vram(line: str) -> tuple[str, str] | None:
    """Parse `nvidia-smi --query-gpu=name,memory.total --format=csv,noheader` line into `(gpu_tier, 'XX GB')`."""
    s = (line or "").strip()
    if "," not in s:
        return None
    m = re.match(r"^([^,]+),\s*([0-9]+(?:\.[0-9]+)?)\s*(MiB|MB|GiB|GB)\s*$", s, re.I)
    if not m:
        return None
    hw_name, num_raw, unit = m.group(1).strip(), float(m.group(2)), m.group(3).upper()
    tier = _detect_gpu_tier(hw_name)
    if not tier:
        return None
    gb_raw = num_raw / 1024.0 if unit in ("MIB", "MB") else num_raw
    # Snap common physical GPU memory capacities (e.g. 15360 MiB -> 16 GB, 23034 MiB -> 24 GB, 81920 MiB -> 80 GB)
    snapped = int(round(gb_raw))
    for std in (16, 24, 32, 40, 48, 80, 96, 141, 180, 192, 288):
        if abs(gb_raw - std) <= max(1.8, std * 0.05):
            snapped = std
            break
    if snapped <= 0:
        return None
    return tier, f"{snapped} GB"
