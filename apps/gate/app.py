"""comfy-gate HTTP server (aiohttp)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from aiohttp import web

from . import __version__, stopper
from .auth import AuthError, IDENT, Identity, JWKSCache, authorize, identify
from .colab import ColabCLI, ColabError, ColabRunner
from .config import Settings, read_secret_file
from .db import GateDB, DB_KEY, is_upload_image
from .device_auth import (
    create_agent_token_endpoint,
    device_approve_endpoint,
    device_code_endpoint,
    device_deny_endpoint,
    device_page_endpoint,
    device_token_endpoint,
    list_agent_tokens_endpoint,
    revoke_agent_token_endpoint,
)
from .local_auth import (
    LoginAttemptLimiter,
    SESSION_COOKIE_NAME,
    clear_session_cookie,
    hash_password,
    render_local_auth_html,
    sanitize_next_path,
    set_session_cookie,
    validate_new_password,
    validate_username,
    verify_password,
)
from .notify import (
    DEFAULT_PREFS,
    NotificationConfigError,
    broadcast_notifications,
    list_provider_definitions,
    parse_channel_config,
    send_notification_channel,
)
from .plan import estimate_switch_delta
from .profiles import Profile, load_all
from .proxy import Proxy, is_progress_socket
from .queue import JobManager, extract_prompt_text, is_poisoned_prompt_text
from .session import REPO_ROOT, Session
from .state import State
from .storage import ArchiveStore, build_store, guess_mime, is_video, parse_range_header, valid_video_cover
from .vault import (
    ACTIVE_PROJECT_COOKIE,
    DEFAULT_PROJECT_ID,
    PROJECT_MODES,
    VAULT_SID_COOKIE,
    ProjectVaultManager,
    VaultCorruptError,
    VaultLockedError,
    create_passcode_hash,
    create_vault_envelope,
    decrypt_bytes,
    normalize_project_name,
    open_decrypted_output_stream,
    validate_project_secret,
)

log = logging.getLogger("gate")
def _find_web_dir() -> Path:
    app_web = Path("/app/apps/gate/web")
    if app_web.is_dir() and (app_web / "index.html").is_file():
        return app_web
    repo_web = REPO_ROOT / "apps" / "gate" / "web"
    if repo_web.is_dir() and (repo_web / "index.html").is_file():
        return repo_web
    pkg_web = Path(__file__).parent / "web"
    if pkg_web.is_dir() and (pkg_web / "index.html").is_file():
        return pkg_web
    return Path(__file__).parent / "web"


WEB = _find_web_dir()
PUBLIC_PATHS = (
    "/_gate/healthz",
    "/robots.txt",
    "/login",
    "/_gate/auth/status",
    "/_gate/auth/setup",
    "/_gate/auth/login",
    "/_gate/auth/logout",
    "/api/auth/device/code",
    "/api/auth/device/token",
)
BOT_UA_RE = re.compile(
    r"(bot|crawler|spider|crawling|slurp|archiver|scraper|yandex|bingbot|googlebot|baiduspider|bytespider|twitterbot|facebookexternalhit|rogerbot|linkedinbot|embedly|quora link preview|showyoubot|outbrain|pinterest|slackbot|vkShare|W3C_Validator)",
    re.IGNORECASE,
)
SESSION = web.AppKey("session", Session)
SETTINGS = web.AppKey("settings", Settings)
PROXY = web.AppKey("proxy", Proxy)
PROFILES = web.AppKey("profiles", dict)
PROFILE_ERRORS = web.AppKey("profile_errors", dict)
JWKS = web.AppKey("jwks", object)
AGENT_TOKEN = web.AppKey("agent_token", str)
BG = web.AppKey("bg", object)
LEASE = web.AppKey("lease", object)
JOBS = web.AppKey("jobs", JobManager)
STORE = web.AppKey("store", object)
DISPATCHER = web.AppKey("dispatcher", object)
LOGIN_LIMITER = web.AppKey("login_limiter", LoginAttemptLimiter)
VAULT = web.AppKey("vault", ProjectVaultManager)
VAULT_SKEY = web.RequestKey("vault_session_key", str) if hasattr(web, "RequestKey") else "vault_session_key"


def _fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310 (fixed https URL)
        return json.loads(r.read())


def err(status: int, code: str, msg: str) -> web.Response:
    return web.json_response({"error": code, "message": msg}, status=status)


@web.middleware
async def anti_crawler_mw(request: web.Request, handler):
    if request.path == "/robots.txt":
        return await handler(request)
    ua = request.headers.get("User-Agent", "")
    if BOT_UA_RE.search(ua):
        return web.Response(
            status=403,
            text="Access forbidden for automated bots, crawlers, and scrapers.",
            content_type="text/plain",
            headers={"X-Robots-Tag": "noindex, nofollow, noarchive, nosnippet"},
        )
    resp = await handler(request)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet"
    return resp


@web.middleware
async def auth_mw(request: web.Request, handler):
    if request.path in PUBLIC_PATHS or request.path.startswith("/_gate/static/") or (request.method == "GET" and request.path in ("/mcp", "/_gate/mcp")):
        return await handler(request)
    app = request.app
    query_token = request.query.get("token", "")
    cookie_token = request.cookies.get("agent_token", "")
    cf_cookie = request.cookies.get("CF_Authorization", "")
    local_sess_cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
    try:
        ident = await asyncio.get_running_loop().run_in_executor(
            None,
            identify,
            request.headers,
            app[SETTINGS],
            app[JWKS],
            app[AGENT_TOKEN],
            query_token,
            cookie_token,
            app.get(DB_KEY),
            cf_cookie,
            local_sess_cookie,
        )
    except AuthError as e:
        accept = request.headers.get("Accept", "")
        if (
            app[SETTINGS].auth_mode == "local"
            and e.code in ("setup_required", "login_required")
            and request.method in ("GET", "HEAD")
            and not request.path.startswith("/_gate/")
            and not request.path.startswith("/api/")
            and ("text/html" in accept or request.path in ("/", "/auth/device"))
        ):
            next_p = sanitize_next_path(request.rel_url.path_qs)
            loc = "/login" if next_p == "/" else f"/login?next={urllib.parse.quote(next_p, safe='')}"
            raise web.HTTPFound(location=loc)
        if "text/html" in accept and not request.path.startswith("/_gate/") and not request.path.startswith("/api/"):
            html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>访问受限 · Comfy Colab Kit</title>
<style>
:root {{
  --bg: #090a0f; --card: #12141c; --border: rgba(255, 255, 255, 0.08);
  --text: #f3f4f6; --muted: #9ca3af; --primary: #3b82f6; --danger: #f87171;
  --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  background: var(--bg); color: var(--text); font-family: var(--font);
  min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 1.5rem;
}}
.card {{
  background: var(--card); border: 1px solid var(--border); border-radius: 16px;
  width: 100%; max-width: 440px; padding: 2rem; box-shadow: 0 20px 40px rgba(0, 0, 0, 0.5);
  text-align: center;
}}
h1 {{ font-size: 1.35rem; font-weight: 700; margin-bottom: 0.75rem; }}
p {{ font-size: 0.9rem; color: var(--muted); line-height: 1.5; margin-bottom: 1.25rem; }}
.code-box {{
  background: rgba(0, 0, 0, 0.4); border: 1px solid var(--border); border-radius: 8px;
  padding: 0.75rem 1rem; font-family: ui-monospace, Menlo, monospace; font-size: 0.85rem;
  color: var(--danger); margin-bottom: 1.5rem; word-break: break-all;
}}
.btn {{
  display: inline-block; padding: 0.7rem 1.4rem; border-radius: 8px;
  background: var(--primary); color: #fff; text-decoration: none; font-size: 0.9rem; font-weight: 600;
  transition: opacity 0.15s;
}}
.btn:hover {{ opacity: 0.9; }}
</style>
</head>
<body>
<div class="card">
  <h1>访问受限 (Access Denied)</h1>
  <p>您的 Cloudflare 身份认证已通过，但当前账号未在网关允许访问列表中。</p>
  <div class="code-box">{e.msg}</div>
  <p style="font-size:0.82rem;margin-bottom:1.5rem">如需访问，请联系管理员将该邮箱加入允许列表，或点击下方重新登录已授权账号。</p>
  <a class="btn" href="/cdn-cgi/access/logout">重新登录</a>
</div>
</body>
</html>"""
            return web.Response(text=html, content_type="text/html", status=e.status)
        return err(e.status, e.code, e.msg)
    request[IDENT] = ident
    request["identity"] = ident

    # Bind stable per-browser-session vault key for isolated project unlocks
    new_vsid = ""
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        vault_skey = hashlib.sha256(f"bearer:{auth_hdr[7:].strip()}".encode("utf-8")).hexdigest()
    elif app[SETTINGS].auth_mode == "local" and local_sess_cookie:
        vault_skey = hashlib.sha256(f"local:{local_sess_cookie}".encode("utf-8")).hexdigest()
    else:
        vsid = (request.cookies.get(VAULT_SID_COOKIE) or "").strip()
        if not vsid:
            vsid = f"vsid_{secrets.token_urlsafe(24)}"
            new_vsid = vsid
        vault_skey = hashlib.sha256(f"vsid:{vsid}".encode("utf-8")).hexdigest()
    request[VAULT_SKEY] = vault_skey

    def _attach_cookies(r: web.StreamResponse) -> web.StreamResponse:
        if new_vsid:
            proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "").split(",")[0].strip().lower()
            r.set_cookie(
                VAULT_SID_COOKIE,
                new_vsid,
                max_age=30 * 86400,
                path="/",
                httponly=True,
                samesite="Lax",
                secure=(proto == "https"),
            )
        if query_token and app[AGENT_TOKEN] and hmac.compare_digest(query_token, app[AGENT_TOKEN]):
            r.set_cookie("agent_token", query_token, path="/", httponly=True, samesite="Lax")
        return r

    gate_proj = _resolve_gpu_private_project(app)
    if gate_proj is not None and not app[VAULT].is_unlocked(vault_skey, gate_proj, touch=False):
        if not _is_private_gate_allowed_request(request, gate_proj):
            denied_resp = web.json_response(
                {
                    "error": "private_task_locked",
                    "project_id": gate_proj["id"],
                    "project_name": gate_proj["name"],
                    "project_mode": gate_proj["mode"],
                    "message": "当前实例正在私密项目中运行，请先解锁该项目",
                },
                status=423,
            )
            return _attach_cookies(denied_resp)

    resp = await handler(request)
    return _attach_cookies(resp)


def _ident(request: web.Request) -> Identity:
    return request[IDENT]


def get_client_ip(request: web.Request) -> str:
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        client = xff.split(",")[0].strip()
        if client:
            return client
    if request.remote:
        return request.remote.strip()
    return ""


def _vault_skey(request: web.Request) -> str:
    return str(request.get(VAULT_SKEY) or "")


def _set_active_project_cookie(request: web.Request, resp: web.StreamResponse, project_id: str) -> None:
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "").split(",")[0].strip().lower()
    resp.set_cookie(
        ACTIVE_PROJECT_COOKIE,
        project_id or DEFAULT_PROJECT_ID,
        max_age=30 * 86400,
        path="/",
        httponly=False,
        samesite="Lax",
        secure=(proto == "https"),
    )


def _resolve_active_project_id(
    request: web.Request,
    explicit_pid: str | None = None,
    *,
    allow_locked_fallback: bool = True,
) -> str:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    cand = (
        (explicit_pid or "").strip()
        or (request.headers.get("X-Kit-Project") or "").strip()
        or (request.cookies.get(ACTIVE_PROJECT_COOKIE) or "").strip()
        or vault.get_active_project_id(skey)
        or DEFAULT_PROJECT_ID
    )
    proj = db.get_project(cand, include_secrets=False)
    if not proj:
        return DEFAULT_PROJECT_ID
    if explicit_pid or request.headers.get("X-Kit-Project") or not allow_locked_fallback:
        return str(proj["id"])
    # For implicit cookie/session fallback on read/UI bootstrap: if locked/expired, fall back to default
    if not vault.is_unlocked(skey, proj, touch=False):
        vault.set_active_project_id(skey, DEFAULT_PROJECT_ID)
        return DEFAULT_PROJECT_ID
    return str(proj["id"])


_GPU_HELD_STATES = frozenset({
    State.INSTALLING,
    State.DOWNLOADING,
    State.BOOTING,
    State.SMOKE_TESTING,
    State.READY,
    State.SWITCHING,
})


def _session_holds_gpu(s: Session) -> bool:
    st = s.machine.state
    if st in _GPU_HELD_STATES:
        return True
    if st == State.ALLOCATING and bool(s.active_accelerator):
        return True
    return False


def _resolve_gpu_private_project(app: web.Application) -> dict[str, Any] | None:
    db = app.get(DB_KEY)
    vault: ProjectVaultManager | None = app.get(VAULT)
    s: Session | None = app.get(SESSION)
    if not (db and vault and s and getattr(db, "_initialized", False)):
        return None
    if not _session_holds_gpu(s):
        return None

    bound_pid = vault.get_gpu_project()
    if bound_pid and bound_pid != DEFAULT_PROJECT_ID:
        b_proj = db.get_project(bound_pid, include_secrets=False)
        if b_proj and b_proj.get("mode") in ("passcode", "vault"):
            if vault.has_unlocked_active_session_for(b_proj):
                return b_proj
        vault.set_gpu_project("")
        if s.machine.state == State.READY and PROXY in app:
            try:
                asyncio.get_running_loop().create_task(app[PROXY].clear_comfy_history())
            except RuntimeError:
                pass
    return None


def _is_private_gate_allowed_request(request: web.Request, gate_proj: dict[str, Any]) -> bool:
    p = request.path
    if p in ("/robots.txt", "/login", "/_gate/healthz", "/_gate/status", "/_gate/events"):
        return True
    if p.startswith("/_gate/auth/") or p.startswith("/_gate/static/"):
        return True
    if request.method in ("GET", "HEAD") and p in ("/", "/index.html") and request.query.get("embed") != "1":
        return True
    if request.method == "POST" and p == f"/_gate/projects/{gate_proj['id']}/unlock":
        return True
    return False


def _is_request_gated_by_private_task(request: web.Request) -> dict[str, Any] | None:
    gate_proj = _resolve_gpu_private_project(request.app)
    if gate_proj is None:
        return None
    if request.app[VAULT].is_unlocked(_vault_skey(request), gate_proj, touch=False):
        return None
    return gate_proj


def _sync_private_gpu_gate(app: web.Application, *, force_broadcast: bool = False) -> None:
    vault: ProjectVaultManager | None = app.get(VAULT)
    if vault is None:
        return
    gate_proj = _resolve_gpu_private_project(app)
    cur_pid = str(gate_proj["id"]) if gate_proj else ""
    prev_pid = vault._last_private_gate_pid
    changed = cur_pid != prev_pid
    vault._last_private_gate_pid = cur_pid
    if gate_proj is not None and PROXY in app:
        try:
            asyncio.get_running_loop().create_task(
                app[PROXY].close_ws_except(lambda sk: vault.is_unlocked(sk, gate_proj, touch=False))
            )
        except RuntimeError:
            pass
    elif prev_pid and not cur_pid and SESSION in app and app[SESSION].machine.state == State.READY and PROXY in app:
        try:
            asyncio.get_running_loop().create_task(app[PROXY].clear_comfy_history())
        except RuntimeError:
            pass
    if (changed or force_broadcast) and SESSION in app:
        s: Session = app[SESSION]
        s.bus.publish("state", s.status())


def _bind_gpu_project_for_session(
    request: web.Request,
    project_id: str | None = None,
    *,
    clear_if_open: bool = False,
) -> None:
    app = request.app
    db = app.get(DB_KEY)
    vault: ProjectVaultManager | None = app.get(VAULT)
    if not (db and vault and getattr(db, "_initialized", False)):
        return
    skey = _vault_skey(request)
    resolved_active = _resolve_active_project_id(request)
    vault.set_active_project_id(skey, resolved_active)
    pid = (project_id or "").strip() or resolved_active
    proj = db.get_project(pid, include_secrets=False)
    if proj and proj.get("mode") in ("passcode", "vault") and vault.is_unlocked(skey, proj, touch=True):
        if project_id is None or resolved_active == pid:
            vault.set_gpu_project(pid)
            _sync_private_gpu_gate(app)
    elif clear_if_open:
        vault.set_gpu_project("")
        _sync_private_gpu_gate(app)


def _projects_payload_for_request(
    request: web.Request, *, override_active_pid: str | None = None
) -> dict[str, Any]:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    raw_projects = db.list_projects(include_secrets=False)
    active_pid = _resolve_active_project_id(request, explicit_pid=override_active_pid)
    vault.set_active_project_id(skey, active_pid)

    # Fold same-name high-security vaults into a single entry with no hint of siblings.
    folded_projects: list[tuple[dict[str, Any], bool]] = []
    vault_group_pos: dict[str, int] = {}
    for p in raw_projects:
        unlocked = vault.is_unlocked(skey, p, touch=False)
        if p.get("mode") == "vault":
            norm_name = normalize_project_name(p.get("name"))
            if norm_name in vault_group_pos:
                pos = vault_group_pos[norm_name]
                _prev_p, prev_unlocked = folded_projects[pos]
                if unlocked and not prev_unlocked:
                    folded_projects[pos] = (p, True)
                continue
            vault_group_pos[norm_name] = len(folded_projects)
        folded_projects.append((p, unlocked))

    items: list[dict[str, Any]] = []
    for p, unlocked in folded_projects:
        item = {
            "id": p["id"],
            "name": p["name"],
            "color": p["color"],
            "mode": p["mode"],
            "is_system": p["is_system"],
            "unlocked": unlocked,
            "created_at": p["created_at"],
            "updated_at": p["updated_at"],
            "total_jobs": p["total_jobs"] if unlocked else 0,
            "completed_jobs": p["completed_jobs"] if unlocked else 0,
            "active_jobs": p["active_jobs"] if unlocked else 0,
            "pinned_jobs": p["pinned_jobs"] if unlocked else 0,
        }
        items.append(item)
    return {
        "projects": items,
        "active_project_id": active_pid,
    }


