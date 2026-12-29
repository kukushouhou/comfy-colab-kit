import gzip
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import brotli
import pytest

from gate.proxy import KIT_INIT_PATH, OVERLAY_TAG, Proxy


async def test_reattached_vm_legacy_bootstrap_yields_to_the_embedded_studio():
    from tests.test_setup_helpers import setup
    current = setup.KIT_JS
    legacy = "\n".join(s for s in current.splitlines() if "window.__kitBridge" not in s)
    backend = web.Application()

    async def script(request):
        assert "If-None-Match" not in request.headers
        return web.Response(text=current if "current" in request.query else legacy,
                            content_type="application/javascript", headers={"ETag": "old"})

    backend.router.add_get(KIT_INIT_PATH, script)
    async with TestServer(backend) as server:
        proxy = Proxy(str(server.make_url("/")).rstrip("/"), "", lambda: None, lambda: None, lambda: None)
        gate = web.Application()
        gate.router.add_get(KIT_INIT_PATH, proxy.handle)
        try:
            async with TestClient(TestServer(gate)) as client:
                response = await client.get(KIT_INIT_PATH, headers={"If-None-Match": "old"})
                text = await response.text()
                assert text.index("window.__kitBridge") < text.index("await app.loadGraphData")
                assert response.headers["Cache-Control"] == "no-store" and "ETag" not in response.headers
                assert response.content_type == "application/javascript"
                assert await (await client.get(KIT_INIT_PATH + "?current")).text() == current
        finally:
            await proxy.close()


async def test_proxy_headers_rewrites_accept_encoding():
    p = Proxy("https://comfy-colab.example.com", "/nonexistent", lambda: None, lambda: None, lambda: None)
    # mock request with Accept-Encoding: gzip, deflate, br, zstd
    req = aiohttp.test_utils.make_mocked_request(
        "GET", "/index.html",
        headers={"Accept-Encoding": "gzip, deflate, br, zstd", "Host": "comfy.example.com"}
    )
    h = p._headers(req)
    assert h["Host"] == "comfy-colab.example.com"
    assert h["Accept-Encoding"] == "gzip, deflate, br"


async def test_proxy_decompresses_brotli_html_and_injects_overlay():
    raw_html = b"<html><head><title>ComfyUI</title></head><body><h1>Hello</h1></body></html>"
    compressed_br = brotli.compress(raw_html)

    backend = web.Application()

    async def handle_root(req: web.Request) -> web.Response:
        return web.Response(
            body=compressed_br,
            status=200,
            content_type="text/html",
            headers={"Content-Encoding": "br"}
        )

    backend.router.add_get("/", handle_root)
    backend.router.add_get("/index.html", handle_root)

    server = TestServer(backend)
    await server.start_server()

    try:
        p = Proxy(f"http://127.0.0.1:{server.port}", "/nonexistent", lambda: None, lambda: None, lambda: None)
        gate_app = web.Application()

        async def gate_handler(req: web.Request):
            return await p.handle(req)

        gate_app.router.add_get("/", gate_handler)
        gate_app.router.add_get("/index.html", gate_handler)

        client = TestClient(TestServer(gate_app))
        await client.start_server()
        try:
            res = await client.get("/", headers={"Accept-Encoding": "gzip, deflate, br"})
            assert res.status == 200
            text = await res.text()
            assert OVERLAY_TAG in text
            assert "<h1>Hello</h1>" in text
            assert "Content-Encoding" not in res.headers
        finally:
            await client.close()
            await p.close()
    finally:
        await server.close()


async def test_proxy_decompresses_brotli_stream_asset():
    raw_json = b'{"status": "ok", "items": [1, 2, 3]}'
    compressed_br = brotli.compress(raw_json)

    backend = web.Application()

    async def handle_api(req: web.Request) -> web.Response:
        return web.Response(
            body=compressed_br,
            status=200,
            content_type="application/json",
            headers={"Content-Encoding": "br"}
        )

    backend.router.add_get("/api/test", handle_api)

    server = TestServer(backend)
    await server.start_server()

    try:
        p = Proxy(f"http://127.0.0.1:{server.port}", "/nonexistent", lambda: None, lambda: None, lambda: None)
        gate_app = web.Application()

        async def gate_handler(req: web.Request):
            return await p.handle(req)

        gate_app.router.add_get("/api/test", gate_handler)

        client = TestClient(TestServer(gate_app))
        await client.start_server()
        try:
            res = await client.get("/api/test", headers={"Accept-Encoding": "gzip, deflate, br"})
            assert res.status == 200
            body = await res.read()
            assert body == raw_json
            assert "Content-Encoding" not in res.headers
        finally:
            await client.close()
            await p.close()
    finally:
        await server.close()


