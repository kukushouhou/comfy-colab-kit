import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gate.app import SESSION, build_app
from gate.colab import ColabError, parse_nvidia_smi_vram, parse_usage_info
from gate.config import Settings
from gate.notify import (
    BARK_SOUNDS,
    NotificationConfigError,
    dingtalk_signed_url,
    feishu_sign,
    list_provider_definitions,
    parse_channel_config,
    redact_notification_error,
    send_notification_channel,
    serverchan_endpoint,
)
from gate.profiles import load_profile
from gate.state import State
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parent.parent


async def wait_for(pred, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise TimeoutError("condition timed out")
        await asyncio.sleep(0.01)


def _make_profiles():
    return {
        "tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny"),
        "minimax-h3-image": load_profile(ROOT / "profiles/examples/minimax-h3-image"),
    }


def test_parse_usage_info_and_nvidia_smi_vram():
    raw = json.dumps({
        "currentBalance": 84.6,
        "consumptionRate": 9.4,
        "eligibleGpus": ["B200", "H100", "G4", "A100", "L4", "T4"],
    })
    parsed = parse_usage_info(raw)
    assert parsed["balance"] == pytest.approx(84.6)
    assert parsed["consumption_rate"] == pytest.approx(9.4)
    assert parsed["eligible_gpus"] == ["B200", "H100", "G4", "A100", "L4", "T4"]

    txt = "Current Balance: 42.5 CU\nConsumption Rate: 1.71 CU/h\nEligible GPUs: L4, G4, H200\n"
    parsed2 = parse_usage_info(txt)
    assert parsed2["balance"] == pytest.approx(42.5)
    assert parsed2["consumption_rate"] == pytest.approx(1.71)
    assert parsed2["eligible_gpus"] == ["L4", "G4", "H200"]

    assert parse_nvidia_smi_vram("NVIDIA L4, 23034 MiB") == ("L4", "24 GB")
    assert parse_nvidia_smi_vram("NVIDIA RTX PRO 6000 Blackwell, 98304 MiB") == ("G4", "96 GB")
    assert parse_nvidia_smi_vram("NVIDIA B200, 184320 MiB") == ("B200", "180 GB")
    assert parse_nvidia_smi_vram("not a csv line") is None


async def test_ordered_queue_strictly_skips_disabled_t4_and_loops_back_to_head(tmp_path):
    class RoundTwoColab(FakeColab):
        def __init__(self):
            super().__init__()
            self.attempt_count = 0

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            self.attempt_count += 1
            # Fail all attempts in Round 1 (L4 x1, G4 x1 -> 2 attempts), succeed on Round 2 head (L4)
            if self.attempt_count <= 2:
                raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "minimax-h3-image",
        "COLAB_ALLOC_RETRIES": "1",
        "COLAB_ALLOC_BACKOFF_S": "0",
        "COLAB_LOOP_COOLDOWN_S": "0.02",
    })
    colab = RoundTwoColab()
    app = build_app(s, colab, _make_profiles(), run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.post("/_gate/wake", json={
            "profile": "minimax-h3-image",
            "accelerators": ["L4", "G4"],
            "loop_until_allocated": True,
        })
        assert r.status == 202
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)
        new_calls = [x for x in colab.calls if x.startswith("new:")]
        # T4, A100, H100 must NEVER be touched; Round 1 tries L4 -> G4, then loops back to head L4!
        assert new_calls == ["new:comfy:L4", "new:comfy:G4", "new:comfy:L4"]
        assert sess.status()["accelerator"] == "L4"
        hist = sess.status()["hunt"]["history"]
        assert not any(h["gpu"] == "LOOP" for h in hist)
        assert hist[0]["state"] == "allocated" and hist[0]["gpu"] == "L4" and hist[0]["round"] == 2
    finally:
        await c.close()