def _touch_project_on_read(request: web.Request) -> bool:
    # Reconnecting is not user activity. The vault independently retains
    # in-flight work until it has been saved, even on a passive read.
    return request.query.get("progress_sync") != "1"


def _decrypt_jobs_for_session(request: web.Request, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    jm: JobManager = request.app[JOBS]
    skey = _vault_skey(request)
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)
    proj_cache: dict[str, dict[str, Any] | None] = {}
    dek_cache: dict[str, bytes | None] = {}
    out: list[dict[str, Any]] = []
    for j in jobs:
        pid = str(j.get("project_id") or DEFAULT_PROJECT_ID)
        if pid not in proj_cache:
            proj_cache[pid] = db.get_project(pid, include_secrets=False)
        proj = proj_cache[pid]
        if proj and proj.get("mode") == "vault":
            if pid not in dek_cache:
                dek_cache[pid] = vault.get_read_dek(skey, proj, touch=_touch_project_on_read(request))
            j_view = jm.decrypt_job_for_view(j, dek_cache[pid])
        else:
            j_view = dict(j)
            j_view.pop("_raw_prompt_json", None)
            j_view.pop("_raw_extra_data_json", None)
        if isinstance(j_view.get("inputs"), list):
            j_view["inputs"] = [
                inp for inp in j_view["inputs"]
                if inp.get("kind") != "job_input" and str(inp.get("project_id") or DEFAULT_PROJECT_ID) in allowed_pids
            ]
        out.append(j_view)
    return out


async def _body(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        d = await request.json()
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _build_user_status(request: web.Request, raw_st: dict | None = None) -> dict:
    s: Session = request.app[SESSION]
    settings: Settings = request.app[SETTINGS]
    ident = _ident(request)
    client_ip = get_client_ip(request)
    can_stop = s.can_stop(email=ident.email, ip=client_ip, is_owner=ident.is_owner)
    can_wake = "wake" not in settings.owner_only_actions or ident.is_owner
    can_extend_action = "extend" not in settings.owner_only_actions or ident.is_owner
    can_upgrade = bool(can_wake and can_stop)
    st = dict(raw_st) if isinstance(raw_st, dict) else s.status()
    if not ident.is_owner:
        st["cu"] = None
        st["woken_by"] = None
    db = request.app.get(DB_KEY)
    gated_proj = _is_request_gated_by_private_task(request)
    queue_summary: dict[str, int] = {}
    if gated_proj is not None:
        # Locked viewers get only the unlock screen, never private work/timer details.
        st["profile"] = None
        st["queue_busy"] = False
        st["shutdown"] = None
        st["progress"] = {}
        st["parallel"] = {}
        st["stage_durations"] = {}
        st["can_extend"] = False
        st["hunt"] = s._empty_hunt()
        st["telemetry"] = {}
        st["last_crash"] = None
        st["upgrade"] = s._empty_upgrade()
        st["models"] = {"on_demand": [], "fetching": [], "fetch_error": ""}
        private_gate: dict[str, Any] | None = {
            "locked": True,
            "project_id": gated_proj["id"],
            "project_name": gated_proj["name"],
            "project_color": gated_proj["color"],
            "project_mode": gated_proj["mode"],
            "accelerator": st.get("accelerator") or s.active_accelerator or "",
        }
    else:
        private_gate = None
        if JOBS in request.app and getattr(db, "_initialized", False):
            allowed_pids = (
                request.app[VAULT].unlocked_project_ids(
                    _vault_skey(request), db.list_projects(include_secrets=False), touch=False
                )
                if VAULT in request.app
                else None
            )
            queue_summary = request.app[JOBS].active_queue_summary(allowed_project_ids=allowed_pids)
    eff_can_stop = can_stop if private_gate is None else False
    eff_can_wake = can_wake if private_gate is None else False
    eff_can_ext = can_extend_action and private_gate is None and not (st.get("shutdown") or {}).get("restricted")
    eff_can_upg = can_upgrade if private_gate is None else False
    return {
        **st,
        "queue": queue_summary,
        "private_task_gate": private_gate,
        "can_stop": eff_can_stop,
        "can_wake": eff_can_wake,
        "can_extend_any": eff_can_ext,
        "can_upgrade": eff_can_upg,
        "you": {
            "email": ident.email,
            "owner": ident.is_owner,
            "ip": client_ip,
            "can_stop": eff_can_stop,
            "can_wake": eff_can_wake,
            "can_extend_any": eff_can_ext,
            "can_upgrade": eff_can_upg,
            "auth_mode": settings.auth_mode,
        },
        "owner_only": list(settings.owner_only_actions),
        "version": __version__,
    }


async def status(request: web.Request) -> web.Response:
    return web.json_response(_build_user_status(request))


async def profiles_route(request: web.Request) -> web.Response:
    return web.json_response({
        "default": request.app[SETTINGS].default_profile,
        "profiles": [p.summary() for p in request.app[PROFILES].values()],
        "errors": request.app[PROFILE_ERRORS],
    })


async def wake(request: web.Request) -> web.Response:
    ident = _ident(request)
    try:
        authorize(ident, "wake", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    body = await _body(request)
    s = request.app[SESSION]
    profile = body.get("profile")
    accel = body.get("accelerator")
    if accel is not None and not isinstance(accel, str):
        return err(400, "bad_request", "accelerator must be a string")
    accels = body.get("accelerators")
    if accels is not None and (not isinstance(accels, list) or not all(isinstance(x, str) for x in accels)):
        return err(400, "invalid_accelerator", "accelerators must be a list of GPU names")
    loop_flag = body.get("loop_until_allocated")
    if loop_flag is not None and not isinstance(loop_flag, bool):
        return err(400, "bad_request", "loop_until_allocated must be a boolean")
    gpu_profiles = body.get("gpu_profiles")
    if gpu_profiles is not None and not isinstance(gpu_profiles, dict):
        return err(400, "bad_request", "gpu_profiles must be an object mapping GPU tier -> profile id")
    client_ip = get_client_ip(request)
    # if a session is already starting/running, the caller joins it (its profile wins);
    # changing profile is the separate, owner-only /_gate/switch action (or /_gate/wake/queue while hunting)
    try:
        res = await s.wake(profile, by=ident.email, ip=client_ip,
                           workflows=body.get("workflows"), accelerator=accel,
                           accelerators=accels, loop_until_allocated=loop_flag,
                           gpu_profiles=gpu_profiles)
    except KeyError as ke:
        return err(404, "unknown_profile", f"unknown profile {ke.args[0] if ke.args else profile!r}")
    except ValueError as e:
        return err(400, "invalid_accelerator", str(e))
    if res.refused:
        return err(409, res.refused, f"wake refused: {res.refused}")
    if not res.joined:
        _bind_gpu_project_for_session(request, clear_if_open=True)
    return web.json_response({"joined": res.joined, "state": res.state, "profile": res.profile},
                             status=200 if res.joined else 202)


async def wake_queue_route(request: web.Request) -> web.Response:
    """POST /_gate/wake/queue {"accelerators": [...], "profile": "..."}: hot-update queue/profile while hunting."""
    ident = _ident(request)
    try:
        authorize(ident, "wake", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    body = await _body(request)
    accels = body.get("accelerators")
    if accels is not None and (not isinstance(accels, list) or not all(isinstance(x, str) for x in accels)):
        return err(400, "invalid_accelerator", "accelerators must be a list of GPU names")
    profile = body.get("profile")
    if profile is not None and not isinstance(profile, str):
        return err(400, "bad_request", "profile must be a string")
    gpu_profiles = body.get("gpu_profiles")
    if gpu_profiles is not None and not isinstance(gpu_profiles, dict):
        return err(400, "bad_request", "gpu_profiles must be an object mapping GPU tier -> profile id")
    try:
        st = await request.app[SESSION].update_hunt(accelerators=accels, profile_id=profile, gpu_profiles=gpu_profiles)
    except KeyError as ke:
        return err(404, "unknown_profile", f"unknown profile {ke.args[0] if ke.args else profile!r}")
    except ValueError as e:
        return err(400, "invalid_accelerator", str(e))
    except RuntimeError:
        return err(409, "not_allocating", "GPU queue can only be hot-updated while waiting for allocation")
    return web.json_response({"ok": True, "profile": st.get("profile"), "hunt": st.get("hunt")})


async def wake_web_gpu_route(request: web.Request) -> web.Response:
    """GET /_gate/wake/web-gpu: read-only check for an unassigned browser-connected Colab GPU while sleeping.

    Intentional scope: internal Web Studio sleep-card helper omitted from external Agent `openapi.yaml`.
    """
    ident = _ident(request)
    try:
        authorize(ident, "wake", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    s: Session = request.app[SESSION]
    res = await s.inspect_web_gpu()
    return web.json_response({"ok": True, **res})


async def wake_adopt_route(request: web.Request) -> web.Response:
    """POST /_gate/wake/adopt: immediately probe and adopt an unassigned browser-connected Colab GPU.

    Supports both direct sleep-card adoption (adopting & booting the selected profile in one step without
    starting a background hunt loop when no browser GPU exists) and mid-hunt adoption during `ALLOCATING`.

    Intentional scope: like `/_gate/wake/queue`, this is an internal Web Studio wake-panel helper
    and is deliberately omitted from the concise external Agent contract in `openapi.yaml`.
    """
    ident = _ident(request)
    try:
        authorize(ident, "wake", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    body = await _body(request)
    profile = body.get("profile")
    if profile is not None and not isinstance(profile, str):
        return err(400, "bad_request", "profile must be a string")
    workflows = body.get("workflows")
    if workflows is not None and (not isinstance(workflows, list) or not all(isinstance(x, str) for x in workflows)):
        return err(400, "bad_request", "workflows must be a list of strings")
    gpu_profiles = body.get("gpu_profiles")
    if gpu_profiles is not None and not isinstance(gpu_profiles, dict):
        return err(400, "bad_request", "gpu_profiles must be an object mapping GPU tier -> profile id")
    s: Session = request.app[SESSION]
    client_ip = get_client_ip(request)
    try:
        res = await s.adopt_now(
            profile_id=profile,
            by=ident.email,
            ip=client_ip,
            workflows=workflows,
            gpu_profiles=gpu_profiles,
        )
    except KeyError as ke:
        return err(404, "unknown_profile", f"unknown profile {ke.args[0] if ke.args else profile!r}")
    except ValueError as e:
        return err(400, "invalid_accelerator", str(e))
    except RuntimeError:
        return err(409, "not_allocating", "当前实例已在运行或关机中，无需手动接管")
    if res.get("refused"):
        return err(409, str(res["refused"]), f"wake refused: {res['refused']}")
    if res.get("adopted") and not res.get("already_allocated"):
        _bind_gpu_project_for_session(request, clear_if_open=bool(res.get("woke")))
    return web.json_response({"ok": True, **res, "state": s.machine.state.value, "hunt": s.status().get("hunt")})


async def gpus_refresh_route(request: web.Request) -> web.Response:
    """POST /_gate/gpus/refresh: refresh live Colab eligibleGpus, CU balance, and consumptionRate."""
    s = request.app[SESSION]
    ident = _ident(request)
    await s.refresh_usage()
    st = s.status()
    return web.json_response({
        "gpus": st["gpus"],
        "eligible_gpus": st["eligible_gpus"],
        "cu": st["cu"] if ident.is_owner else None,
    })


def _check_upgrade_auth(request: web.Request) -> web.Response | None:
    ident = _ident(request)
    try:
        authorize(ident, "wake", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    s: Session = request.app[SESSION]
    client_ip = get_client_ip(request)
    if not s.can_stop(email=ident.email, ip=client_ip, is_owner=ident.is_owner):
        return err(403, "forbidden", "仅当前实例开机者或管理员可操作后台高配卡抢卡与切换")
    return None


async def upgrade_start_route(request: web.Request) -> web.Response:
    denied = _check_upgrade_auth(request)
    if denied is not None:
        return denied
    body = await _body(request)
    accels = body.get("accelerators")
    if not isinstance(accels, list) or not accels or not all(isinstance(x, str) for x in accels):
        return err(400, "invalid_accelerator", "请至少勾选一张目标高配显卡")
    gpu_profiles = body.get("gpu_profiles")
    if gpu_profiles is not None and not isinstance(gpu_profiles, dict):
        return err(400, "bad_request", "gpu_profiles must be an object mapping GPU tier -> profile id")
    raw_hold = body.get("hold_minutes", 10)
    try:
        hold_min = int(raw_hold)
    except (TypeError, ValueError):
        return err(400, "bad_request", "hold_minutes must be an integer")
    try:
        st = await request.app[SESSION].start_upgrade(accels, hold_minutes=hold_min, gpu_profiles=gpu_profiles)
    except KeyError as ke:
        return err(404, "unknown_profile", f"unknown profile {ke.args[0] if ke.args else ''!r}")
    except ValueError as e:
        return err(400, "invalid_accelerator", str(e))
    except RuntimeError as e:
        code = str(e)
        if code.startswith("budget_refused:"):
            why = code.split(":", 1)[1]
            return err(409, why, f"算力预算不足，无法开启后台抢卡: {why}")
        msg = "当前已有预热中或待切换的高配实例" if code == "upgrade_already_allocated" else "仅在当前实例就绪运行期间可开启后台抢高配卡"
        return err(409, code, msg)
    return web.json_response({"ok": True, "upgrade": st.get("upgrade")})


async def upgrade_extend_route(request: web.Request) -> web.Response:
    denied = _check_upgrade_auth(request)
    if denied is not None:
        return denied
    body = await _body(request)
    try:
        mins = int(body.get("minutes", 10))
    except (TypeError, ValueError):
        mins = 10
    try:
        st = await request.app[SESSION].extend_upgrade_hold(add_minutes=mins)
    except RuntimeError:
        return err(409, "upgrade_not_ready", "当前没有处于保留待切换状态的新显卡实例")
    return web.json_response({"ok": True, "upgrade": st.get("upgrade")})


async def upgrade_cancel_route(request: web.Request) -> web.Response:
    denied = _check_upgrade_auth(request)
    if denied is not None:
        return denied
    st = await request.app[SESSION].cancel_upgrade("cancelled by user")
    return web.json_response({"ok": True, "upgrade": st.get("upgrade")})


async def upgrade_switch_route(request: web.Request) -> web.Response:
    denied = _check_upgrade_auth(request)
    if denied is not None:
        return denied
    ident = _ident(request)
    try:
        st = await request.app[SESSION].switch_to_upgrade(by=ident.email)
    except ColabError as ce:
        return err(502, "switch_failed", str(ce))
    except RuntimeError as re_err:
        code = str(re_err)
        if code == "standby_unreachable":
            return err(409, "standby_unreachable", "后台预热实例已被释放或失联，当前运行实例未受影响")
        return err(409, "upgrade_not_ready", "新显卡实例尚未就绪或保留已过期")
    await request.app[PROXY].close()
    return web.json_response({
        "ok": True,
        "accelerator": st.get("accelerator"),
        "profile": st.get("profile"),
        "upgrade": st.get("upgrade"),
    })


async def fetch(request: web.Request) -> web.Response:
    """POST /_gate/fetch {"workflows": [...]}: download those workflows' models onto the running VM."""
    ident = _ident(request)
    try:
        authorize(ident, "wake", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    body = await _body(request)
    wids = body.get("workflows")
    if not isinstance(wids, list) or not all(isinstance(w, str) for w in wids) or not wids:
        return err(400, "bad_request", "body must be {\"workflows\": [\"<id>\", ...]}")
    why = await request.app[SESSION].fetch(wids)
    if why == "shutdown_restricted":
        return err(409, why, "已到用量或时段限制，暂时不能下载新模型")
    if why:
        return err(404 if why == "unknown_workflow" else 409, why, f"fetch refused: {why}")
    return web.json_response({"fetching": wids}, status=202)


async def switch_preview_route(request: web.Request) -> web.Response:
    s = request.app[SESSION]
    s.reload_profiles()
    target_id = (request.query.get("profile") or "").strip()
    if not target_id or target_id not in request.app[PROFILES]:
        return err(404, "unknown_profile", "unknown profile")
    target = request.app[PROFILES][target_id]
    cur = request.app[PROFILES].get(s.machine.profile or "") if s.machine.profile else None
    delta = estimate_switch_delta(cur, target, accelerator=s.active_accelerator or None,
                                  current_on_demand=s.on_demand if s.machine.state == State.READY else None)
    q_counts = request.app[DB_KEY].count_jobs_by_status()
    active_jobs = int(q_counts.get("running", 0)) + int(q_counts.get("archiving", 0))
    return web.json_response({
        "current_profile": s.machine.profile or "",
        "target_profile": target.id,
        "target_title": target.title,
        "target_quant": target.quant,
        "accelerator": s.active_accelerator or "",
        "active_jobs": active_jobs,
        **delta,
    })


async def switch(request: web.Request) -> web.Response:
    ident = _ident(request)
    try:
        authorize(ident, "switch", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    body = await _body(request)
    client_ip = get_client_ip(request)
    s = request.app[SESSION]
    cold = bool(body.get("cold", False))
    try:
        res = await s.switch(str(body.get("profile", "")), by=ident.email, ip=client_ip, cold=cold)
    except KeyError:
        return err(404, "unknown_profile", "unknown profile")
    if res.refused:
        return err(409, res.refused, f"switch refused: {res.refused}")
    mode = res.mode or "cold"
    return web.json_response({"state": res.state, "profile": res.profile, "mode": mode}, status=202)


async def stop(request: web.Request) -> web.Response:
    ident = _ident(request)
    s = request.app[SESSION]
    client_ip = get_client_ip(request)
    if not s.can_stop(email=ident.email, ip=client_ip, is_owner=ident.is_owner):
        return err(403, "not_initiator", "Only the user who started the session (or owner) can stop it.")
    body = await _body(request)
    # Lock first so the browser's encrypted projects are revoked immediately, even if releasing the VM
    # takes a while; a failed release then still leaves the projects locked, which is the safe side.
    locked_ids = _lock_all_session_projects(request) if body.get("lock_projects") is True else []
    await s.stop(f"stopped by {ident.email or client_ip or 'unknown'}")
    resp = web.json_response({
        "state": request.app[SESSION].machine.state.value,
        "locked_project_ids": locked_ids,
    })
    if locked_ids:
        _set_active_project_cookie(request, resp, DEFAULT_PROJECT_ID)
    return resp


def _lock_all_session_projects(request: web.Request) -> list[str]:
    """Lock every encrypted project this browser session currently has unlocked; return their ids."""
    db = request.app.get(DB_KEY)
    vault: ProjectVaultManager | None = request.app.get(VAULT)
    if not (db and vault and getattr(db, "_initialized", False)):
        return []
    skey = _vault_skey(request)
    if not skey:
        return []
    locked: list[str] = []
    for p in db.list_projects(include_secrets=False):
        if p.get("mode") in ("passcode", "vault") and vault.is_unlocked(skey, p, touch=False):
            vault.lock_project(skey, str(p["id"]))
            locked.append(str(p["id"]))
    if locked:
        vault.set_active_project_id(skey, DEFAULT_PROJECT_ID)
        _sync_private_gpu_gate(request.app, force_broadcast=True)
    return locked


def _push_live_session_limit_async(app: web.Application) -> None:
    s: Session = app[SESSION]
    if s.machine.state == State.READY and PROXY in app:
        lim = stopper.session_limit_s(
            app[SETTINGS].auto_stop,
            s.machine.extends_used,
            s.machine.extra_session_s,
        )
        asyncio.create_task(app[PROXY].heartbeat(max_session_s=lim))


async def extend(request: web.Request) -> web.Response:
    ident = _ident(request)
    try:
        authorize(ident, "extend", request.app[SETTINGS])
    except AuthError as e:
        return err(e.status, e.code, e.msg)
    body = await _body(request)
    session = request.app[SESSION]
    if session.dispatch_restricted():
        return err(409, "shutdown_restricted", "已到用量或时段限制，无法加时")
    if isinstance(body, dict) and body.get("idle_only") is True:
        if not await session.extend(idle_only=True):
            return err(409, "not_running", "session is not currently running")
        return web.json_response(_build_user_status(request))
    raw_mins = body.get("minutes") if isinstance(body, dict) else None
    if raw_mins is not None:
        if isinstance(raw_mins, bool):
            return err(400, "bad_request", "minutes must be an integer between 1 and 2880")
        try:
            mins = int(raw_mins)
        except (TypeError, ValueError):
            return err(400, "bad_request", "minutes must be an integer between 1 and 2880")
        try:
            ok = await request.app[SESSION].extend(add_minutes=mins)
        except ValueError as ve:
            return err(400, "bad_request", str(ve))
        if not ok:
            return err(409, "not_running", "session is not currently running")
        _push_live_session_limit_async(request.app)
        return web.json_response(_build_user_status(request))
    if not await request.app[SESSION].extend():
        return err(409, "extend_limit", "no extensions left")
    _push_live_session_limit_async(request.app)
    return web.json_response(_build_user_status(request))


MCP_INSTRUCTIONS = (
    "Comfy Colab Kit MCP server. Manage the shared Colab GPU session (gate_status, gate_wake, gate_stop), "
    "run foreground generations when ready (gate_txt2img, gate_img2img, gate_generate), "
    "and manage the durable offline queue & Google Drive/local archive even while the GPU is sleeping "
    "(gate_queue_job, gate_list_jobs, gate_get_job, gate_manage_job, gate_storage_status)."
)

MCP_TOOLS = [
    {
        "name": "gate_status",
        "description": "Inspect the Comfy Colab session state, active profile, and CU balance.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gate_wake",
        "description": "Wake or join the shared Google Colab GPU instance with a model profile (e.g. 'moss-image', 'flux-klein', 'wan-ltx-video', 'sd-latest', 'qwen-image', 'minimax-h3-image', 'minimax-h3-video').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Profile ID, e.g. 'moss-image', 'flux-klein', 'wan-ltx-video', 'sd-latest', 'qwen-image', 'minimax-h3-image', 'minimax-h3-video'."},
                "accelerator": {"type": "string", "description": "Optional preferred GPU tier: 'G4', 'A100', 'L4', 'T4', or 'H100'."},
            },
        },
    },
    {
        "name": "gate_txt2img",
        "description": "Generate an image or video from a text prompt using the active profile's pipeline (MOSS-Image DeBand, FLUX.2 Klein 4B, Wan 2.2 5B TI2V, or SD 3.5 Large fp8).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Text description of the image or video to generate."},
                "negative_prompt": {"type": "string", "description": "Negative elements to avoid."},
                "preset": {"type": "string", "description": "Preset: 'Fast alt' (default), 'Fast', 'Balanced', 'Quality'."},
                "seed": {"type": "integer", "description": "Random seed (optional)."},
                "width": {"type": "integer", "description": "Output width (default 1024; 832 for wan-ltx-video)."},
                "height": {"type": "integer", "description": "Output height (default 1024; 480 for wan-ltx-video)."},
                "project_id": {"type": "string", "description": "Optional target project ID (must be unlocked if encrypted)."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gate_img2img",
        "description": "Generate an image edit/variation or image-to-video clip from a reference image (filename in ComfyUI input/ or HTTP/HTTPS image URL) and a text prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image": {"type": "string", "description": "Reference image filename in ComfyUI input/ or an HTTP/HTTPS URL."},
                "prompt": {"type": "string", "description": "Text prompt guiding the image transformation, edit, or video motion."},
                "denoise": {"type": "number", "description": "Denoising strength (0.05 to 1.0, default 0.75)."},
                "negative_prompt": {"type": "string", "description": "Negative elements to avoid."},
                "preset": {"type": "string", "description": "Preset: 'Fast alt' (default), 'Fast', 'Balanced', 'Quality'."},
                "seed": {"type": "integer", "description": "Random seed (optional)."},
                "project_id": {"type": "string", "description": "Optional target project ID (must be unlocked if encrypted)."},
            },
            "required": ["image", "prompt"],
        },
    },
    {
        "name": "gate_generate",
        "description": "Submit a raw ComfyUI prompt graph and return completed image outputs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "object", "description": "The ComfyUI API prompt dictionary."},
                "project_id": {"type": "string", "description": "Optional target project ID (must be unlocked if encrypted)."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gate_stop",
        "description": "Stop the Colab GPU session immediately to release Compute Units.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gate_queue_job",
        "description": "Enqueue a ComfyUI prompt graph into the durable persistent queue (works even while GPU is sleeping). Auto-dispatches when the matching profile wakes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "object", "description": "The ComfyUI API prompt dictionary."},
                "profile": {"type": "string", "description": "Target profile ID (optional; defaults to active or default profile)."},
                "project_id": {"type": "string", "description": "Optional target project ID (must be unlocked if encrypted)."},
                "workflow_id": {"type": "string", "description": "Optional workflow ID label."},
                "image": {"type": "string", "description": "Optional reference image HTTP/HTTPS URL (downloaded offline to archive) or existing uploaded input filename."},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gate_list_jobs",
        "description": "List queued, running, interrupted, and archived jobs from persistent storage (works while GPU is sleeping).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Filter by profile ID."},
                "project_id": {"type": "string", "description": "Filter by project ID."},
                "status": {"type": "string", "description": "Filter by status ('queued', 'running', 'archiving', 'interrupted', 'completed', 'failed', 'canceled')."},
                "query": {"type": "string", "description": "Search text in prompt, job ID, profile, or error."},
                "pinned": {"type": "boolean", "description": "Filter by pinned status."},
                "limit": {"type": "integer", "description": "Max jobs to return (default: 20)."},
            },
        },
    },
    {
        "name": "gate_get_job",
        "description": "Get detailed status, metadata, inputs, and output archive URLs for a single job (works while GPU is sleeping).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID or prompt_id."},
                "include_prompt": {"type": "boolean", "description": "Include full prompt JSON graph (default: false)."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "gate_manage_job",
        "description": "Manage a queued or archived job: retry, cancel, pin, unpin, or delete (works while GPU is sleeping).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Target job ID."},
                "action": {
                    "type": "string",
                    "enum": ["retry", "cancel", "pin", "unpin", "delete"],
                    "description": "Action to perform.",
                },
                "delete_files": {"type": "boolean", "description": "When action is 'delete', also delete unshared output blobs and thumbnails (default: false)."},
            },
            "required": ["job_id", "action"],
        },
    },
    {
        "name": "gate_storage_status",
        "description": "Inspect ArchiveStore backend status (Google Drive or Local Disk), job counts, and per-profile archive stats; optionally trigger an immediate SQLite backup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backup_now": {"type": "boolean", "description": "If true, create and upload an immediate DB backup snapshot first (default: false)."},
            },
        },
    },
]


