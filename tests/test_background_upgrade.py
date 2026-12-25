import asyncio
import json
import tarfile
from pathlib import Path

from dataclasses import replace

from aiohttp.test_utils import TestClient, TestServer

from gate.app import JOBS, SESSION, build_app
from gate.colab import ColabError, is_session_limit_alloc_error
from gate.config import Settings
from gate.db import GateDB
from gate.profiles import load_profile
from gate.queue import extract_enhanced_prompt, extract_prompt_text, is_poisoned_prompt_text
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
    tiny = load_profile(ROOT / "tests/fixtures/profiles/tiny")
    alt = replace(tiny, id="tiny-pro", family="SD 1.5", title="SD 1.5 Full", quant="FP16", description="Full FP16 tier")
    return {"tiny": tiny, "tiny-pro": alt}


class UpgradeColab(FakeColab):
    def __init__(self):
        super().__init__(new_delay=0.01)
        self.uploaded_plans: dict[str, dict] = {}
        self.exec_codes_by_session: list[tuple[str, str]] = []
        self.fail_g4_once = True

    async def new(self, name, accelerator, high_mem=False, timeout=180):
        self.calls.append(f"new:{name}:{accelerator}")
        if name != "comfy" and accelerator == "G4" and self.fail_g4_once:
            self.fail_g4_once = False
            raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")
        await asyncio.sleep(self.new_delay)
        self.live.add(name)
        self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    async def upload(self, name, src, dst):
        self.calls.append(f"upload:{name}")
        if str(src).endswith(".tgz") and Path(src).is_file():
            with tarfile.open(src, "r:gz") as tar:
                plan_raw = tar.extractfile("plan.json").read()
                self.uploaded_plans[name] = json.loads(plan_raw)

    async def exec_stream(self, name, code, timeout_s):
        self.calls.append(f"exec:{name}")
        self.exec_codes_by_session.append((name, code))
        if "KIT_ACTIVATE_TUNNEL_ONLY" in code:
            yield "KIT_TUNNEL_ACTIVE"
            return
        for line in self.lines:
            await asyncio.sleep(0)
            yield line

    async def stop(self, name):
        self.calls.append(f"stop:{name}")
        self.live.discard(name)


async def test_background_upgrade_deferred_tunnel_extend_and_manual_switch(tmp_path):
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "st"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
        "COLAB_LOOP_COOLDOWN_S": "0.01",
    })
    colab = UpgradeColab()
    app = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
    events: list[tuple[str, dict]] = []
    app[SESSION].event_hooks.append(lambda ev, pl: events.append((ev, pl)))

    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        # 1. Boot initial L4 instance on primary session "comfy"
        r = await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["L4"]})
        assert r.status == 202
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)
        assert sess.active_accelerator == "L4"
        assert sess.active_session_name == "comfy"
        assert colab.uploaded_plans["comfy"]["defer_tunnel"] is False

        # Simulate an uploaded input cached on L4
        app[JOBS]._vm_uploaded_files.add("cached_on_l4.png")

        # 2. Start background upgrade hunting [G4, A100] while L4 stays live!
        ru = await c.post("/_gate/upgrade/start", json={"accelerators": ["G4", "A100"], "hold_minutes": 10})
        assert ru.status == 200
        await wait_for(lambda: sess.upgrade.get("state") == "ready")

        # Primary L4 must still be READY and live; standby "comfy-alt" allocated A100 with defer_tunnel=True!
        assert sess.machine.state == State.READY
        assert sess.active_accelerator == "L4"
        assert "comfy" in colab.live and "comfy-alt" in colab.live
        assert sess.upgrade["allocated_gpu"] == "A100"
        assert colab.uploaded_plans["comfy-alt"]["defer_tunnel"] is True
        assert any(ev == "upgrade_ready" and pl["accelerator"] == "A100" for ev, pl in events)

        # 3. User clicks "稍后再切 (+10 分钟)" -> hold_expires_at increases by 600s
        before_exp = sess.upgrade["hold_expires_at"]
        rext = await c.post("/_gate/upgrade/extend", json={"minutes": 10})
        assert rext.status == 200
        after_exp = (await rext.json())["upgrade"]["hold_expires_at"]
        assert after_exp >= before_exp + 599

        # 4. User clicks "立即切换至 A100（关闭 L4）" -> stops "comfy", activates tunnel on "comfy-alt", promotes A100!
        rsw = await c.post("/_gate/upgrade/switch")
        assert rsw.status == 200
        assert (await rsw.json())["accelerator"] == "A100"
        assert "comfy" not in colab.live
        assert "comfy-alt" in colab.live
        assert sess.active_session_name == "comfy-alt"
        assert sess.active_accelerator == "A100"
        assert sess.upgrade["state"] == "idle"
        assert any(name == "comfy-alt" and "KIT_ACTIVATE_TUNNEL_ONLY" in code for name, code in colab.exec_codes_by_session)
        # JobManager cleared VM input cache so reference images rehydrate onto the new A100 VM automatically
        assert "cached_on_l4.png" not in app[JOBS]._vm_uploaded_files

        # 5. Chained second upgrade from A100 ("comfy-alt") -> G4 alternates back to session name "comfy"!
        ru2 = await c.post("/_gate/upgrade/start", json={"accelerators": ["G4"], "hold_minutes": 5})
        assert ru2.status == 200
        await wait_for(lambda: sess.upgrade.get("state") == "ready")
        assert sess.upgrade["session_name"] == "comfy"
        assert sess.upgrade["allocated_gpu"] == "G4"
    finally:
        await c.close()