async def test_live_hot_update_aborts_unchecked_gpu_and_switches_profile_mid_hunt(tmp_path):
    g4_started = asyncio.Event()
    a100_gate = asyncio.Event()

    class HotSwitchColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            if accelerator == "G4":
                g4_started.set()
                await asyncio.sleep(30)  # Will be aborted immediately when user unchecks G4!
            if accelerator == "A100":
                await a100_gate.wait()
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "minimax-h3-image",
        "COLAB_ALLOC_RETRIES": "1",
        "COLAB_ALLOC_BACKOFF_S": "0",
    })
    colab = HotSwitchColab()
    app = build_app(s, colab, _make_profiles(), run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.post("/_gate/wake", json={
            "profile": "minimax-h3-image",
            "accelerators": ["G4", "A100"],
        })
        assert r.status == 202
        await asyncio.wait_for(g4_started.wait(), timeout=2.0)

        # Hot-disable G4 (currently in-flight!) and hot-switch target profile to "tiny"
        rq = await c.post("/_gate/wake/queue", json={
            "profile": "tiny",
            "accelerators": ["A100", "L4"],
        })
        assert rq.status == 200
        sess = app[SESSION]
        await wait_for(lambda: "new:comfy:A100" in colab.calls)
        a100_gate.set()
        await wait_for(lambda: sess.machine.state == State.READY)

        st = sess.status()
        assert st["profile"] == "tiny"
        assert st["accelerator"] == "A100"
        assert any(h["gpu"] == "G4" and h["state"] == "skipped" for h in st["hunt"]["history"])
    finally:
        await c.close()


async def test_dynamic_future_gpu_discovery_and_vram_learning(tmp_path):
    class FutureGpuColab(FakeColab):
        def __init__(self):
            super().__init__(lines=[
                "KIT_STAGE bootstrap start",
                "NVIDIA B200, 184320 MiB",
                "KIT_STAGE bootstrap done 1.0",
                'KIT_READY {"total_s": 2}',
            ])

        async def usage_info(self):
            return {
                "balance": 120.5,
                "consumption_rate": 24.5,
                "eligible_gpus": ["B200", "H100", "G4", "A100", "L4"],
            }

    s = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "DEFAULT_PROFILE": "tiny"})
    colab = FutureGpuColab()
    app = build_app(s, colab, _make_profiles(), run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        rf = await c.post("/_gate/gpus/refresh")
        assert rf.status == 200
        gpu_ids = [g["id"] for g in (await rf.json())["gpus"]]
        assert "B200" in gpu_ids

        # Unknown BOGUS still rejected
        bad = await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["BOGUS"]})
        assert bad.status == 400

        # Dynamically discovered B200 is accepted and learns 180 GB VRAM from nvidia-smi!
        ok = await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["B200"]})
        assert ok.status == 202
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)
        st = sess.status()
        assert st["accelerator"] == "B200"
        assert st["cu"]["balance"] == pytest.approx(120.5)
        assert st["cu"]["per_hour"] == pytest.approx(24.5)
        b200_entry = next(g for g in st["gpus"] if g["id"] == "B200")
        assert b200_entry["vram"] == "180 GB"
        saved_specs = json.loads((tmp_path / "gpu_specs.json").read_text(encoding="utf-8"))
        assert saved_specs["B200"] == "180 GB"
    finally:
        await c.close()