def _mcp_ok(req_id: Any, text: str) -> web.Response:
    return web.json_response({
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"content": [{"type": "text", "text": text}]},
    })


def _mcp_err(req_id: Any, msg: str) -> web.Response:
    return web.json_response({
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"isError": True, "content": [{"type": "text", "text": msg}]},
    })


def _enrich_job_urls(job: dict[str, Any], public_base: str) -> dict[str, Any]:
    out = dict(job)
    for key in ("inputs", "outputs"):
        items = []
        for item in job.get(key) or []:
            if item.get("kind") == "job_input":
                continue  # Available only to the original queue entry, never as a public media link.
            d = dict(item)
            if d.get("url", "").startswith("/"):
                d["url"] = f"{public_base}{d['url']}"
            if d.get("thumb_url", "").startswith("/"):
                d["thumb_url"] = f"{public_base}{d['thumb_url']}"
            items.append(d)
        out[key] = items
    return out


async def _download_and_store_input_url(
    client,
    job_manager: JobManager,
    image_ref: str,
    *,
    project_id: str = DEFAULT_PROJECT_ID,
    dek: bytes | None = None,
) -> dict[str, Any]:
    import aiohttp as _aiohttp
    async with client.get(image_ref, timeout=_aiohttp.ClientTimeout(total=30)) as ir:
        if ir.status >= 400:
            raise ValueError(f"Failed to download image URL ({ir.status})")
        img_bytes = await ir.read()
        img_mime = (ir.headers.get("Content-Type") or "image/png").split(";")[0].strip()
    fn = image_ref.rsplit("/", 1)[-1].split("?")[0] or "reference.png"
    return await job_manager.store_input_bytes(
        fn, img_bytes, mime=img_mime, project_id=project_id, dek=dek
    )


def _set_job_pinned_helper(app: web.Application, job_id: str, pinned: bool | None = None) -> dict[str, Any] | None:
    db: GateDB = app[DB_KEY]
    existing = db.get_job(job_id, include_prompt=False)
    if not existing:
        return None
    new_pinned = (not existing["pinned"]) if pinned is None else bool(pinned)
    updated = db.set_job_pinned(job_id, new_pinned)
    jm: JobManager = app[JOBS]
    jm.mark_db_dirty()
    jm._publish_job_event(updated, "pinned")
    return updated


async def _storage_status_payload(
    app: web.Application,
    include_profiles: bool = False,
    *,
    project_id: str | None = None,
    allowed_project_ids: set[str] | None = None,
) -> dict[str, Any]:
    store: ArchiveStore = app[STORE]
    db: GateDB = app[DB_KEY]
    jm: JobManager = app[JOBS]
    info = await store.status_info()
    payload: dict[str, Any] = {
        **info,
        "counts": db.count_jobs_by_status(project_id=project_id, allowed_project_ids=allowed_project_ids),
        "db_dirty": jm.db_dirty,
    }
    if include_profiles:
        payload["profiles"] = db.profile_archive_stats(
            project_id=project_id, allowed_project_ids=allowed_project_ids
        )
    return payload