async def test_upgrade_hold_timeout_auto_releases_new_gpu_without_interrupting_active_l4(tmp_path):
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "st_exp"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
    })
    colab = UpgradeColab()
    colab.fail_g4_once = False
    app = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["L4"]})
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)

        await c.post("/_gate/upgrade/start", json={"accelerators": ["G4"], "hold_minutes": 5})
        await wait_for(lambda: sess.upgrade.get("state") == "ready")
        assert "comfy" in colab.live and "comfy-alt" in colab.live

        # Simulate hold timer reaching expiry -> new G4 ("comfy-alt") auto-releases while active L4 ("comfy") stays READY!
        sess.upgrade["hold_expires_at"] = sess.clock() + 0.08
        sess._schedule_upgrade_hold_timer()
        await wait_for(lambda: sess.upgrade.get("state") == "idle")

        assert sess.machine.state == State.READY
        assert sess.active_accelerator == "L4"
        assert "comfy" in colab.live
        assert "comfy-alt" not in colab.live
    finally:
        await c.close()


async def test_per_gpu_profiles_on_wake_and_upgrade_plus_rollback_safety(tmp_path):
    """Verify per-GPU profile overrides on both initial wake fallback and background upgrade,
    plus verify-before-destroy rollback when standby VM vanishes or old VM fails to stop."""
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "st_gp"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
        "COLAB_LOOP_COOLDOWN_S": "0.01",
    })

    classSelectiveColab = UpgradeColab

    class GpuProfileColab(classSelectiveColab):
        def __init__(self):
            super().__init__()
            self.fail_g4_once = False
            self.fail_l4_once = True
            self.fail_stop_for: str | None = None

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            if accelerator == "L4" and self.fail_l4_once:
                self.fail_l4_once = False
                raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")
            await asyncio.sleep(self.new_delay)
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

        async def stop(self, name):
            self.calls.append(f"stop:{name}")
            if self.fail_stop_for == name:
                raise ColabError("colab stop failed (1): backend network timeout")
            self.live.discard(name)

    colab = GpuProfileColab()
    app = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        # 1. Wake with default profile "tiny" on [L4, G4], mapping G4 -> "tiny-pro".
        # L4 fails with 503 -> falls back to G4 -> must auto-switch active profile to "tiny-pro"!
        r = await c.post("/_gate/wake", json={
            "profile": "tiny",
            "accelerators": ["L4", "G4"],
            "gpu_profiles": {"G4": "tiny-pro"},
        })
        assert r.status == 202
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)
        assert sess.active_accelerator == "G4"
        assert sess.machine.profile == "tiny-pro"
        assert colab.uploaded_plans["comfy"]["profile"] == "tiny-pro"

        # 2. Start background upgrade to A100 mapped back to "tiny"
        ru = await c.post("/_gate/upgrade/start", json={
            "accelerators": ["A100"],
            "hold_minutes": 10,
            "gpu_profiles": {"A100": "tiny"},
        })
        assert ru.status == 200
        await wait_for(lambda: sess.upgrade.get("state") == "ready")
        assert sess.upgrade["target_profile"] == "tiny"
        assert colab.uploaded_plans["comfy-alt"]["profile"] == "tiny"

        # 3. Rollback test A: old VM ("comfy") fails to stop -> switch MUST abort before activating new tunnel!
        colab.fail_stop_for = "comfy"
        r_fail_stop = await c.post("/_gate/upgrade/switch")
        assert r_fail_stop.status == 502
        assert sess.active_accelerator == "G4"
        assert sess.machine.profile == "tiny-pro"
        assert sess.upgrade["state"] == "ready"
        assert not any(
            name == "comfy-alt" and "KIT_ACTIVATE_TUNNEL_ONLY" in code
            for name, code in colab.exec_codes_by_session
        )
        colab.fail_stop_for = None

        # 4. Rollback test B: standby VM ("comfy-alt") disappears externally before manual switch ->
        # verify-before-destroy keeps active G4 untouched and returns 409 standby_unreachable!
        colab.live.discard("comfy-alt")
        r_vanished = await c.post("/_gate/upgrade/switch")
        assert r_vanished.status == 409
        assert (await r_vanished.json())["error"] == "standby_unreachable"
        assert sess.machine.state == State.READY
        assert sess.active_accelerator == "G4"
        assert "comfy" in colab.live
        assert sess.upgrade["state"] == "idle"
    finally:
        await c.close()


