"""Exercise both clocks, the real serial dispatcher and final shutdown rechecks."""
import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gate import stopper
from gate.colab import ColabCLI
from gate.app import JOBS, PROXY, SESSION
from gate.state import State
from tests.test_config_autostop import CFG, NOON, snap
from tests.test_durable_queue import FakeComfyBackend, _make_gate_client, _sample_prompt, _wait_for
from tests.test_setup_helpers import setup


def test_studio_timer():
    subprocess.run([shutil.which("node") or "node", "tests/shutdown.cjs"],
                   cwd=Path(__file__).resolve().parents[1], timeout=15, check=True)


@pytest.mark.parametrize("work", ["queued", "running", "saving", "direct"])
def test_protect_work_across_both_clocks(work):
    s = snap(session_started=NOON - 22000, last_activity=NOON - 3000, work=work)
    d = stopper.evaluate(CFG, s)
    assert not d.stop and d.deadline is None and d.remaining_s == 0
    limited = stopper.evaluate(CFG, snap(work=work, cu_today=12))
    assert limited.stop == (work == "queued")
    assert limited.trigger == "daily_budget"


def test_clocks_and_failed_probe():
    closed = snap(open_clients=0, clients_zero_since=NOON - 550, last_activity=NOON - 30)
    assert stopper.evaluate(CFG, closed).deadline == NOON + 50
    s = snap(last_activity=NOON - 1801, queue_unknown=True)
    assert stopper.evaluate(CFG, s).phase == "checking"
    assert not stopper.evaluate(CFG, s).stop
    d = stopper.evaluate(CFG, snap(last_activity=NOON - 1798))
    assert d.deadline == NOON + 2 and d.trigger == "idle"


async def test_budget_protects_archive_and_resumes_queue_next_wake(tmp_path, monkeypatch):
    async with FakeComfyBackend() as backend:
        backend.hold_event = asyncio.Event()
        app, client = _make_gate_client(tmp_path, backend.base_url)
        s, jm = app[SESSION], app[JOBS]
        now = s.clock()
        s.clock = s.machine.clock = lambda: now
        release = asyncio.Event()
        saving = asyncio.Event()
        archive = jm._archive_outputs

        async def hold_archive(*args, **kwargs):
            saving.set()
            await release.wait()
            return await archive(*args, **kwargs)

        monkeypatch.setattr(jm, "_archive_outputs", hold_archive)
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            async def submit():
                return await (await client.post("/_gate/jobs", json={"prompt": _sample_prompt()})).json()

            first, second = await submit(), await submit()
            await _wait_for(lambda: len(backend.submitted_prompts) == 1)
            s.ledger.add(12, now)
            assert (await s.tick()).phase == "running"
            backend.hold_event.set()
            await asyncio.wait_for(saving.wait(), 4)
            now += 90
            assert (await s.tick()).phase == "saving"
            assert (await client.post("/_gate/extend", json={"minutes": 30})).status == 409
            assert (await client.post("/_gate/fetch", json={"workflows": ["examples-img2img"]})).status == 409
            status = await (await client.get("/_gate/status")).json()
            assert not status["can_extend"] and not status["you"]["can_extend_any"]
            release.set()
            await _wait_for(lambda: jm._active_job_id is None)
            d = await s.tick()
            assert d.deadline == now + 60 and not d.stop
            assert jm.db.get_job(first["id"])["status"] == "completed"
            assert jm.db.get_job(second["id"])["status"] == "queued"
            now += 60
            assert (await s.tick()).stop
            assert s.colab.calls.count("stop") == 1
            assert len(backend.submitted_prompts) == 1
            s.ledger.per_day.clear()
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: jm.db.get_job(second["id"])["status"] == "completed")


async def test_expired_session_rechecks_new_work_and_ignores_failed_queue_read(tmp_path, monkeypatch):
    async with FakeComfyBackend() as backend:
        backend.hold_event = asyncio.Event()
        app, client = _make_gate_client(tmp_path, backend.base_url, MAX_SESSION_HOURS="0.1")
        s = app[SESSION]
        now = s.clock()
        s.clock = s.machine.clock = lambda: now
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            now += 361
            original = app[PROXY].queue_busy

            async def insert_job():
                await client.post("/api/prompt", json={"prompt": _sample_prompt()})
                return False

            monkeypatch.setattr(app[PROXY], "queue_busy", insert_job)
            assert not (await s.tick()).stop
            await _wait_for(lambda: bool(backend.active_prompts))
            assert (await s.tick()).phase == "running"
            backend.hold_event.set()
            await _wait_for(lambda: app[JOBS]._active_job_id is None)
            assert s.status()["shutdown"]["at"] == now + 60
            now += 60
            monkeypatch.setattr(app[PROXY], "queue_busy", AsyncMock(return_value=None))
            assert (await s.tick()).phase == "checking"
            assert "stop" not in s.colab.calls
            monkeypatch.setattr(app[PROXY], "queue_busy", original)
            s.observe_queue(await original())
            assert s.status()["shutdown"]["at"] == now + 60
            assert s.machine.extends_used == 0
            assert (await client.post("/_gate/extend", json={"minutes": 30})).status == 200
            assert s.status()["remaining_s"] == pytest.approx(1800)
            now += 1801
            assert (await s.tick()).stop
            assert s.colab.calls.count("stop") == 1