def _query_jobs_for_session(
    request: web.Request,
    *,
    profile: str | None = None,
    status_f: str | None = None,
    q_str: str | None = None,
    pinned_f: bool | None = None,
    limit: int = 50,
    offset: int = 0,
    include_prompt: bool = False,
    project_id: str | None = None,
    allowed_pids: set[str] | None = None,
    all_projects: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    db: GateDB = request.app[DB_KEY]
    projs = all_projects if all_projects is not None else db.list_projects(include_secrets=False)
    needle = (q_str or "").strip().lower()
    has_unlocked_vault = bool(
        needle and any(p["mode"] == "vault" and p["id"] in (allowed_pids or set()) for p in projs)
    )
    if not has_unlocked_vault:
        raw_jobs = db.list_jobs(
            profile=profile,
            status=status_f,
            q=q_str,
            pinned=pinned_f,
            limit=limit,
            offset=offset,
            include_prompt=include_prompt,
            project_id=project_id,
            allowed_project_ids=allowed_pids,
        )
        jobs = _decrypt_jobs_for_session(request, raw_jobs)
        total = db.count_jobs(
            profile=profile,
            status=status_f,
            q=q_str,
            pinned=pinned_f,
            project_id=project_id,
            allowed_project_ids=allowed_pids,
        )
        return jobs, total

    matched: list[dict[str, Any]] = []
    scan_offset = 0
    batch_size = 200
    while True:
        batch = db.list_jobs(
            profile=profile,
            status=status_f,
            q=None,
            pinned=pinned_f,
            limit=batch_size,
            offset=scan_offset,
            include_prompt=include_prompt,
            project_id=project_id,
            allowed_project_ids=allowed_pids,
        )
        if not batch:
            break
        dec_batch = _decrypt_jobs_for_session(request, batch)
        for j in dec_batch:
            if (
                needle in str(j.get("prompt_text") or "").lower()
                or needle in str(j.get("enhanced_prompt") or "").lower()
                or needle in str(j.get("id") or "").lower()
                or needle in str(j.get("profile_id") or "").lower()
                or needle in str(j.get("seed") or "").lower()
                or needle in str(j.get("error_message") or "").lower()
            ):
                matched.append(j)
        if len(batch) < batch_size:
            break
        scan_offset += batch_size
    return matched[offset : offset + limit], len(matched)


async def mcp_endpoint(request: web.Request) -> web.Response:
    """Model Context Protocol (MCP) Streamable/HTTP JSON-RPC 2.0 endpoint."""
    if request.method == "GET":
        return web.json_response({
            "name": "comfy-colab-kit",
            "version": __version__,
            "protocol": "2024-11-05",
            "tools": [t["name"] for t in MCP_TOOLS],
        })
    body = await _body(request)
    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params", {})
    s = request.app[SESSION]

    if method == "initialize":
        return web.json_response({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "comfy-colab-kit", "version": __version__},
                "instructions": MCP_INSTRUCTIONS,
            },
        })
    elif method == "tools/list":
        return web.json_response({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": MCP_TOOLS},
        })
    elif method == "tools/call":
        tool_name = params.get("name")
        args = params.get("arguments") or {}
        ident = _ident(request)
        public_base = f"{request.scheme}://{request.host}".rstrip("/")
        job_manager: JobManager = request.app[JOBS]
        db: GateDB = request.app[DB_KEY]

        if tool_name == "gate_status":
            vault: ProjectVaultManager = request.app[VAULT]
            allowed_pids = vault.unlocked_project_ids(
                _vault_skey(request), db.list_projects(include_secrets=False), touch=False
            )
            st_view = dict(s.status())
            if not ident.is_owner:
                st_view["cu"] = None
                st_view["woken_by"] = None
            return _mcp_ok(
                req_id,
                json.dumps(
                    {**st_view, "queue": job_manager.active_queue_summary(allowed_project_ids=allowed_pids)},
                    indent=2,
                ),
            )

        elif tool_name == "gate_wake":
            prof = args.get("profile") or request.app[SETTINGS].default_profile
            try:
                res = await s.wake(prof, by=ident.email, ip=get_client_ip(request), accelerator=args.get("accelerator"))
            except (KeyError, ValueError) as e:
                return _mcp_err(req_id, f"Wake error: {e}")
            if res.refused:
                return _mcp_err(req_id, f"Wake refused: {res.refused}")
            if not res.joined:
                _bind_gpu_project_for_session(request, clear_if_open=True)
            return _mcp_ok(req_id, f"Wake initiated for profile '{prof}'. State: {res.state}")

        elif tool_name in ("gate_txt2img", "gate_img2img", "gate_generate"):
            if s.machine.state != State.READY:
                return _mcp_err(req_id, f"Cannot generate: GPU is not ready (state: '{s.machine.state.value}'). Call gate_wake first.")
            vault = request.app[VAULT]
            skey = _vault_skey(request)
            explicit_pid = str(args.get("project_id") or "").strip() or None
            target_pid = _resolve_active_project_id(request, explicit_pid=explicit_pid, allow_locked_fallback=False)
            proj = db.get_project(target_pid, include_secrets=False)
            if not proj:
                return _mcp_err(req_id, f"Unknown project {target_pid!r}")
            if not vault.is_unlocked(skey, proj, touch=True):
                return _mcp_err(req_id, f"Project {target_pid!r} is locked")
            _bind_gpu_project_for_session(request, target_pid)
            dek = vault.get_read_dek(skey, proj, touch=True) if proj.get("mode") == "vault" else None
            allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)

            proxy = request.app[PROXY]
            client = await proxy.client()
            active_profile = s.machine.profile or request.app[SETTINGS].default_profile
            extra_input_ids: list[str] = []

            if tool_name == "gate_txt2img":
                prompt_text = (args.get("prompt") or "").strip()
                if not prompt_text:
                    return _mcp_err(req_id, "Missing required argument 'prompt'")
                from ckit.moss_template import make_txt2img_graph
                prompt_graph = make_txt2img_graph(
                    profile=active_profile,
                    prompt=prompt_text,
                    negative_prompt=args.get("negative_prompt", "worst quality, bad anatomy, watermark, jpeg artifact"),
                    preset=args.get("preset", "Fast alt · fix + darask0 0.35 · 10 steps"),
                    seed=args.get("seed", -1),
                    width=args.get("width", 1024),
                    height=args.get("height", 1024),
                )
            elif tool_name == "gate_img2img":
                prompt_text = (args.get("prompt") or "").strip()
                image_ref = (args.get("image") or "").strip()
                if not prompt_text or not image_ref:
                    return _mcp_err(req_id, "Missing required arguments 'image' and 'prompt'")
                if image_ref.startswith("http://") or image_ref.startswith("https://"):
                    try:
                        asset = await _download_and_store_input_url(
                            client, job_manager, image_ref, project_id=target_pid, dek=dek
                        )
                        image_ref = asset["filename"]
                        extra_input_ids.append(asset["id"])
                    except Exception as e:
                        return _mcp_err(req_id, f"Error storing reference image: {e}")
                from ckit.moss_template import make_img2img_graph
                prompt_graph = make_img2img_graph(
                    profile=active_profile,
                    prompt=prompt_text,
                    image=image_ref,
                    negative_prompt=args.get("negative_prompt", "worst quality, bad anatomy, watermark, jpeg artifact"),
                    preset=args.get("preset", "Fast alt · fix + darask0 0.35 · 10 steps"),
                    denoise=args.get("denoise", 0.75),
                    seed=args.get("seed", -1),
                )
            else:
                prompt_graph = args.get("prompt")
                if not isinstance(prompt_graph, dict) or not prompt_graph:
                    return _mcp_err(req_id, "Argument 'prompt' must be a non-empty ComfyUI graph dictionary")

            timeout_s = int(args.get("timeout_seconds") or 180)
            try:
                job = await job_manager.enqueue_prompt(
                    prompt_graph,
                    profile_id=active_profile,
                    project_id=target_pid,
                    submitted_by=ident.email,
                    input_asset_ids=extra_input_ids or None,
                    allowed_project_ids=allowed_pids,
                    dek=dek,
                )
            except VaultLockedError:
                return _mcp_err(req_id, f"Project {target_pid!r} is locked")
            final_job = await job_manager.wait_for_job(job["id"], timeout_s=timeout_s)
            if not final_job or final_job["status"] not in ("completed", "failed", "canceled", "interrupted"):
                return _mcp_err(req_id, f"Generation timed out after {timeout_s}s. Job ID: {job['id']}")
            if final_job["status"] != "completed":
                return _mcp_err(req_id, f"Generation {final_job['status']}: {final_job.get('error_message') or 'unknown error'}")

            images = [
                {
                    "filename": out["filename"],
                    "url": f"{public_base}{out['url']}",
                    "asset_id": out["id"],
                    "node_id": out.get("node_id", ""),
                }
                for out in final_job.get("outputs") or []
            ]
            res_data = {
                "job_id": final_job["id"],
                "prompt_id": final_job["comfy_prompt_id"] or final_job["client_prompt_id"],
                "status": {"status_str": "success", "completed": True},
                "images": images,
            }
            res_text = json.dumps(res_data, indent=2, ensure_ascii=False)
            if images:
                img_md = "\n".join([f"![{img['filename']}]({img['url']})\nLink: {img['url']}" for img in images])
                res_text += f"\n\n### Generated Outputs\n{img_md}"
            return _mcp_ok(req_id, res_text)

        elif tool_name == "gate_stop":
            client_ip = get_client_ip(request)
            if not s.can_stop(email=ident.email, ip=client_ip, is_owner=ident.is_owner):
                return _mcp_err(req_id, "Permission denied: only the session initiator or owner can stop it")
            await s.stop("mcp agent requested stop")
            return _mcp_ok(req_id, f"Session stopped. State: {s.machine.state.value}")

        elif tool_name == "gate_queue_job":
            prompt_graph = args.get("prompt")
            if not isinstance(prompt_graph, dict) or not prompt_graph:
                return _mcp_err(req_id, "Argument 'prompt' must be a non-empty ComfyUI graph dictionary")
            profile = args.get("profile") or args.get("profile_id") or s.machine.profile or request.app[SETTINGS].default_profile
            if profile not in request.app[PROFILES]:
                return _mcp_err(req_id, f"Unknown profile {profile!r}")
            vault = request.app[VAULT]
            skey = _vault_skey(request)
            explicit_pid = str(args.get("project_id") or "").strip() or None
            target_pid = _resolve_active_project_id(request, explicit_pid=explicit_pid, allow_locked_fallback=False)
            proj = db.get_project(target_pid, include_secrets=False)
            if not proj:
                return _mcp_err(req_id, f"Unknown project {target_pid!r}")
            if not vault.is_unlocked(skey, proj, touch=True):
                return _mcp_err(req_id, f"Project {target_pid!r} is locked")
            _bind_gpu_project_for_session(request, target_pid)
            dek = vault.get_read_dek(skey, proj, touch=True) if proj.get("mode") == "vault" else None
            allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)

            image_ref = (args.get("image") or "").strip()
            input_asset_ids: list[str] = []
            extra_input_filenames: list[str] = []
            if image_ref:
                if image_ref.startswith("http://") or image_ref.startswith("https://"):
                    try:
                        client = await request.app[PROXY].client()
                        asset = await _download_and_store_input_url(
                            client, job_manager, image_ref, project_id=target_pid, dek=dek
                        )
                        input_asset_ids.append(asset["id"])
                        extra_input_filenames.append(asset["filename"])
                    except Exception as e:
                        return _mcp_err(req_id, f"Error downloading reference image: {e}")
                else:
                    extra_input_filenames.append(image_ref)
            try:
                job = await job_manager.enqueue_prompt(
                    prompt_graph,
                    profile_id=str(profile),
                    project_id=target_pid,
                    submitted_by=ident.email,
                    workflow_id=str(args.get("workflow_id") or ""),
                    extra_input_filenames=extra_input_filenames or None,
                    input_asset_ids=input_asset_ids or None,
                    allowed_project_ids=allowed_pids,
                    dek=dek,
                )
            except VaultLockedError:
                return _mcp_err(req_id, f"Project {target_pid!r} is locked")
            return _mcp_ok(req_id, json.dumps({
                "job_id": job["id"],
                "prompt_id": job["client_prompt_id"],
                "status": job["status"],
                "profile_id": job["profile_id"],
                "project_id": job["project_id"],
                "inputs": _enrich_job_urls(job, public_base).get("inputs", []),
            }, indent=2, ensure_ascii=False))

        elif tool_name == "gate_list_jobs":
            profile = (args.get("profile") or "").strip() or None
            project_id = (args.get("project_id") or "").strip() or None
            status_f = (args.get("status") or "").strip() or None
            q_str = (args.get("query") or "").strip() or None
            pinned_f = args.get("pinned") if isinstance(args.get("pinned"), bool) else None
            try:
                limit = max(1, min(200, int(args.get("limit") or 20)))
            except (TypeError, ValueError):
                limit = 20
            all_projects = db.list_projects(include_secrets=False)
            skey = _vault_skey(request)
            if project_id and project_id.lower() != "all":
                proj = db.get_project(project_id, include_secrets=False)
                if not proj:
                    return _mcp_err(req_id, f"Project {project_id!r} not found")
                if not request.app[VAULT].is_unlocked(skey, proj, touch=True):
                    return _mcp_err(req_id, f"Project {project_id!r} is locked")
                allowed_pids = {project_id}
            else:
                allowed_pids = request.app[VAULT].unlocked_project_ids(skey, all_projects, touch=True)
            dec_jobs, total = _query_jobs_for_session(
                request,
                profile=profile,
                status_f=status_f,
                q_str=q_str,
                pinned_f=pinned_f,
                limit=limit,
                offset=0,
                include_prompt=False,
                project_id=project_id,
                allowed_pids=allowed_pids,
                all_projects=all_projects,
            )
            jobs = [_enrich_job_urls(j, public_base) for j in dec_jobs]
            return _mcp_ok(req_id, json.dumps({
                "jobs": jobs,
                "total": total,
                "counts": db.count_jobs_by_status(profile, project_id=project_id, allowed_project_ids=allowed_pids),
                "limit": limit,
            }, indent=2, ensure_ascii=False))

        elif tool_name == "gate_get_job":
            job_id = str(args.get("job_id") or "").strip()
            if not job_id:
                return _mcp_err(req_id, "Missing required argument 'job_id'")
            include_prompt = bool(args.get("include_prompt", False))
            job = db.get_job(job_id, include_prompt=include_prompt)
            if not job:
                return _mcp_err(req_id, f"Job {job_id!r} not found")
            proj = db.get_project(str(job.get("project_id") or DEFAULT_PROJECT_ID), include_secrets=False)
            if proj and not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=True):
                return _mcp_err(req_id, f"Job {job_id!r} belongs to a locked project")
            dec = _decrypt_jobs_for_session(request, [job])[0]
            return _mcp_ok(req_id, json.dumps(_enrich_job_urls(dec, public_base), indent=2, ensure_ascii=False))

        elif tool_name == "gate_manage_job":
            job_id = str(args.get("job_id") or "").strip()
            action = str(args.get("action") or "").strip().lower()
            if not job_id or action not in ("retry", "cancel", "pin", "unpin", "delete"):
                return _mcp_err(req_id, "Required arguments: 'job_id' and 'action' in ('retry', 'cancel', 'pin', 'unpin', 'delete')")
            existing_job = db.get_job(job_id, include_prompt=False)
            if not existing_job:
                return _mcp_err(req_id, f"Job {job_id!r} not found")
            proj = db.get_project(str(existing_job.get("project_id") or DEFAULT_PROJECT_ID), include_secrets=False)
            if proj and not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=True):
                return _mcp_err(req_id, f"Job {job_id!r} belongs to a locked project")
            dek = request.app[VAULT].get_read_dek(_vault_skey(request), proj, touch=True) if proj else None
            if action == "retry":
                if not job_manager.retry_available(existing_job):
                    return _mcp_err(req_id, "Only failed jobs can be retried")
                if proj:
                    _bind_gpu_project_for_session(request, str(proj["id"]))
                try:
                    job, code = await job_manager.retry_job(job_id, dek=dek)
                except RuntimeError as re_err:
                    return _mcp_err(req_id, str(re_err))
                except VaultLockedError:
                    return _mcp_err(req_id, f"Job {job_id!r} belongs to a locked project")
                if not job:
                    return _mcp_err(req_id, f"Job {job_id!r} not found")
                if code == "already_active":
                    return _mcp_err(req_id, f"Job {job_id!r} is already active ({job['status']})")
                dec = _decrypt_jobs_for_session(request, [job])[0]
                return _mcp_ok(req_id, json.dumps(_enrich_job_urls(dec, public_base), indent=2, ensure_ascii=False))
            elif action == "cancel":
                job, code = await job_manager.cancel_job(job_id)
                if not job:
                    return _mcp_err(req_id, f"Job {job_id!r} not found")
                if code == "already_finished":
                    return _mcp_err(req_id, f"Job {job_id!r} already finished ({job['status']})")
                dec = _decrypt_jobs_for_session(request, [job])[0]
                return _mcp_ok(req_id, json.dumps(_enrich_job_urls(dec, public_base), indent=2, ensure_ascii=False))
            elif action in ("pin", "unpin"):
                job = _set_job_pinned_helper(request.app, job_id, pinned=(action == "pin"))
                if not job:
                    return _mcp_err(req_id, f"Job {job_id!r} not found")
                dec = _decrypt_jobs_for_session(request, [job])[0]
                return _mcp_ok(req_id, json.dumps(_enrich_job_urls(dec, public_base), indent=2, ensure_ascii=False))
            else:
                delete_files = bool(args.get("delete_files", False))
                try:
                    ok = await job_manager.delete_job(job_id, delete_files=delete_files)
                except RuntimeError as re_err:
                    return _mcp_err(req_id, str(re_err))
                if not ok:
                    return _mcp_err(req_id, f"Job {job_id!r} not found")
                return _mcp_ok(req_id, json.dumps({"deleted": True, "id": job_id, "delete_files": delete_files}, indent=2))

        elif tool_name == "gate_storage_status":
            backup_res = None
            if bool(args.get("backup_now", False)):
                backup_res = await job_manager.backup_now()
            allowed_pids = request.app[VAULT].unlocked_project_ids(
                _vault_skey(request), request.app[DB_KEY].list_projects(include_secrets=False), touch=False
            )
            payload = await _storage_status_payload(
                request.app, include_profiles=True, allowed_project_ids=allowed_pids
            )
            if backup_res is not None:
                payload["backup"] = backup_res
            return _mcp_ok(req_id, json.dumps(payload, indent=2, ensure_ascii=False))

        return web.json_response({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
        })

    return web.json_response({
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not supported: {method}"},
    })


async def events(request: web.Request) -> web.StreamResponse:
    s = request.app[SESSION]
    ident = _ident(request)
    cid = (request.query.get("cid") or
           request.headers.get("CF-Connecting-IP") or
           request.headers.get("X-Forwarded-For") or
           request.remote or
           str(id(request))).strip()
    try:
        since = int(request.query.get("since", 0))
    except (ValueError, TypeError):
        since = 0
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                       "X-Accel-Buffering": "no"})
    await resp.prepare(request)

    async def send(kind: str, data) -> None:
        await resp.write(f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode())

    q = s.bus.subscribe()
    s.client_opened(cid)
    try:
        init_status = _build_user_status(request)
        is_init_gated = bool(init_status.get("private_task_gate"))
        await send("state", init_status)
        if not is_init_gated:
            if s.progress:
                await send("progress", s.progress)
            db_init_inst = request.app.get(DB_KEY)
            if JOBS in request.app and VAULT in request.app and getattr(db_init_inst, "_initialized", False):
                init_allowed = request.app[VAULT].unlocked_project_ids(
                    _vault_skey(request), db_init_inst.list_projects(include_secrets=False), touch=False
                )
                cur_mv = request.app[JOBS].get_move_task_for_session(
                    _vault_skey(request), allowed_project_ids=init_allowed
                )
                if cur_mv and cur_mv.get("status") == "running":
                    await send("move", cur_mv)
            for line in s.bus.logs_since(since):
                await send("log", line)
        while True:
            try:
                kind, data = await asyncio.wait_for(q.get(), timeout=20)
                currently_gated = _is_request_gated_by_private_task(request) is not None
                if currently_gated and kind != "state":
                    continue
                if kind == "state" and isinstance(data, dict):
                    data = _build_user_status(request, raw_st=data)
                elif kind == "job" and isinstance(data, dict):
                    db_inst = request.app.get(DB_KEY)
                    if JOBS in request.app and VAULT in request.app and getattr(db_inst, "_initialized", False):
                        allowed_pids = request.app[VAULT].unlocked_project_ids(
                            _vault_skey(request), db_inst.list_projects(include_secrets=False), touch=False
                        )
                        filtered_q = request.app[JOBS].active_queue_summary(allowed_project_ids=allowed_pids)
                        ev_pid = str(data.get("project_id") or DEFAULT_PROJECT_ID)
                        if data.get("project_id") and ev_pid not in allowed_pids:
                            data = {"event": "queue_updated", "queue": filtered_q}
                        else:
                            data = {**data, "queue": filtered_q}
                elif kind == "move" and isinstance(data, dict):
                    db_inst = request.app.get(DB_KEY)
                    if not (JOBS in request.app and VAULT in request.app and getattr(db_inst, "_initialized", False)):
                        continue
                    skey = _vault_skey(request)
                    allowed_pids = request.app[VAULT].unlocked_project_ids(
                        skey, db_inst.list_projects(include_secrets=False), touch=False
                    )
                    owner_skey = str(data.get("_owner_session_key") or "")
                    involved = set(data.get("_involved_project_ids") or set())
                    if not ((skey and skey == owner_skey) or (bool(involved) and involved.issubset(allowed_pids))):
                        continue
                    data = {k: v for k, v in data.items() if not k.startswith("_")}
                await send(kind, data)
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        s.bus.unsubscribe(q)
        s.client_closed(cid)
    return resp


async def logs_pull_route(request: web.Request) -> web.Response:
    """POST /_gate/logs/pull: immediately fetch incremental VM runtime logs & telemetry into session.bus."""
    s: Session = request.app[SESSION]
    res = await s.pull_runtime_logs(request.app[PROXY], force_kernel_on_fail=True)
    return web.json_response({
        **res,
        "telemetry": s.runtime_telemetry,
        "last_crash": s.last_backend_crash,
        "total_logs": s.bus.total_logs,
    })


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "state": request.app[SESSION].machine.state.value})


async def robots_txt(request: web.Request) -> web.Response:
    return web.Response(
        text="User-agent: *\nDisallow: /\n",
        content_type="text/plain",
        headers={"Cache-Control": "public, max-age=86400", "X-Robots-Tag": "noindex, nofollow, noarchive, nosnippet"},
    )


async def wake_page(request: web.Request) -> web.Response:
    html = (WEB / "index.html").read_text(encoding="utf-8")
    s = request.app[SESSION]
    settings = request.app[SETTINGS]
    status_data = _build_user_status(request)
    is_gated = bool(status_data.get("private_task_gate"))
    profiles_data = {
        "profiles": [] if is_gated else [p.summary() for p in request.app[PROFILES].values()],
        "default": settings.default_profile,
    }
    proj_data = (
        _projects_payload_for_request(request)
        if (not is_gated and getattr(request.app.get(DB_KEY), "_initialized", False))
        else {"projects": [], "active_project_id": DEFAULT_PROJECT_ID}
    )
    init_json = json.dumps({
        "status": status_data,
        "profiles": profiles_data,
        "projects": proj_data,
        "logs": [] if is_gated else list(s.bus.logs),
        "total_logs": 0 if is_gated else s.bus.total_logs,
    }).replace("</script>", "<\\/script>")
    tag = f'<script id="init-data">window.__INIT__ = {init_json};</script>'
    if "</head>" in html:
        html = html.replace("</head>", f"{tag}\n</head>", 1)
    else:
        html = tag + html
    resp = web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})
    cookie_pid = (request.cookies.get(ACTIVE_PROJECT_COOKIE) or "").strip()
    if cookie_pid and cookie_pid != proj_data.get("active_project_id"):
        _set_active_project_cookie(request, resp, str(proj_data.get("active_project_id") or DEFAULT_PROJECT_ID))
    return resp