async def test_arbitrary_session_extend_and_session_cu_persistence(tmp_path):
    """Verify arbitrary POST /_gate/extend {"minutes": N}, legacy extend cap, dual-VM non-double-billing,
    and persisted session_cu across Session restore."""
    now = 1_700_000_000.0

    def fake_clock():
        return now

    st_dir = tmp_path / "st_ext"
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(st_dir),
        "DEFAULT_PROFILE": "tiny",
        "MAX_SESSION_HOURS": "6",
        "EXTEND_MAX_TIMES": "1",
        "EXTEND_HOURS": "1",
        "COLAB_ALLOC_BACKOFF_S": "0",
    })
    colab = UpgradeColab()
    colab.fail_g4_once = False
    app = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
    app[SESSION].clock = fake_clock
    app[SESSION].machine.clock = fake_clock
    app[SESSION]._last_accrual = now
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        # Extending while sleeping must return 409 not_running
        r_sleep = await c.post("/_gate/extend", json={"minutes": 30})
        assert r_sleep.status == 409

        # Invalid bounds must return 400
        r_bad = await c.post("/_gate/extend", json={"minutes": 0})
        assert r_bad.status == 400
        r_bool = await c.post("/_gate/extend", json={"minutes": True})
        assert r_bool.status == 400

        await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["L4"]})
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)

        # Advance 1 hour on active L4 (1.71 CU/h) with user activity -> session_cu == 1.71, remaining_s == 5h (18000s)
        now += 3600.0
        sess.touch()
        await sess.tick()
        st1 = await (await c.get("/_gate/status")).json()
        assert abs(st1["cu"]["session"] - 1.71) < 0.01
        assert abs(st1["remaining_s"] - 18000.0) < 1.0

        # Arbitrary extensions (+45m, +180m, +360m) work unlimited times regardless of EXTEND_MAX_TIMES=1!
        for mins in (45, 180, 360):
            rext = await c.post("/_gate/extend", json={"minutes": mins})
            assert rext.status == 200
        st2 = await (await c.get("/_gate/status")).json()
        expected_rem = 18000.0 + (45 + 180 + 360) * 60.0
        assert abs(st2["remaining_s"] - expected_rem) < 1.0

        # Legacy empty-body POST /_gate/extend still respects EXTEND_MAX_TIMES=1
        r_leg1 = await c.post("/_gate/extend")
        assert r_leg1.status == 200
        r_leg2 = await c.post("/_gate/extend")
        assert r_leg2.status == 409

        # Dual-VM billing check: if live_consumption_rate reports aggregate (L4 + G4 = 11.11),
        # _cu_per_hour() during standby pre-warm falls back to L4's tier rate (1.71) so G4 isn't double-counted!
        sess.live_consumption_rate = 11.11
        await c.post("/_gate/upgrade/start", json={"accelerators": ["G4"], "hold_minutes": 10})
        await wait_for(lambda: sess.upgrade.get("state") == "ready")
        assert abs(sess._cu_per_hour() - 1.71) < 0.01

        # Restore into a fresh Session from disk -> session_cu and extra_session_s must persist!
        app2 = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
        sess2 = app2[SESSION]
        assert abs(sess2.session_cu - sess.session_cu) < 0.01
        assert abs(sess2.machine.extra_session_s - (45 + 180 + 360) * 60.0) < 1.0
    finally:
        await c.close()