async def test_direct_jobs_drain_before_limit_shutdown(tmp_path):
    async with FakeComfyBackend() as backend:
        backend.hold_event = asyncio.Event()
        app, client = _make_gate_client(tmp_path, backend.base_url, QUEUE_INTERCEPT_ENABLED="false")
        s = app[SESSION]
        now = s.clock()
        s.clock = s.machine.clock = lambda: now
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            for path in ("/api/prompt", "/prompt"):
                assert (await client.post(path, json={"prompt": _sample_prompt()})).status == 200
            s.ledger.balance = 1
            assert (await s.tick()).phase == "direct"
            assert (await client.post("/prompt", json={"prompt": _sample_prompt()})).status == 409
            backend.hold_event.set()
            await _wait_for(lambda: len(backend.history) == 2)
            s.observe_queue(await app[PROXY].queue_busy())
            now += 61
            assert not (await s.tick()).stop  # last history pull saved both outputs
            assert app[JOBS].queue_summary().get("completed") == 2
            now += 61
            assert (await s.tick()).stop


async def test_late_prompt_receipt_cannot_undo_an_interruption(tmp_path):
    accepted, acknowledge = asyncio.Event(), asyncio.Event()

    class DelayedReceipt(FakeComfyBackend):
        async def _prompt(self, req):
            reply = await super()._prompt(req)
            accepted.set()
            await acknowledge.wait()
            return reply

    async with DelayedReceipt() as backend:
        backend.hold_event = asyncio.Event()
        app, client = _make_gate_client(tmp_path, backend.base_url)
        s, jm = app[SESSION], app[JOBS]
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            job = await jm.enqueue_prompt(_sample_prompt(), "tiny")
            try:
                await asyncio.wait_for(accepted.wait(), 3)
                await s.stop("simulated VM crash")
            finally:
                acknowledge.set()
            await _wait_for(lambda: jm._active_job_id is None)
            assert jm.db.get_job(job["id"])["status"] == "interrupted"


async def test_keep_using_does_not_consume_extension_and_manual_stop_still_works(tmp_path):
    async with FakeComfyBackend() as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url)
        s = app[SESSION]
        now = s.clock()
        s.clock = s.machine.clock = lambda: now
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            now += 1760
            before = s.status()
            assert before["shutdown"]["at"] == now + 40
            r = await client.post("/_gate/extend", json={"idle_only": True})
            after = await r.json()
            assert after["shutdown"]["at"] == now + 1800
            assert after["remaining_s"] == before["remaining_s"]
            assert after["extends_used"] == 0
            s.observe_queue(True)
            assert (await client.post("/_gate/stop")).status == 200
            assert s.machine.state == State.SLEEPING
            assert s.status()["shutdown"] is None


@pytest.mark.parametrize("recovered", [True, False])
async def test_missing_queue_needs_both_probes_and_full_warning(tmp_path, monkeypatch, recovered):
    async with FakeComfyBackend() as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url, MAX_SESSION_HOURS="0.1")
        s, jm = app[SESSION], app[JOBS]
        now = s.clock()
        s.clock = s.machine.clock = lambda: now
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            fallback = AsyncMock(return_value=None)
            monkeypatch.setattr(s.colab, "queue_busy", fallback, raising=False)
            monkeypatch.setattr(app[PROXY], "queue_busy", AsyncMock(return_value=None))
            now += 365
            assert (await s.tick()).phase == "checking"
            now += 1199
            s.observe_queue(await jm.probe_queue())
            assert (await s.tick()).phase == "checking"
            now += 1
            warning = await s.tick()
            assert warning.trigger == "unconfirmed" and warning.deadline == now + 60
            now += 59
            assert not (await s.tick()).stop
            now += 1
            if recovered:
                fallback.return_value = True
            assert (await s.tick()).stop is not recovered
            assert s.colab.calls.count("stop") == int(not recovered)
            assert fallback.await_count == 3


async def test_kernel_probe_and_watchdog_dont_forge_gate_activity(tmp_path):
    for reply, expected in [("KIT_QUEUE 3", True), ("KIT_QUEUE 0", False), ("missing", None)]:
        runner = SimpleNamespace(exec_quick=AsyncMock(return_value=reply))
        assert await ColabCLI.queue_busy(runner, "test") is expected
    hb = tmp_path / "hb"
    src = setup.HEARTBEAT_NODE
    ns = {"HB": str(hb), "time": SimpleNamespace(time=lambda: 123)}
    exec(src[src.index("async def _touch_hb_mw"):src.index("try:\n    if hasattr(PromptServer")], ns)
    req = SimpleNamespace(path="/prompt", query={"kit_watchdog": "1"})
    assert await ns["_touch_hb_mw"](req, AsyncMock(return_value=7)) == 7
    assert not hb.exists()
    req.query.clear()
    await ns["_touch_hb_mw"](req, AsyncMock())
    assert hb.read_text() == "123"