async def test_all_10_notification_providers_redaction_and_event_triggers(tmp_path):
    received: list[dict] = []

    async def mock_receiver(req: web.Request) -> web.Response:
        raw_body = (await req.read()).decode("utf-8", errors="replace")
        received.append({
            "method": req.method,
            "path": req.path,
            "query": dict(req.query),
            "headers": dict(req.headers),
            "body": raw_body,
        })
        p = req.path
        if "/bark_echo_fail/" in p:
            return web.json_response({"code": 400, "message": f"invalid key at {req.url}"}, status=400)
        if "/bark/" in p:
            return web.json_response({"code": 200, "message": "success"})
        if p.startswith("/ntfy"):
            return web.json_response({"id": "ntfy-msg-1"})
        if p.endswith("/message"):
            return web.json_response({"id": 77})
        if "/bot" in p and p.endswith("/sendMessage"):
            return web.json_response({"ok": True})
        if p.startswith("/wecom") or p.startswith("/dingtalk"):
            return web.json_response({"errcode": 0, "errmsg": "ok"})
        if p.startswith("/feishu"):
            return web.json_response({"code": 0, "msg": "success"})
        return web.json_response({"ok": True})

    recv_app = web.Application()
    recv_app.router.add_route("*", "/{tail:.*}", mock_receiver)
    recv_srv = TestServer(recv_app)
    await recv_srv.start_server()
    base = f"http://127.0.0.1:{recv_srv.port}"

    try:
        assert len(list_provider_definitions()) == 10
        assert len(BARK_SOUNDS) == 32
        assert serverchan_endpoint("SCT12345Txyz") == "https://sctapi.ftqq.com/SCT12345Txyz.send"
        assert serverchan_endpoint("sctp9981tabc") == "https://9981.push.ft07.com/send/sctp9981tabc.send"
        assert "sign=" in dingtalk_signed_url("https://oapi.dingtalk.com/robot/send?access_token=abc", "SEC123", ts_ms=1700000000000)
        assert len(feishu_sign("FEISHU_SEC", "1700000000")) > 10

        with pytest.raises(NotificationConfigError):
            parse_channel_config("serverchan", {"sendKey": "BADKEY"})

        # Secret redaction check
        secret_cfg = {"url": f"{base}/bark_echo_fail/SUPER_SECRET_KEY_999"}
        red = redact_notification_error({"ok": False, "error": f"Failed calling {base}/bark_echo_fail/SUPER_SECRET_KEY_999"}, secret_cfg)
        assert not red["ok"]
        assert "SUPER_SECRET_KEY_999" not in red["error"]
        assert "[已隐藏]" in red["error"]

        # Test direct delivery across local mock endpoints (bark, ntfy, gotify, telegram, wecom, dingtalk, feishu, custom-http)
        cases = [
            ("bark", {"url": f"{base}/bark/DEVKEY123", "sound": "bell", "level": "timeSensitive"}),
            ("ntfy", {"serverUrl": f"{base}/ntfy", "topic": "gpu-ready", "token": "ntfy_tok_123"}),
            ("gotify", {"serverUrl": f"{base}/gotify", "token": "gotify_tok_123", "priority": 8}),
            ("telegram", {"botToken": "123456:ABCDEF_ghijk", "chatId": "-100999", "apiBaseUrl": base}),
            ("wecom", {"webhookUrl": f"{base}/wecom?key=wc_secret"}),
            ("dingtalk", {"webhookUrl": f"{base}/dingtalk?access_token=dt_tok", "secret": "DT_SEC_123"}),
            ("feishu", {"webhookUrl": f"{base}/feishu/hook123", "secret": "FS_SEC_123"}),
            ("custom-http", {
                "method": "POST",
                "url": f"{base}/custom",
                "bodyType": "json",
                "bodyTemplate": '{"headline":"{{title}}","detail":"{{body}}","app":"{{appName}}"}',
                "parameters": [],
                "queryParams": [{"key": "src", "value": "{{group}}"}],
                "headers": [{"key": "X-Custom-Auth", "value": "tok_custom"}],
            }),
        ]
        for ptype, pcfg in cases:
            res = await send_notification_channel(ptype, pcfg, "抢到 G4", "实例已启动")
            assert res == {"ok": True}, f"{ptype} failed: {res}"

        custom_req = next(r for r in received if r["path"] == "/custom")
        assert json.loads(custom_req["body"])["headline"] == "抢到 G4"
        assert custom_req["query"]["src"] == "Comfy Colab Kit"
        assert custom_req["headers"]["X-Custom-Auth"] == "tok_custom"

        # Test Gate HTTP Notification CRUD + automatic allocation & ready push trigger!
        received.clear()
        s = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "DEFAULT_PROFILE": "tiny"})
        app = build_app(s, FakeColab(), _make_profiles(), run_background=False)
        c = TestClient(TestServer(app))
        await c.start_server()
        try:
            st_res = await c.get("/_gate/notifications/settings")
            assert st_res.status == 200
            assert len((await st_res.json())["providers"]) == 10

            cr = await c.post("/_gate/notifications/channels", json={
                "name": "我的 iPhone",
                "type": "bark",
                "enabled": True,
                "config": {"url": f"{base}/bark/MY_IPHONE_KEY", "sound": "bell"},
            })
            assert cr.status == 201
            ch_id = (await cr.json())["id"]

            tr = await c.post(f"/_gate/notifications/channels/{ch_id}/test")
            assert tr.status == 200 and (await tr.json())["ok"] is True
            assert len(received) == 1

            # Wake session -> should fire both "allocated" and "ready" push notifications automatically!
            received.clear()
            await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["L4"]})
            sess = app[SESSION]
            await wait_for(lambda: sess.machine.state == State.READY)
            await wait_for(lambda: len(received) >= 2)
            bodies = [json.loads(r["body"])["title"] for r in received]
            assert any("已抢到 Colab L4 实例" in t for t in bodies)
            assert any("ComfyUI 已就绪" in t for t in bodies)

            dl = await c.delete(f"/_gate/notifications/channels/{ch_id}")
            assert dl.status == 200
        finally:
            await c.close()
    finally:
        await recv_srv.close()