def test_prompt_extraction_enhancer_topologies_and_sqlite_historical_repair(tmp_path):
    """Verify prompt extraction across Prompt Enhancer graphs (MiniMax-H3 / MOSS / Qwen) and multi-hop
    video conditioning (Wan), enhanced_prompt extraction, and real SQLite auto-repair of poisoned rows."""
    poisoned_sys = (
        "Reason in the thinking section first. The visible final content must be exactly one JSON object "
        "with exactly two keys: expanded_caption and aspect_ratio. Every ASCII double quotation mark "
        'used as caption content inside expanded_caption must be serialized as the JSON escape sequence \\". '
        "Do not output text outside that object."
    )

    # 1. MiniMax-H3 / MOSS / Qwen Prompt Enhancer topology (both switch=True and switch=False)
    for enhancer_on in (True, False):
        h3_graph = {
            "17": {
                "class_type": "PrimitiveStringMultiline",
                "_meta": {"title": "Text (system_prompt)"},
                "inputs": {"value": poisoned_sys},
            },
            "18": {
                "class_type": "PrimitiveStringMultiline",
                "_meta": {"title": "Prompt"},
                "inputs": {"value": "清晰度修复，保留人物面部光影与服饰细节"},
            },
            "19": {
                "class_type": "StringReplace",
                "inputs": {
                    "string": "Rewrite the user's image prompt: <<PROMPT>>",
                    "find": "<<PROMPT>>",
                    "replace": ["18", 0],
                },
            },
            "20": {
                "class_type": "TextGenerateQwenVL",
                "inputs": {"system_prompt": ["17", 0], "prompt": ["19", 0]},
            },
            "21": {
                "class_type": "JsonExtractString",
                "inputs": {"json_string": ["20", 0], "key": "expanded_caption"},
            },
            "22": {
                "class_type": "ComfySwitchNode",
                "inputs": {"switch": enhancer_on, "on_false": ["18", 0], "on_true": ["21", 0]},
            },
            "23": {
                "class_type": "PreviewAny",
                "inputs": {"source": ["22", 0]},
            },
            "24": {
                "class_type": "MiniMaxH3ImageConditioning",
                "inputs": {"text": ["23", 0]},
            },
            "25": {
                "class_type": "MiniMaxH3Sampler",
                "inputs": {"positive": ["24", 0], "seed": 123456789},
            },
        }
        assert extract_prompt_text(h3_graph) == "清晰度修复，保留人物面部光影与服饰细节"

    # 2. Multi-hop WanImageToVideo topology with Chinese negative prompt
    wan_graph = {
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "镜头缓慢向前推进，清晨薄雾中的日式庭院樱花飘落"},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止"},
        },
        "50": {
            "class_type": "WanImageToVideo",
            "inputs": {"positive": ["6", 0], "negative": ["7", 0]},
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {"positive": ["50", 0], "negative": ["50", 1], "seed": 42},
        },
    }
    assert extract_prompt_text(wan_graph) == "镜头缓慢向前推进，清晨薄雾中的日式庭院樱花飘落"

    # 3. extract_enhanced_prompt: extracts expanded_caption when switch=True, ignores echo when switch=False
    enh_history = {
        "outputs": {
            "20": {
                "text": [
                    '<think>Analyzing portrait lighting...</think>{"expanded_caption": "High-definition restoration preserving natural facial lighting, skin texture, and fine fabric weave details.", "aspect_ratio": "1:1"}'
                ]
            },
            "23": {
                "text": [
                    "High-definition restoration preserving natural facial lighting, skin texture, and fine fabric weave details."
                ]
            },
        }
    }
    h3_on = json.loads(json.dumps(h3_graph))
    h3_on["22"]["inputs"]["switch"] = True
    assert extract_enhanced_prompt(
        h3_on,
        enh_history,
        raw_prompt="清晰度修复，保留人物面部光影与服饰细节",
    ) == "High-definition restoration preserving natural facial lighting, skin texture, and fine fabric weave details."

    h3_off = json.loads(json.dumps(h3_graph))
    h3_off["22"]["inputs"]["switch"] = False
    echo_history = {"outputs": {"23": {"text": ["清晰度修复，保留人物面部光影与服饰细节"]}}}
    assert extract_enhanced_prompt(
        h3_off,
        echo_history,
        raw_prompt="清晰度修复，保留人物面部光影与服饰细节",
    ) == ""

    # 4. Real SQLite historical repair: poisoned prompt_text row is healed automatically, valid row untouched!
    db = GateDB(tmp_path / "repair.db")
    bad_job = db.create_job(
        client_prompt_id="bad-1",
        profile_id="minimax-h3-image",
        prompt_json=h3_on,
        prompt_text=poisoned_sys,
        status="completed",
    )
    good_job = db.create_job(
        client_prompt_id="good-1",
        profile_id="moss-image",
        prompt_json=wan_graph,
        prompt_text="用户原本正确的提示词",
        status="completed",
    )
    repaired_count = db.repair_historical_job_prompts(extract_prompt_text, is_poisoned_prompt_text)
    assert repaired_count == 1
    assert db.get_job(bad_job["id"])["prompt_text"] == "清晰度修复，保留人物面部光影与服饰细节"
    assert db.get_job(good_job["id"])["prompt_text"] == "用户原本正确的提示词"


