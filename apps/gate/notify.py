"""Multi-channel push notification engine for Comfy Colab Kit.

Supports 10 built-in providers (Bark, ntfy, Gotify, Telegram Bot, ServerChan Turbo/3,
PushPlus, WeCom webhook, DingTalk signed webhook, Feishu signed webhook, and Custom HTTP)
with strict config validation and credential redaction on error responses.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import aiohttp

log = logging.getLogger("gate.notify")

REQUEST_TIMEOUT_S = 15.0
MAX_NOTIFICATION_RESPONSE_BYTES = 64 * 1024
DEFAULT_GROUP = "Comfy Colab Kit"
APP_NAME = "Comfy Colab Kit"
DEFAULT_BARK_ICON = "https://assets.bark.day.app/card.png"

BARK_SOUNDS: list[dict[str, str]] = [
    {"value": val, "label": f"{lbl} · {val}"}
    for val, lbl in (
        ("alarm", "闹钟"), ("anticipate", "期待"), ("bell", "铃铛"), ("birdsong", "鸟鸣"),
        ("bloom", "绽放"), ("calypso", "卡利普索"), ("chime", "钟声"), ("choo", "汽笛"),
        ("descent", "下降"), ("electronic", "电子音"), ("fanfare", "号角齐鸣"), ("glass", "玻璃"),
        ("gotosleep", "入睡"), ("healthnotification", "健康提醒"), ("horn", "喇叭"), ("ladder", "阶梯"),
        ("mailsent", "邮件发出"), ("minuet", "小步舞曲"), ("multiwayinvitation", "多人邀请"), ("newmail", "新邮件"),
        ("newsflash", "快讯"), ("noir", "黑色电影"), ("paymentsuccess", "支付成功"), ("shake", "摇动"),
        ("sherwoodforest", "舍伍德森林"), ("silence", "无声"), ("spell", "咒语"), ("suspense", "悬念"),
        ("telegraph", "电报"), ("tiptoes", "轻步"), ("typewriters", "打字机"), ("update", "更新"),
    )
]

ALLOWED_PLACEHOLDERS = {"title", "body", "group", "count", "appName"}
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9]*)\s*\}\}")

DEFAULT_PREFS: dict[str, bool] = {
    "sound_enabled": True,
    "browser_notify": True,
    "on_allocated": True,
    "on_ready": True,
    "on_job_completed": True,
}


class NotificationConfigError(ValueError):
    pass


def _req_http_url(val: Any, msg: str, max_len: int = 1000) -> str:
    s = str(val if val is not None else "").strip()
    if not s or len(s) > max_len:
        raise NotificationConfigError(msg if not s else f"地址不能超过 {max_len} 个字符")
    parts = urlsplit(s)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise NotificationConfigError(msg)
    return s


def _opt_str(val: Any, max_len: int = 500) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if len(s) > max_len:
        raise NotificationConfigError(f"字段长度不能超过 {max_len} 个字符")
    return s


def _req_str(val: Any, msg: str, max_len: int = 500) -> str:
    s = str(val if val is not None else "").strip()
    if not s:
        raise NotificationConfigError(msg)
    if len(s) > max_len:
        raise NotificationConfigError(f"字段长度不能超过 {max_len} 个字符")
    return s


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max(0, max_len - 1)] + "…"


def _join_title_body(title: str, body: str) -> str:
    return f"{title}\n\n{body}" if body else title


def redact_notification_error(result: dict[str, Any], config: Any) -> dict[str, Any]:
    """Strip any configured tokens, passwords, or URL credentials from outbound error messages."""
    if result.get("ok"):
        return {"ok": True}
    hidden: set[str] = set()

    def visit(val: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(val, str):
            s = val.strip()
            if len(s) >= 3:
                hidden.add(s)
            m_bearer = re.match(r"^Bearer\s+(.+)$", s, re.I)
            if m_bearer and len(m_bearer.group(1)) >= 3:
                hidden.add(m_bearer.group(1))
            parts = urlsplit(s)
            if parts.scheme in ("http", "https") and parts.netloc:
                candidates = [
                    parts.username or "",
                    parts.password or "",
                    parts.path.rsplit("/", 1)[-1] if parts.path else "",
                    *(v for _, v in parse_qsl(parts.query, keep_blank_values=False)),
                ]
                for entry in candidates:
                    if len(entry) >= 3:
                        hidden.add(entry)
                        hidden.add(unquote(entry))
        elif isinstance(val, dict):
            for v in val.values():
                visit(v, depth + 1)
        elif isinstance(val, (list, tuple)):
            for item in val:
                visit(item, depth + 1)

    visit(config, 0)
    msg = str(result.get("error") or "通知服务拒绝了请求")
    for secret in sorted(hidden, key=len, reverse=True):
        msg = msg.replace(secret, "[已隐藏]")
        msg = msg.replace(quote(secret, safe=""), "[已隐藏]")
    clean = re.sub(r"[\x00-\x1f\x7f]", " ", msg)[:500]
    return {"ok": False, "error": clean}


PROVIDER_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "bark",
        "name": "Bark",
        "description": "向 iPhone 或 iPad 上的 Bark 应用发送系统通知。",
        "configMode": "fields",
        "fields": [
            {"key": "url", "label": "推送地址", "type": "url", "placeholder": "https://api.day.app/YourKey", "required": True},
            {"key": "group", "label": "推送分组", "type": "text", "placeholder": DEFAULT_GROUP, "required": False, "advanced": True},
            {"key": "sound", "label": "通知铃声", "type": "bark-sound", "placeholder": "默认铃声", "options": BARK_SOUNDS, "required": False, "advanced": True},
            {
                "key": "level",
                "label": "通知级别",
                "type": "select",
                "placeholder": "普通通知",
                "required": False,
                "advanced": True,
                "options": [
                    {"value": "active", "label": "普通通知"},
                    {"value": "timeSensitive", "label": "时效性通知"},
                    {"value": "passive", "label": "仅通知列表"},
                    {"value": "critical", "label": "重要警报"},
                ],
            },
            {"key": "icon", "label": "通知图标", "type": "url", "placeholder": DEFAULT_BARK_ICON, "required": False, "advanced": True},
        ],
    },
    {
        "type": "ntfy",
        "name": "ntfy",
        "description": "向 ntfy 官方服务或自建服务发送跨端通知。",
        "configMode": "fields",
        "fields": [
            {"key": "serverUrl", "label": "服务地址", "type": "url", "placeholder": "https://ntfy.sh", "required": True},
            {"key": "topic", "label": "主题", "type": "text", "placeholder": "请输入不易猜测的主题名", "required": True},
            {"key": "token", "label": "访问令牌", "type": "password", "placeholder": "公开主题可留空", "required": False},
        ],
    },
    {
        "type": "gotify",
        "name": "Gotify",
        "description": "向自建 Gotify 服务发送 Android 与 Web 通知。",
        "configMode": "fields",
        "fields": [
            {"key": "serverUrl", "label": "服务地址", "type": "url", "placeholder": "https://push.example.com", "required": True},
            {"key": "token", "label": "应用令牌", "type": "password", "placeholder": "Gotify 应用 Token", "required": True},
            {"key": "priority", "label": "优先级", "type": "text", "placeholder": "5", "required": False},
        ],
    },
    {
        "type": "telegram",
        "name": "Telegram Bot",
        "description": "通过 Telegram 机器人向私聊、群组或频道发送通知。",
        "configMode": "fields",
        "fields": [
            {"key": "botToken", "label": "Bot Token", "type": "password", "placeholder": "123456:ABC-DEF...", "required": True},
            {"key": "chatId", "label": "Chat ID", "type": "text", "placeholder": "用户、群组或频道 ID", "required": True},
            {"key": "apiBaseUrl", "label": "API 地址", "type": "url", "placeholder": "留空使用 https://api.telegram.org", "required": False},
        ],
    },
    {
        "type": "serverchan",
        "name": "Server酱",
        "description": "通过 Server酱 Turbo 或 Server酱³ 向微信、App 等目标发送通知。",
        "configMode": "fields",
        "fields": [
            {"key": "sendKey", "label": "SendKey", "type": "password", "placeholder": "SCT... 或 sctp...", "required": True},
        ],
    },
    {
        "type": "pushplus",
        "name": "PushPlus",
        "description": "通过 PushPlus 向账户默认渠道或指定渠道发送通知。",
        "configMode": "fields",
        "fields": [
            {"key": "token", "label": "Token", "type": "password", "placeholder": "用户 Token 或消息 Token", "required": True},
            {"key": "channel", "label": "发送渠道", "type": "text", "placeholder": "留空使用账户默认渠道", "required": False},
            {"key": "topic", "label": "群组编码", "type": "text", "placeholder": "一对一推送可留空", "required": False},
        ],
    },
    {
        "type": "wecom",
        "name": "企业微信机器人",
        "description": "向企业微信群机器人所在群聊发送通知。",
        "configMode": "fields",
        "fields": [
            {"key": "webhookUrl", "label": "Webhook 地址", "type": "url", "placeholder": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...", "required": True},
        ],
    },
    {
        "type": "dingtalk",
        "name": "钉钉机器人",
        "description": "向钉钉自定义机器人所在群聊发送通知，支持加签安全设置。",
        "configMode": "fields",
        "fields": [
            {"key": "webhookUrl", "label": "Webhook 地址", "type": "url", "placeholder": "https://oapi.dingtalk.com/robot/send?access_token=...", "required": True},
            {"key": "secret", "label": "加签密钥", "type": "password", "placeholder": "未开启加签可留空", "required": False},
        ],
    },
    {
        "type": "feishu",
        "name": "飞书机器人",
        "description": "向飞书自定义机器人所在群聊发送通知，支持签名校验。",
        "configMode": "fields",
        "fields": [
            {"key": "webhookUrl", "label": "Webhook 地址", "type": "url", "placeholder": "https://open.feishu.cn/open-apis/bot/v2/hook/...", "required": True},
            {"key": "secret", "label": "签名密钥", "type": "password", "placeholder": "未开启签名校验可留空", "required": False},
        ],
    },
    {
        "type": "custom-http",
        "name": "自定义 HTTP 推送",
        "description": "向自定义 URL 发送结构化 HTTP 请求，可配置方法、参数、请求头与正文模板。",
        "configMode": "custom-http",
        "fields": [],
    },
]

PROVIDER_TYPES = {p["type"] for p in PROVIDER_DEFINITIONS}


def list_provider_definitions() -> list[dict[str, Any]]:
    return PROVIDER_DEFINITIONS


def _check_template(val: str, max_len: int) -> str:
    if len(val) > max_len:
        raise NotificationConfigError(f"模板长度不能超过 {max_len} 个字符")
    for m in PLACEHOLDER_RE.finditer(val):
        if m.group(1) not in ALLOWED_PLACEHOLDERS:
            raise NotificationConfigError("仅支持 title、body、group、count、appName 占位符")
    return val


def _parse_pairs(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise NotificationConfigError("参数列表格式错误")
    if len(raw) > 50:
        raise NotificationConfigError("同一区域最多配置 50 个参数")
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise NotificationConfigError("参数项格式错误")
        k = _req_str(item.get("key"), "参数名不能为空", 200)
        v = _check_template(str(item.get("value") if item.get("value") is not None else ""), 10000)
        out.append({"key": k, "value": v})
    return out


def parse_channel_config(provider_type: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise NotificationConfigError("渠道配置格式错误")
    t = (provider_type or "").strip()
    if t not in PROVIDER_TYPES:
        raise NotificationConfigError(f"未知通知渠道类型: {t!r}")

    if t == "bark":
        url = _req_http_url(raw.get("url"), "推送地址格式错误，应形如 https://api.day.app/YourKey", 500)
        group = _opt_str(raw.get("group"), 100)
        sound = _opt_str(raw.get("sound"), 100)
        level = _opt_str(raw.get("level"), 40)
        if level and level not in ("active", "timeSensitive", "passive", "critical"):
            raise NotificationConfigError("通知级别无效")
        icon = _opt_str(raw.get("icon"), 1000)
        if icon:
            _req_http_url(icon, "通知图标地址格式错误", 1000)
        cfg: dict[str, Any] = {"url": url}
        if group:
            cfg["group"] = group
        if sound:
            cfg["sound"] = sound
        if level:
            cfg["level"] = level
        if icon:
            cfg["icon"] = icon
        return cfg

    if t == "ntfy":
        srv = _req_http_url(raw.get("serverUrl") or "https://ntfy.sh", "ntfy 服务地址格式错误")
        topic = _req_str(raw.get("topic"), "请输入 ntfy 主题", 200)
        token = _opt_str(raw.get("token"), 500)
        cfg = {"serverUrl": srv, "topic": topic}
        if token:
            cfg["token"] = token
        return cfg

    if t == "gotify":
        srv = _req_http_url(raw.get("serverUrl"), "Gotify 服务地址格式错误")
        token = _req_str(raw.get("token"), "请输入 Gotify 应用令牌", 500)
        prio_raw = raw.get("priority")
        if prio_raw in (None, ""):
            prio = 5
        else:
            try:
                prio = int(prio_raw)
            except (TypeError, ValueError) as e:
                raise NotificationConfigError("优先级必须为 0~10 的整数") from e
            if prio < 0 or prio > 10:
                raise NotificationConfigError("优先级必须为 0~10 的整数")
        return {"serverUrl": srv, "token": token, "priority": prio}

    if t == "telegram":
        tok = _req_str(raw.get("botToken"), "请输入 Telegram Bot Token", 500)
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", tok):
            raise NotificationConfigError("Telegram Bot Token 格式错误")
        chat_id = _req_str(raw.get("chatId"), "请输入 Telegram Chat ID", 200)
        base = _opt_str(raw.get("apiBaseUrl"), 1000)
        if base:
            _req_http_url(base, "Telegram API 地址格式错误", 1000)
        cfg = {"botToken": tok, "chatId": chat_id}
        if base:
            cfg["apiBaseUrl"] = base
        return cfg

    if t == "serverchan":
        sk = _req_str(raw.get("sendKey"), "请输入 Server酱 SendKey", 500)
        if not (sk.startswith("SCT") or re.match(r"^sctp\d+t", sk)):
            raise NotificationConfigError("SendKey 应以 SCT 或 sctp 开头")
        return {"sendKey": sk}

    if t == "pushplus":
        tok = _req_str(raw.get("token"), "请输入 PushPlus Token", 500)
        ch = _opt_str(raw.get("channel"), 100)
        topic = _opt_str(raw.get("topic"), 200)
        cfg = {"token": tok}
        if ch:
            cfg["channel"] = ch
        if topic:
            cfg["topic"] = topic
        return cfg

    if t == "wecom":
        return {"webhookUrl": _req_http_url(raw.get("webhookUrl"), "企业微信机器人 Webhook 地址格式错误")}

    if t == "dingtalk":
        url = _req_http_url(raw.get("webhookUrl"), "钉钉机器人 Webhook 地址格式错误")
        sec = _opt_str(raw.get("secret"), 500)
        cfg = {"webhookUrl": url}
        if sec:
            cfg["secret"] = sec
        return cfg

    if t == "feishu":
        url = _req_http_url(raw.get("webhookUrl"), "飞书机器人 Webhook 地址格式错误")
        sec = _opt_str(raw.get("secret"), 500)
        cfg = {"webhookUrl": url}
        if sec:
            cfg["secret"] = sec
        return cfg

    # custom-http
    method = str(raw.get("method") or "POST").strip().upper()
    if method not in ("GET", "POST", "PUT", "PATCH"):
        raise NotificationConfigError("请求方法仅支持 GET、POST、PUT、PATCH")
    raw_url = _check_template(_req_str(raw.get("url"), "请输入自定义推送 URL", 2000), 2000)
    preview_url = PLACEHOLDER_RE.sub("preview", raw_url)
    _req_http_url(preview_url, "自定义推送 URL 格式错误", 2000)
    body_type = str(raw.get("bodyType") or "json").strip().lower()
    if body_type not in ("json", "form", "text", "none"):
        raise NotificationConfigError("正文格式无效")
    body_tpl = _check_template(str(raw.get("bodyTemplate") or ""), 50000)
    if body_type == "json" and body_tpl.strip():
        try:
            json.loads(body_tpl)
        except json.JSONDecodeError as e:
            raise NotificationConfigError("JSON 正文模板格式错误") from e
    return {
        "method": method,
        "url": raw_url,
        "parameters": _parse_pairs(raw.get("parameters")),
        "queryParams": _parse_pairs(raw.get("queryParams")),
        "headers": _parse_pairs(raw.get("headers")),
        "bodyType": body_type,
        "bodyTemplate": body_tpl,
    }


def render_template(template: str, vars_map: dict[str, str]) -> str:
    return PLACEHOLDER_RE.sub(lambda m: vars_map.get(m.group(1), ""), template)


def _render_json_value(val: Any, vars_map: dict[str, str]) -> Any:
    if isinstance(val, str):
        return render_template(val, vars_map)
    if isinstance(val, list):
        return [_render_json_value(x, vars_map) for x in val]
    if isinstance(val, dict):
        return {k: _render_json_value(v, vars_map) for k, v in val.items()}
    return val


def dingtalk_signed_url(webhook_url: str, secret: str | None = None, ts_ms: int | None = None) -> str:
    if not secret:
        return webhook_url
    timestamp = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    sign = base64.b64encode(hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()).decode("ascii")
    parts = urlsplit(webhook_url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("timestamp", "sign")]
    q.extend([("timestamp", timestamp), ("sign", sign)])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def feishu_sign(secret: str, timestamp: str) -> str:
    key = f"{timestamp}\n{secret}".encode("utf-8")
    return base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode("ascii")


def serverchan_endpoint(send_key: str) -> str:
    m = re.match(r"^sctp(\d+)t", send_key)
    if m:
        return f"https://{m.group(1)}.push.ft07.com/send/{quote(send_key, safe='')}.send"
    return f"https://sctapi.ftqq.com/{quote(send_key, safe='')}.send"


async def _read_bounded_json(resp: aiohttp.ClientResponse) -> dict[str, Any] | None:
    cl = resp.headers.get("Content-Length")
    if cl and cl.isdigit() and int(cl) > MAX_NOTIFICATION_RESPONSE_BYTES:
        return None
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(8192):
        if len(buf) + len(chunk) > MAX_NOTIFICATION_RESPONSE_BYTES:
            return None
        buf.extend(chunk)
    try:
        parsed = json.loads(buf.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


async def _send_raw(
    provider_type: str,
    cfg: dict[str, Any],
    title: str,
    body: str,
    group: str = DEFAULT_GROUP,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    own_session = session is None
    client = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S))
    try:
        if provider_type == "bark":
            payload: dict[str, Any] = {
                "title": title,
                "body": body,
                "group": cfg.get("group") or group,
                "icon": cfg.get("icon") or DEFAULT_BARK_ICON,
            }
            if cfg.get("sound"):
                payload["sound"] = cfg["sound"]
            if cfg.get("level"):
                payload["level"] = cfg["level"]
            async with client.post(
                cfg["url"].rstrip("/"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if not res or res.get("code") != 200:
                    return {"ok": False, "error": "Bark 未接受通知，请检查推送地址"}
                return {"ok": True}

        if provider_type == "ntfy":
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if cfg.get("token"):
                headers["Authorization"] = f"Bearer {cfg['token']}"
            payload = {"topic": cfg["topic"], "title": title, "message": body}
            async with client.post(
                cfg["serverUrl"].rstrip("/"),
                headers=headers,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if res and isinstance(res.get("id"), str) and res["id"]:
                    return {"ok": True}
                err_msg = str(res.get("error") or "").strip() if res else ""
                return {"ok": False, "error": err_msg or "通知服务未确认发送成功"}

        if provider_type == "gotify":
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "X-Gotify-Key": cfg["token"],
            }
            payload = {"title": title, "message": body, "priority": int(cfg.get("priority", 5))}
            async with client.post(
                f"{cfg['serverUrl'].rstrip('/')}/message",
                headers=headers,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if res and isinstance(res.get("id"), int) and not isinstance(res.get("id"), bool) and res["id"] > 0:
                    return {"ok": True}
                err_msg = str(res.get("error") or "").strip() if res else ""
                return {"ok": False, "error": err_msg or "通知服务未确认发送成功"}

        if provider_type == "telegram":
            base = (cfg.get("apiBaseUrl") or "https://api.telegram.org").rstrip("/")
            url = f"{base}/bot{cfg['botToken']}/sendMessage"
            payload = {
                "chat_id": cfg["chatId"],
                "text": _truncate(_join_title_body(title, body), 4096),
                "disable_web_page_preview": True,
            }
            async with client.post(
                url,
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if res and res.get("ok") is True:
                    return {"ok": True}
                err_msg = str(res.get("description") or "").strip() if res else ""
                return {"ok": False, "error": err_msg or "通知服务未确认发送成功"}

        if provider_type == "serverchan":
            url = serverchan_endpoint(cfg["sendKey"])
            payload = {
                "title": _truncate(re.sub(r"\r?\n", " ", title), 32),
                "desp": body,
            }
            async with client.post(
                url,
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if not res:
                    return {"ok": False, "error": "通知服务响应无效，请稍后重试"}
                if res.get("code") in (0, "0"):
                    return {"ok": True}
                err_msg = str(res.get("message") or res.get("msg") or "").strip()
                return {"ok": False, "error": err_msg or "通知服务拒绝了请求"}

        if provider_type == "pushplus":
            payload = {
                "token": cfg["token"],
                "title": title,
                "content": body,
                "template": "markdown",
            }
            if cfg.get("channel"):
                payload["channel"] = cfg["channel"]
            if cfg.get("topic"):
                payload["topic"] = cfg["topic"]
            async with client.post(
                "https://www.pushplus.plus/send",
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if not res:
                    return {"ok": False, "error": "通知服务响应无效，请稍后重试"}
                if res.get("code") in (200, "200"):
                    return {"ok": True}
                err_msg = str(res.get("msg") or "").strip()
                return {"ok": False, "error": err_msg or "通知服务拒绝了请求"}

        if provider_type == "wecom":
            payload = {"msgtype": "text", "text": {"content": _join_title_body(title, body)}}
            async with client.post(
                cfg["webhookUrl"],
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if not res:
                    return {"ok": False, "error": "通知服务响应无效，请稍后重试"}
                if res.get("errcode") in (0, "0"):
                    return {"ok": True}
                err_msg = str(res.get("errmsg") or "").strip()
                return {"ok": False, "error": err_msg or "通知服务拒绝了请求"}

        if provider_type == "dingtalk":
            url = dingtalk_signed_url(cfg["webhookUrl"], cfg.get("secret"))
            payload = {"msgtype": "text", "text": {"content": _join_title_body(title, body)}}
            async with client.post(
                url,
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if not res:
                    return {"ok": False, "error": "通知服务响应无效，请稍后重试"}
                if res.get("errcode") in (0, "0"):
                    return {"ok": True}
                err_msg = str(res.get("errmsg") or "").strip()
                return {"ok": False, "error": err_msg or "通知服务拒绝了请求"}

        if provider_type == "feishu":
            ts = str(int(time.time()))
            payload = {
                "msg_type": "text",
                "content": {"text": _join_title_body(title, body)},
            }
            if cfg.get("secret"):
                payload["timestamp"] = ts
                payload["sign"] = feishu_sign(cfg["secret"], ts)
            async with client.post(
                cfg["webhookUrl"],
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ) as resp:
                if resp.status >= 400:
                    return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
                res = await _read_bounded_json(resp)
                if not res:
                    return {"ok": False, "error": "通知服务响应无效，请稍后重试"}
                code = res.get("code") if "code" in res else res.get("StatusCode")
                if code in (0, "0"):
                    return {"ok": True}
                err_msg = str(res.get("msg") or res.get("StatusMessage") or "").strip()
                return {"ok": False, "error": err_msg or "通知服务拒绝了请求"}

        # custom-http
        vars_map = {
            "title": title,
            "body": body,
            "group": group,
            "count": "1",
            "appName": APP_NAME,
        }
        rendered_url = render_template(cfg["url"], vars_map)
        parts = urlsplit(rendered_url)
        q_items = list(parse_qsl(parts.query, keep_blank_values=True))
        for p in cfg.get("queryParams") or []:
            q_items.append((p["key"], render_template(p["value"], vars_map)))
        method = cfg.get("method", "POST")
        params_list = cfg.get("parameters") or []
        if method == "GET":
            for p in params_list:
                q_items.append((p["key"], render_template(p["value"], vars_map)))
        final_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q_items), parts.fragment))

        headers = {p["key"]: render_template(p["value"], vars_map) for p in (cfg.get("headers") or [])}
        has_ct = any(k.lower() == "content-type" for k in headers)
        body_type = cfg.get("bodyType", "json")
        body_tpl = str(cfg.get("bodyTemplate") or "")
        body_bytes: bytes | None = None

        if method != "GET" and body_type != "none":
            if body_tpl.strip():
                if body_type == "json":
                    parsed_tpl = json.loads(body_tpl)
                    if not has_ct:
                        headers["Content-Type"] = "application/json; charset=utf-8"
                    body_bytes = json.dumps(_render_json_value(parsed_tpl, vars_map), ensure_ascii=False).encode("utf-8")
                else:
                    if not has_ct:
                        headers["Content-Type"] = (
                            "application/x-www-form-urlencoded; charset=utf-8"
                            if body_type == "form"
                            else "text/plain; charset=utf-8"
                        )
                    body_bytes = render_template(body_tpl, vars_map).encode("utf-8")
            elif body_type == "form":
                if not has_ct:
                    headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
                body_bytes = urlencode([(p["key"], render_template(p["value"], vars_map)) for p in params_list]).encode("utf-8")
            elif body_type == "text":
                if not has_ct:
                    headers["Content-Type"] = "text/plain; charset=utf-8"
                body_bytes = "\n".join(render_template(p["value"], vars_map) for p in params_list).encode("utf-8")
            else:
                if not has_ct:
                    headers["Content-Type"] = "application/json; charset=utf-8"
                obj = {p["key"]: render_template(p["value"], vars_map) for p in params_list}
                body_bytes = json.dumps(obj, ensure_ascii=False).encode("utf-8")

        async with client.request(method, final_url, headers=headers, data=body_bytes) as resp:
            if resp.status >= 400:
                return {"ok": False, "error": f"通知服务返回 HTTP {resp.status}"}
            await resp.read()
            return {"ok": True}

    except asyncio.TimeoutError:
        return {"ok": False, "error": "连接通知服务超时，请稍后重试"}
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "无法连接通知服务，请检查配置或稍后重试"}
    finally:
        if own_session:
            await client.close()


async def send_notification_channel(
    provider_type: str,
    raw_config: Any,
    title: str,
    body: str,
    group: str = DEFAULT_GROUP,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    try:
        cfg = parse_channel_config(provider_type, raw_config)
    except NotificationConfigError as e:
        return redact_notification_error({"ok": False, "error": str(e)}, raw_config)
    raw_res = await _send_raw(provider_type, cfg, title, body, group=group, session=session)
    return redact_notification_error(raw_res, cfg)


async def broadcast_notifications(
    channels: list[dict[str, Any]],
    title: str,
    body: str,
    group: str = DEFAULT_GROUP,
) -> list[dict[str, Any]]:
    enabled = [c for c in channels if c.get("enabled")]
    if not enabled:
        return []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)) as client:
        tasks = [
            send_notification_channel(c["type"], c.get("config") or {}, title, body, group=group, session=client)
            for c in enabled
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
    summary: list[dict[str, Any]] = []
    for ch, res in zip(enabled, results):
        if isinstance(res, Exception):
            item = {"id": ch.get("id"), "name": ch.get("name"), "ok": False, "error": "发送通知异常"}
        else:
            item = {"id": ch.get("id"), "name": ch.get("name"), **res}
        summary.append(item)
    return summary