async def test_fast_503_skips_redundant_sessions_probe_and_progressive_cooldown(tmp_path):
    """503 capacity errors must skip `colab sessions`, try each GPU once per round,
    scale progressive cooldown across rounds, and stop immediately on anti-abuse blocks."""
    class ProgressiveColab(FakeColab):
        def __init__(self):
            super().__init__()
            self.new_count = 0

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}:to={timeout}")
            self.new_count += 1
            # Fail 3 rounds of [L4, G4] (6 attempts) with fast 503, succeed on Round 4 L4
            if self.new_count <= 6:
                raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
        "COLAB_LOOP_COOLDOWN_S": "0.02",
    })
    assert s.colab_alloc_retries == 1
    assert s.colab_alloc_timeout_s == 95

    colab = ProgressiveColab()
    app = build_app(s, colab, _make_profiles(), run_background=False)
    sess = app[SESSION]
    await sess.wake("tiny", accelerators=["L4", "G4"], loop_until_allocated=True)
    await wait_for(lambda: sess.machine.state == State.READY)

    # Initial sessions() check ran once at start of _allocate_vm; NO extra sessions() ran on any of the six 503 failures!
    assert colab.calls.count("sessions") == 1
    new_calls = [x for x in colab.calls if x.startswith("new:")]
    assert new_calls == [
        "new:comfy:L4:to=95",
        "new:comfy:G4:to=95",
        "new:comfy:L4:to=95",
        "new:comfy:G4:to=95",
        "new:comfy:L4:to=95",
        "new:comfy:G4:to=95",
        "new:comfy:L4:to=95",
    ]
    hist = sess.status()["hunt"]["history"]
    loop_entries = [h for h in hist if h["gpu"] == "LOOP"]
    # Multi-GPU queues (>= 2 GPUs) skip the redundant end-of-round 30s loop cooldown row
    assert len(loop_entries) == 0

    # Single-GPU queues (1 GPU) retain the inter-round LOOP cooldown entry
    class SingleGpuColab(FakeColab):
        def __init__(self):
            super().__init__()
            self.n = 0

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.n += 1
            if self.n == 1:
                raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    s1 = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "single"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
        "COLAB_LOOP_COOLDOWN_S": "0.02",
    })
    app1 = build_app(s1, SingleGpuColab(), _make_profiles(), run_background=False)
    sess1 = app1[SESSION]
    await sess1.wake("tiny", accelerators=["A100"], loop_until_allocated=True)
    await wait_for(lambda: sess1.machine.state == State.READY)
    assert any(h["gpu"] == "LOOP" and h["state"] == "loop" for h in sess1.status()["hunt"]["history"])

    # Also verify anti-abuse block message halts immediately as a fatal error instead of looping!
    class AbuseBlockColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            raise ColabError("This account has been blocked from accessing Colab runtimes due to suspected abusive activity.")

    s2 = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path / "abuse"), "DEFAULT_PROFILE": "tiny"})
    colab_abuse = AbuseBlockColab()
    app2 = build_app(s2, colab_abuse, _make_profiles(), run_background=False)
    sess2 = app2[SESSION]
    await sess2.wake("tiny", accelerators=["L4", "G4"], loop_until_allocated=True)
    await wait_for(lambda: sess2.machine.state == State.FAILED)
    assert [x for x in colab_abuse.calls if x.startswith("new:")] == ["new:comfy:L4"]