async def test_proxy_strips_cf_authorization_cookie_and_rewrites_location():
    backend = web.Application()
    port_holder: dict[str, int | None] = {"port": None}

    async def handle_redirect(req: web.Request) -> web.Response:
        resp = web.Response(status=302)
        resp.headers["Location"] = f"http://127.0.0.1:{port_holder['port']}/somewhere"
        resp.headers.add("Set-Cookie", "CF_Authorization=corrupted_jwt; Path=/; HttpOnly")
        resp.headers.add("Set-Cookie", "valid_cookie=hello; Path=/")
        return resp

    backend.router.add_get("/login_test", handle_redirect)
    server = TestServer(backend)
    await server.start_server()
    port_holder["port"] = server.port

    try:
        p = Proxy(f"http://127.0.0.1:{server.port}", "/nonexistent", lambda: None, lambda: None, lambda: None)
        gate_app = web.Application()

        async def gate_handler(req: web.Request):
            return await p.handle(req)

        gate_app.router.add_get("/login_test", gate_handler)
        client = TestClient(TestServer(gate_app))
        await client.start_server()
        try:
            res = await client.get("/login_test", allow_redirects=False)
            assert res.status == 302
            # Location must be rewritten to client host
            assert res.headers["Location"] == f"https://{client.host}:{client.port}/somewhere"
            # Set-Cookie for CF_Authorization must be completely stripped
            set_cookies = res.headers.getall("Set-Cookie", [])
            assert not any("CF_Authorization" in c for c in set_cookies)
            # Other valid cookies must be preserved
            assert any("valid_cookie" in c for c in set_cookies)
        finally:
            await client.close()
            await p.close()
    finally:
        await server.close()


async def test_proxy_multipart_image_upload():
    backend = web.Application()

    async def handle_upload(req: web.Request) -> web.Response:
        post = await req.post()
        img = post.get("image")
        subfolder = post.get("subfolder", "")
        content = img.file.read() if hasattr(img, "file") else b""
        return web.json_response({
            "name": getattr(img, "filename", "unnamed.png"),
            "subfolder": subfolder,
            "type": "input",
            "size": len(content),
            "origin": req.headers.get("Origin"),
        })

    backend.router.add_post("/upload/image", handle_upload)
    server = TestServer(backend)
    await server.start_server()

    try:
        p = Proxy(f"http://127.0.0.1:{server.port}", "/nonexistent", lambda: None, lambda: None, lambda: None)
        gate_app = web.Application()

        async def gate_handler(req: web.Request):
            return await p.handle(req)

        gate_app.router.add_post("/upload/image", gate_handler)
        client = TestClient(TestServer(gate_app))
        await client.start_server()
        try:
            data = aiohttp.FormData()
            data.add_field("image", b"\x89PNG\r\n\x1a\nfakeimagebytes", filename="ref.png", content_type="image/png")
            data.add_field("subfolder", "")
            data.add_field("type", "input")
            res = await client.post("/upload/image", data=data)
            assert res.status == 200
            res_json = await res.json()
            assert res_json["name"] == "ref.png"
            assert res_json["size"] == 22
            assert res_json["origin"] == f"http://127.0.0.1:{server.port}"
        finally:
            await client.close()
            await p.close()
    finally:
        await server.close()


async def test_proxy_prevents_304_stale_overlay_on_root_embed_while_preserving_asset_304():
    backend = web.Application()

    async def handle_root(req: web.Request) -> web.Response:
        if req.headers.get("If-None-Match") == '"comfy-etag-1"' or req.headers.get("If-Modified-Since"):
            return web.Response(status=304)
        return web.Response(
            text="<html><body><div>ComfyUI</div></body></html>",
            content_type="text/html",
            headers={"ETag": '"comfy-etag-1"', "Last-Modified": "Wed, 21 Oct 2026 07:28:00 GMT"},
        )

    async def handle_js(req: web.Request) -> web.Response:
        if req.headers.get("If-None-Match") == '"asset-etag"':
            return web.Response(status=304)
        return web.Response(text="console.log(1);", content_type="application/javascript", headers={"ETag": '"asset-etag"'})

    backend.router.add_get("/", handle_root)
    backend.router.add_get("/assets/app.js", handle_js)
    server = TestServer(backend)
    await server.start_server()

    try:
        p = Proxy(f"http://127.0.0.1:{server.port}", "/nonexistent", lambda: None, lambda: None, lambda: None)
        gate_app = web.Application()
        gate_app.router.add_get("/", p.handle)
        gate_app.router.add_get("/assets/app.js", p.handle)
        client = TestClient(TestServer(gate_app))
        await client.start_server()
        try:
            res = await client.get(
                "/?embed=1&kv=0.7.5",
                headers={"If-None-Match": '"comfy-etag-1"', "If-Modified-Since": "Wed, 21 Oct 2026 07:28:00 GMT"},
            )
            assert res.status == 200
            assert OVERLAY_TAG in (await res.text())
            assert res.headers.get("Cache-Control") == "no-store"
            assert "ETag" not in res.headers
            assert "Last-Modified" not in res.headers

            js_res = await client.get("/assets/app.js", headers={"If-None-Match": '"asset-etag"'})
            assert js_res.status == 304
        finally:
            await client.close()
            await p.close()
    finally:
        await server.close()