# ── Projects & Vault Routes ───────────────────────────────────────────────────
async def list_projects_route(request: web.Request) -> web.Response:
    # Heartbeats and the header only need project lock status, never a full archive scan.
    payload = _projects_payload_for_request(request)
    with_counts = bool(request.query.get("media"))
    if with_counts:
        counts = await asyncio.to_thread(request.app[DB_KEY].project_media_counts)
        for project in payload["projects"]:
            project["media_count"] = counts.get(project["id"], 0) if project["unlocked"] else 0
    resp = web.json_response(payload)
    cookie_pid = (request.cookies.get(ACTIVE_PROJECT_COOKIE) or "").strip()
    if not with_counts and cookie_pid and cookie_pid != payload.get("active_project_id"):
        _set_active_project_cookie(request, resp, str(payload.get("active_project_id") or DEFAULT_PROJECT_ID))
    return resp


async def create_project_route(request: web.Request) -> web.Response:
    body = await _body(request)
    name = str(body.get("name") or "").strip()
    mode = str(body.get("mode") or "open").strip().lower()
    color = str(body.get("color") or "").strip() or (
        "#0284C7" if mode == "vault" else ("#D97706" if mode == "passcode" else "#10B981")
    )
    secret = str(body.get("secret") or body.get("password") or "")
    set_active = bool(body.get("set_active", True))

    if mode not in PROJECT_MODES:
        return err(400, "bad_request", "无效的存储模式")

    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    client_ip = get_client_ip(request)
    pid = f"prj_{secrets.token_hex(6)}"
    pw_hash = ""
    envelope = ""
    raw_dek: bytes | None = None

    if mode == "vault":
        # Serialize vault creation so concurrent same-name requests cannot bypass passphrase
        # collision checks or mount two same-name vaults simultaneously.
        async with vault.create_lock:
            try:
                validate_project_secret(secret, min_len=6)
                if name:
                    existing_same_name = db.list_projects_by_name(name, include_secrets=True)
                    if existing_same_name:
                        if any(str(ep.get("mode") or "open") != "vault" for ep in existing_same_name):
                            raise ValueError("已存在同名项目")
                        blocked, status_code, msg = await asyncio.get_running_loop().run_in_executor(
                            None,
                            lambda: vault.check_vault_group_secret_collision(
                                name,
                                existing_same_name,
                                secret,
                                client_ip=client_ip,
                                session_key=skey,
                            ),
                        )
                        if blocked:
                            return err(
                                status_code,
                                "invalid_project_secret" if status_code == 429 else "bad_request",
                                msg,
                            )
                envelope, raw_dek = await asyncio.get_running_loop().run_in_executor(
                    None, create_vault_envelope, secret, pid
                )
                proj = db.create_project(
                    name,
                    mode=mode,
                    color=color,
                    password_hash=pw_hash,
                    vault_envelope=envelope,
                    project_id=pid,
                )
            except ValueError as ve:
                return err(400, "bad_request", str(ve))

            # Re-read the latest same-name group inside create_lock right before mounting so
            # sibling_active is never decided on a stale pre-await snapshot.
            latest_same_name = db.list_projects_by_name(name, include_secrets=False)
            sibling_active = vault.has_active_sibling_vault(latest_same_name, exclude_pid=pid)
            if sibling_active:
                # Keep the already-active sibling untouched and leave the newly created sibling locked.
                # `raw_dek` is an immutable bytes object returned by create_vault_envelope (never mounted
                # into `_vault_deks`), so dropping the reference without ctypes memory mutation is intentional.
                raw_dek = None
                request.app[JOBS].mark_db_dirty()
                payload = _projects_payload_for_request(request)
                return web.json_response(
                    {"project": {**proj, "unlocked": False}, "active_project_id": payload["active_project_id"]},
                    status=201,
                )

            vault.mount_created_project(skey, proj, dek=raw_dek, set_active=set_active)
            if set_active:
                vault.set_gpu_project(pid)
    else:
        try:
            if mode == "passcode":
                pw_hash = await asyncio.get_running_loop().run_in_executor(None, create_passcode_hash, secret)
            proj = db.create_project(
                name,
                mode=mode,
                color=color,
                password_hash=pw_hash,
                vault_envelope=envelope,
                project_id=pid,
            )
        except ValueError as ve:
            return err(400, "bad_request", str(ve))

        vault.mount_created_project(skey, proj, dek=None, set_active=set_active)
        if set_active and mode == "passcode":
            vault.set_gpu_project(pid)

    request.app[JOBS].mark_db_dirty()
    payload = _projects_payload_for_request(
        request, override_active_pid=(pid if set_active else None)
    )
    _sync_private_gpu_gate(request.app, force_broadcast=bool(set_active and mode in ("passcode", "vault")))
    created_item = next((x for x in payload["projects"] if x["id"] == pid), {**proj, "unlocked": True})
    resp = web.json_response(
        {"project": created_item, "active_project_id": payload["active_project_id"]},
        status=201,
    )
    if set_active:
        _set_active_project_cookie(request, resp, pid)
    return resp


async def update_project_route(request: web.Request) -> web.Response:
    pid = request.match_info["project_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    proj = db.get_project(pid, include_secrets=False)
    if not proj:
        return err(404, "not_found", "项目不存在")
    if not vault.is_unlocked(_vault_skey(request), proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    body = await _body(request)
    try:
        updated = db.rename_project(
            pid,
            name=body["name"] if "name" in body and isinstance(body["name"], str) else None,
            color=body["color"] if "color" in body and isinstance(body["color"], str) else None,
        )
    except ValueError as ve:
        return err(400, "bad_request", str(ve))
    if not updated:
        return err(404, "not_found", "项目不存在")
    request.app[JOBS].mark_db_dirty()
    if vault.get_gpu_project() == pid:
        _sync_private_gpu_gate(request.app, force_broadcast=True)
    return web.json_response({"project": {**updated, "unlocked": True}})


async def unlock_project_route(request: web.Request) -> web.Response:
    pid = request.match_info["project_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    proj = db.get_project(pid, include_secrets=True)
    if not proj:
        return err(404, "not_found", "项目不存在")
    body = await _body(request)
    secret = str(body.get("secret") or body.get("password") or "")
    set_active = bool(body.get("set_active", False))
    skey = _vault_skey(request)
    client_ip = get_client_ip(request)
    real_pid = pid
    if proj.get("mode") == "vault":
        # Share `vault.create_lock` with vault creation so concurrent unlocks or unlock+create
        # on the same-name group are strictly serialized and can never enable two siblings at once.
        async with vault.create_lock:
            candidates = [
                p
                for p in db.list_projects_by_name(str(proj["name"]), include_secrets=True)
                if p.get("mode") == "vault"
            ]
            if not candidates:
                candidates = [proj]
            ok, msg, matched_proj = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: vault.unlock_vault_group(
                    skey,
                    str(proj["name"]),
                    candidates,
                    secret,
                    client_ip=client_ip,
                    set_active=set_active,
                ),
            )
            if ok and matched_proj is not None:
                real_pid = str(matched_proj["id"])
    else:
        ok, msg = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: vault.unlock_project(
                skey, proj, secret, client_ip=client_ip, set_active=set_active
            ),
        )
    if not ok:
        status_code = 429 if "分钟" in msg else 401
        return err(status_code, "invalid_project_secret", msg)
    # Wake dispatcher in case deferred vault jobs were waiting for DEK
    request.app[JOBS]._wake_event.set()
    if set_active and proj.get("mode") in ("passcode", "vault"):
        vault.set_gpu_project(real_pid)
    payload = _projects_payload_for_request(
        request, override_active_pid=(real_pid if set_active else None)
    )
    _sync_private_gpu_gate(request.app, force_broadcast=True)
    item = next((x for x in payload["projects"] if x["id"] == real_pid), None)
    resp = web.json_response({
        "ok": True,
        "project": item,
        "active_project_id": payload["active_project_id"],
    })
    if set_active:
        _set_active_project_cookie(request, resp, real_pid)
    return resp


async def lock_project_route(request: web.Request) -> web.Response:
    pid = request.match_info["project_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    proj = db.get_project(pid, include_secrets=False)
    if not proj:
        return err(404, "not_found", "项目不存在")
    if proj["mode"] == "open":
        return err(400, "not_encryptable", "开放存储项目无需锁定")
    skey = _vault_skey(request)
    prev_cookie_pid = (request.cookies.get(ACTIVE_PROJECT_COOKIE) or "").strip()
    res = vault.lock_project(skey, pid)
    _sync_private_gpu_gate(request.app, force_broadcast=True)
    gate_after = _build_user_status(request).get("private_task_gate")
    active_after = DEFAULT_PROJECT_ID if gate_after else _projects_payload_for_request(request)["active_project_id"]
    resp = web.json_response({
        **res,
        "active_project_id": active_after,
        "private_task_gate": gate_after,
    })
    if prev_cookie_pid == pid or active_after == DEFAULT_PROJECT_ID:
        _set_active_project_cookie(request, resp, active_after)
    return resp


async def set_active_project_route(request: web.Request) -> web.Response:
    body = await _body(request)
    pid = str(body.get("project_id") or "").strip() or DEFAULT_PROJECT_ID
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    proj = db.get_project(pid, include_secrets=False)
    if not proj:
        return err(404, "not_found", "项目不存在")
    skey = _vault_skey(request)
    if not vault.is_unlocked(skey, proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    vault.set_active_project_id(skey, pid)
    if proj.get("mode") in ("passcode", "vault"):
        vault.set_gpu_project(pid)
    _sync_private_gpu_gate(request.app, force_broadcast=True)
    resp = web.json_response({"ok": True, "active_project_id": pid})
    _set_active_project_cookie(request, resp, pid)
    return resp


async def delete_project_route(request: web.Request) -> web.Response:
    pid = request.match_info["project_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    proj = db.get_project(pid, include_secrets=False)
    if not proj:
        return err(404, "not_found", "项目不存在")
    if proj.get("is_system") or pid == DEFAULT_PROJECT_ID:
        return err(400, "system_project", "默认项目不可删除")
    skey = _vault_skey(request)
    if not vault.is_unlocked(skey, proj, touch=False):
        return err(423, "project_locked", "请先解锁该项目后再删除")
    if request.app[JOBS].is_project_busy_moving(pid):
        return err(409, "project_busy", "该项目正在执行批量移动，请等待完成或停止后再删除")
    try:
        deleted_info = db.delete_project(pid, auto_retry=request.app[JOBS].settings.queue_auto_retry)
    except ValueError as ve:
        return err(400, "bad_request", str(ve))
    except RuntimeError as exc:
        if str(exc) == "project_input_in_use":
            return err(409, "project_busy", "其他项目的任务还需要这里的素材，请先处理这些任务。")
        return err(409, "project_busy", "该项目仍有正在排队或生成的任务，请等待完成后再删除")
    if not deleted_info:
        return err(404, "not_found", "项目不存在")
    await request.app[JOBS].purge_deleted_project_assets(
        pid,
        deleted_info.get("deleted_manifests") or [],
    )
    _sync_private_gpu_gate(request.app, force_broadcast=True)
    payload = _projects_payload_for_request(request)
    resp = web.json_response({
        "deleted": True,
        "id": pid,
        "deleted_jobs": deleted_info.get("deleted_jobs", 0),
        "active_project_id": payload["active_project_id"],
    })
    if (request.cookies.get(ACTIVE_PROJECT_COOKIE) or "").strip() == pid:
        _set_active_project_cookie(request, resp, DEFAULT_PROJECT_ID)
    return resp


async def move_jobs_route(request: web.Request) -> web.Response:
    body = await _body(request)
    raw_ids = body.get("job_ids", [])
    asset_ids = body.get("asset_ids", [])
    if not isinstance(raw_ids, list) or not isinstance(asset_ids, list):
        return err(400, "bad_request", "请选择要移动的媒体")
    raw_ids = [*raw_ids, *("upload:" + str(aid) for aid in asset_ids)]
    target_pid = str(body.get("target_project_id") or body.get("project_id") or "").strip()
    background = bool(body.get("background", False))
    if not raw_ids:
        return err(400, "bad_request", "请选择要移动的媒体")
    if not target_pid:
        return err(400, "bad_request", "请选择目标项目")
    try:
        if background:
            task_view = await request.app[JOBS].start_batch_move(
                [str(x) for x in raw_ids],
                target_pid,
                session_key=_vault_skey(request),
            )
            http_st = 202 if task_view.get("status") == "running" else 200
            return web.json_response({"ok": True, "background": True, "task": task_view}, status=http_st)
        res = await request.app[JOBS].move_jobs_to_project(
            [str(x) for x in raw_ids],
            target_pid,
            session_key=_vault_skey(request),
        )
    except KeyError:
        return err(404, "not_found", "任务或目标项目不存在")
    except VaultLockedError as vle:
        return err(423, "project_locked", str(vle))
    except ValueError as ve:
        return err(400, "bad_request", str(ve))
    except RuntimeError as re_err:
        return err(409, "job_active", str(re_err))
    return web.json_response({"ok": True, **res})


async def move_jobs_status_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)
    task_view = request.app[JOBS].get_move_task_for_session(skey, allowed_project_ids=allowed_pids)
    return web.json_response({"task": task_view})


async def move_jobs_cancel_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)
    task_view = request.app[JOBS].cancel_batch_move(skey, allowed_project_ids=allowed_pids)
    if task_view is None:
        return err(404, "not_found", "当前没有正在执行的移动任务")
    return web.json_response({"ok": True, "task": task_view})


async def storage_status_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)
    req_proj = (request.query.get("project_id") or "").strip() or None
    if req_proj:
        proj = db.get_project(req_proj, include_secrets=False)
        if not proj:
            return err(404, "not_found", "项目不存在")
        if not vault.is_unlocked(skey, proj, touch=False):
            return err(423, "project_locked", "该项目已锁定")
    return web.json_response(
        await _storage_status_payload(request.app, project_id=req_proj, allowed_project_ids=allowed_pids)
    )


async def storage_backup_route(request: web.Request) -> web.Response:
    jm: JobManager = request.app[JOBS]
    res = await jm.backup_now()
    return web.json_response(res, status=200 if res.get("ok") else 502)


def _cover_ratios(root: Path, items: list[dict[str, Any]], dek: bytes | None) -> None:
    """Reserve the first cover's exact space before browser loads. Never open an original here."""
    from io import BytesIO
    from PIL import Image

    root = root.resolve()
    for item in items:
        if not item["outputs"]:
            continue
        asset = item["outputs"][0]
        rel = asset.get("thumb_relpath")
        if not rel:
            continue
        try:
            path = (root / rel).resolve()
            if not path.is_relative_to(root):
                continue
            if rel.endswith(".enc"):
                if not dek:
                    continue
                source = BytesIO(decrypt_bytes(dek, path.read_bytes()))
            else:
                source = path
            with Image.open(source) as image:
                asset["cover_ratio"] = image.width / image.height
        except Exception:
            # A missing or corrupt cover affects this card only. Its normal thumb request can repair it.
            continue


async def archive_media_route(request: web.Request) -> web.Response:
    """Gallery-specific pagination; the task, CLI and studio history APIs remain job-only."""
    db, vault, jm = request.app[DB_KEY], request.app[VAULT], request.app[JOBS]
    query = request.query
    pid = query.get("project_id") or DEFAULT_PROJECT_ID
    proj = db.get_project(pid, include_secrets=False)
    if not proj:
        return err(404, "not_found", "项目不存在")
    skey = _vault_skey(request)
    if not vault.is_unlocked(skey, proj, touch=_touch_project_on_read(request)):
        return err(423, "project_locked", "该项目已锁定")
    dek = vault.get_read_dek(skey, proj, touch=False) if proj["mode"] == "vault" else None
    tab, media_type = query.get("tab", "all"), query.get("type", "all")
    if tab not in ("all", "pinned", "queue") or media_type not in ("all", "image", "video", "reference"):
        return err(400, "bad_request", "未知筛选条件")
    try:
        limit = min(200, max(1, int(query.get("limit", "48"))))
        before = (float(query["before"]), query["before_id"]) if "before" in query else None
    except (ValueError, KeyError):
        return err(400, "bad_request", "翻页参数无效")
    profiles = request.app[PROFILES]
    page = await asyncio.to_thread(
        db.media_page, pid, model_titles={key: prof.title for key, prof in profiles.items()}, tab=tab, media_type="all" if tab == "queue" else media_type,
        profile=query.get("profile", ""), query=query.get("q", ""), before=before, limit=limit,
        decode=lambda item: jm.decrypt_job_for_view(item, dek) if dek else item,
    )
    await asyncio.to_thread(_cover_ratios, jm.thumbs_dir, page["items"], dek)
    if not vault.is_unlocked(skey, proj, touch=False):
        return err(423, "project_locked", "该项目已锁定")
    if "profiles" in page:
        page["profiles"] = [
            dict(profile_id=key, title=profiles[key].title if key in profiles else key, count=count)
            for key, count in page["profiles"].items()
        ]
    return web.json_response(page, headers={"Cache-Control": "private, no-store"})


async def manage_upload_route(request: web.Request) -> web.Response:
    db, jm = request.app[DB_KEY], request.app[JOBS]
    aid = request.match_info["asset_id"]
    asset = db.get_asset(aid)
    if not asset or not is_upload_image(asset):
        return err(404, "not_found", "找不到这张图片")
    pid = asset["project_id"]
    if pid != request.query.get("project_id"):
        return err(409, "project_changed", "图片已移动，请刷新后再试")
    proj = db.get_project(pid, include_secrets=False)
    if not proj or not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    if request.method == "DELETE":
        try:
            deleted = await jm.delete_upload(asset)
        except RuntimeError as exc:
            return err(409, "delete_failed", str(exc))
        if not deleted:
            return err(404, "not_found", "找不到这张图片")
        return web.json_response({"id": aid, "deleted": True})
    body = await _body(request)
    pinned = bool(body.get("pinned", not asset["pinned"]))
    if not db.pin_upload(aid, pid, pinned):
        return err(404, "not_found", "找不到这张图片")
    jm.mark_db_dirty()
    jm.session.bus.publish("job", {"event": "pinned", "id": aid, "project_id": pid, "upload": True})
    return web.json_response({"id": aid, "pinned": pinned})


async def archive_profiles_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)
    req_proj = (request.query.get("project_id") or "").strip() or None
    if req_proj:
        proj = db.get_project(req_proj, include_secrets=False)
        if not proj:
            return err(404, "not_found", "项目不存在")
        if not vault.is_unlocked(skey, proj, touch=False):
            return err(423, "project_locked", "该项目已锁定")
    profiles = request.app[PROFILES]
    stats = db.profile_archive_stats(project_id=req_proj, allowed_project_ids=allowed_pids)
    for row in stats:
        prof = profiles.get(row["profile_id"])
        row["title"] = prof.title if prof else row["profile_id"]
    return web.json_response({
        "profiles": stats,
        "totals": db.count_jobs_by_status(project_id=req_proj, allowed_project_ids=allowed_pids),
    })


