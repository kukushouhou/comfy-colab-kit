"""Built-in local administrator password authentication (`AUTH_MODE=local`).

Provides:
- Salted scrypt / PBKDF2-HMAC-SHA256 password hashing & constant-time verification
- Sliding-window per-IP brute-force protection (5 failed attempts -> 15 min lock)
- `HttpOnly` revocable session cookie management (`kit_session`, SHA-256 hashed in SQLite)
- Initial one-shot administrator setup (`POST /_gate/auth/setup`, permanently 403 once installed)
- Login, logout, status, password rotation (invalidating other sessions), and standalone `/login` HTML UI
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import math
import re
import secrets
import time
import urllib.parse
from typing import Any

from aiohttp import web

from .config import Settings
from .db import DB_KEY, GateDB

SESSION_COOKIE_NAME = "kit_session"
SESSION_TTL_SECONDS = 30 * 86400
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{2,64}$")


def hash_password(password: str) -> str:
    pw_bytes = password.encode("utf-8")
    salt = secrets.token_bytes(16)
    if hasattr(hashlib, "scrypt"):
        dk = hashlib.scrypt(pw_bytes, salt=salt, n=16384, r=8, p=1, dklen=32)
        return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"
    dk = hashlib.pbkdf2_hmac("sha256", pw_bytes, salt, 310_000, dklen=32)
    return f"pbkdf2_sha256$310000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = (stored_hash or "").split("$")
        pw_bytes = password.encode("utf-8")
        if parts[0] == "scrypt" and len(parts) == 6 and hasattr(hashlib, "scrypt"):
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = bytes.fromhex(parts[4])
            expected = bytes.fromhex(parts[5])
            actual = hashlib.scrypt(pw_bytes, salt=salt, n=n, r=r, p=p, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
        if parts[0] == "pbkdf2_sha256" and len(parts) == 4:
            iters = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
            actual = hashlib.pbkdf2_hmac("sha256", pw_bytes, salt, iters, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False
    return False


def validate_username(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("请输入管理员用户名")
    u = raw.strip()
    if not u:
        raise ValueError("请输入管理员用户名")
    if len(u) < 2 or len(u) > 64 or not USERNAME_RE.fullmatch(u):
        raise ValueError("用户名需为 2~64 位字母、数字或 _ . @ -")
    return u


def validate_new_password(raw: Any) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueError("请输入密码")
    if len(raw) < 8:
        raise ValueError("密码长度至少 8 位")
    if len(raw) > 72 or len(raw.encode("utf-8")) > 72:
        raise ValueError("密码长度不能超过 72 个字节")
    return raw


class LoginAttemptLimiter:
    """In-memory per-IP brute-force guard: 5 consecutive failures locks for 15 minutes."""

    def __init__(self, max_failures: int = 5, window_s: float = 900.0, lock_s: float = 900.0):
        self.max_failures = max_failures
        self.window_s = window_s
        self.lock_s = lock_s
        self._records: dict[str, dict[str, Any]] = {}

    def check_locked(self, key: str, now: float | None = None) -> int:
        """Return remaining lock seconds (> 0 if locked, 0 if allowed)."""
        t = time.time() if now is None else now
        rec = self._records.get(key)
        if not rec:
            return 0
        locked_until = float(rec.get("locked_until", 0.0))
        if locked_until > t:
            return max(1, int(math.ceil(locked_until - t)))
        if locked_until > 0:
            self._records.pop(key, None)
        return 0

    def record_failure(self, key: str, now: float | None = None) -> tuple[int, int]:
        """Record a failed attempt; return `(remaining_attempts_before_lock, lock_seconds_if_locked)`."""
        t = time.time() if now is None else now
        rec = self._records.get(key)
        if not rec:
            rec = {"fails": [], "locked_until": 0.0}
            self._records[key] = rec
        cutoff = t - self.window_s
        fails = [ts for ts in rec["fails"] if ts >= cutoff]
        fails.append(t)
        rec["fails"] = fails
        if len(fails) >= self.max_failures:
            rec["locked_until"] = t + self.lock_s
            rec["fails"] = []
            return 0, int(self.lock_s)
        return max(0, self.max_failures - len(fails)), 0

    def reset(self, key: str) -> None:
        self._records.pop(key, None)


def _is_https(request: web.Request) -> bool:
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def set_session_cookie(request: web.Request, resp: web.StreamResponse, raw_token: str) -> None:
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        raw_token,
        max_age=SESSION_TTL_SECONDS,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=_is_https(request),
    )


def clear_session_cookie(resp: web.StreamResponse) -> None:
    resp.del_cookie(SESSION_COOKIE_NAME, path="/")


def sanitize_next_path(raw_next: str | None) -> str:
    val = (raw_next or "").strip()
    if not val or not val.startswith("/") or val.startswith("//") or val.startswith("/login"):
        return "/"
    return val


def render_local_auth_html(*, installed: bool, next_path: str = "/") -> str:
    safe_next_js = json.dumps(sanitize_next_path(next_path))
    installed_js = "true" if installed else "false"
    page_title = "登录 · Comfy Colab Kit" if installed else "初始化管理员账户 · Comfy Colab Kit"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(page_title)}</title>
<link rel="icon" type="image/svg+xml" href="/_gate/static/logo.svg">
<script>
(function(){{
  const saved = localStorage.getItem("kit.theme") || localStorage.getItem("theme");
  const light = saved ? saved === "light" : (window.matchMedia && window.matchMedia("(prefers-color-scheme:light)").matches);
  if (light) document.documentElement.setAttribute("data-theme", "light");
}})();
</script>
<style>
:root {{
  --bg: #0E0A12;
  --card: rgba(24, 18, 30, 0.92);
  --input-bg: rgba(10, 8, 14, 0.65);
  --fg: #F4F1F6;
  --muted: #A095A8;
  --line: rgba(255, 255, 255, 0.10);
  --line2: rgba(255, 255, 255, 0.16);
  --y: #F9AB00;
  --y-hover: #E59C00;
  --y-fg: #0E0A12;
  --bad: #FF6B4A;
  --ok: #3AD29F;
  --shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
}}
:root[data-theme=light] {{
  --bg: #F6F7FB;
  --card: #FFFFFF;
  --input-bg: #F8FAFC;
  --fg: #0F172A;
  --muted: #64748B;
  --line: rgba(15, 23, 42, 0.08);
  --line2: rgba(15, 23, 42, 0.15);
  --y: #EA8600;
  --y-hover: #D67900;
  --y-fg: #FFFFFF;
  --bad: #DC2626;
  --ok: #059669;
  --shadow: 0 18px 42px rgba(15, 23, 42, 0.08);
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  background: var(--bg);
  color: var(--fg);
  font: 14px/1.5 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background-image:
    radial-gradient(circle at 20% 15%, rgba(249, 171, 0, 0.08), transparent 45%),
    radial-gradient(circle at 80% 85%, rgba(249, 171, 0, 0.05), transparent 45%);
}}
.top-tools {{
  position: fixed;
  top: 16px;
  right: 18px;
  display: flex;
  gap: 8px;
}}
.tool-btn {{
  height: 34px;
  padding: 0 12px;
  border-radius: 9px;
  border: 1px solid var(--line2);
  background: var(--card);
  color: var(--muted);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}}
.tool-btn:hover {{ color: var(--fg); }}
.auth-card {{
  width: 100%;
  max-width: 480px;
  background: var(--card);
  border: 1px solid var(--line2);
  border-radius: 18px;
  padding: 28px;
  box-shadow: var(--shadow);
}}
.auth-card.login-narrow {{ max-width: 420px; }}
.brand-row {{
  display: flex;
  align-items: center;
  gap: 13px;
  margin-bottom: 20px;
}}
.brand-logo {{
  width: 42px;
  height: 42px;
  border-radius: 11px;
  flex-shrink: 0;
  box-shadow: 0 6px 18px rgba(249, 171, 0, 0.22);
}}
.brand-title {{
  font-size: 18px;
  font-weight: 700;
  letter-spacing: -0.01em;
}}
.brand-sub {{
  font-size: 12.5px;
  color: var(--muted);
  margin-top: 2px;
}}
.msg-box {{
  display: none;
  padding: 10px 12px;
  border-radius: 10px;
  font-size: 12.5px;
  margin-bottom: 16px;
  word-break: break-word;
}}
.msg-box.err {{
  display: block;
  border: 1px solid rgba(255, 107, 74, 0.45);
  background: rgba(255, 107, 74, 0.10);
  color: var(--bad);
}}
.field {{ margin-bottom: 14px; }}
.field-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}}
.field label {{
  display: block;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--muted);
}}
.pw-grid {{
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}}
@media (max-width: 520px) {{
  .pw-grid {{ grid-template-columns: 1fr; gap: 0; }}
  .auth-card {{ padding: 22px 18px; }}
}}
.input {{
  width: 100%;
  height: 40px;
  padding: 0 12px;
  border-radius: 10px;
  border: 1px solid var(--line2);
  background: var(--input-bg);
  color: var(--fg);
  font-size: 13.5px;
  outline: none;
  transition: border-color 0.15s;
}}
.input:focus {{ border-color: var(--y); }}
.link-btn {{
  background: transparent;
  border: 0;
  color: var(--muted);
  font-size: 12px;
  cursor: pointer;
}}
.link-btn:hover {{ color: var(--fg); }}
.submit-btn {{
  width: 100%;
  height: 42px;
  margin-top: 6px;
  border-radius: 11px;
  border: 0;
  background: var(--y);
  color: var(--y-fg);
  font-size: 14px;
  font-weight: 700;
  cursor: pointer;
  transition: background-color 0.15s, opacity 0.15s;
}}
.submit-btn:hover {{ background: var(--y-hover); }}
.submit-btn:disabled {{ opacity: 0.6; cursor: not-allowed; }}
.foot-row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 10px;
}}
</style>
</head>
<body>
<div class="top-tools">
  <button type="button" class="tool-btn" id="theme-toggle">切换明暗</button>
</div>

<div class="auth-card {'login-narrow' if installed else ''}" id="auth-card">
  <div class="brand-row">
    <img class="brand-logo" src="/_gate/static/logo.svg" alt="Comfy Colab Kit">
    <div>
      <div class="brand-title" id="card-title">{'登录 Comfy Colab Kit' if installed else '初始化管理员账户'}</div>
      <div class="brand-sub" id="card-sub">{'请输入管理员账号与密码' if installed else '设置网关登录账号与密码以保护算力与生成归档'}</div>
    </div>
  </div>

  <div class="msg-box" id="msg-box" role="alert"></div>

  <form id="auth-form" autocomplete="on">
    <div class="field">
      <div class="field-head">
        <label for="f-user">{'用户名' if installed else '管理员用户名'}</label>
      </div>
      <input class="input" id="f-user" name="username" type="text" value="admin" required maxlength="64" autocomplete="username">
    </div>

    <div id="login-pw-wrap" style="{'display:block' if installed else 'display:none'}">
      <div class="field">
        <div class="field-head">
          <label for="f-pw">密码</label>
          <button type="button" class="link-btn" id="toggle-pw-login">显示密码</button>
        </div>
        <input class="input" id="f-pw" name="password" type="password" {'required' if installed else ''} maxlength="72" autocomplete="current-password">
      </div>
    </div>

    <div id="setup-pw-wrap" style="{'display:none' if installed else 'display:block'}">
      <div class="pw-grid">
        <div class="field">
          <div class="field-head">
            <label for="f-pw1">登录密码（至少 8 位）</label>
          </div>
          <input class="input" id="f-pw1" type="password" {'' if installed else 'required'} minlength="8" maxlength="72" autocomplete="new-password">
        </div>
        <div class="field">
          <div class="field-head">
            <label for="f-pw2">确认登录密码</label>
          </div>
          <input class="input" id="f-pw2" type="password" {'' if installed else 'required'} minlength="8" maxlength="72" autocomplete="new-password">
        </div>
      </div>
      <div class="foot-row" style="margin-top:0;margin-bottom:8px">
        <button type="button" class="link-btn" id="toggle-pw-setup">显示密码</button>
      </div>
    </div>

    <button type="submit" class="submit-btn" id="submit-btn">{'登录' if installed else '创建账户并进入'}</button>
  </form>
</div>

<script>
(function() {{
  const INSTALLED = {installed_js};
  const NEXT_URL = {safe_next_js};
  let showPw = false;

  const form = document.getElementById("auth-form");
  const msgBox = document.getElementById("msg-box");
  const submitBtn = document.getElementById("submit-btn");
  const userEl = document.getElementById("f-user");
  const pwEl = document.getElementById("f-pw");
  const pw1El = document.getElementById("f-pw1");
  const pw2El = document.getElementById("f-pw2");

  function setError(txt) {{
    if (!txt) {{
      msgBox.className = "msg-box";
      msgBox.textContent = "";
      return;
    }}
    msgBox.className = "msg-box err";
    msgBox.textContent = txt;
  }}

  function syncPwVisibility() {{
    const t = showPw ? "text" : "password";
    if (pwEl) pwEl.type = t;
    if (pw1El) pw1El.type = t;
    if (pw2El) pw2El.type = t;
    const lbl = showPw ? "隐藏密码" : "显示密码";
    const b1 = document.getElementById("toggle-pw-login");
    const b2 = document.getElementById("toggle-pw-setup");
    if (b1) b1.textContent = lbl;
    if (b2) b2.textContent = lbl;
  }}

  document.getElementById("toggle-pw-login").onclick = () => {{ showPw = !showPw; syncPwVisibility(); }};
  document.getElementById("toggle-pw-setup").onclick = () => {{ showPw = !showPw; syncPwVisibility(); }};
  document.getElementById("theme-toggle").onclick = () => {{
    const isLight = document.documentElement.getAttribute("data-theme") === "light";
    if (isLight) {{
      document.documentElement.removeAttribute("data-theme");
      localStorage.setItem("kit.theme", "dark");
    }} else {{
      document.documentElement.setAttribute("data-theme", "light");
      localStorage.setItem("kit.theme", "light");
    }}
  }};

  if (INSTALLED && pwEl) pwEl.focus();
  else if (pw1El) pw1El.focus();

  form.onsubmit = async (e) => {{
    e.preventDefault();
    setError("");
    const username = userEl.value.trim();
    if (!username) {{
      setError("请输入用户名");
      return;
    }}
    let payload = {{ username }};
    let url = "/_gate/auth/login";
    if (!INSTALLED) {{
      const p1 = pw1El.value;
      const p2 = pw2El.value;
      if (p1.length < 8) {{
        setError("密码长度至少 8 位");
        return;
      }}
      if (p1 !== p2) {{
        setError("两次输入的密码不一致，请重新核对");
        return;
      }}
      payload.password = p1;
      url = "/_gate/auth/setup";
    }} else {{
      if (!pwEl.value) {{
        setError("请输入密码");
        return;
      }}
      payload.password = pwEl.value;
    }}

    submitBtn.disabled = true;
    try {{
      const res = await fetch(url, {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(payload),
      }});
      const data = await res.json().catch(() => ({{}}));
      if (!res.ok) {{
        setError(data.message || data.error || "操作失败，请重试");
        submitBtn.disabled = false;
        return;
      }}
      window.location.replace(NEXT_URL || "/");
    }} catch (err) {{
      setError("网络请求失败，请检查网关连接");
      submitBtn.disabled = false;
    }}
  }};
}})();
</script>
</body>
</html>"""