async def test_ssl_eof_rich_traceback_recovers_and_unallocated_stop_never_fails(tmp_path):
    """Real NAS Rich 80-col wrapped SSLError (even containing line numbers 401/403 or oauth paths)
    must be classified as transient 'network' and continue hunting, and stopping while unallocated
    must never fail with `stop failed` even if `colab stop` would throw SSLError."""
    rich_ssl_err = (
        "colab new failed (1):\n"
        "│ /usr/local/lib/python3.12/site-packages/google/oauth2/credentials.py:401 │\n"
        "│   403 │   raise ConnectionError(e, request=request)                      │\n"
        "│   730 │                                                                  │\n"
        "SSLError: HTTPSConnectionPool(host='colab.research.google.com', port=443): "
        "Max retries exceeded with url: /tun/m/assi\n"
        "│ gnments?authuser=0 (Caused by SSLError(SSLEOFError(8, "
        "'[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1011)')))"
    )

    class FlakySslColab(FakeColab):
        def __init__(self):
            super().__init__()
            self.n = 0

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            self.n += 1
            if self.n == 1:
                raise ColabError(rich_ssl_err)
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "ssl_recover"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0.01",
        "COLAB_LOOP_COOLDOWN_S": "0.02",
    })
    colab = FlakySslColab()
    app = build_app(s, colab, _make_profiles(), run_background=False)
    sess = app[SESSION]
    await sess.wake("tiny", accelerators=["L4", "G4"], loop_until_allocated=True)
    await wait_for(lambda: sess.machine.state == State.READY)
    assert sess.status()["accelerator"] == "G4"
    hist = sess.status()["hunt"]["history"]
    assert any(h["gpu"] == "L4" and h["state"] == "network" for h in hist)

    # Now test stopping during unallocated hunting when remote colab.stop would throw SSLError
    hold = asyncio.Event()

    class UnallocatedStopSslColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            await hold.wait()

        async def stop(self, name):
            self.calls.append("stop")
            raise ColabError(rich_ssl_err)

    s_stop = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "ssl_stop"),
        "DEFAULT_PROFILE": "tiny",
    })
    colab_stop = UnallocatedStopSslColab()
    app_stop = build_app(s_stop, colab_stop, _make_profiles(), run_background=False)
    sess_stop = app_stop[SESSION]
    await sess_stop.wake("tiny", accelerators=["L4"], loop_until_allocated=True)
    await wait_for(lambda: len([c for c in colab_stop.calls if c.startswith("new:")]) == 1)
    await sess_stop.stop("user cancel")
    assert sess_stop.machine.state == State.SLEEPING