async def list_jobs_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    q_params = request.query
    touch = _touch_project_on_read(request)
    profile = q_params.get("profile") or None
    project_id = (q_params.get("project_id") or "").strip() or None
    status_f = q_params.get("status") or None
    q_str = q_params.get("q") or None

    all_projects = db.list_projects(include_secrets=False)
    if project_id and project_id.lower() != "all":
        proj = db.get_project(project_id, include_secrets=False)
        if not proj:
            return err(404, "not_found", f"project {project_id!r} not found")
        if not vault.is_unlocked(skey, proj, touch=touch):
            return web.json_response(
                {"error": "project_locked", "project_id": project_id, "message": "该项目已锁定"},
                status=423,
            )
        allowed_pids: set[str] | None = {project_id}
    else:
        allowed_pids = vault.unlocked_project_ids(skey, all_projects, touch=touch)

    pinned_raw = (q_params.get("pinned") or "").strip().lower()
    pinned_f: bool | None = None
    if pinned_raw in ("1", "true", "yes"):
        pinned_f = True
    elif pinned_raw in ("0", "false", "no"):
        pinned_f = False
    try:
        limit = max(1, min(200, int(q_params.get("limit", "50"))))
    except ValueError:
        limit = 50
    try:
        offset = max(0, int(q_params.get("offset", "0")))
    except ValueError:
        offset = 0
    include_prompt = (q_params.get("include_prompt") or "").strip().lower() in ("1", "true")

    jobs, total = _query_jobs_for_session(
        request,
        profile=profile,
        status_f=status_f,
        q_str=q_str,
        pinned_f=pinned_f,
        limit=limit,
        offset=offset,
        include_prompt=include_prompt,
        project_id=project_id,
        allowed_pids=allowed_pids,
        all_projects=all_projects,
    )
    return web.json_response({
        "jobs": jobs,
        "total": total,
        "counts": db.count_jobs_by_status(
            profile, project_id=project_id, allowed_project_ids=allowed_pids
        ),
        "limit": limit,
        "offset": offset,
    })


async def get_job_route(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    db: GateDB = request.app[DB_KEY]
    job = db.get_job(job_id, include_prompt=True)
    if not job:
        return err(404, "not_found", f"job {job_id!r} not found")
    job_pid = str(job.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(job_pid, include_secrets=False)
    if job_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    touch = _touch_project_on_read(request)
    if proj and not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=touch):
        return err(423, "project_locked", "该项目已锁定")
    return web.json_response(_decrypt_jobs_for_session(request, [job])[0])


async def create_job_route(request: web.Request) -> web.Response:
    body = await _body(request)
    s = request.app[SESSION]
    settings = request.app[SETTINGS]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)

    profile = body.get("profile") or body.get("profile_id") or s.machine.profile or settings.default_profile
    if profile not in request.app[PROFILES]:
        return err(404, "unknown_profile", f"unknown profile {profile!r}")
    prompt_dict = body.get("prompt")
    if not isinstance(prompt_dict, dict) or not prompt_dict:
        return err(400, "bad_request", "prompt must be a non-empty JSON object")

    explicit_pid = str(body.get("project_id") or "").strip() or None
    target_pid = _resolve_active_project_id(request, explicit_pid=explicit_pid, allow_locked_fallback=False)
    proj = db.get_project(target_pid, include_secrets=False)
    if not proj:
        return err(404, "unknown_project", "项目不存在")
    if not vault.is_unlocked(skey, proj, touch=True):
        return web.json_response(
            {"error": "project_locked", "project_id": target_pid, "message": "该项目已锁定"},
            status=423,
        )
    _bind_gpu_project_for_session(request, target_pid)
    dek = vault.get_read_dek(skey, proj, touch=True) if proj.get("mode") == "vault" else None
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)

    ident = _ident(request)
    extra_data = body.get("extra_data") if isinstance(body.get("extra_data"), dict) else None
    extra_inputs = body.get("inputs") if isinstance(body.get("inputs"), list) else None
    input_asset_ids = body.get("input_asset_ids") if isinstance(body.get("input_asset_ids"), list) else None
    try:
        job = await request.app[JOBS].enqueue_prompt(
            prompt_dict,
            profile_id=str(profile),
            project_id=target_pid,
            submitted_by=ident.email,
            workflow_id=str(body.get("workflow_id") or ""),
            extra_data=extra_data,
            extra_input_filenames=[str(x) for x in extra_inputs] if extra_inputs else None,
            input_asset_ids=[str(x) for x in input_asset_ids] if input_asset_ids else None,
            disable_enhancer=bool(body.get("disable_enhancer")),
            allowed_project_ids=allowed_pids,
            dek=dek,
        )
    except VaultLockedError:
        return web.json_response(
            {"error": "project_locked", "project_id": target_pid, "message": "该项目已锁定"},
            status=423,
        )
    return web.json_response(job, status=202)


