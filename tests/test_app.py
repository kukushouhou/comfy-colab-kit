from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from gate.app import SESSION, build_app
from gate.config import Settings
from gate.profiles import load_profile
from gate.state import State
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parent.parent


async def client(tmp_path, **env):
    s = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "DEFAULT_PROFILE": "tiny",
                           "AGENT_TOKEN_FILE": "", **env})
    prof = {"tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny")}
    app = build_app(s, FakeColab(), prof, run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    return c, app


async def test_wake_page_and_api(tmp_path):
    c, app = await client(tmp_path)
    try:
        r = await c.get("/")
        assert r.status == 200 and "Comfy Colab Kit" in await r.text()
        r = await c.get("/_gate/profiles")
        assert (await r.json())["profiles"][0]["id"] == "tiny"
        r = await c.post("/_gate/wake", json={"profile": "tiny"})
        assert r.status == 202
        r2 = await c.post("/_gate/wake", json={})
        assert r2.status == 200 and (await r2.json())["joined"] is True
        r = await c.post("/_gate/wake", json={"profile": "nope"})
        assert r.status in (200, 404)
        r = await c.get("/api/queue")
        assert r.status in (503, 502)
        r = await c.get("/_gate/healthz")
        assert r.status == 200
    finally:
        await c.close()


async def test_requires_access_when_auth_enabled(tmp_path):
    s = Settings.from_env({"CF_ACCESS_TEAM_DOMAIN": "t.cloudflareaccess.com", "CF_ACCESS_AUD": "x",
                           "STATE_DIR": str(tmp_path)})
    app = build_app(s, FakeColab(), {"tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny")},
                    run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        assert (await c.get("/_gate/status")).status == 401
        assert (await c.post("/_gate/wake")).status == 401
        assert (await c.get("/_gate/healthz")).status == 200
        assert (await c.get("/_gate/static/overlay.js")).status == 200
    finally:
        await c.close()


async def test_stop_endpoint(tmp_path):
    c, app = await client(tmp_path)
    try:
        await c.post("/_gate/wake", json={})
        sess = app[SESSION]
        import asyncio
        for _ in range(200):
            if sess.machine.state == State.READY:
                break
            await asyncio.sleep(0.01)
        r = await c.post("/_gate/stop")
        assert (await r.json())["state"] == "sleeping"
    finally:
        await c.close()


async def test_events_sse_replays_logs_and_progress(tmp_path):
    c, app = await client(tmp_path)
    try:
        sess = app[SESSION]
        sess.progress = {"download": {"bytes_done": 100, "bytes_total": 200}}
        sess.bus.publish("log", "historical line 1")
        sess.bus.publish("log", "historical line 2")

        res = await c.get("/_gate/events")
        assert res.status == 200
        body = b""
        for _ in range(10):
            chunk = await res.content.read(1024)
            body += chunk
            if b"historical line 2" in body and b"bytes_done" in body:
                break
        assert b"historical line 1" in body
        assert b"historical line 2" in body
        assert b"bytes_done" in body
    finally:
        await c.close()


async def test_wake_page_inlines_initial_data(tmp_path):
    c, app = await client(tmp_path)
    try:
        r = await c.get("/")
        assert r.status == 200
        text = await r.text()
        assert "window.__INIT__" in text
        assert '"profiles":' in text
        assert '"status":' in text
    finally:
        await c.close()


async def test_client_deduplication_by_cid(tmp_path):
    c, app = await client(tmp_path)
    sess = app[SESSION]
    try:
        r1 = await c.get("/_gate/events?cid=tab-1")
        assert sess.open_clients == 1
        r2 = await c.get("/_gate/events?cid=tab-1")
        assert sess.open_clients == 1

        r3 = await c.get("/_gate/events?cid=tab-2")
        assert sess.open_clients == 2

        r1.close()
        assert sess.open_clients == 2
        r2.close()
        import asyncio
        for _ in range(75):
            if sess.open_clients == 1:
                break
            await asyncio.sleep(0.02)
        assert sess.open_clients == 1
    finally:
        await c.close()


async def test_robots_txt_and_crawler_blocking(tmp_path):
    c, app = await client(tmp_path)
    try:
        r = await c.get("/robots.txt")
        assert r.status == 200
        text = await r.text()
        assert "User-agent: *" in text
        assert "Disallow: /" in text
        assert "noindex" in r.headers.get("X-Robots-Tag", "")

        r = await c.get("/")
        assert r.headers.get("X-Robots-Tag") == "noindex, nofollow, noarchive, nosnippet"

        r_bot = await c.get("/", headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"})
        assert r_bot.status == 403
        assert "forbidden" in (await r_bot.text()).lower()
    finally:
        await c.close()


async def test_mcp_endpoint(tmp_path):
    c, app = await client(tmp_path)
    try:
        r = await c.get("/mcp")
        assert r.status == 200
        info = await r.json()
        assert info["name"] == "comfy-colab-kit"

        r = await c.post("/_gate/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert r.status == 200
        init_res = await r.json()
        assert init_res["result"]["serverInfo"]["name"] == "comfy-colab-kit"

        r = await c.post("/_gate/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert r.status == 200
        tools_res = await r.json()
        tool_names = [t["name"] for t in tools_res["result"]["tools"]]
        assert "gate_status" in tool_names
        assert "gate_wake" in tool_names
        assert "gate_stop" in tool_names

        r = await c.post("/_gate/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gate_status"}})
        assert r.status == 200
        call_res = await r.json()
        assert "state" in call_res["result"]["content"][0]["text"]
    finally:
        await c.close()


async def test_stop_restricted_to_initiator_and_owner(tmp_path):
    # Mode A (collaborative): non-owners can wake, but only the initiator or owner can stop
    c, app = await client(tmp_path, OWNER_ONLY_CONTROL="false", OWNER_EMAILS="boss@example.com")
    try:
        # Wake from IP 1.1.1.1
        r = await c.post("/_gate/wake", json={}, headers={"CF-Connecting-IP": "1.1.1.1"})
        assert r.status == 202

        sess = app[SESSION]
        import asyncio
        for _ in range(200):
            if sess.machine.state == State.READY:
                break
            await asyncio.sleep(0.01)

        # Another user from IP 2.2.2.2 checks status: can_stop is False
        r = await c.get("/_gate/status", headers={"CF-Connecting-IP": "2.2.2.2"})
        status_data = await r.json()
        assert status_data["can_stop"] is False
        assert status_data["you"]["can_stop"] is False

        # Another user from IP 2.2.2.2 attempts stop: 403 Forbidden
        r = await c.post("/_gate/stop", headers={"CF-Connecting-IP": "2.2.2.2"})
        assert r.status == 403
        err_data = await r.json()
        assert err_data["error"] == "not_initiator"

        # Initiator from IP 1.1.1.1 checks status: can_stop is True
        r = await c.get("/_gate/status", headers={"CF-Connecting-IP": "1.1.1.1"})
        assert (await r.json())["can_stop"] is True

        # Initiator from IP 1.1.1.1 calls stop: 200 OK
        r = await c.post("/_gate/stop", headers={"CF-Connecting-IP": "1.1.1.1"})
        assert r.status == 200
        assert (await r.json())["state"] == "sleeping"
    finally:
        await c.close()


async def test_owner_only_control_mode(tmp_path):
    # Mode where only owner can wake AND only owner can stop
    c, app = await client(tmp_path, OWNER_ONLY_CONTROL="true", OWNER_EMAILS="boss@example.com")
    try:
        # Non-owner checks status: can_wake and can_stop are False, cu and woken_by are null
        r = await c.get("/_gate/status", headers={"CF-Connecting-IP": "2.2.2.2"})
        status_data = await r.json()
        assert status_data["can_wake"] is False
        assert status_data["can_stop"] is False
        assert status_data["cu"] is None
        assert status_data["woken_by"] is None

        # Wake page initial data also masks cu and woken_by for non-owner
        r_page = await c.get("/", headers={"CF-Connecting-IP": "2.2.2.2"})
        page_html = await r_page.text()
        assert '"cu": null' in page_html or '"cu":null' in page_html
        assert '"woken_by": null' in page_html or '"woken_by":null' in page_html

        # Non-owner attempts wake: 403 owner_only
        r = await c.post("/_gate/wake", json={}, headers={"CF-Connecting-IP": "2.2.2.2"})
        assert r.status == 403
        assert (await r.json())["error"] == "owner_only"
    finally:
        await c.close()


async def test_in_place_hot_switch_keeps_gpu_and_estimates_shared_weights(tmp_path):
    import asyncio
    from gate.profiles import load_all

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "minimax-h3-image-heretic-w4a8",
        "AGENT_TOKEN_FILE": "",
    })
    profs, errs = load_all(s.profiles, ROOT)
    assert not errs
    colab = FakeColab()
    app = build_app(s, colab, profs, run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.post("/_gate/wake", json={"profile": "minimax-h3-image-heretic-w4a8", "accelerator": "L4"})
        assert r.status == 202
        sess = app[SESSION]
        for _ in range(200):
            if sess.machine.state == State.READY:
                break
            await asyncio.sleep(0.01)
        assert sess.machine.state == State.READY
        assert sess.active_accelerator == "L4"
        orig_started = sess.machine.session_started
        new_calls_before = [x for x in colab.calls if x.startswith("new:")]
        stop_calls_before = [x for x in colab.calls if x.startswith("stop:")]

        # 1. Preview shared-weight reuse when switching L4 H3-Image Heretic -> H3-Video Heretic W4A8
        rp = await c.get("/_gate/switch/preview?profile=minimax-h3-video-heretic-w4a8")
        assert rp.status == 200
        pv = await rp.json()
        assert pv["shared_gb"] == 24.55
        assert pv["download_gb"] == 14.94
        assert pv["vram_warning"] == ""

        # 2. Preview VRAM warning when switching L4 -> BF16 80G+ tier
        rp_warn = await c.get("/_gate/switch/preview?profile=minimax-h3-image-heretic-bf16")
        assert rp_warn.status == 200
        pv_warn = await rp_warn.json()
        assert "L4" in pv_warn["vram_warning"] and "80 GB" in pv_warn["vram_warning"]

        # 3. Preview G4-only NVFP4 warning on L4
        rp_nv = await c.get("/_gate/switch/preview?profile=minimax-h3-image-heretic-nvfp4")
        assert rp_nv.status == 200
        assert "G4" in (await rp_nv.json())["vram_warning"]

        # 4. Execute in-place hot switch -> keeps GPU (zero stop/new calls!)
        rsw = await c.post("/_gate/switch", json={"profile": "minimax-h3-video-heretic-w4a8"})
        assert rsw.status == 202
        sw_body = await rsw.json()
        assert sw_body["mode"] == "in_place"
        assert sw_body["profile"] == "minimax-h3-video-heretic-w4a8"

        for _ in range(200):
            if sess.machine.state == State.READY and sess.machine.profile == "minimax-h3-video-heretic-w4a8":
                break
            await asyncio.sleep(0.01)
        assert sess.machine.state == State.READY
        assert sess.machine.profile == "minimax-h3-video-heretic-w4a8"
        assert sess.active_accelerator == "L4"
        assert sess.machine.session_started == orig_started
        assert [x for x in colab.calls if x.startswith("new:")] == new_calls_before
        assert [x for x in colab.calls if x.startswith("stop:")] == stop_calls_before

        # 5. Verify boot_timeout does NOT kill an old session (> boot_timeout_min) during a fresh in-place switch
        from gate import stopper
        from gate.config import AutoStop
        cfg = AutoStop(boot_timeout_min=20, max_session_hours=6.0)
        d_ok = stopper.evaluate(cfg, stopper.Snapshot(
            now=4000.0, state=State.INSTALLING, state_since=3990.0,
            session_started=1000.0, boot_started=3980.0,
            last_activity=3980.0, queue_busy=False, open_clients=1,
            clients_zero_since=None, extends_used=0, cu_today=0.0, cu_month=0.0, cu_balance=100.0,
        ))
        assert d_ok.stop is False
        d_timeout = stopper.evaluate(cfg, stopper.Snapshot(
            now=6000.0, state=State.SWITCHING, state_since=4000.0,
            session_started=1000.0, boot_started=4000.0,
            last_activity=5900.0, queue_busy=False, open_clients=1,
            clients_zero_since=None, extends_used=0, cu_today=0.0, cu_month=0.0, cu_balance=100.0,
        ))
        assert d_timeout.stop is True and d_timeout.reason == "boot_timeout"

        # 6. Verify concurrent switch while SWITCHING is rejected with 409 switch_in_progress
        sess.machine.to(State.SWITCHING, "busy switch")
        r_dup = await c.post("/_gate/switch", json={"profile": "moss-image"})
        assert r_dup.status == 409
        assert (await r_dup.json())["error"] == "switch_in_progress"
    finally:
        await c.close()