async def test_browser_gpu_prewake_auto_adopt_midhunt_adopt_and_instant_endpoint(tmp_path):
    """Cover all 3 browser GPU adoption paths + negative assertions:
    1) Pre-wake: browser GPU already connected before Wake -> adopted immediately with 0 `colab new` calls;
    2) Mid-hunt hands-free: browser connects a fallback T4 while hunting [A100, G4] -> adopted at round boundary and NEVER stopped;
    3) On-demand `POST /_gate/wake/adopt`: returns adopted=False without interrupting hunt when empty,
       409 when sleeping, and immediately interrupts a slow 30s `colab new` wait to boot when connected!
    """
    # 1) Pre-wake adoption
    s_pre = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path / "pre"), "DEFAULT_PROFILE": "tiny"})
    colab_pre = FakeColab()
    colab_pre.add_browser_gpu("A100", high_mem=True, endpoint="gpu-a100-web-pre")
    app_pre = build_app(s_pre, colab_pre, _make_profiles(), run_background=False)
    sess_pre = app_pre[SESSION]
    await sess_pre.wake("tiny", accelerators=["L4", "A100"])
    await wait_for(lambda: sess_pre.machine.state == State.READY)
    assert not any(c.startswith("new:") for c in colab_pre.calls)
    assert sess_pre.status()["accelerator"] == "A100"
    assert sess_pre.status()["high_mem"] is True
    assert sess_pre.status()["hunt"]["history"][0]["detail"] == "adopted"

    # 2) Hands-free mid-hunt adoption (even when Colab Web UI downgraded user to T4 outside candidate list [A100, G4])
    class MidHuntBrowserColab(FakeColab):
        def __init__(self):
            super().__init__()
            self.n = 0

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            self.n += 1
            if self.n == 2:
                # While G4 failed in Round 1, user connected a T4 in Colab Web UI
                self.add_browser_gpu("T4", high_mem=False, endpoint="gpu-t4-web-fallback")
            raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")

    s_mid = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "mid"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
        "COLAB_LOOP_COOLDOWN_S": "0.02",
    })
    colab_mid = MidHuntBrowserColab()
    app_mid = build_app(s_mid, colab_mid, _make_profiles(), run_background=False)
    sess_mid = app_mid[SESSION]
    await sess_mid.wake("tiny", accelerators=["A100", "G4"], loop_until_allocated=True)
    await wait_for(lambda: sess_mid.machine.state == State.READY)
    assert sess_mid.status()["accelerator"] == "T4"
    assert "stop" not in colab_mid.calls
    assert [c for c in colab_mid.calls if c.startswith("new:")] == ["new:comfy:A100", "new:comfy:G4"]

    # 3) On-demand `GET /_gate/wake/web-gpu` + `POST /_gate/wake/adopt` directly from SLEEPING
    #    (empty -> stays SLEEPING without starting hunt; connected -> peeks & adopts directly;
    #     disconnect + refresh -> available=False) AND mid-hunt instant interrupt!
    in_flight = asyncio.Event()

    class SlowQueueColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            in_flight.set()
            await asyncio.sleep(30)

    s_api = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "api"),
        "DEFAULT_PROFILE": "minimax-h3-image",
        "COLAB_ALLOC_BACKOFF_S": "0",
    })
    colab_api = SlowQueueColab()
    app_api = build_app(s_api, colab_api, _make_profiles(), run_background=False)
    c = TestClient(TestServer(app_api))
    await c.start_server()
    try:
        # Unknown profile while sleeping -> 404 and stays SLEEPING
        r_bad_prof = await c.post("/_gate/wake/adopt", json={"profile": "no-such-prof"})
        assert r_bad_prof.status == 404
        assert app_api[SESSION].machine.state == State.SLEEPING

        # Empty browser account while sleeping -> 200 adopted=False, woke=False, MUST stay SLEEPING (no hunt!)
        r_sleep_empty = await c.post("/_gate/wake/adopt", json={"profile": "tiny"})
        assert r_sleep_empty.status == 200
        j_sleep_empty = await r_sleep_empty.json()
        assert j_sleep_empty["adopted"] is False and j_sleep_empty["woke"] is False
        assert app_api[SESSION].machine.state == State.SLEEPING
        assert not any(x.startswith("new:") for x in colab_api.calls)

        # Connect A100 in browser -> GET /_gate/wake/web-gpu sees A100 (read-only), then disconnect -> refresh sees False!
        colab_api.add_browser_gpu("A100", high_mem=True, endpoint="gpu-a100-web-sleep")
        r_peek_1 = await c.get("/_gate/wake/web-gpu")
        assert r_peek_1.status == 200
        j_peek_1 = await r_peek_1.json()
        assert j_peek_1["available"] is True and j_peek_1["accelerator"] == "A100" and j_peek_1["vram"] == "80 GB"
        assert "comfy" not in colab_api.live

        colab_api.clear_browser_gpus()
        r_peek_2 = await c.get("/_gate/wake/web-gpu")
        assert (await r_peek_2.json())["available"] is False

        # Direct sleep-to-ready adoption with per-GPU profile override (`gpu_profiles: {"A100": "tiny"}`)
        colab_api.add_browser_gpu("A100", high_mem=True, endpoint="gpu-a100-web-direct")
        r_direct = await c.post("/_gate/wake/adopt", json={
            "profile": "minimax-h3-image",
            "gpu_profiles": {"A100": "tiny"},
        })
        assert r_direct.status == 200
        j_direct = await r_direct.json()
        assert j_direct["adopted"] is True and j_direct["woke"] is True and j_direct["accelerator"] == "A100"
        assert j_direct["profile"] == "tiny"
        await wait_for(lambda: app_api[SESSION].machine.state == State.READY)
        assert app_api[SESSION].status()["profile"] == "tiny"
        assert app_api[SESSION].status()["accelerator"] == "A100"
        assert not any(x.startswith("new:") for x in colab_api.calls)
        await app_api[SESSION].stop("reset for failed-state test")
        assert app_api[SESSION].machine.state == State.SLEEPING

        # State.FAILED regression test (Candidates 1, 2 & 3):
        # Simulate a CLI-allocated L4 VM failing mid-setup (`State.FAILED` with `"comfy"` still live in `colab_api.live`).
        sess_f = app_api[SESSION]
        colab_api.live.add("comfy")
        colab_api.live_details["comfy"] = {"endpoint": "gpu-l4-cli-failed", "hardware": "L4", "accelerator": "L4"}
        sess_f.active_accelerator = "L4"
        sess_f.machine.state = State.FAILED
        sess_f.machine.reason = "KIT_FAILED: simulated setup failure"

        # 1) `GET /_gate/wake/web-gpu` in FAILED must NOT misreport Gate's own failed CLI "comfy" L4 as a Web GPU!
        r_fail_peek = await c.get("/_gate/wake/web-gpu")
        assert (await r_fail_peek.json())["available"] is False
        # Empty `POST /_gate/wake/adopt` in FAILED must NOT wipe FAILED state or stop anything yet
        r_fail_empty = await c.post("/_gate/wake/adopt", json={"profile": "tiny"})
        assert (await r_fail_empty.json())["adopted"] is False
        assert sess_f.machine.state == State.FAILED

        # 2) When user connects a fresh browser A100 while Gate is in FAILED:
        #    2a) If stopping the old failed CLI L4 fails with a non-404 error, `adopt_now` aborts cleanly
        #        BEFORE touching or killing the browser A100!
        colab_api.add_browser_gpu("A100", high_mem=True, endpoint="gpu-a100-web-after-fail")
        orig_stop = colab_api.stop

        async def _fail_once_stop(target_name):
            raise ColabError("colab stop failed (1): HTTP 500 Internal Server Error")

        colab_api.stop = _fail_once_stop
        r_fail_stop_err = await c.post("/_gate/wake/adopt", json={"profile": "tiny"})
        j_fail_stop_err = await r_fail_stop_err.json()
        assert j_fail_stop_err["adopted"] is False
        assert sess_f.machine.state == State.FAILED
        assert len(colab_api.unassigned_vms) == 1 and colab_api.unassigned_vms[0]["endpoint"] == "gpu-a100-web-after-fail"
        assert colab_api.live_details["comfy"]["endpoint"] == "gpu-l4-cli-failed"

        #    2b) Once `stop` succeeds, `POST /_gate/wake/adopt` stops the old failed CLI L4 FIRST
        #        and THEN binds & boots the new browser A100 without killing A100!
        colab_api.stop = orig_stop
        r_fail_adopt = await c.post("/_gate/wake/adopt", json={"profile": "tiny"})
        j_fail_adopt = await r_fail_adopt.json()
        assert j_fail_adopt["adopted"] is True and j_fail_adopt["accelerator"] == "A100"
        await wait_for(lambda: sess_f.machine.state == State.READY)
        assert sess_f.status()["accelerator"] == "A100"
        assert colab_api.live_details["comfy"]["endpoint"] == "gpu-a100-web-after-fail"

        await sess_f.stop("reset for mid-hunt test")
        assert sess_f.machine.state == State.SLEEPING

        # 3) Coalescing check when first caller cancels mid-flight: only 1 `peek_unassigned` call runs!
        orig_adopt = colab_api.adopt_unassigned
        slow_peek_started = asyncio.Event()
        release_slow_peek = asyncio.Event()

        async def _gated_adopt(name, candidates=None, allow_any_gpu=True, *, dry_run=False, ignore_target_local=False):
            if dry_run:
                slow_peek_started.set()
                await release_slow_peek.wait()
            return await orig_adopt(
                name, candidates=candidates, allow_any_gpu=allow_any_gpu,
                dry_run=dry_run, ignore_target_local=ignore_target_local,
            )

        colab_api.adopt_unassigned = _gated_adopt
        before_peeks = colab_api.calls.count("peek_unassigned")
        t1 = asyncio.create_task(sess_f.inspect_web_gpu())
        await asyncio.wait_for(slow_peek_started.wait(), timeout=2.0)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        t2 = asyncio.create_task(sess_f.inspect_web_gpu())
        release_slow_peek.set()
        await t2
        assert colab_api.calls.count("peek_unassigned") - before_peeks == 1
        colab_api.adopt_unassigned = orig_adopt

        # Start hunting with per-GPU profile override (L4 -> tiny)
        rw = await c.post("/_gate/wake", json={
            "profile": "minimax-h3-image",
            "accelerators": ["H100", "A100"],
            "gpu_profiles": {"L4": "tiny"},
        })
        assert rw.status == 202
        await asyncio.wait_for(in_flight.wait(), timeout=2.0)

        # User clicks "立即接管" before connecting GPU in Colab Web -> adopted=False, hunt stays active!
        r_empty = await c.post("/_gate/wake/adopt", json={})
        assert r_empty.status == 200
        j_empty = await r_empty.json()
        assert j_empty["ok"] is True and j_empty["adopted"] is False
        assert app_api[SESSION].machine.state == State.ALLOCATING
        assert app_api[SESSION].status()["hunt"]["active"] is True

        # Now user connects an L4 in Colab Web UI and clicks "立即接管" -> interrupts 30s wait immediately!
        colab_api.add_browser_gpu("L4", high_mem=False, endpoint="gpu-l4-web-now")
        r_hit = await c.post("/_gate/wake/adopt", json={})
        assert r_hit.status == 200
        j_hit = await r_hit.json()
        assert j_hit["adopted"] is True and j_hit["accelerator"] == "L4"

        await wait_for(lambda: app_api[SESSION].machine.state == State.READY)
        st_final = app_api[SESSION].status()
        assert st_final["accelerator"] == "L4"
        assert st_final["profile"] == "tiny"
        top_hist = st_final["hunt"]["history"][0]
        assert top_hist["gpu"] == "L4" and top_hist["state"] == "allocated" and top_hist["detail"] == "adopted"
        assert app_api[SESSION]._adopted_vm_result is None
        # The interrupted H100 row must be marked skipped rather than dangling as "trying"
        assert any(h["gpu"] == "H100" and h["state"] == "skipped" for h in st_final["hunt"]["history"])

        # Once READY, POST /_gate/wake/adopt must return 409 not_allocating (never hijack private gate)
        r_ready = await c.post("/_gate/wake/adopt", json={})
        assert r_ready.status == 409
    finally:
        await c.close()
