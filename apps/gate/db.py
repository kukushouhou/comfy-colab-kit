"""SQLite database layer for Comfy Colab Kit gate.

Manages agent tokens, RFC 8628 device codes, and dynamic owners.
Database is stored in STATE_DIR / "gate.db" with WAL mode for concurrency.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from aiohttp import web

from .storage import is_video

DB_KEY = web.AppKey("db", object)


def normalize_project_name(name: Any) -> str:
    """Unicode-aware case-insensitive project name key shared across DB, vault, and UI folding."""
    return str(name or "").strip().lower()

ACTIVE_JOB_STATUSES = ("queued", "running", "archiving", "interrupted")
TERMINAL_JOB_STATUSES = ("completed", "failed", "canceled")
ALL_JOB_STATUSES = ACTIVE_JOB_STATUSES + TERMINAL_JOB_STATUSES

# A failed job can be retried. An interrupted one only needs a copy for a possible
# automatic recovery or a result still awaiting archival.
_NEEDS_INPUT = """(j.status IN ('queued','running','archiving','failed')
    OR (j.status='interrupted' AND ((? AND j.retries < j.max_retries)
    OR j.error_message='gate restarted' OR j.error_message LIKE 'archive interrupted:%')))"""


def media_file_type(mime: str | None, filename: str | None) -> str:
    mime, filename = (mime or "").lower(), (filename or "").lower()
    if is_video(mime, filename):
        return "video"
    if mime.startswith("image/") or filename.endswith((".png", ".webp", ".jpg", ".jpeg", ".gif", ".avif", ".bmp")):
        return "image"
    return ""


def is_upload_image(asset: dict[str, Any]) -> bool:
    return asset["kind"] == "input" and media_file_type(asset["mime"], asset["filename"]) == "image"


def _random_user_code() -> str:
    # 8-char base32-like alphabet (no confusing chars: 0/O, 1/I/L)
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    part1 = "".join(random.choice(chars) for _ in range(4))
    part2 = "".join(random.choice(chars) for _ in range(4))
    return f"{part1}-{part2}"


class GateDB:
    def __init__(self, db_path: str | Path, defer_init: bool = False):
        self.path = Path(db_path)
        self._initialized = False
        if not defer_init:
            self.ensure_initialized()

    def ensure_initialized(self) -> None:
        if not self._initialized:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._init_db()
            self._initialized = True

    @contextmanager
    def _get_conn(self) -> Iterator[sqlite3.Connection]:
        self.ensure_initialized()
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            with conn:
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS agent_tokens (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        token_hash TEXT NOT NULL UNIQUE,
                        email TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        last_used_at REAL,
                        revoked INTEGER NOT NULL DEFAULT 0,
                        token_plain TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_tokens_hash ON agent_tokens(token_hash);
                    CREATE INDEX IF NOT EXISTS idx_tokens_email ON agent_tokens(email);

                    CREATE TABLE IF NOT EXISTS device_codes (
                        device_code TEXT PRIMARY KEY,
                        user_code TEXT NOT NULL UNIQUE,
                        client_name TEXT,
                        email TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        token_id TEXT,
                        token_plain TEXT,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_device_user_code ON device_codes(user_code);

                    CREATE TABLE IF NOT EXISTS dynamic_owners (
                        email TEXT PRIMARY KEY,
                        added_by TEXT,
                        created_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS projects (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        color TEXT NOT NULL DEFAULT '#10B981',
                        mode TEXT NOT NULL DEFAULT 'open',
                        password_hash TEXT NOT NULL DEFAULT '',
                        vault_envelope TEXT NOT NULL DEFAULT '',
                        is_system INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS assets (
                        id TEXT PRIMARY KEY,
                        project_id TEXT NOT NULL DEFAULT 'default',
                        encrypted INTEGER NOT NULL DEFAULT 0,
                        sha256 TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        filename TEXT NOT NULL,
                        mime TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        storage_backend TEXT NOT NULL,
                        storage_key TEXT NOT NULL,
                        remote_id TEXT NOT NULL DEFAULT '',
                        thumb_relpath TEXT NOT NULL DEFAULT '',
                        pinned INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_assets_sha_kind ON assets(sha256, kind);
                    CREATE INDEX IF NOT EXISTS idx_assets_storage_key ON assets(storage_key);
                    CREATE INDEX IF NOT EXISTS idx_assets_filename ON assets(filename);

                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        project_id TEXT NOT NULL DEFAULT 'default',
                        client_prompt_id TEXT NOT NULL UNIQUE,
                        comfy_prompt_id TEXT NOT NULL DEFAULT '',
                        profile_id TEXT NOT NULL,
                        workflow_id TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL,
                        submitted_by TEXT NOT NULL DEFAULT '',
                        accelerator TEXT NOT NULL DEFAULT '',
                        prompt_json TEXT NOT NULL,
                        extra_data_json TEXT NOT NULL DEFAULT '{}',
                        prompt_text TEXT NOT NULL DEFAULT '',
                        enhanced_prompt TEXT NOT NULL DEFAULT '',
                        warning_message TEXT NOT NULL DEFAULT '',
                        seed INTEGER,
                        error_message TEXT NOT NULL DEFAULT '',
                        error_node TEXT NOT NULL DEFAULT '',
                        retries INTEGER NOT NULL DEFAULT 0,
                        max_retries INTEGER NOT NULL DEFAULT 2,
                        pinned INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        started_at REAL,
                        finished_at REAL,
                        elapsed_s REAL,
                        est_cu REAL
                    );
                    CREATE INDEX IF NOT EXISTS idx_jobs_profile_created ON jobs(profile_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at ASC);
                    CREATE INDEX IF NOT EXISTS idx_jobs_comfy_prompt_id ON jobs(comfy_prompt_id);

                    CREATE TABLE IF NOT EXISTS job_assets (
                        job_id TEXT NOT NULL,
                        asset_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        node_id TEXT NOT NULL DEFAULT '',
                        field_name TEXT NOT NULL DEFAULT '',
                        idx INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (job_id, asset_id, role, idx)
                    );
                    CREATE INDEX IF NOT EXISTS idx_job_assets_asset_id ON job_assets(asset_id);

                    CREATE TABLE IF NOT EXISTS notification_channels (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        type TEXT NOT NULL,
                        name TEXT NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        config_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS notification_prefs (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS local_admin (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        username TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        session_version INTEGER NOT NULL DEFAULT 1,
                        installed_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS local_sessions (
                        token_hash TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        session_version INTEGER NOT NULL,
                        ip TEXT NOT NULL DEFAULT '',
                        user_agent TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_local_sessions_exp ON local_sessions(expires_at);
                """)
                try:
                    conn.execute("ALTER TABLE agent_tokens ADD COLUMN token_plain TEXT;")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE jobs ADD COLUMN enhanced_prompt TEXT NOT NULL DEFAULT '';")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE jobs ADD COLUMN warning_message TEXT NOT NULL DEFAULT '';")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE jobs ADD COLUMN project_id TEXT NOT NULL DEFAULT 'default';")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE assets ADD COLUMN project_id TEXT NOT NULL DEFAULT 'default';")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE assets ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0;")
                except Exception:
                    pass
                if "pinned" not in {r["name"] for r in conn.execute("PRAGMA table_info(assets)")}:
                    conn.execute("ALTER TABLE assets ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_project_created ON jobs(project_id, created_at DESC);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_project_created ON assets(project_id, created_at DESC);")
                now_ts = time.time()
                conn.execute(
                    """INSERT OR IGNORE INTO projects
                       (id, name, color, mode, password_hash, vault_envelope, is_system, created_at, updated_at)
                       VALUES ('default', '默认项目', '#10B981', 'open', '', '', 1, ?, ?)""",
                    (now_ts, now_ts),
                )
        finally:
            conn.close()

    def create_backup_snapshot(self, dest_path: str | Path) -> Path:
        """Create a consistent SQLite online backup at dest_path atomically."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{secrets.token_hex(4)}.tmp")
        self.ensure_initialized()
        src = sqlite3.connect(str(self.path), timeout=15.0)
        dst = sqlite3.connect(str(tmp), timeout=15.0)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        os.replace(tmp, dest)
        return dest

    # ── Device Code Authorization (RFC 8628) ──────────────────────────────────
    def create_device_code(self, client_name: str = "", expires_in_sec: int = 600) -> dict[str, Any]:
        device_code = f"dev_{secrets.token_hex(16)}"
        user_code = _random_user_code()
        now = time.time()
        expires_at = now + expires_in_sec

        with self._get_conn() as conn:
            conn.execute(
                """INSERT INTO device_codes (device_code, user_code, client_name, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (device_code, user_code, client_name or "AI Agent", now, expires_at)
            )

        return {
            "device_code": device_code,
            "user_code": user_code,
            "expires_in": expires_in_sec,
            "interval": 3,
        }

    def get_device_code_info(self, user_code: str) -> dict[str, Any] | None:
        code = user_code.strip().upper()
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM device_codes WHERE user_code = ?", (code,)).fetchone()
            if not row:
                return None
            now = time.time()
            if row["status"] == "pending" and now > row["expires_at"]:
                conn.execute("UPDATE device_codes SET status = 'expired' WHERE user_code = ?", (code,))
                return {**dict(row), "status": "expired"}
            return dict(row)

    def approve_device_code(self, user_code: str, email: str, token_name: str = "") -> dict[str, Any]:
        code = user_code.strip().upper()
        now = time.time()
        raw_token = f"sk_agent_{secrets.token_hex(24)}"
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        token_id = f"tok_{secrets.token_hex(6)}"

        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM device_codes WHERE user_code = ?", (code,)).fetchone()
            if not row:
                raise ValueError("invalid_user_code")
            if row["status"] != "pending":
                raise ValueError(f"code_already_{row['status']}")
            if now > row["expires_at"]:
                conn.execute("UPDATE device_codes SET status = 'expired' WHERE user_code = ?", (code,))
                raise ValueError("code_expired")

            name = token_name or row["client_name"] or "AI Agent"
            conn.execute(
                """INSERT INTO agent_tokens (id, name, token_hash, email, created_at, revoked, token_plain)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (token_id, name, token_hash, email.lower(), now, raw_token)
            )
            conn.execute(
                """UPDATE device_codes
                   SET status = 'approved', email = ?, token_id = ?, token_plain = ?
                   WHERE user_code = ?""",
                (email.lower(), token_id, raw_token, code)
            )

        return {
            "token_id": token_id,
            "name": name,
            "email": email.lower(),
            "token": raw_token,
        }

    def deny_device_code(self, user_code: str) -> bool:
        code = user_code.strip().upper()
        with self._get_conn() as conn:
            cur = conn.execute(
                "UPDATE device_codes SET status = 'denied' WHERE user_code = ? AND status = 'pending'",
                (code,)
            )
            return cur.rowcount > 0

    def poll_device_token(self, device_code: str) -> dict[str, Any]:
        now = time.time()
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM device_codes WHERE device_code = ?", (device_code,)).fetchone()
            if not row:
                return {"status": "not_found"}
            if row["status"] == "pending":
                if now > row["expires_at"]:
                    conn.execute("UPDATE device_codes SET status = 'expired' WHERE device_code = ?", (device_code,))
                    return {"status": "expired"}
                return {"status": "pending"}
            if row["status"] == "approved":
                token = row["token_plain"]
                if token:
                    # Clear token_plain immediately after first retrieval for security
                    conn.execute("UPDATE device_codes SET token_plain = NULL WHERE device_code = ?", (device_code,))
                return {
                    "status": "approved",
                    "access_token": token,
                    "token_id": row["token_id"],
                    "email": row["email"],
                }
            return {"status": row["status"]}

    # ── Token Management ──────────────────────────────────────────────────────
    def list_tokens(self, email: str = "", is_owner: bool = False) -> list[dict[str, Any]]:
        with self._get_conn() as conn:
            if is_owner and not email:
                rows = conn.execute("SELECT * FROM agent_tokens WHERE revoked = 0 ORDER BY created_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM agent_tokens WHERE email = ? AND revoked = 0 ORDER BY created_at DESC",
                    (email.lower(),)
                ).fetchall()
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "email": r["email"],
                    "created_at": r["created_at"],
                    "last_used_at": r["last_used_at"],
                    "revoked": bool(r["revoked"]),
                    "token": r["token_plain"] if "token_plain" in r.keys() and r["token_plain"] else "",
                }
                for r in rows
            ]

    def create_direct_token(self, email: str, name: str, force_new: bool = False) -> dict[str, Any]:
        norm_email = email.lower()
        now = time.time()
        with self._get_conn() as conn:
            if not force_new:
                existing = conn.execute(
                    """SELECT * FROM agent_tokens
                       WHERE email = ? AND revoked = 0 AND last_used_at IS NULL AND token_plain IS NOT NULL AND token_plain != ''
                       ORDER BY created_at DESC LIMIT 1""",
                    (norm_email,)
                ).fetchone()
                if existing:
                    return {
                        "id": existing["id"],
                        "token_id": existing["id"],
                        "name": existing["name"],
                        "email": existing["email"],
                        "token": existing["token_plain"],
                        "created_at": existing["created_at"],
                        "reused": True,
                    }

            raw_token = f"sk_agent_{secrets.token_hex(24)}"
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            token_id = f"tok_{secrets.token_hex(6)}"

            conn.execute(
                """INSERT INTO agent_tokens (id, name, token_hash, email, created_at, revoked, token_plain)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (token_id, name or "AI Agent", token_hash, norm_email, now, raw_token)
            )

        return {
            "id": token_id,
            "token_id": token_id,
            "name": name,
            "email": norm_email,
            "token": raw_token,
            "created_at": now,
            "reused": False,
        }

    def delete_token(self, token_id: str, email: str, is_owner: bool = False) -> bool:
        with self._get_conn() as conn:
            if is_owner:
                cur = conn.execute("DELETE FROM agent_tokens WHERE id = ?", (token_id,))
            else:
                cur = conn.execute(
                    "DELETE FROM agent_tokens WHERE id = ? AND email = ?",
                    (token_id, email.lower())
                )
            return cur.rowcount > 0

    def revoke_token(self, token_id: str, email: str, is_owner: bool = False) -> bool:
        return self.delete_token(token_id, email, is_owner)

    def verify_token(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token or not raw_token.startswith("sk_agent_"):
            return None
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        now = time.time()
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM agent_tokens WHERE token_hash = ? AND revoked = 0",
                (token_hash,)
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE agent_tokens SET last_used_at = ? WHERE id = ?", (now, row["id"]))
            return {
                "id": row["id"],
                "name": row["name"],
                "email": row["email"],
                "created_at": row["created_at"],
                "last_used_at": now,
            }

    # ── Dynamic Owners Management ─────────────────────────────────────────────
    def list_owners(self) -> list[str]:
        with self._get_conn() as conn:
            rows = conn.execute("SELECT email FROM dynamic_owners ORDER BY email ASC").fetchall()
            return [r["email"] for r in rows]

    def add_owner(self, email: str, added_by: str = "") -> bool:
        norm = email.strip().lower()
        if not norm or "@" not in norm:
            return False
        with self._get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO dynamic_owners (email, added_by, created_at) VALUES (?, ?, ?)",
                (norm, added_by.lower(), time.time())
            )
            return True

    def remove_owner(self, email: str) -> bool:
        with self._get_conn() as conn:
            cur = conn.execute("DELETE FROM dynamic_owners WHERE email = ?", (email.strip().lower(),))
            return cur.rowcount > 0

    # ── Projects Management ───────────────────────────────────────────────────
    @staticmethod
    def _project_row_to_dict(row: sqlite3.Row, *, include_secrets: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "color": str(row["color"] or "#10B981"),
            "mode": str(row["mode"] or "open"),
            "is_system": bool(row["is_system"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        if include_secrets:
            d["password_hash"] = str(row["password_hash"] or "")
            d["vault_envelope"] = str(row["vault_envelope"] or "")
        return d

    def get_project(self, project_id: str, *, include_secrets: bool = True) -> dict[str, Any] | None:
        pid = (project_id or "").strip() or "default"
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
            return self._project_row_to_dict(row, include_secrets=include_secrets) if row else None

    def project_media_counts(self) -> dict[str, int]:
        with self._get_conn() as conn:
            conn.create_function("media_type", 2, media_file_type, deterministic=True)
            rows = conn.execute("""
                SELECT project_id, COUNT(*) FROM (
                    SELECT project_id FROM jobs j WHERE status='completed' OR EXISTS(
                        SELECT 1 FROM job_assets WHERE job_id=j.id AND role='output')
                    UNION ALL
                    SELECT project_id FROM assets WHERE kind='input' AND media_type(mime,filename)='image'
                ) GROUP BY project_id
            """)
            return dict(rows)

    def list_projects(self, *, include_secrets: bool = False) -> list[dict[str, Any]]:
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY is_system DESC, created_at DESC"
            ).fetchall()
            stat_rows = conn.execute(
                """SELECT
                       project_id,
                       COUNT(*) AS total_jobs,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_jobs,
                       SUM(CASE WHEN status IN ('queued', 'running', 'archiving', 'interrupted') THEN 1 ELSE 0 END) AS active_jobs,
                       SUM(CASE WHEN pinned = 1 THEN 1 ELSE 0 END) AS pinned_jobs
                   FROM jobs
                   GROUP BY project_id"""
            ).fetchall()
            stats = {
                str(r["project_id"]): {
                    "total_jobs": int(r["total_jobs"] or 0),
                    "completed_jobs": int(r["completed_jobs"] or 0),
                    "active_jobs": int(r["active_jobs"] or 0),
                    "pinned_jobs": int(r["pinned_jobs"] or 0),
                }
                for r in stat_rows
            }
            result: list[dict[str, Any]] = []
            for r in rows:
                d = self._project_row_to_dict(r, include_secrets=include_secrets)
                st = stats.get(d["id"]) or {
                    "total_jobs": 0,
                    "completed_jobs": 0,
                    "active_jobs": 0,
                    "pinned_jobs": 0,
                }
                d.update(st)
                result.append(d)
            return result

    def list_projects_by_name(
        self, name: str, *, include_secrets: bool = False
    ) -> list[dict[str, Any]]:
        norm = normalize_project_name(name)
        if not norm:
            return []
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY created_at ASC, id ASC",
            ).fetchall()
            return [
                self._project_row_to_dict(r, include_secrets=include_secrets)
                for r in rows
                if normalize_project_name(r["name"]) == norm
            ]

    def create_project(
        self,
        name: str,
        *,
        mode: str = "open",
        color: str = "#10B981",
        password_hash: str = "",
        vault_envelope: str = "",
        project_id: str = "",
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("请输入项目名称")
        if len(clean_name) > 80:
            raise ValueError("项目名称不能超过 80 个字符")
        if mode not in ("open", "passcode", "vault"):
            raise ValueError("无效的项目存储模式")
        clean_color = (color or "").strip()
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", clean_color):
            clean_color = "#0284C7" if mode == "vault" else ("#D97706" if mode == "passcode" else "#10B981")
        pid = project_id or f"prj_{secrets.token_hex(6)}"
        now = time.time()
        with self._get_conn() as conn:
            norm = normalize_project_name(clean_name)
            existing_rows = [
                r
                for r in conn.execute("SELECT name, mode FROM projects").fetchall()
                if normalize_project_name(r["name"]) == norm
            ]
            if existing_rows:
                # Only high-security vaults (mode == 'vault') may share a name with other vaults.
                if mode != "vault" or any(str(r["mode"] or "open") != "vault" for r in existing_rows):
                    raise ValueError("已存在同名项目")
            conn.execute(
                """INSERT INTO projects
                   (id, name, color, mode, password_hash, vault_envelope, is_system, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (pid, clean_name, clean_color, mode, password_hash, vault_envelope, now, now),
            )
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
            assert row is not None
            d = self._project_row_to_dict(row, include_secrets=False)
            d.update({"total_jobs": 0, "completed_jobs": 0, "active_jobs": 0, "pinned_jobs": 0})
            return d

    def rename_project(
        self, project_id: str, *, name: str | None = None, color: str | None = None
    ) -> dict[str, Any] | None:
        pid = (project_id or "").strip()
        if not pid:
            return None
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
            if not row:
                return None
            new_name = str(row["name"])
            if name is not None:
                clean_name = name.strip()
                if not clean_name:
                    raise ValueError("请输入项目名称")
                if len(clean_name) > 80:
                    raise ValueError("项目名称不能超过 80 个字符")
                if row["is_system"] and clean_name != row["name"]:
                    raise ValueError("默认项目不可重命名")
                norm = normalize_project_name(clean_name)
                if norm != normalize_project_name(row["name"]):
                    dup = any(
                        normalize_project_name(r["name"]) == norm
                        for r in conn.execute("SELECT id, name FROM projects WHERE id != ?", (pid,)).fetchall()
                    )
                    if dup:
                        raise ValueError("已存在同名项目")
                new_name = clean_name
            cand_color = (color or "").strip()
            new_color = cand_color if re.fullmatch(r"#[0-9A-Fa-f]{6}", cand_color) else str(row["color"] or "#10B981")
            now = time.time()
            conn.execute(
                "UPDATE projects SET name = ?, color = ?, updated_at = ? WHERE id = ?",
                (new_name, new_color, now, pid),
            )
        projects = self.list_projects(include_secrets=False)
        return next((p for p in projects if p["id"] == pid), None)

    def delete_project(self, project_id: str, *, auto_retry: bool = True) -> dict[str, Any] | None:
        """Delete a non-system project and its jobs/assets safely without touching other projects' assets."""
        pid = (project_id or "").strip()
        if not pid or pid == "default":
            raise ValueError("默认项目不可删除")
        with self._get_conn() as conn:
            proj = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
            if not proj:
                return None
            if proj["is_system"]:
                raise ValueError("默认项目不可删除")
            active = conn.execute(
                "SELECT COUNT(*) AS cnt FROM jobs WHERE project_id = ? AND status IN ('queued', 'running', 'archiving')",
                (pid,),
            ).fetchone()
            if active and int(active["cnt"] or 0) > 0:
                raise RuntimeError("project_has_active_jobs")

            # Another project's pending job cannot recover once its source key is gone.
            if conn.execute(f"""
                SELECT 1 FROM assets a JOIN job_assets ja ON a.id=ja.asset_id JOIN jobs j ON j.id=ja.job_id
                WHERE a.project_id=? AND j.project_id!=? AND ja.role='input'
                  AND {_NEEDS_INPUT} LIMIT 1
            """, (pid, pid, auto_retry)).fetchone():
                raise RuntimeError("project_input_in_use")
            job_rows = conn.execute(
                "SELECT id, profile_id, created_at, started_at FROM jobs WHERE project_id = ?",
                (pid,),
            ).fetchall()
            deleted_manifests = [
                {
                    "job_id": str(r["id"]),
                    "profile_id": str(r["profile_id"]),
                    "ts": float(r["started_at"] or r["created_at"] or time.time()),
                }
                for r in job_rows
            ]
            conn.execute("DELETE FROM job_assets WHERE job_id IN (SELECT id FROM jobs WHERE project_id = ?)", (pid,))
            conn.execute("DELETE FROM job_assets WHERE asset_id IN (SELECT id FROM assets WHERE project_id = ?)", (pid,))
            conn.execute("DELETE FROM jobs WHERE project_id = ?", (pid,))
            # Let the same reference-aware cleanup handle pending uploads and interrupted deletes.
            conn.execute("UPDATE assets SET kind='job_input', pinned=0 WHERE project_id=?", (pid,))
            conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
            return {
                "deleted": True,
                "id": pid,
                "deleted_jobs": len(job_rows),
                "deleted_manifests": deleted_manifests,
            }

    # ── Assets & Durable Job Queue ────────────────────────────────────────────
    @staticmethod
    def _asset_dict(row: sqlite3.Row, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        aid = row["id"]
        thumb_rel = row["thumb_relpath"] or ""
        mime_low = str(row["mime"] or "").lower()
        is_raster_img = mime_low.startswith("image/") and "svg" not in mime_low
        keys = row.keys()
        d = {
            "id": aid,
            "asset_id": aid,
            "project_id": str(row["project_id"] or "default") if "project_id" in keys else "default",
            "encrypted": bool(row["encrypted"]) if "encrypted" in keys else False,
            "sha256": row["sha256"],
            "kind": row["kind"],
            "filename": row["filename"],
            "mime": row["mime"],
            "size_bytes": int(row["size_bytes"]),
            "storage_backend": row["storage_backend"],
            "storage_key": row["storage_key"],
            "remote_id": row["remote_id"] or "",
            "thumb_relpath": thumb_rel,
            "created_at": float(row["created_at"]),
            "pinned": bool(row["pinned"]),
            "has_thumb": bool(thumb_rel),
            "url": f"/_gate/archive/assets/{aid}",
            "thumb_url": f"/_gate/archive/thumbs/{aid}" if (thumb_rel or is_raster_img or is_video(mime_low, row["filename"])) else "",
        }
        if extra:
            d.update(extra)
        return d

    def _attach_job_assets(self, conn: sqlite3.Connection, jobs: list[dict[str, Any]]) -> None:
        if not jobs:
            return
        by_id = {j["id"]: j for j in jobs}
        for j in jobs:
            j["inputs"] = []
            j["outputs"] = []
        placeholders = ",".join("?" for _ in jobs)
        rows = conn.execute(
            f"""SELECT ja.job_id, ja.role, ja.node_id, ja.field_name, ja.idx, a.*
                FROM job_assets ja
                JOIN assets a ON a.id = ja.asset_id
                WHERE ja.job_id IN ({placeholders})
                ORDER BY ja.idx ASC, a.created_at ASC""",
            tuple(by_id.keys()),
        ).fetchall()
        for r in rows:
            j = by_id.get(r["job_id"])
            if not j:
                continue
            item = self._asset_dict(r, {
                "role": r["role"],
                "node_id": r["node_id"] or "",
                "field_name": r["field_name"] or "",
                "idx": int(r["idx"]),
            })
            if r["role"] == "input":
                j["inputs"].append(item)
            else:
                j["outputs"].append(item)

    @staticmethod
    def _job_row_to_dict(row: sqlite3.Row, include_prompt: bool = True) -> dict[str, Any]:
        keys = row.keys()
        raw_extra = row["extra_data_json"] or "{}"
        extra_encrypted = isinstance(raw_extra, str) and raw_extra.startswith("ckit_enc_v1:")
        if extra_encrypted:
            extra_data: dict[str, Any] = {}
        else:
            try:
                extra_data = json.loads(raw_extra)
            except ValueError:
                extra_data = {}
        raw_pjson = row["prompt_json"] or "{}"
        prompt_encrypted = isinstance(raw_pjson, str) and raw_pjson.startswith("ckit_enc_v1:")
        d: dict[str, Any] = {
            "id": row["id"],
            "project_id": str(row["project_id"] or "default") if "project_id" in keys else "default",
            "client_prompt_id": row["client_prompt_id"],
            "comfy_prompt_id": row["comfy_prompt_id"] or "",
            "profile_id": row["profile_id"],
            "workflow_id": row["workflow_id"] or "",
            "status": row["status"],
            "submitted_by": row["submitted_by"] or "",
            "accelerator": row["accelerator"] or "",
            "prompt_text": row["prompt_text"] or "",
            "enhanced_prompt": (row["enhanced_prompt"] or "") if "enhanced_prompt" in keys else "",
            "warning_message": (row["warning_message"] or "") if "warning_message" in keys else "",
            "seed": row["seed"],
            "error_message": row["error_message"] or "",
            "error_node": row["error_node"] or "",
            "retries": int(row["retries"]),
            "max_retries": int(row["max_retries"]),
            "pinned": bool(row["pinned"]),
            "created_at": float(row["created_at"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "elapsed_s": row["elapsed_s"],
            "est_cu": row["est_cu"],
            "extra_data": extra_data,
            "prompt_encrypted": prompt_encrypted,
        }
        if extra_encrypted:
            d["_raw_extra_data_json"] = raw_extra
        if include_prompt:
            if prompt_encrypted:
                d["prompt"] = {}
                d["_raw_prompt_json"] = raw_pjson
            else:
                try:
                    d["prompt"] = json.loads(raw_pjson)
                except ValueError:
                    d["prompt"] = {}
        return d

    def upsert_input_asset(
        self,
        sha256: str,
        filename: str,
        mime: str,
        size_bytes: int,
        storage_backend: str,
        storage_key: str,
        remote_id: str = "",
        thumb_relpath: str = "",
        *,
        project_id: str = "default",
        encrypted: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        pid = (project_id or "").strip() or "default"
        enc_int = 1 if encrypted else 0
        with self._get_conn() as conn:
            row = conn.execute(
                """SELECT * FROM assets
                   WHERE project_id = ? AND encrypted = ? AND sha256 = ? AND kind = 'input' AND filename = ?
                   LIMIT 1""",
                (pid, enc_int, sha256, filename),
            ).fetchone()
            if row:
                new_remote = remote_id or row["remote_id"] or ""
                new_thumb = thumb_relpath or row["thumb_relpath"] or ""
                conn.execute(
                    """UPDATE assets
                       SET mime = ?, size_bytes = ?, storage_backend = ?, storage_key = ?,
                           remote_id = ?, thumb_relpath = ?
                       WHERE id = ?""",
                    (mime, int(size_bytes), storage_backend, storage_key, new_remote, new_thumb, row["id"]),
                )
                updated = conn.execute("SELECT * FROM assets WHERE id = ?", (row["id"],)).fetchone()
                return self._asset_dict(updated)

            aid = f"ast_{secrets.token_hex(8)}"
            conn.execute(
                """INSERT INTO assets
                   (id, project_id, encrypted, sha256, kind, filename, mime, size_bytes, storage_backend, storage_key, remote_id, thumb_relpath, created_at)
                   VALUES (?, ?, ?, ?, 'input', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (aid, pid, enc_int, sha256, filename, mime, int(size_bytes), storage_backend, storage_key, remote_id or "", thumb_relpath or "", now),
            )
            inserted = conn.execute("SELECT * FROM assets WHERE id = ?", (aid,)).fetchone()
            return self._asset_dict(inserted)

    def find_input_asset_by_filename_or_sha(
        self,
        filename: str = "",
        sha256: str = "",
        *,
        allowed_project_ids: set[str] | None = None,
        prefer_project_id: str = "",
    ) -> dict[str, Any] | None:
        if allowed_project_ids is not None and not allowed_project_ids:
            return None
        proj_clause = ""
        proj_args: tuple[Any, ...] = ()
        if allowed_project_ids is not None:
            ph = ",".join("?" for _ in allowed_project_ids)
            proj_clause = f" AND project_id IN ({ph})"
            proj_args = tuple(allowed_project_ids)
        order_sql = (
            "ORDER BY CASE WHEN project_id = ? THEN 0 ELSE 1 END, created_at DESC LIMIT 1"
            if prefer_project_id
            else "ORDER BY created_at DESC LIMIT 1"
        )
        order_args: tuple[Any, ...] = (prefer_project_id,) if prefer_project_id else ()

        with self._get_conn() as conn:
            if filename:
                row = conn.execute(
                    f"SELECT * FROM assets WHERE kind = 'input' AND filename = ?{proj_clause} {order_sql}",
                    (filename, *proj_args, *order_args),
                ).fetchone()
                if not row and "/" in filename:
                    base = Path(filename).name
                    row = conn.execute(
                        f"SELECT * FROM assets WHERE kind = 'input' AND filename = ?{proj_clause} {order_sql}",
                        (base, *proj_args, *order_args),
                    ).fetchone()
                if row:
                    return self._asset_dict(row)
            if sha256:
                row = conn.execute(
                    f"SELECT * FROM assets WHERE kind = 'input' AND sha256 = ?{proj_clause} {order_sql}",
                    (sha256, *proj_args, *order_args),
                ).fetchone()
                if row:
                    return self._asset_dict(row)
            return None

    def find_asset_by_sha_prefix(
        self, sha_prefix: str, *, allowed_project_ids: set[str] | None = None
    ) -> dict[str, Any] | None:
        pref = (sha_prefix or "").strip().lower()
        if len(pref) < 6:
            return None
        if allowed_project_ids is not None and not allowed_project_ids:
            return None
        proj_clause = ""
        proj_args: tuple[Any, ...] = ()
        if allowed_project_ids is not None:
            ph = ",".join("?" for _ in allowed_project_ids)
            proj_clause = f" AND project_id IN ({ph})"
            proj_args = tuple(allowed_project_ids)
        with self._get_conn() as conn:
            row = conn.execute(
                f"SELECT * FROM assets WHERE kind != 'job_input' AND sha256 LIKE ?{proj_clause} ORDER BY created_at DESC LIMIT 1",
                (f"{pref}%", *proj_args),
            ).fetchone()
            return self._asset_dict(row) if row else None

    def list_library_assets(
        self,
        limit: int = 80,
        *,
        project_id: str | None = None,
        allowed_project_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List recent unique image/video/audio assets scoped to unlocked/allowed projects."""
        if allowed_project_ids is not None and not allowed_project_ids:
            return []
        cap = max(1, min(200, int(limit)))
        clauses = ["kind != 'job_input'", "(mime LIKE 'image/%' OR mime LIKE 'video/%' OR mime LIKE 'audio/%')"]
        args: list[Any] = []
        if project_id:
            if allowed_project_ids is not None and project_id not in allowed_project_ids:
                return []
            clauses.append("project_id = ?")
            args.append(project_id)
        elif allowed_project_ids is not None:
            ph = ",".join("?" for _ in allowed_project_ids)
            clauses.append(f"project_id IN ({ph})")
            args.extend(allowed_project_ids)

        where = " AND ".join(clauses)
        with self._get_conn() as conn:
            rows = conn.execute(
                f"""SELECT * FROM assets
                   WHERE {where}
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (*args, cap * 3),
            ).fetchall()
        seen_sha: set[str] = set()
        items: list[dict[str, Any]] = []
        for r in rows:
            sha = str(r["sha256"] or "")
            dedup_key = f"{r['project_id']}:{sha}"
            if dedup_key in seen_sha:
                continue
            seen_sha.add(dedup_key)
            items.append(self._asset_dict(r))
            if len(items) >= cap:
                break
        return items

    def add_output_asset(
        self,
        sha256: str,
        filename: str,
        mime: str,
        size_bytes: int,
        storage_backend: str,
        storage_key: str,
        remote_id: str = "",
        thumb_relpath: str = "",
        *,
        project_id: str = "default",
        encrypted: bool = False,
    ) -> dict[str, Any]:
        aid = f"ast_{secrets.token_hex(8)}"
        pid = (project_id or "").strip() or "default"
        enc_int = 1 if encrypted else 0
        now = time.time()
        with self._get_conn() as conn:
            conn.execute(
                """INSERT INTO assets
                   (id, project_id, encrypted, sha256, kind, filename, mime, size_bytes, storage_backend, storage_key, remote_id, thumb_relpath, created_at)
                   VALUES (?, ?, ?, ?, 'output', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (aid, pid, enc_int, sha256, filename, mime, int(size_bytes), storage_backend, storage_key, remote_id or "", thumb_relpath or "", now),
            )
            row = conn.execute("SELECT * FROM assets WHERE id = ?", (aid,)).fetchone()
            return self._asset_dict(row)

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM assets WHERE id = ? AND kind != 'job_input'", (asset_id,)
            ).fetchone()
            return self._asset_dict(row) if row else None

    def pin_upload(self, asset_id: str, project_id: str, pinned: bool) -> bool:
        with self._get_conn() as conn:
            return bool(conn.execute(
                "UPDATE assets SET pinned=? WHERE id=? AND project_id=? AND kind='input'",
                (int(pinned), asset_id, project_id),
            ).rowcount)

    def retire_upload(self, asset_id: str, project_id: str) -> bool:
        # The library no longer owns this file. Only a job still using it can read it.
        with self._get_conn() as conn:
            return bool(conn.execute(
                "UPDATE assets SET kind='job_input', pinned=0 WHERE id=? AND project_id=? AND kind='input'",
                (asset_id, project_id),
            ).rowcount)

    def disposable_inputs(self, auto_retry: bool) -> list[dict[str, Any]]:
        """A failed job still has a retry button. Completed and canceled jobs do not."""
        with self._get_conn() as conn:
            rows = conn.execute(f"""
                SELECT a.* FROM assets a WHERE a.kind='job_input' AND NOT EXISTS(
                    SELECT 1 FROM job_assets ja JOIN jobs j ON j.id=ja.job_id
                    WHERE ja.asset_id=a.id AND {_NEEDS_INPUT}
                )
            """, (auto_retry,)).fetchall()
            return [dict(row) for row in rows]

    def forget_job_input(self, asset_id: str) -> None:
        with self._get_conn() as conn:
            deleted = conn.execute("DELETE FROM assets WHERE id=? AND kind='job_input'", (asset_id,))
            if deleted.rowcount:
                conn.execute("DELETE FROM job_assets WHERE asset_id=?", (asset_id,))

    def update_asset_thumb(self, asset_id: str, thumb_relpath: str) -> None:
        if not asset_id or not thumb_relpath:
            return
        with self._get_conn() as conn:
            conn.execute("UPDATE assets SET thumb_relpath = ? WHERE id = ?", (thumb_relpath, asset_id))

    def update_asset_storage(
        self,
        asset_id: str,
        *,
        project_id: str,
        encrypted: bool,
        storage_backend: str,
        storage_key: str,
        remote_id: str = "",
        thumb_relpath: str = "",
    ) -> None:
        with self._get_conn() as conn:
            conn.execute(
                """UPDATE assets
                   SET project_id = ?, encrypted = ?, storage_backend = ?, storage_key = ?,
                       remote_id = ?, thumb_relpath = ?
                   WHERE id = ?""",
                (
                    project_id,
                    1 if encrypted else 0,
                    storage_backend,
                    storage_key,
                    remote_id or "",
                    thumb_relpath or "",
                    asset_id,
                ),
            )

    def find_asset_projects_by_filename(self, filename: str) -> set[str]:
        clean = (filename or "").strip()
        if not clean:
            return set()
        base = Path(clean).name
        cand_names = {clean, base}
        # Also match `ref_{sha10}_{orig}` staged names back to original filename or sha prefix
        m = re.match(r"^ref_([0-9a-fA-F]{10})_(.+)$", base)
        sha_prefix = ""
        if m:
            sha_prefix = m.group(1).lower()
            cand_names.add(m.group(2))
        ph = ",".join("?" for _ in cand_names)
        with self._get_conn() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT project_id FROM assets WHERE filename IN ({ph})",
                tuple(cand_names),
            ).fetchall()
            pids = {str(r["project_id"] or "default") for r in rows}
            if sha_prefix:
                s_rows = conn.execute(
                    "SELECT DISTINCT project_id FROM assets WHERE LOWER(sha256) LIKE ?",
                    (f"{sha_prefix}%",),
                ).fetchall()
                pids.update(str(r["project_id"] or "default") for r in s_rows)
            return pids

    def count_asset_references(self, asset_id: str, *, exclude_job_ids: set[str] | None = None) -> int:
        with self._get_conn() as conn:
            if exclude_job_ids:
                ph = ",".join("?" for _ in exclude_job_ids)
                row = conn.execute(
                    f"SELECT COUNT(DISTINCT job_id) AS cnt FROM job_assets WHERE asset_id = ? AND job_id NOT IN ({ph})",
                    (asset_id, *exclude_job_ids),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT job_id) AS cnt FROM job_assets WHERE asset_id = ?",
                    (asset_id,),
                ).fetchone()
            return int(row["cnt"] or 0) if row else 0

    def has_asset_storage_key(self, storage_key: str, *, exclude: str = "") -> bool:
        if not storage_key:
            return False
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM assets WHERE storage_key = ? AND id != ? LIMIT 1",
                (storage_key, exclude),
            ).fetchone()
            return row is not None

    def has_remote_object(self, remote_id: str, exclude: str) -> bool:
        with self._get_conn() as conn:
            return bool(conn.execute(
                "SELECT 1 FROM assets WHERE remote_id=? AND id!=? LIMIT 1", (remote_id, exclude)
            ).fetchone())

    def has_asset_thumb_relpath(self, thumb_relpath: str, *, exclude: str = "") -> bool:
        if not thumb_relpath:
            return False
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM assets WHERE thumb_relpath = ? AND id != ? LIMIT 1",
                (thumb_relpath, exclude),
            ).fetchone()
            return row is not None

    @staticmethod
    def _defer_file_cleanup(conn, pid, key, remote="", thumb="", digest="") -> None:
        """Keep the old storage pointers until their deletion succeeds, including across restarts."""
        if key or thumb:
            conn.execute(
                """INSERT INTO assets
                   (id,project_id,kind,filename,mime,size_bytes,sha256,storage_backend,
                    storage_key,remote_id,thumb_relpath,created_at)
                   VALUES (?,?,'job_input','','',0,?,'',?,?,?,?)""",
                ("ast_" + secrets.token_hex(8), pid, digest, key, remote, thumb, time.time()),
            )

    def commit_jobs_move_transaction(
        self,
        *,
        dest_pid: str,
        dest_is_vault: bool,
        job_migrations: list[dict[str, Any]],
    ) -> None:
        """Commit storage pointers and job links together, including recoverable old-file cleanup."""
        migrated_asset_ids: set[str] = set()
        enc_int = 1 if dest_is_vault else 0
        now = time.time()
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for mig in job_migrations:
                job = mig["job"]
                standalone = job.get("media_kind") == "reference"
                if not standalone:
                    row = conn.execute("SELECT status,project_id FROM jobs WHERE id=?", (job["id"],)).fetchone()
                    if not row or row["status"] != job["status"] or row["project_id"] != job["project_id"]:
                        raise RuntimeError("任务状态已变化，请刷新后再试")
                    # A round-trip may have just reused an old manifest path. It has no normal asset row.
                    if mig.get("manifest"):
                        conn.execute(
                            "DELETE FROM assets WHERE kind='job_input' AND filename='' AND storage_key=?",
                            (mig["manifest"],),
                        )
                for au in mig["asset_updates"]:
                    source = au["old_asset"]
                    nb = au["new_blob"]
                    # Copy can take minutes. Check ownership, cover, pin and actual links at commit.
                    current = conn.execute("SELECT * FROM assets WHERE id=?", (source["id"],)).fetchone()
                    if not current or any(current[k] != source[k] for k in ("project_id", "kind", "storage_key")):
                        raise RuntimeError("媒体已变更，请刷新后再试")
                    old_a = dict(current)
                    akind = au["kind"]
                    transfer_upload = is_upload_image(old_a) and (
                        standalone or (dest_is_vault and old_a["project_id"] == job["project_id"])
                    )
                    if transfer_upload:
                        conn.execute(
                            """DELETE FROM job_assets WHERE asset_id=? AND job_id!=? AND role='input'
                               AND job_id IN (SELECT id FROM jobs WHERE status IN ('completed','canceled'))""",
                            (old_a["id"], job["id"]),
                        )
                    shared = old_a["project_id"] != job["project_id"] or bool(conn.execute(
                        "SELECT 1 FROM job_assets WHERE asset_id=? AND job_id!=? LIMIT 1",
                        (old_a["id"], job["id"]),
                    ).fetchone())
                    if shared and akind == "output":
                        # Preserve the ID in the new manifest. Only pending consumers keep
                        # an internal copy of the old file, not a public source library card.
                        conn.execute(
                            """DELETE FROM job_assets WHERE asset_id=? AND role='input'
                               AND job_id IN (SELECT id FROM jobs WHERE status IN ('completed','canceled'))""",
                            (old_a["id"],),
                        )
                        if conn.execute("SELECT 1 FROM job_assets WHERE asset_id=? AND role='input'", (old_a["id"],)).fetchone():
                            retained = f"ast_{secrets.token_hex(8)}"
                            conn.execute("""
                               INSERT INTO assets (id,project_id,encrypted,sha256,kind,filename,mime,size_bytes,
                                                   storage_backend,storage_key,remote_id,thumb_relpath,created_at)
                               SELECT ?,project_id,encrypted,sha256,'job_input',filename,mime,size_bytes,
                                      storage_backend,storage_key,remote_id,thumb_relpath,created_at FROM assets WHERE id=?
                            """, (retained, old_a["id"]))
                            conn.execute("UPDATE job_assets SET asset_id=? WHERE asset_id=? AND role='input'",
                                         (retained, old_a["id"]))
                        shared = False
                    if akind == "job_input" and old_a["kind"] != "job_input":
                        shared = True  # Preserve the owner's normal asset when a failed job needs a private copy.
                    if shared and transfer_upload:
                        conn.execute("UPDATE assets SET kind='job_input', pinned=0 WHERE id=?", (old_a["id"],))
                    if shared:
                        aid = f"ast_{secrets.token_hex(8)}"
                        conn.execute(
                            """INSERT INTO assets
                               (id, project_id, encrypted, sha256, kind, filename, mime, size_bytes, storage_backend, storage_key, remote_id, thumb_relpath, created_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                aid,
                                dest_pid,
                                enc_int,
                                au["plain_sha"],
                                akind,
                                au["orig_fn"],
                                au["orig_mime"],
                                int(au["plain_size"]),
                                nb.storage_backend,
                                nb.storage_key,
                                nb.remote_id or "",
                                au["new_thumb"] or "",
                                now,
                            ),
                        )
                        if old_a.get("pinned") and akind != "job_input":
                            conn.execute("UPDATE assets SET pinned=1 WHERE id=?", (aid,))
                        conn.execute(
                            "UPDATE job_assets SET asset_id = ? WHERE job_id = ? AND asset_id = ?",
                            (aid, job["id"], old_a["id"]),
                        )
                    elif old_a["id"] not in migrated_asset_ids:
                        migrated_asset_ids.add(old_a["id"])
                        self._defer_file_cleanup(
                            conn, old_a["project_id"],
                            old_a["storage_key"] if old_a["storage_key"] != nb.storage_key else "",
                            old_a["remote_id"],
                            old_a["thumb_relpath"] if old_a["thumb_relpath"] != au["new_thumb"] else "",
                            old_a["sha256"],
                        )
                        conn.execute(
                            """UPDATE assets
                               SET project_id = ?, encrypted = ?, storage_backend = ?, storage_key = ?,
                                   remote_id = ?, thumb_relpath = ?
                               WHERE id = ?""",
                            (
                                dest_pid,
                                enc_int,
                                nb.storage_backend,
                                nb.storage_key,
                                nb.remote_id or "",
                                au["new_thumb"] or "",
                                old_a["id"],
                            ),
                        )

                if standalone:
                    continue
                for key in mig.get("old_manifests", ()):
                    self._defer_file_cleanup(conn, job["project_id"], key)
                p_raw = mig["new_pjson"]
                p_str = json.dumps(p_raw) if not isinstance(p_raw, str) else p_raw
                e_raw = mig.get("new_extra", job.get("extra_data") or {})
                e_str = json.dumps(e_raw) if not isinstance(e_raw, str) else e_raw
                conn.execute(
                    """UPDATE jobs
                       SET project_id = ?, prompt_json = ?, extra_data_json = ?, prompt_text = ?, enhanced_prompt = ?
                       WHERE id = ?""",
                    (dest_pid, p_str, e_str, mig["new_pt"], mig["new_enh"], job["id"]),
                )

    def update_job_project_and_prompts(
        self,
        job_id: str,
        *,
        project_id: str,
        prompt_json: str | dict,
        prompt_text: str,
        enhanced_prompt: str,
        extra_data_json: str | dict | None = None,
    ) -> dict[str, Any] | None:
        p_str = json.dumps(prompt_json) if not isinstance(prompt_json, str) else prompt_json
        with self._get_conn() as conn:
            if extra_data_json is not None:
                e_str = json.dumps(extra_data_json) if not isinstance(extra_data_json, str) else extra_data_json
                cur = conn.execute(
                    """UPDATE jobs
                       SET project_id = ?, prompt_json = ?, extra_data_json = ?, prompt_text = ?, enhanced_prompt = ?
                       WHERE id = ?""",
                    (project_id, p_str, e_str, prompt_text, enhanced_prompt, job_id),
                )
            else:
                cur = conn.execute(
                    """UPDATE jobs
                       SET project_id = ?, prompt_json = ?, prompt_text = ?, enhanced_prompt = ?
                       WHERE id = ?""",
                    (project_id, p_str, prompt_text, enhanced_prompt, job_id),
                )
            if cur.rowcount == 0:
                return None
        return self.get_job(job_id, include_prompt=True)

    def create_job(
        self,
        client_prompt_id: str,
        profile_id: str,
        prompt_json: dict | str,
        *,
        project_id: str = "default",
        job_id: str = "",
        workflow_id: str = "",
        status: str = "queued",
        submitted_by: str = "",
        accelerator: str = "",
        extra_data_json: dict | str = "{}",
        prompt_text: str = "",
        enhanced_prompt: str = "",
        warning_message: str = "",
        seed: int | None = None,
        max_retries: int = 2,
        pinned: int | bool = 0,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        jid = job_id or f"job_{secrets.token_hex(8)}"
        pid = (project_id or "").strip() or "default"
        now = created_at if created_at is not None else time.time()
        p_str = json.dumps(prompt_json) if not isinstance(prompt_json, str) else prompt_json
        e_str = json.dumps(extra_data_json) if not isinstance(extra_data_json, str) else extra_data_json
        with self._get_conn() as conn:
            conn.execute(
                """INSERT INTO jobs
                   (id, project_id, client_prompt_id, comfy_prompt_id, profile_id, workflow_id, status, submitted_by,
                    accelerator, prompt_json, extra_data_json, prompt_text, enhanced_prompt, warning_message, seed, retries, max_retries, pinned, created_at)
                   VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                (jid, pid, client_prompt_id, profile_id, workflow_id, status, submitted_by,
                 accelerator, p_str, e_str, prompt_text, enhanced_prompt, warning_message, seed, int(max_retries), 1 if pinned else 0, now),
            )
        job = self.get_job(jid, include_prompt=True)
        assert job is not None
        return job

    def link_job_asset(
        self,
        job_id: str,
        asset_id: str,
        role: str,
        node_id: str = "",
        field_name: str = "",
        idx: int = 0,
    ) -> None:
        with self._get_conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO job_assets (job_id, asset_id, role, node_id, field_name, idx)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (job_id, asset_id, role, node_id, field_name, int(idx)),
            )

    def get_job(self, job_id_or_client_prompt_id: str, include_prompt: bool = True) -> dict[str, Any] | None:
        key = (job_id_or_client_prompt_id or "").strip()
        if not key:
            return None
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = ? OR client_prompt_id = ? LIMIT 1",
                (key, key),
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE comfy_prompt_id = ? LIMIT 1",
                    (key,),
                ).fetchone()
            if not row:
                return None
            job = self._job_row_to_dict(row, include_prompt=include_prompt)
            self._attach_job_assets(conn, [job])
            return job

    def _build_job_filters(
        self,
        profile: str | None = None,
        status: str | None = None,
        q: str | None = None,
        pinned: bool | None = None,
        project_id: str | None = None,
        allowed_project_ids: set[str] | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if allowed_project_ids is not None:
            if not allowed_project_ids:
                clauses.append("1 = 0")
            else:
                ph = ",".join("?" for _ in allowed_project_ids)
                clauses.append(f"project_id IN ({ph})")
                args.extend(allowed_project_ids)
        if project_id and project_id.lower() != "all":
            clauses.append("project_id = ?")
            args.append(project_id)
        if profile and profile.lower() != "all":
            clauses.append("profile_id = ?")
            args.append(profile)
        if status and status.lower() != "all":
            statuses = [s.strip().lower() for s in status.split(",") if s.strip()]
            if len(statuses) == 1:
                clauses.append("status = ?")
                args.append(statuses[0])
            elif statuses:
                ph = ",".join("?" for _ in statuses)
                clauses.append(f"status IN ({ph})")
                args.extend(statuses)
        if pinned is True:
            clauses.append("pinned = 1")
        elif pinned is False:
            clauses.append("pinned = 0")
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            clauses.append(
                "(LOWER(prompt_text) LIKE ? OR LOWER(enhanced_prompt) LIKE ? OR LOWER(id) LIKE ? "
                "OR LOWER(profile_id) LIKE ? OR LOWER(error_message) LIKE ? "
                "OR CAST(COALESCE(seed, '') AS TEXT) LIKE ?)"
            )
            args.extend([like, like, like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, args

    def list_jobs(
        self,
        profile: str | None = None,
        status: str | None = None,
        q: str | None = None,
        pinned: bool | None = None,
        limit: int = 50,
        offset: int = 0,
        include_prompt: bool = False,
        *,
        project_id: str | None = None,
        allowed_project_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        where, args = self._build_job_filters(
            profile=profile,
            status=status,
            q=q,
            pinned=pinned,
            project_id=project_id,
            allowed_project_ids=allowed_project_ids,
        )
        lim = max(1, min(200, int(limit)))
        off = max(0, int(offset))
        with self._get_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*args, lim, off),
            ).fetchall()
            jobs = [self._job_row_to_dict(r, include_prompt=include_prompt) for r in rows]
            self._attach_job_assets(conn, jobs)
            return jobs

    def count_jobs(
        self,
        profile: str | None = None,
        status: str | None = None,
        q: str | None = None,
        pinned: bool | None = None,
        *,
        project_id: str | None = None,
        allowed_project_ids: set[str] | None = None,
    ) -> int:
        where, args = self._build_job_filters(
            profile=profile,
            status=status,
            q=q,
            pinned=pinned,
            project_id=project_id,
            allowed_project_ids=allowed_project_ids,
        )
        with self._get_conn() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM jobs {where}", tuple(args)).fetchone()
            return int(row["cnt"]) if row else 0

    _UNSET: Any = object()

    def update_job_status(
        self,
        job_id: str,
        status: str,
        *,
        comfy_prompt_id: Any = _UNSET,
        accelerator: Any = _UNSET,
        prompt_json: Any = _UNSET,
        prompt_text: Any = _UNSET,
        enhanced_prompt: Any = _UNSET,
        warning_message: Any = _UNSET,
        error_message: Any = _UNSET,
        error_node: Any = _UNSET,
        retries: Any = _UNSET,
        max_retries: Any = _UNSET,
        started_at: Any = _UNSET,
        finished_at: Any = _UNSET,
        elapsed_s: Any = _UNSET,
        est_cu: Any = _UNSET,
    ) -> dict[str, Any] | None:
        fields: list[str] = ["status = ?"]
        vals: list[Any] = [status]
        serialized_prompt = (
            (json.dumps(prompt_json) if not isinstance(prompt_json, str) else prompt_json)
            if prompt_json is not self._UNSET
            else self._UNSET
        )
        mapping = {
            "comfy_prompt_id": comfy_prompt_id,
            "accelerator": accelerator,
            "prompt_json": serialized_prompt,
            "prompt_text": prompt_text,
            "enhanced_prompt": enhanced_prompt,
            "warning_message": warning_message,
            "error_message": error_message,
            "error_node": error_node,
            "retries": retries,
            "max_retries": max_retries,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_s": elapsed_s,
            "est_cu": est_cu,
        }
        for col, val in mapping.items():
            if val is not self._UNSET:
                fields.append(f"{col} = ?")
                vals.append(val)
        vals.append(job_id)
        with self._get_conn() as conn:
            cur = conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", tuple(vals))
            if cur.rowcount == 0:
                return None
        return self.get_job(job_id, include_prompt=True)

    def repair_historical_job_prompts(
        self,
        extractor_fn: Any,
        should_replace_fn: Any,
    ) -> int:
        """Re-extract `prompt_text` from stored `prompt_json` for rows with empty or mis-captured system/negative prompts."""
        fixed = 0
        with self._get_conn() as conn:
            rows = conn.execute("SELECT id, prompt_text, prompt_json, extra_data_json FROM jobs").fetchall()
            for r in rows:
                raw_p = r["prompt_json"] or ""
                if isinstance(raw_p, str) and raw_p.startswith("ckit_enc_v1:"):
                    continue
                old_txt = (r["prompt_text"] or "").strip()
                try:
                    p_dict = json.loads(raw_p or "{}")
                except ValueError:
                    continue
                if not isinstance(p_dict, dict) or not p_dict:
                    continue
                try:
                    e_dict = json.loads(r["extra_data_json"] or "{}")
                except ValueError:
                    e_dict = {}
                if old_txt and not should_replace_fn(old_txt, p_dict):
                    continue
                new_txt = (extractor_fn(p_dict, e_dict) or "").strip()
                if new_txt and new_txt != old_txt:
                    conn.execute("UPDATE jobs SET prompt_text = ? WHERE id = ?", (new_txt, r["id"]))
                    fixed += 1
        return fixed

    def mark_all_running_interrupted(self, reason: str = "VM stopped or crashed") -> int:
        with self._get_conn() as conn:
            cur = conn.execute(
                """UPDATE jobs
                   SET status = 'interrupted', error_message = ?
                   WHERE status IN ('running', 'archiving')""",
                (reason,),
            )
            return cur.rowcount

    def next_dispatchable_job(
        self,
        profile_id: str,
        include_interrupted_retry: bool = True,
        *,
        exclude_project_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        excl_clause = ""
        excl_args: tuple[Any, ...] = ()
        if exclude_project_ids:
            ph = ",".join("?" for _ in exclude_project_ids)
            excl_clause = f" AND project_id NOT IN ({ph})"
            excl_args = tuple(exclude_project_ids)
        with self._get_conn() as conn:
            if include_interrupted_retry:
                row = conn.execute(
                    f"""SELECT * FROM jobs
                       WHERE profile_id = ?{excl_clause}
                         AND (status = 'queued' OR (status = 'interrupted' AND retries < max_retries))
                       ORDER BY created_at ASC LIMIT 1""",
                    (profile_id, *excl_args),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""SELECT * FROM jobs
                       WHERE profile_id = ?{excl_clause} AND status = 'queued'
                       ORDER BY created_at ASC LIMIT 1""",
                    (profile_id, *excl_args),
                ).fetchone()
            if not row:
                return None
            job = self._job_row_to_dict(row, include_prompt=True)
            self._attach_job_assets(conn, [job])
            return job

    def count_jobs_by_status(
        self,
        profile_id: str | None = None,
        *,
        project_id: str | None = None,
        allowed_project_ids: set[str] | None = None,
    ) -> dict[str, int]:
        counts = {s: 0 for s in ALL_JOB_STATUSES}
        total = 0
        clauses: list[str] = []
        args: list[Any] = []
        if allowed_project_ids is not None:
            if not allowed_project_ids:
                counts["total"] = 0
                return counts
            ph = ",".join("?" for _ in allowed_project_ids)
            clauses.append(f"project_id IN ({ph})")
            args.extend(allowed_project_ids)
        if project_id and project_id.lower() != "all":
            clauses.append("project_id = ?")
            args.append(project_id)
        if profile_id and profile_id.lower() != "all":
            clauses.append("profile_id = ?")
            args.append(profile_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._get_conn() as conn:
            rows = conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM jobs {where} GROUP BY status",
                tuple(args),
            ).fetchall()
            for r in rows:
                st = r["status"]
                cnt = int(r["cnt"])
                counts[st] = cnt
                total += cnt
        counts["total"] = total
        return counts

    def profile_archive_stats(
        self,
        *,
        project_id: str | None = None,
        allowed_project_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if allowed_project_ids is not None:
            if not allowed_project_ids:
                return []
            ph = ",".join("?" for _ in allowed_project_ids)
            clauses.append(f"j.project_id IN ({ph})")
            args.extend(allowed_project_ids)
        if project_id and project_id.lower() != "all":
            clauses.append("j.project_id = ?")
            args.append(project_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._get_conn() as conn:
            rows = conn.execute(
                f"""SELECT
                       j.profile_id AS profile_id,
                       COUNT(DISTINCT j.id) AS total_jobs,
                       SUM(CASE WHEN j.status = 'completed' THEN 1 ELSE 0 END) AS completed,
                       SUM(CASE WHEN j.status = 'queued' THEN 1 ELSE 0 END) AS queued,
                       SUM(CASE WHEN j.status IN ('running', 'archiving') THEN 1 ELSE 0 END) AS running,
                       SUM(CASE WHEN j.status = 'interrupted' THEN 1 ELSE 0 END) AS interrupted,
                       SUM(CASE WHEN j.status = 'failed' THEN 1 ELSE 0 END) AS failed,
                       SUM(CASE WHEN j.pinned = 1 THEN 1 ELSE 0 END) AS pinned,
                       MAX(j.created_at) AS latest_at
                   FROM jobs j
                   {where}
                   GROUP BY j.profile_id
                   ORDER BY latest_at DESC""",
                tuple(args),
            ).fetchall()
            out_rows = conn.execute(
                f"""SELECT j.profile_id AS profile_id, COUNT(a.id) AS output_count, COALESCE(SUM(a.size_bytes), 0) AS output_bytes
                   FROM jobs j
                   JOIN job_assets ja ON ja.job_id = j.id AND ja.role = 'output'
                   JOIN assets a ON a.id = ja.asset_id
                   {where}
                   GROUP BY j.profile_id""",
                tuple(args),
            ).fetchall()
            out_map = {r["profile_id"]: (int(r["output_count"]), int(r["output_bytes"])) for r in out_rows}
            result: list[dict[str, Any]] = []
            for r in rows:
                pid = r["profile_id"]
                oc, ob = out_map.get(pid, (0, 0))
                result.append({
                    "profile_id": pid,
                    "id": pid,
                    "total_jobs": int(r["total_jobs"]),
                    "count": int(r["total_jobs"]),
                    "completed": int(r["completed"] or 0),
                    "queued": int(r["queued"] or 0),
                    "running": int(r["running"] or 0),
                    "interrupted": int(r["interrupted"] or 0),
                    "failed": int(r["failed"] or 0),
                    "pinned": int(r["pinned"] or 0),
                    "output_count": oc,
                    "output_bytes": ob,
                    "latest_at": r["latest_at"],
                })
            return result

    def media_page(
        self, project_id: str, *, tab: str, media_type: str, profile: str, query: str,
        before: tuple[float, str] | None, limit: int, decode: Any, model_titles: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """One ordered feed. Count matching cards before limiting, never expand a multi-output job."""
        types = dict(all=0, image=0, video=0, reference=0)
        counts = dict(all=0, pinned=0, queue=0)
        profiles: dict[str, int] = {}
        first, selected = [], []
        needle = query.strip().casefold()
        # Count once per card, including actual image uploads only. A model never owns an upload.
        # Only the first page needs totals. Skip the prompt columns entirely unless searching.
        search_cols = ("j.client_prompt_id, j.prompt_text, j.enhanced_prompt, j.seed, j.error_message, "
                       "GROUP_CONCAT(a.filename, ' ')" if needle else "NULL,NULL,NULL,NULL,NULL,NULL")
        boundary = "AND (j.created_at, j.id) < (?, ?)" if before else ""
        args = (project_id, *(before or ()))
        sql = f"""
            SELECT j.id, j.created_at, j.status, j.profile_id, j.pinned,
                   MAX(media_type(a.mime, a.filename) = 'image') AS image,
                   MAX(media_type(a.mime, a.filename) = 'video') AS video,
                   COUNT(a.id) AS outputs, {search_cols}
              FROM jobs j LEFT JOIN job_assets ja ON ja.job_id=j.id AND ja.role='output'
              LEFT JOIN assets a ON a.id=ja.asset_id AND a.project_id=j.project_id
             WHERE j.project_id=? {boundary} GROUP BY j.id
            UNION ALL
            SELECT j.id, j.created_at, 'reference', '', j.pinned, 0, 0, 1,
                   NULL,NULL,NULL,NULL,NULL,j.filename
              FROM assets j WHERE j.project_id=? {boundary}
               AND j.kind='input' AND media_type(j.mime, j.filename)='image'
            ORDER BY 2 DESC, 1 DESC
        """
        with self._get_conn() as conn:
            conn.create_function("media_type", 2, media_file_type, deterministic=True)
            conn.execute("BEGIN")
            for row in conn.execute(sql, args + args):
                aid, created, status, model, pinned, image, video, outputs, *text = row
                reference = status == "reference"
                flags = dict(all=bool(outputs or status == "completed"), pinned=pinned,
                             queue=not reference and status != "completed")
                for key, enabled in flags.items():
                    counts[key] += int(enabled)
                if not flags[tab]:
                    continue
                if needle:
                    cpid, prompt, enhanced, seed, error, names = text
                    if cpid:
                        view = decode(dict(client_prompt_id=cpid, prompt_text=prompt, enhanced_prompt=enhanced))
                        prompt, enhanced = view["prompt_text"], view["enhanced_prompt"]
                    if not any(needle in str(value).casefold() for value in
                               (aid, prompt, enhanced, model, (model_titles or {}).get(model), seed, error, names)
                               if value is not None):
                        continue
                matches = dict(all=True, image=image, video=video, reference=reference)
                for key, ok in matches.items():
                    types[key] += int(ok)
                if not matches[media_type]:
                    continue
                if model:
                    profiles[model] = profiles.get(model, 0) + 1
                entry = (aid, created, reference)
                if len(first) <= limit:
                    first.append(entry)
                if profile == model and len(selected) <= limit:
                    selected.append(entry)
                if before and len(selected if profile else first) > limit:
                    break

            if not before and profile not in profiles:
                profile = ""
            page = selected if profile else first
            has_more = len(page) > limit
            page = page[:limit]
            jobs, refs = [], []
            for aid, _, ref in page:
                (refs if ref else jobs).append(aid)
            by_id = {}
            if jobs:
                ph = ",".join("?" for _ in jobs)
                # Never deserialize large workflow graphs or extension metadata for a thumbnail grid.
                rows = conn.execute(
                    f"""SELECT id,project_id,client_prompt_id,comfy_prompt_id,profile_id,workflow_id,status,
                               submitted_by,accelerator,prompt_text,enhanced_prompt,warning_message,seed,
                               error_message,error_node,retries,max_retries,pinned,created_at,started_at,
                               finished_at,elapsed_s,est_cu,'{{}}' AS prompt_json,'{{}}' AS extra_data_json
                          FROM jobs WHERE id IN ({ph}) AND project_id=?""", (*jobs, project_id)
                )
                items = [self._job_row_to_dict(row, include_prompt=False) for row in rows]
                self._attach_job_assets(conn, items)
                for item in items:
                    # Gallery cards never need the input graph or another project's attachments.
                    item.pop("inputs", None)
                    item.pop("_raw_extra_data_json", None)
                    item.pop("extra_data", None)
                    item["outputs"] = [a for a in item["outputs"] if a["project_id"] == project_id]
                    # Keep all files for the task-level delete confirmation, but preview the matching one.
                    if media_type in ("image", "video"):
                        item["outputs"].sort(key=lambda a: media_file_type(a["mime"], a["filename"]) != media_type)
                    by_id[item["id"]] = decode(item)
            if refs:
                ph = ",".join("?" for _ in refs)
                for row in conn.execute(f"SELECT * FROM assets WHERE id IN ({ph}) AND project_id=?", (*refs, project_id)):
                    asset = self._asset_dict(row)
                    by_id[asset["id"]] = dict(
                        id=asset["id"], project_id=project_id, media_kind="reference", outputs=[asset],
                        pinned=asset["pinned"], created_at=asset["created_at"], status="completed",
                    )
        result = dict(items=[by_id[x[0]] for x in page],
                      next=[page[-1][1], page[-1][0]] if has_more else None)
        if not before:
            result.update(counts=counts, types=types, profile=profile, profiles=profiles)
        return result

    def set_job_pinned(self, job_id: str, pinned: bool) -> dict[str, Any] | None:
        with self._get_conn() as conn:
            cur = conn.execute("UPDATE jobs SET pinned = ? WHERE id = ?", (1 if pinned else 0, job_id))
            if cur.rowcount == 0:
                return None
        return self.get_job(job_id, include_prompt=True)

    def delete_job(self, job_id: str, delete_unshared_outputs: bool = False) -> dict[str, Any] | None:
        with self._get_conn() as conn:
            exists = conn.execute(
                "SELECT id, project_id, profile_id, created_at, started_at FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if not exists:
                return None
            job_meta = {
                "job_id": str(exists["id"]),
                "project_id": str(exists["project_id"] or "default"),
                "profile_id": str(exists["profile_id"]),
                "ts": float(exists["started_at"] or exists["created_at"] or time.time()),
            }
            unshared: list[dict[str, Any]] = []
            if delete_unshared_outputs:
                linked = conn.execute(
                    """SELECT a.* FROM job_assets ja
                       JOIN assets a ON a.id = ja.asset_id
                       WHERE ja.job_id = ? AND ja.role = 'output'""",
                    (job_id,),
                ).fetchall()
                conn.execute("DELETE FROM job_assets WHERE job_id = ?", (job_id,))
                for a in linked:
                    ref = conn.execute(
                        "SELECT 1 FROM job_assets WHERE asset_id = ? LIMIT 1",
                        (a["id"],),
                    ).fetchone()
                    if not ref:
                        conn.execute("DELETE FROM assets WHERE id = ?", (a["id"],))
                        ad = self._asset_dict(a)
                        if ad["storage_key"]:
                            still_k = conn.execute(
                                "SELECT 1 FROM assets WHERE storage_key = ? LIMIT 1",
                                (ad["storage_key"],),
                            ).fetchone()
                            if still_k:
                                ad["storage_key"] = ""
                                ad["remote_id"] = ""
                        if ad["thumb_relpath"]:
                            still_t = conn.execute(
                                "SELECT 1 FROM assets WHERE thumb_relpath = ? LIMIT 1",
                                (ad["thumb_relpath"],),
                            ).fetchone()
                            if still_t:
                                ad["thumb_relpath"] = ""
                        if ad["storage_key"] or ad["thumb_relpath"]:
                            unshared.append(ad)
            else:
                conn.execute("DELETE FROM job_assets WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            return {"deleted": True, "id": job_id, "unshared_assets": unshared, "job_meta": job_meta}

    def list_pinned_storage_keys(self) -> set[str]:
        with self._get_conn() as conn:
            rows = conn.execute(
                """SELECT DISTINCT a.storage_key
                   FROM jobs j
                   JOIN job_assets ja ON ja.job_id = j.id
                   JOIN assets a ON a.id = ja.asset_id
                   WHERE j.pinned = 1
                   UNION SELECT storage_key FROM assets WHERE pinned = 1"""
            ).fetchall()
            return {r["storage_key"] for r in rows if r["storage_key"]}

    # ── Notification Channels & Preferences ──────────────────────────────────
    def get_notification_prefs(self, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
        out = dict(defaults or {})
        with self._get_conn() as conn:
            row = conn.execute("SELECT value_json FROM notification_prefs WHERE key = 'global'").fetchone()
            if row and row["value_json"]:
                try:
                    saved = json.loads(row["value_json"])
                    if isinstance(saved, dict):
                        for k, v in saved.items():
                            if not defaults or k in defaults:
                                out[k] = bool(v)
                except ValueError:
                    pass
        return out

    def set_notification_prefs(self, prefs: dict[str, Any], defaults: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = self.get_notification_prefs(defaults)
        for k, v in (prefs or {}).items():
            if not defaults or k in defaults:
                merged[k] = bool(v)
        with self._get_conn() as conn:
            conn.execute(
                "INSERT INTO notification_prefs (key, value_json) VALUES ('global', ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (json.dumps(merged, ensure_ascii=False),),
            )
        return merged

    @staticmethod
    def _channel_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        cfg_err = ""
        try:
            cfg = json.loads(row["config_json"])
            if not isinstance(cfg, dict):
                cfg = {}
                cfg_err = "渠道配置无法读取，请重新填写并保存"
        except ValueError:
            cfg = {}
            cfg_err = "渠道配置无法读取，请重新填写并保存"
        item: dict[str, Any] = {
            "id": int(row["id"]),
            "type": str(row["type"]),
            "name": str(row["name"]),
            "enabled": bool(row["enabled"]),
            "config": cfg,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
        if cfg_err:
            item["configError"] = cfg_err
        return item

    def list_notification_channels(self) -> list[dict[str, Any]]:
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM notification_channels ORDER BY id ASC").fetchall()
            return [self._channel_row_to_dict(r) for r in rows]

    def get_notification_channel(self, channel_id: int) -> dict[str, Any] | None:
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM notification_channels WHERE id = ?", (channel_id,)).fetchone()
            return self._channel_row_to_dict(row) if row else None

    def create_notification_channel(
        self, provider_type: str, name: str, config: dict[str, Any], enabled: bool = True
    ) -> dict[str, Any]:
        now = time.time()
        with self._get_conn() as conn:
            cur = conn.execute(
                """INSERT INTO notification_channels (type, name, enabled, config_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (provider_type, name, 1 if enabled else 0, json.dumps(config, ensure_ascii=False), now, now),
            )
            cid = int(cur.lastrowid or 0)
            row = conn.execute("SELECT * FROM notification_channels WHERE id = ?", (cid,)).fetchone()
            assert row is not None
            return self._channel_row_to_dict(row)

    def update_notification_channel(
        self,
        channel_id: int,
        *,
        provider_type: str | None = None,
        name: str | None = None,
        config: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_notification_channel(channel_id)
        if not existing:
            return None
        now = time.time()
        new_type = provider_type if provider_type is not None else existing["type"]
        new_name = name if name is not None else existing["name"]
        new_cfg = config if config is not None else existing["config"]
        new_en = enabled if enabled is not None else existing["enabled"]
        with self._get_conn() as conn:
            conn.execute(
                """UPDATE notification_channels
                   SET type = ?, name = ?, enabled = ?, config_json = ?, updated_at = ?
                   WHERE id = ?""",
                (new_type, new_name, 1 if new_en else 0, json.dumps(new_cfg, ensure_ascii=False), now, channel_id),
            )
            row = conn.execute("SELECT * FROM notification_channels WHERE id = ?", (channel_id,)).fetchone()
            return self._channel_row_to_dict(row) if row else None

    def delete_notification_channel(self, channel_id: int) -> bool:
        with self._get_conn() as conn:
            cur = conn.execute("DELETE FROM notification_channels WHERE id = ?", (channel_id,))
            return cur.rowcount > 0

    # ── Local Administrator Auth & Sessions (`AUTH_MODE=local`) ───────────────
    @staticmethod
    def _hash_token(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    def get_local_admin(self) -> dict[str, Any] | None:
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM local_admin WHERE id = 1").fetchone()
            return dict(row) if row else None

    def is_local_admin_installed(self) -> bool:
        with self._get_conn() as conn:
            row = conn.execute("SELECT 1 FROM local_admin WHERE id = 1").fetchone()
            return row is not None

    def setup_local_admin(self, username: str, password_hash: str) -> dict[str, Any] | None:
        now = time.time()
        with self._get_conn() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO local_admin
                   (id, username, password_hash, session_version, installed_at, updated_at)
                   VALUES (1, ?, ?, 1, ?, ?)""",
                (username, password_hash, now, now),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM local_admin WHERE id = 1").fetchone()
            return dict(row) if row else None

    def change_local_admin_password(self, new_password_hash: str, keep_raw_token: str = "") -> int:
        now = time.time()
        keep_hash = self._hash_token(keep_raw_token) if keep_raw_token else ""
        with self._get_conn() as conn:
            conn.execute(
                """UPDATE local_admin
                   SET password_hash = ?, session_version = session_version + 1, updated_at = ?
                   WHERE id = 1""",
                (new_password_hash, now),
            )
            row = conn.execute("SELECT session_version FROM local_admin WHERE id = 1").fetchone()
            new_ver = int(row["session_version"]) if row else 1
            if keep_hash:
                conn.execute("DELETE FROM local_sessions WHERE token_hash != ?", (keep_hash,))
                conn.execute(
                    "UPDATE local_sessions SET session_version = ?, last_seen_at = ? WHERE token_hash = ?",
                    (new_ver, now, keep_hash),
                )
            else:
                conn.execute("DELETE FROM local_sessions")
            return new_ver

    def create_local_session(
        self,
        username: str,
        session_version: int,
        *,
        ttl_s: int = 30 * 86400,
        ip: str = "",
        user_agent: str = "",
    ) -> str:
        raw_token = f"cks_{secrets.token_urlsafe(32)}"
        th = self._hash_token(raw_token)
        now = time.time()
        exp = now + max(60, ttl_s)
        with self._get_conn() as conn:
            conn.execute("DELETE FROM local_sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                """INSERT INTO local_sessions
                   (token_hash, username, session_version, ip, user_agent, created_at, expires_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (th, username, int(session_version), ip[:128], user_agent[:256], now, exp, now),
            )
        return raw_token

    def verify_local_session(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token:
            return None
        th = self._hash_token(raw_token)
        now = time.time()
        with self._get_conn() as conn:
            row = conn.execute(
                """SELECT s.token_hash, s.last_seen_at, a.username, a.session_version
                   FROM local_sessions s
                   JOIN local_admin a ON a.id = 1
                   WHERE s.token_hash = ?
                     AND s.expires_at > ?
                     AND s.session_version = a.session_version""",
                (th, now),
            ).fetchone()
            if not row:
                return None
            if now - float(row["last_seen_at"] or 0) > 60:
                conn.execute("UPDATE local_sessions SET last_seen_at = ? WHERE token_hash = ?", (now, th))
            return {"username": str(row["username"]), "token_hash": str(row["token_hash"])}

    def revoke_local_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        th = self._hash_token(raw_token)
        with self._get_conn() as conn:
            conn.execute("DELETE FROM local_sessions WHERE token_hash = ?", (th,))