async def offline_upload_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    explicit_pid = (request.query.get("project_id") or "").strip() or None
    target_pid = _resolve_active_project_id(request, explicit_pid=explicit_pid, allow_locked_fallback=False)
    proj = db.get_project(target_pid, include_secrets=False)
    if not proj:
        return err(404, "unknown_project", "项目不存在")
    if not vault.is_unlocked(skey, proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    _bind_gpu_project_for_session(request, target_pid)
    dek = vault.get_read_dek(skey, proj, touch=True) if proj.get("mode") == "vault" else None
    return await request.app[JOBS].handle_offline_upload(request, project_id=target_pid, dek=dek)


async def sync_jobs_route(request: web.Request) -> web.Response:
    ingested = await request.app[JOBS].sync_backend_history()
    return web.json_response({"ok": True, "ingested": ingested})


async def retry_job_route(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    existing = db.get_job(job_id, include_prompt=False)
    if not existing:
        return err(404, "not_found", f"job {job_id!r} not found")
    job_pid = str(existing.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(job_pid, include_secrets=False)
    if job_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    if proj and not vault.is_unlocked(skey, proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    if existing["status"] in ("queued", "running", "archiving"):
        return err(409, "already_active", "任务正在执行")
    if not request.app[JOBS].retry_available(existing):
        return err(409, "not_failed", "只有生成失败的任务可以重试")
    _bind_gpu_project_for_session(request, job_pid)
    dek = vault.get_read_dek(skey, proj, touch=True) if (proj and proj.get("mode") == "vault") else None
    body = await _body(request)
    disable_enh = bool(body.get("disable_enhancer")) if isinstance(body, dict) else False
    try:
        job, code = await request.app[JOBS].retry_job(job_id, disable_enhancer=disable_enh, dek=dek)
    except VaultLockedError:
        return err(423, "project_locked", "该项目已锁定")
    except RuntimeError as re_err:
        return err(409, "job_active", str(re_err))
    if not job:
        return err(404, "not_found", f"job {job_id!r} not found")
    if code == "already_active":
        return err(409, "already_active", f"job {job_id!r} is already active ({job['status']})")
    return web.json_response(_decrypt_jobs_for_session(request, [job])[0], status=202)


async def cancel_job_route(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    db: GateDB = request.app[DB_KEY]
    existing = db.get_job(job_id, include_prompt=False)
    if not existing:
        return err(404, "not_found", f"job {job_id!r} not found")
    job_pid = str(existing.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(job_pid, include_secrets=False)
    if job_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    if proj and not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    job, code = await request.app[JOBS].cancel_job(job_id)
    if not job:
        return err(404, "not_found", f"job {job_id!r} not found")
    if code == "already_finished":
        return err(409, "already_finished", f"job {job_id!r} already finished ({job['status']})")
    return web.json_response(_decrypt_jobs_for_session(request, [job])[0])


async def pin_job_route(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    db: GateDB = request.app[DB_KEY]
    existing = db.get_job(job_id, include_prompt=False)
    if not existing:
        return err(404, "not_found", f"job {job_id!r} not found")
    job_pid = str(existing.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(job_pid, include_secrets=False)
    if job_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    if proj and not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    if request.query.get("project_id", job_pid) != job_pid:
        return err(409, "project_changed", "作品已移动，请刷新后再试")
    body = await _body(request)
    pinned = bool(body["pinned"]) if "pinned" in body else None
    updated = _set_job_pinned_helper(request.app, job_id, pinned=pinned)
    if not updated:
        return err(404, "not_found", f"job {job_id!r} not found")
    return web.json_response(_decrypt_jobs_for_session(request, [updated])[0])


async def delete_job_route(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    db: GateDB = request.app[DB_KEY]
    existing = db.get_job(job_id, include_prompt=False)
    if not existing:
        return err(404, "not_found", f"job {job_id!r} not found")
    job_pid = str(existing.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(job_pid, include_secrets=False)
    if job_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    if proj and not request.app[VAULT].is_unlocked(_vault_skey(request), proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    if request.query.get("project_id", job_pid) != job_pid:
        return err(409, "project_changed", "作品已移动，请刷新后再试")
    delete_files = (
        request.query.get("delete_files", "").strip().lower() in ("1", "true")
        or request.query.get("delete_unshared_outputs", "").strip().lower() in ("1", "true")
    )
    try:
        ok = await request.app[JOBS].delete_job(job_id, delete_files=delete_files)
    except RuntimeError as re_err:
        return err(409, "job_active", str(re_err))
    if not ok:
        return err(404, "not_found", f"job {job_id!r} not found")
    return web.json_response({"deleted": True, "id": job_id})


async def archive_asset_route(request: web.Request) -> web.StreamResponse:
    asset_id = request.match_info["asset_id"]
    db: GateDB = request.app[DB_KEY]
    store: ArchiveStore = request.app[STORE]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)

    asset = db.get_asset(asset_id)
    if not asset:
        return err(404, "not_found", f"asset {asset_id!r} not found")

    asset_pid = str(asset.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(asset_pid, include_secrets=False)
    if asset_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    is_protected = bool(proj and proj.get("mode") in ("passcode", "vault"))
    touch = _touch_project_on_read(request)
    if proj and not vault.is_unlocked(skey, proj, touch=touch):
        return err(423, "project_locked", "该项目已锁定")

    is_enc = bool(asset.get("encrypted"))
    dek = vault.get_read_dek(skey, proj, touch=touch) if is_enc else None
    if is_enc and not dek:
        return err(423, "project_locked", "该项目已锁定")

    # An upload can move behind a vault lock without changing its asset ID.
    cache_ctl = "private, no-store" if (is_protected or is_enc or asset["kind"] == "input") else "private, no-cache"
    download = (request.query.get("download") or "").strip().lower() in ("1", "true")
    safe_name = re.sub(r'["\\\r\n]', "_", asset["filename"] or "file")
    range_hdr = request.headers.get("Range")

    if asset["kind"] == "input":
        try:
            data = await request.app[JOBS].read_asset_bytes(asset, dek=dek)
        except VaultCorruptError:
            return err(500, "vault_corrupt", "加密文件校验失败")
        if data is None:
            return err(404, "not_found", f"input asset bytes for {asset_id!r} missing")
        total = len(data)
        parsed = parse_range_header(range_hdr, total)
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": asset["mime"] or "application/octet-stream",
            "Cache-Control": cache_ctl,
        }
        if download:
            headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        if parsed == "invalid":
            return web.Response(status=416, headers={**headers, "Content-Range": f"bytes */{total}"})
        if parsed is None:
            return web.Response(status=200, body=data, headers=headers)
        start, end = parsed
        return web.Response(
            status=206,
            body=data[start : end + 1],
            headers={**headers, "Content-Range": f"bytes {start}-{end}/{total}"},
        )

    try:
        if is_enc and dek:
            status_code, out_headers, byte_iter = await open_decrypted_output_stream(
                dek,
                store,
                asset["storage_key"],
                asset.get("remote_id", ""),
                plain_total_size=int(asset["size_bytes"]),
                mime=asset["mime"] or "application/octet-stream",
                range_header=range_hdr,
            )
        else:
            status_code, out_headers, byte_iter = await store.open_output_stream(
                asset["storage_key"], asset.get("remote_id", ""), range_header=range_hdr
            )
    except FileNotFoundError:
        return err(404, "not_found", f"output blob for {asset_id!r} not found")
    except VaultCorruptError:
        return err(500, "vault_corrupt", "加密文件校验失败")

    headers = {k: v for k, v in out_headers.items() if k.lower() not in ("transfer-encoding", "connection")}
    headers.setdefault("Accept-Ranges", "bytes")
    headers["Content-Type"] = asset["mime"] or headers.get("Content-Type") or "application/octet-stream"
    headers["Cache-Control"] = cache_ctl
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'

    try:
        first_chunk: bytes | None = None
        try:
            first_chunk = await byte_iter.__anext__()
        except StopAsyncIteration:
            first_chunk = None
        except FileNotFoundError:
            return err(404, "not_found", f"output blob for {asset_id!r} not found")
        except VaultCorruptError:
            return err(500, "vault_corrupt", "加密文件校验失败")

        resp = web.StreamResponse(status=status_code, headers=headers)
        await resp.prepare(request)
        if first_chunk:
            await resp.write(first_chunk)
        async for chunk in byte_iter:
            await resp.write(chunk)
        await resp.write_eof()
        return resp
    finally:
        if hasattr(byte_iter, "aclose"):
            await byte_iter.aclose()


async def archive_thumb_route(request: web.Request) -> web.StreamResponse:
    asset_id = request.match_info["asset_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)

    asset = db.get_asset(asset_id)
    if not asset:
        return err(404, "not_found", f"thumbnail for {asset_id!r} not found")

    asset_pid = str(asset.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(asset_pid, include_secrets=False)
    if asset_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    is_protected = bool(proj and proj.get("mode") in ("passcode", "vault"))
    touch = _touch_project_on_read(request)
    if proj and not vault.is_unlocked(skey, proj, touch=touch):
        return err(423, "project_locked", "该项目已锁定")

    is_enc = bool(asset.get("encrypted"))
    dek = vault.get_read_dek(skey, proj, touch=touch) if is_enc else None
    if is_enc and not dek:
        return err(423, "project_locked", "该项目已锁定")

    cache_ctl = "private, no-store" if (is_protected or is_enc or asset["kind"] == "input") else "private, no-cache"
    thumbs_root = request.app[JOBS].thumbs_dir.resolve()
    thumb_rel = asset.get("thumb_relpath") or ""

    async def _serve_thumb_path(tp: Path) -> web.StreamResponse:
        if tp.name.endswith(".enc"):
            if not dek:
                return err(423, "project_locked", "该项目已锁定")
            raw_enc = await asyncio.to_thread(tp.read_bytes)
            try:
                plain_thumb = await asyncio.to_thread(decrypt_bytes, dek, raw_enc)
            except VaultCorruptError:
                return err(500, "vault_corrupt", "加密缩略图校验失败")
            orig_thumb_name = tp.name[:-4]
            return web.Response(
                body=plain_thumb,
                content_type=guess_mime(orig_thumb_name, "image/webp"),
                headers={"Cache-Control": cache_ctl},
            )
        raw_thumb = await asyncio.to_thread(tp.read_bytes)
        return web.Response(
            body=raw_thumb,
            content_type=guess_mime(tp.name, "image/webp"),
            headers={"Cache-Control": cache_ctl},
        )

    if thumb_rel:
        thumb_path = (thumbs_root / thumb_rel).resolve()
        if thumb_path.is_relative_to(thumbs_root) and thumb_path.is_file():
            cached = await _serve_thumb_path(thumb_path)
            if not is_video(asset["mime"], asset["filename"]):
                return cached
            # Repair corrupt derived posters from the original under the same project authorization.
            if cached.status == 200 and await asyncio.to_thread(valid_video_cover, cached.body):
                return cached
    if asset["mime"].lower().startswith("image/") or is_video(asset["mime"], asset["filename"]):
        try:
            generated = await request.app[JOBS].ensure_asset_thumbnail(asset, dek=dek)
        except VaultCorruptError:
            return err(500, "vault_corrupt", "加密缩略图校验失败")
        if proj and not vault.is_unlocked(skey, proj, touch=False):
            return err(423, "project_locked", "该项目已锁定")
        if generated is not None and generated.is_relative_to(thumbs_root) and generated.is_file():
            return await _serve_thumb_path(generated)
    return err(404, "not_found", f"thumbnail for {asset_id!r} not found")


async def archive_library_route(request: web.Request) -> web.Response:
    try:
        limit = max(1, min(200, int(request.query.get("limit", "80"))))
    except ValueError:
        limit = 80
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=True)
    req_proj = (request.query.get("project_id") or "").strip() or None
    if req_proj:
        proj = db.get_project(req_proj, include_secrets=False)
        if not proj:
            return err(404, "not_found", "项目不存在")
        if req_proj not in allowed_pids:
            return err(423, "project_locked", "该项目已锁定")
    assets = db.list_library_assets(limit=limit, project_id=req_proj, allowed_project_ids=allowed_pids)
    return web.json_response({"assets": assets})


async def archive_stage_input_route(request: web.Request) -> web.Response:
    asset_id = request.match_info["asset_id"]
    db: GateDB = request.app[DB_KEY]
    vault: ProjectVaultManager = request.app[VAULT]
    skey = _vault_skey(request)
    asset = db.get_asset(asset_id)
    if not asset:
        return err(404, "not_found", f"asset {asset_id!r} not found")
    asset_pid = str(asset.get("project_id") or DEFAULT_PROJECT_ID)
    proj = db.get_project(asset_pid, include_secrets=False)
    if asset_pid != DEFAULT_PROJECT_ID and not proj:
        return err(404, "not_found", "项目不存在")
    if proj and not vault.is_unlocked(skey, proj, touch=True):
        return err(423, "project_locked", "该项目已锁定")
    dek = vault.get_read_dek(skey, proj, touch=True) if bool(asset.get("encrypted")) else None
    active_pid = _resolve_active_project_id(request, allow_locked_fallback=False)
    target_proj = db.get_project(active_pid, include_secrets=False)
    if not target_proj:
        return err(404, "not_found", "当前项目不存在")
    if not vault.is_unlocked(skey, target_proj, touch=True):
        return err(423, "project_locked", "当前项目已锁定，请解锁或切换项目")
    try:
        res = await request.app[JOBS].stage_archive_asset_as_input(
            asset_id, target_project_id=active_pid, dek=dek, wait_ready=request.query.get("wait_ready") == "1"
        )
    except KeyError:
        return err(404, "not_found", f"asset {asset_id!r} not found")
    except FileNotFoundError:
        return err(404, "not_found", "找不到这份素材，尚未读取，请重新选择。")
    except Exception as exc:  # Storage and instance errors can contain private file paths.
        log.warning("archive input staging failed for %s (%s)", asset_id, type(exc).__name__)
        return err(502, "stage_failed", "素材未能传到当前显卡，尚未读取，请重试。")
    return web.json_response(res)


# ── Local Administrator Password Auth Routes (`AUTH_MODE=local`) ──────────────
_DUMMY_HASH = hash_password("comfy_colab_kit_dummy_timing_guard")


async def login_page_route(request: web.Request) -> web.StreamResponse:
    settings: Settings = request.app[SETTINGS]
    if settings.auth_mode != "local":
        raise web.HTTPFound(location="/")
    db: GateDB = request.app[DB_KEY]
    next_path = sanitize_next_path(request.query.get("next"))
    raw_tok = request.cookies.get(SESSION_COOKIE_NAME, "")
    if raw_tok and db.verify_local_session(raw_tok):
        raise web.HTTPFound(location=next_path)
    page_html = render_local_auth_html(installed=db.is_local_admin_installed(), next_path=next_path)
    return web.Response(text=page_html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def local_auth_status_route(request: web.Request) -> web.Response:
    settings: Settings = request.app[SETTINGS]
    db: GateDB = request.app[DB_KEY]
    return web.json_response({
        "auth_mode": settings.auth_mode,
        "installed": db.is_local_admin_installed() if settings.auth_mode == "local" else True,
    })


async def local_auth_setup_route(request: web.Request) -> web.Response:
    settings: Settings = request.app[SETTINGS]
    if settings.auth_mode != "local":
        return err(400, "unsupported_auth_mode", "当前网关未启用本地账号密码模式")
    db: GateDB = request.app[DB_KEY]
    if db.is_local_admin_installed():
        return err(403, "already_installed", "管理员账户已完成初始化，禁止重复设置")
    body = await _body(request)
    try:
        username = validate_username(body.get("username"))
        password = validate_new_password(body.get("password"))
    except ValueError as exc:
        return err(400, "bad_request", str(exc))
    pw_hash = await asyncio.get_running_loop().run_in_executor(None, hash_password, password)
    admin = db.setup_local_admin(username, pw_hash)
    if not admin:
        return err(403, "already_installed", "管理员账户已完成初始化，禁止重复设置")
    raw_tok = db.create_local_session(
        admin["username"],
        int(admin["session_version"]),
        ip=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", ""),
    )
    request.app[JOBS].mark_db_dirty()
    resp = web.json_response({"ok": True, "username": admin["username"]})
    set_session_cookie(request, resp, raw_tok)
    return resp


async def local_auth_login_route(request: web.Request) -> web.Response:
    settings: Settings = request.app[SETTINGS]
    if settings.auth_mode != "local":
        return err(400, "unsupported_auth_mode", "当前网关未启用本地账号密码模式")
    db: GateDB = request.app[DB_KEY]
    admin = db.get_local_admin()
    if not admin:
        return err(409, "setup_required", "尚未初始化管理员账户，请刷新页面完成首次设置")
    limiter: LoginAttemptLimiter = request.app[LOGIN_LIMITER]
    ip_key = get_client_ip(request) or "local"
    locked_s = limiter.check_locked(ip_key)
    if locked_s > 0:
        mins = max(1, int(math.ceil(locked_s / 60)))
        return err(429, "too_many_attempts", f"密码连续错误次数过多，请 {mins} 分钟后再试")
    body = await _body(request)
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    target_hash = admin["password_hash"] if username == admin["username"] else _DUMMY_HASH
    pw_ok = await asyncio.get_running_loop().run_in_executor(None, verify_password, password, target_hash)
    if username != admin["username"] or not pw_ok:
        rem, new_lock_s = limiter.record_failure(ip_key)
        if new_lock_s > 0:
            mins = max(1, int(math.ceil(new_lock_s / 60)))
            return err(429, "too_many_attempts", f"密码连续错误已达上限，请 {mins} 分钟后再试")
        return err(401, "invalid_credentials", f"用户名或密码错误（还可尝试 {rem} 次）")
    limiter.reset(ip_key)
    raw_tok = db.create_local_session(
        admin["username"],
        int(admin["session_version"]),
        ip=ip_key,
        user_agent=request.headers.get("User-Agent", ""),
    )
    resp = web.json_response({"ok": True, "username": admin["username"]})
    set_session_cookie(request, resp, raw_tok)
    return resp


async def local_auth_logout_route(request: web.Request) -> web.Response:
    raw_tok = request.cookies.get(SESSION_COOKIE_NAME, "")
    if raw_tok:
        request.app[DB_KEY].revoke_local_session(raw_tok)
        skey = hashlib.sha256(f"local:{raw_tok}".encode("utf-8")).hexdigest()
        request.app[VAULT].revoke_session(skey)
        _sync_private_gpu_gate(request.app, force_broadcast=True)
    resp = web.json_response({"ok": True})
    clear_session_cookie(resp)
    resp.del_cookie(ACTIVE_PROJECT_COOKIE, path="/")
    return resp


async def local_auth_change_password_route(request: web.Request) -> web.Response:
    settings: Settings = request.app[SETTINGS]
    if settings.auth_mode != "local":
        return err(400, "unsupported_auth_mode", "当前网关未启用本地账号密码模式")
    ident = _ident(request)
    if not ident.is_owner or ident.kind != "user":
        return err(403, "forbidden", "仅当前登录的管理员可修改登录密码")
    db: GateDB = request.app[DB_KEY]
    admin = db.get_local_admin()
    if not admin:
        return err(409, "setup_required", "管理员账户尚未初始化")
    body = await _body(request)
    old_pw = str(body.get("old_password") or "")
    if not old_pw:
        return err(400, "bad_request", "请输入原密码")
    old_ok = await asyncio.get_running_loop().run_in_executor(None, verify_password, old_pw, admin["password_hash"])
    if not old_ok:
        return err(401, "invalid_old_password", "原密码不正确")
    try:
        new_pw = validate_new_password(body.get("new_password"))
    except ValueError as exc:
        return err(400, "bad_request", str(exc))
    if new_pw == old_pw:
        return err(400, "bad_request", "新密码不能与原密码相同")
    new_hash = await asyncio.get_running_loop().run_in_executor(None, hash_password, new_pw)
    keep_tok = request.cookies.get(SESSION_COOKIE_NAME, "")
    db.change_local_admin_password(new_hash, keep_raw_token=keep_tok)
    request.app[VAULT].revoke_all_sessions_except(_vault_skey(request))
    _sync_private_gpu_gate(request.app, force_broadcast=True)
    request.app[JOBS].mark_db_dirty()
    return web.json_response({"ok": True})


def _require_owner(request: web.Request) -> web.Response | None:
    ident = _ident(request)
    if request.app[SETTINGS].owner_only_control and not ident.is_owner:
        return err(403, "owner_only", "Only owners can manage notification channels.")
    return None


async def notifications_settings_route(request: web.Request) -> web.Response:
    db: GateDB = request.app[DB_KEY]
    ident = _ident(request)
    prefs = db.get_notification_prefs(DEFAULT_PREFS)
    can_manage = (not request.app[SETTINGS].owner_only_control) or ident.is_owner
    channels = db.list_notification_channels() if can_manage else []
    return web.json_response({
        "providers": list_provider_definitions(),
        "prefs": prefs,
        "channels": channels,
        "can_manage": can_manage,
    })


async def notifications_prefs_route(request: web.Request) -> web.Response:
    denied = _require_owner(request)
    if denied:
        return denied
    body = await _body(request)
    db: GateDB = request.app[DB_KEY]
    prefs = db.set_notification_prefs(body, DEFAULT_PREFS)
    request.app[JOBS].mark_db_dirty()
    return web.json_response({"prefs": prefs})


async def notifications_create_channel_route(request: web.Request) -> web.Response:
    denied = _require_owner(request)
    if denied:
        return denied
    body = await _body(request)
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 100:
        return err(400, "bad_request", "请输入渠道名称（不超过 100 个字符）")
    ptype = str(body.get("type") or "").strip()
    enabled = bool(body.get("enabled", True))
    try:
        cfg = parse_channel_config(ptype, body.get("config"))
    except NotificationConfigError as e:
        return err(400, "invalid_config", str(e))
    ch = request.app[DB_KEY].create_notification_channel(ptype, name, cfg, enabled=enabled)
    request.app[JOBS].mark_db_dirty()
    return web.json_response(ch, status=201)


async def notifications_update_channel_route(request: web.Request) -> web.Response:
    denied = _require_owner(request)
    if denied:
        return denied
    raw_id = request.match_info.get("channel_id", "")
    if not raw_id.isdigit():
        return err(400, "bad_request", "invalid channel id")
    cid = int(raw_id)
    db: GateDB = request.app[DB_KEY]
    existing = db.get_notification_channel(cid)
    if not existing:
        return err(404, "not_found", "通知渠道不存在")
    body = await _body(request)
    ptype = str(body.get("type") if body.get("type") is not None else existing["type"]).strip()
    name: str | None = None
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name or len(name) > 100:
            return err(400, "bad_request", "请输入渠道名称（不超过 100 个字符）")
    enabled: bool | None = bool(body["enabled"]) if "enabled" in body else None
    cfg: dict | None = None
    if "config" in body or ptype != existing["type"]:
        try:
            cfg = parse_channel_config(ptype, body.get("config") if "config" in body else existing["config"])
        except NotificationConfigError as e:
            return err(400, "invalid_config", str(e))
    updated = db.update_notification_channel(cid, provider_type=ptype, name=name, config=cfg, enabled=enabled)
    if not updated:
        return err(404, "not_found", "通知渠道不存在")
    request.app[JOBS].mark_db_dirty()
    return web.json_response(updated)


async def notifications_delete_channel_route(request: web.Request) -> web.Response:
    denied = _require_owner(request)
    if denied:
        return denied
    raw_id = request.match_info.get("channel_id", "")
    if not raw_id.isdigit():
        return err(400, "bad_request", "invalid channel id")
    ok = request.app[DB_KEY].delete_notification_channel(int(raw_id))
    if not ok:
        return err(404, "not_found", "通知渠道不存在")
    request.app[JOBS].mark_db_dirty()
    return web.json_response({"deleted": True, "id": int(raw_id)})


async def notifications_test_channel_route(request: web.Request) -> web.Response:
    denied = _require_owner(request)
    if denied:
        return denied
    raw_id = request.match_info.get("channel_id", "")
    if not raw_id.isdigit():
        return err(400, "bad_request", "invalid channel id")
    ch = request.app[DB_KEY].get_notification_channel(int(raw_id))
    if not ch:
        return err(404, "not_found", "通知渠道不存在")
    if ch.get("configError"):
        return web.json_response({"ok": False, "error": ch["configError"]})
    res = await send_notification_channel(
        ch["type"],
        ch["config"],
        "Comfy Colab Kit 测试通知",
        f"渠道「{ch['name']}」连通测试成功，抢到 GPU 或生成完成时将推送到此设备。",
    )
    return web.json_response(res)


async def notifications_test_route(request: web.Request) -> web.Response:
    denied = _require_owner(request)
    if denied:
        return denied
    body = await _body(request)
    if body.get("type") and isinstance(body.get("config"), dict):
        res = await send_notification_channel(
            str(body["type"]),
            body["config"],
            "Comfy Colab Kit 测试通知",
            "推送配置测试成功，保存渠道后即可接收 GPU 分配与生图完成通知。",
        )
        return web.json_response(res)
    channels = request.app[DB_KEY].list_notification_channels()
    results = await broadcast_notifications(
        channels,
        "Comfy Colab Kit 测试通知",
        "这是一条面向全部已启用渠道的连通测试消息。",
    )
    return web.json_response({"results": results})


async def catch_all(request: web.Request) -> web.StreamResponse:
    s = request.app[SESSION]
    if not is_progress_socket(request):
        s.touch()
    if request.path in ("/", "/index.html") and request.query.get("embed") != "1":
        if request.app[SETTINGS].auto_stop.wake_on_visit and s.machine.state == State.SLEEPING:
            res_w = await s.wake(None, by=_ident(request).email, ip=get_client_ip(request))
            if not res_w.refused and not res_w.joined:
                _bind_gpu_project_for_session(request, clear_if_open=True)
        return await wake_page(request)
    if s.machine.state == State.READY:
        if request.app[SETTINGS].queue_intercept_enabled:
            if request.method == "POST" and request.path in (
                "/upload/image",
                "/upload/mask",
                "/api/upload/image",
                "/api/upload/mask",
            ):
                skey = _vault_skey(request)
                active_pid = _resolve_active_project_id(request, allow_locked_fallback=False)
                proj = request.app[DB_KEY].get_project(active_pid, include_secrets=False)
                if proj and not request.app[VAULT].is_unlocked(skey, proj, touch=True):
                    return err(423, "project_locked", "当前项目已锁定，请解锁或切换项目")
                _bind_gpu_project_for_session(request, active_pid)
                dek = request.app[VAULT].get_read_dek(skey, proj, touch=True) if (proj and proj.get("mode") == "vault") else None
                return await request.app[JOBS].handle_upload_proxy(request, project_id=active_pid, dek=dek)
            if request.method == "POST" and request.path in ("/prompt", "/api/prompt"):
                skey = _vault_skey(request)
                db: GateDB = request.app[DB_KEY]
                vault: ProjectVaultManager = request.app[VAULT]
                active_pid = _resolve_active_project_id(request, allow_locked_fallback=False)
                proj = db.get_project(active_pid, include_secrets=False)
                if proj and not vault.is_unlocked(skey, proj, touch=True):
                    return err(423, "project_locked", "当前项目已锁定，请解锁或切换项目")
                _bind_gpu_project_for_session(request, active_pid)
                dek = vault.get_read_dek(skey, proj, touch=True) if (proj and proj.get("mode") == "vault") else None
                allowed_pids = vault.unlocked_project_ids(skey, db.list_projects(include_secrets=False), touch=False)
                return await request.app[JOBS].handle_prompt_proxy(
                    request, project_id=active_pid, allowed_project_ids=allowed_pids, dek=dek
                )
            if request.method in ("GET", "HEAD") and (
                request.path in ("/history", "/history/", "/api/history", "/api/history/")
                or request.path.startswith("/history/")
                or request.path.startswith("/api/history/")
            ):
                skey = _vault_skey(request)
                allowed_pids = request.app[VAULT].unlocked_project_ids(
                    skey, request.app[DB_KEY].list_projects(include_secrets=False), touch=False
                )
                return await request.app[JOBS].handle_history_proxy(
                    request, allowed_project_ids=allowed_pids, session_key=skey
                )
            if request.method in ("GET", "HEAD") and (
                request.path in ("/queue", "/queue/", "/api/queue", "/api/queue/")
            ):
                skey = _vault_skey(request)
                allowed_pids = request.app[VAULT].unlocked_project_ids(
                    skey, request.app[DB_KEY].list_projects(include_secrets=False), touch=False
                )
                return await request.app[JOBS].handle_queue_proxy(
                    request, allowed_project_ids=allowed_pids
                )
            if request.method in ("GET", "HEAD") and (
                request.path in ("/view", "/api/view", "/view_metadata", "/api/view_metadata")
                or request.path.startswith("/view/")
                or request.path.startswith("/api/view/")
                or request.path.startswith("/view_metadata/")
                or request.path.startswith("/api/view_metadata/")
            ):
                fn = (request.query.get("filename") or "").strip()
                if fn:
                    skey = _vault_skey(request)
                    allowed_pids = request.app[VAULT].unlocked_project_ids(
                        skey, request.app[DB_KEY].list_projects(include_secrets=False), touch=False
                    )
                    owner_pids = request.app[DB_KEY].find_asset_projects_by_filename(fn)
                    if owner_pids:
                        if not (owner_pids & allowed_pids):
                            return err(423, "project_locked", "该文件所属项目已锁定")
                    else:
                        exec_pid = request.app[JOBS].active_executing_project_id()
                        if exec_pid and exec_pid not in allowed_pids:
                            return err(423, "project_locked", "该文件所属项目已锁定")
        direct = request.method == "POST" and request.path.rstrip("/") in ("/prompt", "/api/prompt")
        identity = (s.machine.since, s.active_session_name)
        if direct:
            # Read the cached request body before reserving GPU work. A slow sender
            # must not carry a prompt across a shutdown, switch or budget boundary.
            await request.read()
            if s.machine.state != State.READY or identity != (s.machine.since, s.active_session_name):
                return err(409, "not_running", "当前实例已停止或切换，请重新提交")
            if s.dispatch_restricted():
                return err(409, "shutdown_restricted", "已到用量或时段限制，暂不接收新任务")
            s.direct_submissions += 1
            s.bus.publish("state", s.status())
        response = None
        try:
            # Keep the proxy's existing timeout. A slow acknowledgement may
            # already belong to a running prompt and must not prompt a resubmit.
            response = await request.app[PROXY].handle(request, session_key=_vault_skey(request))
            return response
        except Exception as e:  # noqa: BLE001
            log.warning("proxy error: %s", e)
            return err(502, "backend_unreachable", "ComfyUI backend unreachable")
        finally:
            if direct and s.machine.state == State.READY and identity == (s.machine.since, s.active_session_name):
                s.direct_submissions -= 1
                # Lost replies need a fresh probe. A definite rejection creates no work.
                if response is None or response.status >= 500:
                    request.app[JOBS].track_direct("")
                    s.observe_queue(None)
                elif 200 <= response.status < 300:
                    try:
                        pid = json.loads(response.body).get("prompt_id")
                        request.app[JOBS].track_direct(str(pid or ""))
                    except (ValueError, TypeError, AttributeError):
                        request.app[JOBS].track_direct("")  # Custom receipt, check live history.
                    s.observe_queue(True)
                    s.work_finished(saved=False)
                else:
                    s.bus.publish("state", s.status())
    if request.path in ("/", "/index.html") and request.query.get("embed") == "1":
        return err(503, "asleep", f"ComfyUI is {s.machine.state.value}; POST /_gate/wake first")
    api_prefixes = (
        "/api", "/ws", "/prompt", "/view", "/view_metadata",
        "/upload", "/object_info", "/embeddings", "/extensions",
        "/system_stats", "/queue", "/interrupt", "/history"
    )
    if any(request.path.startswith(p) for p in api_prefixes):
        return err(503, "asleep", f"ComfyUI is {s.machine.state.value}; POST /_gate/wake first")
    raise web.HTTPFound("/")


async def maintain_lease(app: web.Application) -> None:
    """Do not let copying a large output block the VM's independent shutdown clock."""
    s, proxy = app[SESSION], app[PROXY]
    while True:
        await asyncio.sleep(5 if s.machine.state != State.READY else 30)
        if s.machine.state != State.READY:
            continue
        limit = stopper.session_limit_s(s.settings.auto_stop, s.machine.extends_used, s.machine.extra_session_s)
        # Already deployed VMs may still enforce the old wall-clock maximum.
        if s.machine.session_started is not None:
            limit = max(limit, s.clock() - s.machine.session_started + 180)
        await proxy.heartbeat(max_session_s=limit)


async def background(app: web.Application) -> None:
    s, proxy, settings, jm = app[SESSION], app[PROXY], app[SETTINGS], app[JOBS]
    sweep_every = max(1, settings.auto_stop.orphan_sweep_min) * 60
    last_sweep = 0.0
    last_full_tick = 0.0
    loop = asyncio.get_running_loop()
    consecutive_probe_failures = 0
    last_hb = 0.0
    hb_task = None
    while True:
        await asyncio.sleep(5)
        try:
            now_l = loop.time()
            # Stream runtime ComfyUI & watchdog logs every 5s whenever a client is connected or work is running
            if s.machine.state == State.READY and (
                s.open_clients > 0 or s.queue_busy or jm.has_active_work_for(s.machine.profile)
            ):
                await s.pull_runtime_logs(proxy, force_kernel_on_fail=False)

            if now_l - last_full_tick < 30:
                if s.machine.state == State.READY:
                    decision = stopper.evaluate(settings.auto_stop, s._snapshot())
                    if decision.stop or decision.trigger == "unconfirmed" or (
                        decision.trigger and decision.phase not in ("countdown", "save_failed")
                    ):
                        if not decision.stop and not s.queue_unknown:
                            s.observe_queue(await jm.probe_queue())
                        await s.tick()
                continue
            last_full_tick = now_l

            if s.machine.state == State.READY:
                # Touch the Colab kernel regularly: the setup script returns after boot so the
                # kernel is free for execs, and an exec every ~90 s is what keeps the runtime
                # from being reclaimed as idle. It also refreshes the VM-side heartbeat file the
                # watchdog uses to decide the gate is still alive.
                if loop.time() - last_hb > 90 and (hb_task is None or hb_task.done()):
                    last_hb = loop.time()

                    async def _touch_all_live() -> None:
                        await s.colab.touch_heartbeat(s.active_session_name or settings.colab_session_name)
                        if s.upgrade.get("state") == "ready" and s.upgrade.get("session_name"):
                            await s.colab.touch_heartbeat(str(s.upgrade["session_name"]))

                    hb_task = asyncio.create_task(_touch_all_live())
                probe_ok = await proxy.probe()
                if not probe_ok:
                    consecutive_probe_failures += 1
                    await s.pull_runtime_logs(proxy, force_kernel_on_fail=(consecutive_probe_failures == 1))
                    if consecutive_probe_failures >= 3:
                        log.warning("backend probe failed %d times; reconciling with colab", consecutive_probe_failures)
                        await s.reconcile()
                else:
                    consecutive_probe_failures = 0
                if s.machine.state == State.READY:
                    observed = await jm.probe_queue()
                    try:
                        if probe_ok or observed is False:
                            await jm.sync_backend_history()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("history sync error: %s", exc)
                    s.observe_queue(observed)
            elif s.is_boot_state() and not s.boot_task_running() and await proxy.probe():
                # re-attached after a gate restart and the backend answers
                if s.machine.can(State.READY):
                    s.machine.to(State.READY, "backend reachable after restart")
                    s.persist()
            await s.tick()
            _sync_private_gpu_gate(app)
            if loop.time() - last_sweep > sweep_every:
                last_sweep = loop.time()
                if s.machine.state == State.SLEEPING and not s.boot_task_running():
                    names = await s.colab.sessions()
                    to_stop: list[str] = []
                    async with s.lock:
                        if s.machine.state == State.SLEEPING and not s.boot_task_running():
                            to_stop = [c for c in s.all_managed_session_names() if c in names]
                    for cand_name in to_stop:
                        s.bus.publish("log", f"orphan VM '{cand_name}' found while sleeping; stopping it")
                        await s.colab.stop(cand_name)
                elif s.machine.is_billing and not s.boot_task_running():
                    await s.reconcile()
                await s.refresh_usage()
        except ColabError as e:
            log.warning("background: %s", e)
        except Exception:  # noqa: BLE001
            log.exception("background loop error")


def build_app(settings: Settings, colab: ColabRunner | None = None,
              profiles: dict[str, Profile] | None = None, run_background: bool = True,
              store: ArchiveStore | None = None, run_dispatcher: bool | None = None) -> web.Application:
    if run_dispatcher is None:
        run_dispatcher = run_background
    app = web.Application(middlewares=[anti_crawler_mw, auth_mw], client_max_size=512 * 1024 * 1024)
    if profiles is None:
        profiles, errors = load_all(settings.profiles, REPO_ROOT)
    else:
        errors = {}
    app[SETTINGS] = settings
    app[PROFILES] = profiles
    app[PROFILE_ERRORS] = errors
    app[JWKS] = (JWKSCache(settings.cf_access_team_domain, _fetch_json)
                   if settings.cf_access_team_domain else None)
    app[AGENT_TOKEN] = read_secret_file(settings.agent_token_file)
    session = Session(settings, profiles, colab or ColabCLI(settings.colab_bin, settings.colab_token_dir))
    session.restore()
    app[SESSION] = session
    app[PROXY] = Proxy(settings.backend_url, settings.cf_service_token_file, session.touch,
                       session.client_opened, session.client_closed)
    resolved_store = store or build_store(settings)
    db_path = Path(settings.state_dir) / "gate.db"
    db = GateDB(db_path, defer_init=(not db_path.exists()))
    vault_mgr = ProjectVaultManager()
    job_manager = JobManager(settings, session, app[PROXY], db, resolved_store, vault=vault_mgr)
    app[DB_KEY] = db
    app[STORE] = resolved_store
    app[VAULT] = vault_mgr
    app[JOBS] = job_manager
    app[LOGIN_LIMITER] = LoginAttemptLimiter()

    def _on_machine_private_gate_sync(ev) -> None:
        if ev.state in (State.SLEEPING, State.STOPPING, State.FAILED):
            vault_mgr.set_gpu_project("")
        _sync_private_gpu_gate(app)

    session.machine.listeners.append(_on_machine_private_gate_sync)
    job_manager.on_private_gate_change = lambda: _sync_private_gpu_gate(app)

    async def _on_notify_event(event_name: str, payload: dict) -> None:
        try:
            prefs = db.get_notification_prefs(DEFAULT_PREFS)
            if event_name == "allocated":
                gpu = payload.get("accelerator") or "GPU"
                ptitle = payload.get("profile_title") or payload.get("profile") or ""
                title = f"已抢到 Colab {gpu} 实例"
                body = f"模型预设：{ptitle}\n正在拉取模型权重并启动 ComfyUI。"
                pref_key = "on_allocated"
            elif event_name == "ready":
                gpu = payload.get("accelerator") or "GPU"
                ptitle = payload.get("profile_title") or payload.get("profile") or ""
                title = f"ComfyUI 已就绪 ({gpu})"
                body = f"模型预设：{ptitle}\n现在可以开始生成图像或视频。"
                pref_key = "on_ready"
            elif event_name == "upgrade_ready":
                gpu = payload.get("accelerator") or "GPU"
                cur_gpu = payload.get("current_accelerator") or "当前实例"
                hold_m = payload.get("hold_minutes") or 10
                ptitle = payload.get("profile_title") or payload.get("profile") or ""
                title = f"高配显卡 {gpu} 已备妥待切换"
                body = f"模型预设：{ptitle}\n后台已完成模型预热，为你保留 {hold_m} 分钟，可在顶栏点击切换（未切换不会影响 {cur_gpu}）。"
                pref_key = "on_ready"
            elif event_name == "job_completed":
                gpu = payload.get("accelerator") or ""
                el = payload.get("elapsed_s")
                el_txt = f" · 耗时 {el:.1f}s" if isinstance(el, (int, float)) else ""
                ptxt = str(payload.get("prompt_text") or "").strip()
                snippet = (ptxt[:80] + "…") if len(ptxt) > 80 else ptxt
                title = f"生成任务已完成{f' ({gpu})' if gpu else ''}"
                body = f"预设：{payload.get('profile_id') or ''}{el_txt}" + (f"\n提示词：{snippet}" if snippet else "")
                pref_key = "on_job_completed"
            else:
                return

            session.bus.publish("notify", {
                "event": event_name,
                "title": title,
                "body": body,
                "enabled": bool(prefs.get(pref_key, True)),
                "sound_enabled": bool(prefs.get("sound_enabled", True)),
                "browser_notify": bool(prefs.get("browser_notify", True)),
            })
            if prefs.get(pref_key, True):
                channels = db.list_notification_channels()
                if channels:
                    await broadcast_notifications(channels, title, body)
        except Exception:  # noqa: BLE001
            log.exception("notification dispatch failed for %s", event_name)

    session.event_hooks.append(_on_notify_event)

    r = app.router
    r.add_get("/robots.txt", robots_txt)
    r.add_get("/login", login_page_route)
    r.add_get("/_gate/auth/status", local_auth_status_route)
    r.add_post("/_gate/auth/setup", local_auth_setup_route)
    r.add_post("/_gate/auth/login", local_auth_login_route)
    r.add_post("/_gate/auth/logout", local_auth_logout_route)
    r.add_post("/_gate/auth/password", local_auth_change_password_route)
    r.add_get("/_gate/healthz", healthz)
    r.add_get("/_gate/status", status)
    r.add_get("/_gate/events", events)
    r.add_post("/_gate/logs/pull", logs_pull_route)
    r.add_get("/_gate/profiles", profiles_route)
    r.add_post("/_gate/wake", wake)
    r.add_post("/_gate/wake/queue", wake_queue_route)
    r.add_get("/_gate/wake/web-gpu", wake_web_gpu_route)
    r.add_post("/_gate/wake/adopt", wake_adopt_route)
    r.add_post("/_gate/gpus/refresh", gpus_refresh_route)
    r.add_post("/_gate/upgrade/start", upgrade_start_route)
    r.add_post("/_gate/upgrade/extend", upgrade_extend_route)
    r.add_post("/_gate/upgrade/cancel", upgrade_cancel_route)
    r.add_post("/_gate/upgrade/switch", upgrade_switch_route)
    r.add_post("/_gate/switch", switch)
    r.add_get("/_gate/switch/preview", switch_preview_route)
    r.add_post("/_gate/fetch", fetch)
    r.add_post("/_gate/stop", stop)
    r.add_post("/_gate/extend", extend)
    r.add_get("/_gate/projects", list_projects_route)
    r.add_post("/_gate/projects", create_project_route)
    r.add_post("/_gate/projects/active", set_active_project_route)
    r.add_patch("/_gate/projects/{project_id}", update_project_route)
    r.add_delete("/_gate/projects/{project_id}", delete_project_route)
    r.add_post("/_gate/projects/{project_id}/unlock", unlock_project_route)
    r.add_post("/_gate/projects/{project_id}/lock", lock_project_route)
    r.add_get("/_gate/storage/status", storage_status_route)
    r.add_post("/_gate/storage/backup", storage_backup_route)
    r.add_get("/_gate/archive/profiles", archive_profiles_route)
    r.add_get("/_gate/archive/media", archive_media_route)
    r.add_delete("/_gate/archive/assets/{asset_id}", manage_upload_route)
    r.add_post("/_gate/archive/assets/{asset_id}/pin", manage_upload_route)
    r.add_get("/_gate/archive/library", archive_library_route)
    r.add_get("/_gate/archive/assets/{asset_id}", archive_asset_route)
    r.add_post("/_gate/archive/assets/{asset_id}/stage_input", archive_stage_input_route)
    r.add_get("/_gate/archive/thumbs/{asset_id}", archive_thumb_route)
    r.add_get("/_gate/jobs", list_jobs_route)
    r.add_post("/_gate/jobs", create_job_route)
    r.add_post("/_gate/jobs/move", move_jobs_route)
    r.add_get("/_gate/jobs/move/status", move_jobs_status_route)
    r.add_post("/_gate/jobs/move/cancel", move_jobs_cancel_route)
    r.add_post("/_gate/jobs/upload", offline_upload_route)
    r.add_post("/_gate/jobs/sync", sync_jobs_route)
    r.add_get("/_gate/jobs/{job_id}", get_job_route)
    r.add_post("/_gate/jobs/{job_id}/retry", retry_job_route)
    r.add_post("/_gate/jobs/{job_id}/cancel", cancel_job_route)
    r.add_post("/_gate/jobs/{job_id}/pin", pin_job_route)
    r.add_delete("/_gate/jobs/{job_id}", delete_job_route)
    r.add_get("/_gate/notifications/settings", notifications_settings_route)
    r.add_put("/_gate/notifications/prefs", notifications_prefs_route)
    r.add_post("/_gate/notifications/channels", notifications_create_channel_route)
    r.add_put("/_gate/notifications/channels/{channel_id}", notifications_update_channel_route)
    r.add_delete("/_gate/notifications/channels/{channel_id}", notifications_delete_channel_route)
    r.add_post("/_gate/notifications/channels/{channel_id}/test", notifications_test_channel_route)
    r.add_post("/_gate/notifications/test", notifications_test_route)
    r.add_route("*", "/_gate/mcp", mcp_endpoint)
    r.add_route("*", "/mcp", mcp_endpoint)
    r.add_post("/api/auth/device/code", device_code_endpoint)
    r.add_post("/api/auth/device/token", device_token_endpoint)
    r.add_get("/auth/device", device_page_endpoint)
    r.add_post("/api/auth/device/approve", device_approve_endpoint)
    r.add_post("/api/auth/device/deny", device_deny_endpoint)
    r.add_get("/api/agent-tokens", list_agent_tokens_endpoint)
    r.add_post("/api/agent-tokens", create_agent_token_endpoint)
    r.add_post("/api/agent-tokens/{id}/revoke", revoke_agent_token_endpoint)
    r.add_delete("/api/agent-tokens/{id}", revoke_agent_token_endpoint)
    r.add_get("/_gate/tokens", list_agent_tokens_endpoint)
    r.add_post("/_gate/tokens", create_agent_token_endpoint)
    r.add_post("/_gate/tokens/{id}/revoke", revoke_agent_token_endpoint)
    async def colab_hunter_userscript_route(request: web.Request) -> web.StreamResponse:
        script_path = WEB / "colab-gpu-hunter.user.js"
        if not script_path.is_file():
            return err(404, "not_found", "Userscript not found.")
        return web.Response(
            text=script_path.read_text(encoding="utf-8"),
            content_type="text/javascript",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    r.add_get("/_gate/static/colab-gpu-hunter.user.js", colab_hunter_userscript_route)
    r.add_static("/_gate/static/", WEB, show_index=False)
    r.add_route("*", "/{tail:.*}", catch_all)

    async def on_startup(app: web.Application) -> None:
        if not db_path.exists():
            try:
                await resolved_store.restore_db_if_missing(db_path)
            except Exception as e:  # noqa: BLE001
                log.warning("cold DB restore failed: %s", e)
        db.ensure_initialized()
        db.mark_all_running_interrupted("gate restarted")
        if session.machine.state == State.READY:
            job_manager.restore_pending_copies()
        try:
            repaired = db.repair_historical_job_prompts(extract_prompt_text, is_poisoned_prompt_text)
            if repaired:
                log.info("auto-repaired %d historical job prompt_text entries", repaired)
        except Exception as exc:  # noqa: BLE001
            log.warning("historical prompt repair skipped on startup: %s", exc)
        await session.reconcile()
        if run_background:
            asyncio.create_task(session.refresh_usage())
            app[BG] = asyncio.create_task(background(app))
            app[LEASE] = asyncio.create_task(maintain_lease(app))
        if run_dispatcher:
            app[DISPATCHER] = asyncio.create_task(job_manager.run())

    async def on_cleanup(app: web.Application) -> None:
        if BG in app:
            app[BG].cancel()
            app[LEASE].cancel()
            await asyncio.gather(app[BG], app[LEASE], return_exceptions=True)
        await job_manager.wait_stopped()
        if DISPATCHER in app:
            app[DISPATCHER].cancel()
            try:
                await app[DISPATCHER]
            except asyncio.CancelledError:
                pass
        if job_manager.db_dirty:
            try:
                await job_manager.backup_now()
            except Exception as e:  # noqa: BLE001
                log.warning("final DB backup failed on cleanup: %s", e)
        await resolved_store.close()
        await app[PROXY].close()
        session.persist()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    web.run_app(build_app(settings), host=settings.listen_host, port=settings.listen_port, access_log=None)


if __name__ == "__main__":
    main()
