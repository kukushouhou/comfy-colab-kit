"""Reverse proxy from the public hostname to ComfyUI behind the Colab tunnel.

Adds Cloudflare Access service-token headers, rewrites Host/Origin so ComfyUI's
origin check passes, proxies WebSockets (/ws), and injects the overlay script
into ComfyUI's index.html.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable, Mapping

import aiohttp
import yarl
from aiohttp import web

from . import __version__
from .config import read_secret_file

log = logging.getLogger("gate.proxy")

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
              "transfer-encoding", "upgrade", "host", "content-length", "content-encoding"}
#: never forward the user's Access credentials to the backend
STRIP_REQ = {"cf-access-jwt-assertion", "cf-access-authenticated-user-email", "cookie", "authorization",
             "cf-connecting-ip", "x-forwarded-for", "cf-ray", "cf-ipcountry", "cf-visitor"}
OVERLAY_TAG = f'<script src="/_gate/static/overlay.js?v={__version__}-multiref" defer></script>'
KIT_INIT_PATH = "/extensions/kit_heartbeat/kit.js"


DEFAULT_BACKEND_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def service_headers(path: str) -> dict[str, str]:
    raw = read_secret_file(path)
    base = {"User-Agent": DEFAULT_BACKEND_UA}
    if not raw:
        return base
    d = json.loads(raw)
    base.update({"CF-Access-Client-Id": d["client_id"], "CF-Access-Client-Secret": d["client_secret"]})
    return base


def inject_overlay(html: str) -> str:
    if OVERLAY_TAG in html:
        return html
    i = html.lower().rfind("</body>")
    return html[:i] + OVERLAY_TAG + html[i:] if i >= 0 else html + OVERLAY_TAG


def is_progress_socket(req: web.Request) -> bool:
    # An automatic reconnect is not a request to extend the idle deadline.
    return (req.path in ("/ws", "/api/ws") and req.headers.get("Upgrade", "").lower() == "websocket"
            and bool(req.query.get("clientId")))


class Proxy:
    def __init__(self, backend_url: str, token_file: str, on_activity: Callable[[], None],
                 on_ws_open: Callable[[], None], on_ws_close: Callable[[], None]):
        self.backend = backend_url.rstrip("/")
        self.token_file = token_file
        self.on_activity, self.on_ws_open, self.on_ws_close = on_activity, on_ws_open, on_ws_close
        self._client: aiohttp.ClientSession | None = None
        self._ws_clients: set[tuple[web.WebSocketResponse, str]] = set()

    async def client(self) -> aiohttp.ClientSession:
        if self._client is None or self._client.closed:
            self._client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=15),
                                                 auto_decompress=True)
        return self._client

    async def close(self) -> None:
        for ws, _ in list(self._ws_clients):
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._client:
            await self._client.close()

    async def close_ws_except(self, is_allowed: Callable[[str], bool]) -> None:
        for ws, skey in list(self._ws_clients):
            if not is_allowed(skey):
                try:
                    await ws.close(code=4423, message=b"private_task_locked")
                except Exception:  # noqa: BLE001
                    pass

    async def clear_comfy_history(self) -> None:
        if not self.backend:
            return
        try:
            c = await self.client()
            h = service_headers(self.token_file)
            h["Origin"] = self.backend
            async with c.post(
                self.backend + "/history",
                headers=h,
                json={"clear": True},
                timeout=aiohttp.ClientTimeout(total=4),
            ):
                pass
        except Exception:  # noqa: BLE001
            pass

    def _headers(self, req: web.Request) -> dict[str, str]:
        boot_asset = req.rel_url.path in ("/", "/index.html", KIT_INIT_PATH)
        cond_hdrs = {"if-none-match", "if-modified-since"} if boot_asset else set()
        h = {k: v for k, v in req.headers.items() if k.lower() not in (HOP_BY_HOP | STRIP_REQ | cond_hdrs)}
        backend_host = self.backend.split("://", 1)[1]
        h["Host"] = backend_host
        h["Origin"] = self.backend  # ComfyUI rejects Host/Origin mismatches
        if "Referer" in h:
            h["Referer"] = h["Referer"].replace(f"https://{req.host}", self.backend).replace(f"http://{req.host}", self.backend)
        # Request only encodings aiohttp can decompress (gzip, deflate, br)
        if any(k.lower() == "accept-encoding" for k in req.headers):
            h["Accept-Encoding"] = "gzip, deflate, br"
        h.update(service_headers(self.token_file))
        ua = req.headers.get("User-Agent", "")
        if not ua or "python" in ua.lower() or "curl" in ua.lower():
            h["User-Agent"] = DEFAULT_BACKEND_UA
        else:
            h["User-Agent"] = ua
        return h

    def _clean_resp_headers(self, raw_headers: Mapping[str, str], client_host: str) -> dict[str, str]:
        headers = {}
        for k, v in raw_headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP or kl == "x-frame-options":
                continue
            # Strip Cloudflare Access service token cookies from backend so client's CF_Authorization cookie isn't clobbered
            if kl == "set-cookie" and any(x in v.lower() for x in ("cf_authorization", "cf_appsession", "cf_clearance")):
                continue
            if kl == "location":
                v = v.replace(self.backend, f"https://{client_host}")
            headers[k] = v
        return headers

    async def probe(self) -> bool:
        try:
            c = await self.client()
            async with c.get(self.backend + "/system_stats", headers=service_headers(self.token_file),
                             timeout=aiohttp.ClientTimeout(total=15)) as r:
                return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def queue_busy(self) -> bool | None:
        try:
            c = await self.client()
            async with c.get(self.backend + "/queue", headers=service_headers(self.token_file),
                             timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status != 200:
                    return None
                q = await r.json()
                if not isinstance(q, dict) or not all(
                    isinstance(q.get(key), list) for key in ("queue_running", "queue_pending")
                ):
                    return None
                return bool(q.get("queue_running") or q.get("queue_pending"))
        except Exception:  # noqa: BLE001
            # A missing queue response does not prove the GPU is idle.
            return None

    async def heartbeat(self, max_session_s: float | None = None) -> None:
        """Tell the Colab-side watchdog that the gate is alive (and sync any extended session limit)."""
        if not self.backend:
            return
        try:
            c = await self.client()
            h = service_headers(self.token_file)
            h["Origin"] = self.backend
            payload = {"max_session_s": float(max_session_s)} if max_session_s and max_session_s > 0 else {}
            async with c.post(self.backend + "/kit/heartbeat", headers=h, json=payload,
                              timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status != 200:
                    log.warning("heartbeat to %s returned %s", self.backend, r.status)
        except Exception as e:  # noqa: BLE001
            log.warning("heartbeat ping failed: %s", e)

    async def pull_runtime_logs(self, comfy_off: int = 0, wd_off: int = 0) -> dict:
        """Fetch incremental ComfyUI + watchdog logs and host RAM/VRAM telemetry via /kit/logs."""
        if not self.backend:
            return {"ok": False, "status": 0, "error": "no_backend"}
        try:
            c = await self.client()
            h = service_headers(self.token_file)
            h["Origin"] = self.backend
            url = f"{self.backend}/kit/logs?comfy_off={int(comfy_off)}&wd_off={int(wd_off)}"
            async with c.get(url, headers=h, timeout=aiohttp.ClientTimeout(total=6)) as r:
                if r.status != 200:
                    return {"ok": False, "status": r.status}
                data = await r.json()
                return data if isinstance(data, dict) else {"ok": False, "status": 500}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": 0, "error": str(e)}

    async def handle(self, req: web.Request, *, session_key: str = "") -> web.StreamResponse:
        if not is_progress_socket(req):
            self.on_activity()
        if req.headers.get("Upgrade", "").lower() == "websocket":
            return await self._ws(req, session_key=session_key)
        c = await self.client()
        # raw_path keeps percent-encoding: the frontend loads /api/userdata/workflows%2Fx.json and ComfyUI's
        # route only matches when %2F stays encoded (rel_url.path_qs would decode it to a 404).
        # Strip the gate-only ?embed=1 flag when forwarding the embedded ComfyUI root page.
        raw_path = req.raw_path
        if req.rel_url.path in ("/", "/index.html") and req.query.get("embed") == "1":
            raw_path = req.rel_url.raw_path
        url = yarl.URL(self.backend + raw_path, encoded=True)
        direct = req.method == "POST" and req.path.rstrip("/") in ("/prompt", "/api/prompt")
        # The gate has already buffered direct prompts. can_read_body becomes
        # false at EOF, but read() still returns the original cached bytes.
        body = await req.read() if direct or req.can_read_body else None
        async with c.request(req.method, url, headers=self._headers(req), data=body, allow_redirects=False) as r:
            ctype = r.headers.get("Content-Type", "")
            headers = self._clean_resp_headers(r.headers, req.host)
            if req.rel_url.path == KIT_INIT_PATH and r.status == 200 and req.method == "GET":
                # A reused VM keeps the earlier kit.init even after a gate upgrade.
                # Patch only our own legacy bootstrap response, never the VM file
                # or the native editor's manual open action.
                body = await r.read()
                if b'name: "kit.init"' in body and b"window.__kitBridge" not in body:
                    body = body.replace(
                        b"await app.loadGraphData(wf, true, true, info.default_workflow);",
                        b"if (window.self !== window.top && window.__kitBridge) return;\n"
                        b"          await app.loadGraphData(wf, true, true, info.default_workflow);", 1,
                    )
            elif req.rel_url.path in ("/", "/index.html") and "text/html" in ctype:
                body = inject_overlay(await r.text()).encode("utf-8")
            else:
                body = None
            if body is not None:
                out_hdrs = {
                    k: v
                    for k, v in headers.items()
                    if k.lower() not in ("etag", "last-modified", "cache-control")
                }
                out_hdrs["Cache-Control"] = "no-store"
                return web.Response(status=r.status, body=body, headers=out_hdrs)
            if direct:
                # Only the small direct receipt is needed to match the current run's outputs.
                return web.Response(status=r.status, body=await r.read(), headers=headers)
            resp = web.StreamResponse(status=r.status, headers=headers)
            await resp.prepare(req)
            async for chunk in r.content.iter_chunked(64 * 1024):
                await resp.write(chunk)
            await resp.write_eof()
            return resp

    async def _ws(self, req: web.Request, *, session_key: str = "") -> web.WebSocketResponse:
        ws_client = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
        await ws_client.prepare(req)
        ws_entry = (ws_client, session_key)
        self._ws_clients.add(ws_entry)
        c = await self.client()
        url = yarl.URL(self.backend.replace("https://", "wss://").replace("http://", "ws://") + req.raw_path,
                       encoded=True)
        self.on_ws_open()
        try:
            # aiohttp builds its own handshake; forwarding the client's Sec-WebSocket-* headers duplicates them
            hdrs = {k: v for k, v in self._headers(req).items() if not k.lower().startswith("sec-websocket")}
            # A tunnel can accept TCP but never answer the upgrade. Limit only
            # the handshake, so the editor can retry even during a long render.
            async with asyncio.timeout(15):
                ws_back = await c.ws_connect(url, headers=hdrs, heartbeat=30, max_msg_size=0)
            try:
                async def pump(src, dst, is_client):
                    first = is_client and is_progress_socket(req)
                    async for msg in src:
                        if is_client:
                            # The native client sends feature_flags on every open.
                            hello = False
                            if first and msg.type == aiohttp.WSMsgType.TEXT:
                                first = False
                                try:
                                    obj = json.loads(msg.data)
                                    hello = isinstance(obj, dict) and obj.get("type") == "feature_flags"
                                except ValueError:
                                    pass  # Non-JSON frames are still proxied unchanged.
                            if not hello:
                                self.on_activity()
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await dst.send_str(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await dst.send_bytes(msg.data)
                        else:
                            break
                tasks = [asyncio.create_task(pump(ws_client, ws_back, True)),
                         asyncio.create_task(pump(ws_back, ws_client, False))]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for t in tasks:
                        t.cancel()
                    # Either side can reset mid-write. The upgrade has already
                    # succeeded, so finish both pumps and close, never send HTTP again.
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await ws_back.close()
        except (aiohttp.ClientError, TimeoutError) as e:
            log.warning("backend ws failed: %s", e)
        finally:
            self._ws_clients.discard(ws_entry)
            self.on_ws_close()
            await ws_client.close()
        return ws_client