async def test_cold_db_defer_init_preserved_and_tunnel_failure_plus_non_owner_redaction(tmp_path):
    """Verify build_app keeps defer_init intact (no premature gate.db creation before on_startup),
    standby tunnel activation failure triggers clean rollback without false-positive READY,
    and POST /_gate/extend redacts owner-only CU/woken_by for non-owners."""
    st_dir = tmp_path / "st_cold"
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "OWNER_EMAILS": "owner@example.com",
        "OWNER_ONLY_CONTROL": "false",
        "OWNER_ONLY_ACTIONS": "stop,switch",
        "STATE_DIR": str(st_dir),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0",
    })

    class BrokenTunnelColab(UpgradeColab):
        def __init__(self):
            super().__init__()
            self.fail_g4_once = False
            self.fail_tunnel_activate = True

        async def exec_stream(self, name, code, timeout_s):
            self.calls.append(f"exec:{name}")
            if "KIT_ACTIVATE_TUNNEL_ONLY" in code:
                if self.fail_tunnel_activate:
                    yield "KIT_FAILED cloudflared exited during tunnel activation"
                    return
                yield "KIT_TUNNEL_ACTIVE"
                return
            for line in self.lines:
                await asyncio.sleep(0)
                yield line

    colab = BrokenTunnelColab()
    app = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
    # CRITICAL contract: build_app must NOT touch or create gate.db before on_startup runs!
    assert not (st_dir / "gate.db").exists()

    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        assert (st_dir / "gate.db").exists()
        await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["L4"]})
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)

        # Non-owner (dev@localhost is not in OWNER_EMAILS={"owner@example.com"}) extends session:
        # response MUST redact owner-only `cu` and `woken_by`!
        rext = await c.post("/_gate/extend", json={"minutes": 30})
        assert rext.status == 200
        ext_body = await rext.json()
        assert ext_body["cu"] is None
        assert ext_body["woken_by"] is None
        assert ext_body["you"]["owner"] is False

        # Start upgrade as initiator and simulate standby tunnel activation failure -> must return 502 and release standby VM!
        ru = await c.post("/_gate/upgrade/start", json={"accelerators": ["G4"], "hold_minutes": 5})
        assert ru.status == 200
        await wait_for(lambda: sess.upgrade.get("state") == "ready")
        rsw = await c.post("/_gate/upgrade/switch")
        assert rsw.status == 502
        assert "comfy-alt" not in colab.live
        assert sess.machine.state == State.FAILED
    finally:
        await c.close()