async def test_interrupted_direct_save_keeps_the_result_and_retries_copy(tmp_path, monkeypatch):
    async with FakeComfyBackend() as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url, QUEUE_INTERCEPT_ENABLED="false")
        s, jm = app[SESSION], app[JOBS]
        now = s.clock()
        s.clock = s.machine.clock = lambda: now
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            backend.reject_next_400 = "invalid"
            assert (await client.post("/prompt", json={"prompt": _sample_prompt()})).status == 400
            assert not s.status()["queue_busy"]
            receipt = await (await client.post("/prompt", json={"prompt": _sample_prompt()})).json()
            await _wait_for(lambda: bool(backend.history))
            s.ledger.balance = 1
            s.observe_queue(False)
            await s.tick()
            now += 61
            with monkeypatch.context() as m:
                m.setattr(jm.store, "put_job_manifest", AsyncMock(side_effect=RuntimeError("offline")))
                assert (await s.tick()).phase == "save_failed"
            pending = jm.db.get_job(receipt["prompt_id"])
            assert len(pending["outputs"]) == 1
            backend.history.clear()
            copied, err = await jm.retry_job(pending["id"])
            assert not err and copied["status"] == "completed"
            finished = jm.db.get_job(receipt["prompt_id"])
            assert finished["id"] == pending["id"] and finished["outputs"] == pending["outputs"]
            assert finished["status"] == "completed" and s.status()["shutdown"]["saved"]
            assert (await s.tick()).deadline == now + 60
            assert len(backend.submitted_prompts) == 1


@pytest.mark.parametrize("during_copy", [True, False])
async def test_reconnect_after_interrupted_managed_copy_preserves_original_job(tmp_path, monkeypatch, during_copy):
    async with FakeComfyBackend() as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url)
        s, jm = app[SESSION], app[JOBS]
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: s.machine.state == State.READY)
            backend.hold_event = asyncio.Event()
            job = await jm.enqueue_prompt(_sample_prompt(), "tiny")
            await _wait_for(lambda: bool(backend.active_prompts))
            if during_copy:
                s.ledger.balance = 1
                await s.tick()
            with monkeypatch.context() as m:
                m.setattr(jm.store, "put_job_manifest", AsyncMock(side_effect=RuntimeError("retry")))
                backend.hold_event.set()
                await _wait_for(lambda: jm._active_job_id is None)
                assert (await s.tick()).phase == "save_failed"
            original = jm.db.get_job(job["id"])
            assert len(original["outputs"]) == 1
            if during_copy:
                jm.db.update_job_status(job["id"], "archiving")
                # The limit clears while the same VM is attached. Next wake only.
                s.ledger.balance = 100
                s.ledger.save()
            else:
                assert original["status"] == "interrupted"
            s.persist()
        # Same SQLite DB, same VM, new gate process. The default dispatcher
        # must not resubmit the prompt before the output copy is recovered.
        app2, client2 = _make_gate_client(tmp_path, backend.base_url, colab=s.colab)
        async with client2:
            jm2 = app2[JOBS]
            assert app2[SESSION].machine.state == State.READY
            assert bool(app2[SESSION].dispatch_restricted()) is during_copy
            await asyncio.sleep(.12)
            assert len(backend.submitted_prompts) == 1
            assert await jm2.sync_backend_history() == 1
            finished = jm2.db.get_job(job["id"])
            assert finished["status"] == "completed"
            assert finished["outputs"] == original["outputs"]
            assert finished["project_id"] == original["project_id"]
            assert len(backend.submitted_prompts) == 1


def test_watchdog_over_limit_and_gate_loss_recheck(tmp_path, monkeypatch):
    # Stop the loop at its release boundary. No real processes or kernels are touched.
    times = iter([60, 120, 180, 240, 300, 360, 420])
    clock = SimpleNamespace(now=0)
    clock.time = lambda: clock.now
    clock.sleep = lambda _: setattr(clock, "now", next(times))
    monkeypatch.setattr(setup, "time", clock)
    monkeypatch.setattr(setup, "HB_FILE", str(tmp_path / "heartbeat"))
    monkeypatch.setenv("KIT_T0", "0")
    monkeypatch.setattr(setup, "PLAN", {"max_session_hours": 0.01, "watchdog_gate_lost_min": 5})
    monkeypatch.setattr(setup, "check_and_revive_comfyui", lambda _: None)
    checks = iter([True, None, True, False, False])
    monkeypatch.setattr(setup, "_is_comfy_busy", lambda: next(checks))
    def release(*args):
        raise RuntimeError("would release")
    monkeypatch.setattr(setup, "subprocess", SimpleNamespace(run=release))
    with pytest.raises(RuntimeError, match="would release"):
        setup.watchdog()
    assert clock.now == 420