async def test_upgrade_cancel_never_blocks_lock_plus_preflight_recovery_and_session_limit_badge(tmp_path):
    """Verify slow standby stop never stalls cancel/start_upgrade under Session.lock,
    pre-upgrade sessions() failure recovers into Round 1 Card 1, and 'Too many active sessions'
    records explicit session_limit history state."""
    assert is_session_limit_alloc_error("colab new failed (1): HTTP 429 Too many active sessions")
    assert is_session_limit_alloc_error("Maximum number of active sessions reached")

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "st_nonblock"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_ALLOC_BACKOFF_S": "0.02",
        "COLAB_LOOP_COOLDOWN_S": "0.02",
    })

    class SlowStopAndLimitColab(UpgradeColab):
        def __init__(self):
            super().__init__()
            self.fail_g4_once = False
            self.slow_stop_gate = asyncio.Event()
            self.fail_sessions_once = False
            self.session_limit_g4_once = False

        async def sessions(self):
            if self.fail_sessions_once:
                self.fail_sessions_once = False
                raise ColabError("colab sessions failed: SSLEOFError unexpected eof")
            return await super().sessions()

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            if name != "comfy" and accelerator == "G4" and self.session_limit_g4_once:
                self.session_limit_g4_once = False
                raise ColabError("colab new failed (1): HTTP 429 Too many active sessions")
            await asyncio.sleep(self.new_delay)
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

        async def stop(self, name):
            self.calls.append(f"stop:{name}")
            if name == "comfy-alt" and not self.slow_stop_gate.is_set():
                await self.slow_stop_gate.wait()
            self.live.discard(name)

    colab = SlowStopAndLimitColab()
    app = build_app(s, colab, _make_profiles(), run_background=False, run_dispatcher=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        await c.post("/_gate/wake", json={"profile": "tiny", "accelerators": ["L4"]})
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)

        # Allocate G4 standby to ready state
        r1 = await c.post("/_gate/upgrade/start", json={"accelerators": ["G4"], "hold_minutes": 10})
        assert r1.status == 200
        await wait_for(lambda: sess.upgrade.get("state") == "ready")

        # Cancel while standby stop hangs on slow_stop_gate: cancel + immediate re-start MUST NOT block Session.lock!
        t0 = asyncio.get_running_loop().time()
        rc = await c.post("/_gate/upgrade/cancel")
        assert rc.status == 200
        assert (await rc.json())["upgrade"]["state"] == "idle"
        assert (asyncio.get_running_loop().time() - t0) < 0.85

        # Immediate re-start while slow_stop_gate is still blocking old standby shutdown,
        # THEN cancel this new hunt -> asyncio.shield MUST protect the background standby stop from cancellation!
        r_mid = await c.post("/_gate/upgrade/start", json={"accelerators": ["G4"], "hold_minutes": 10})
        assert r_mid.status == 200
        rc_mid = await c.post("/_gate/upgrade/cancel")
        assert rc_mid.status == 200
        assert sess._upgrade_stop_task is not None and not sess._upgrade_stop_task.done()
        assert not sess._upgrade_stop_task.cancelled()

        # Immediate re-start with transient sessions() error + G4 "Too many active sessions" -> fallback to A100
        colab.fail_sessions_once = True
        colab.session_limit_g4_once = True
        t1 = asyncio.get_running_loop().time()
        r2 = await c.post("/_gate/upgrade/start", json={"accelerators": ["G4", "A100"], "hold_minutes": 15})
        assert r2.status == 200
        r2_body = await r2.json()
        assert r2_body["upgrade"]["state"] == "hunting"
        assert r2_body["upgrade"]["round"] == 1
        assert (asyncio.get_running_loop().time() - t1) < 0.25

        # Release the old standby stop -> new hunt proceeds cleanly, records session_limit on G4, and allocates A100!
        colab.slow_stop_gate.set()
        await wait_for(lambda: sess.upgrade.get("state") == "ready")
        assert sess.upgrade["allocated_gpu"] == "A100"
        assert sess.upgrade["attempts_total"] == 2
        hist_states = {(h["gpu"], h["state"]) for h in sess.upgrade_history}
        assert ("G4", "session_limit") in hist_states
        assert ("A100", "allocated") in hist_states
    finally:
        colab.slow_stop_gate.set()
        await c.close()
