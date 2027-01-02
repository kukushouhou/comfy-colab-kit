import asyncio
import json
from pathlib import Path

import pytest

from gate.config import Settings
from gate.colab import ColabError
from gate.profiles import load_profile
from gate.session import Session
from gate.state import State
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parent.parent


def make(tmp_path, colab=None, **env):
    s = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "DEFAULT_PROFILE": "tiny", **env})
    moss_path = ROOT / "profiles/examples/moss-image" if (ROOT / "profiles/examples/moss-image").is_dir() else ROOT / "examples/profiles/moss-image"
    prof = {p.id: p for p in (load_profile(ROOT / "tests/fixtures/profiles/tiny"),
                              load_profile(moss_path))}
    return Session(s, prof, colab or FakeColab())


async def wait_for(pred, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise TimeoutError
        await asyncio.sleep(0.01)


async def test_concurrent_wake_launches_exactly_one_colab():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        colab = FakeColab(new_delay=0.1)
        s = make(Path(d), colab)
        results = await asyncio.gather(*[s.wake(None, by=f"user{i}@x.com") for i in range(25)])
        assert sum(1 for r in results if not r.joined) == 1
        assert sum(1 for r in results if r.joined) == 24
        await wait_for(lambda: s.machine.state == State.READY)
        assert [c for c in colab.calls if c.startswith("new:")] == ["new:comfy:L4"]
        # waking again while ready just joins
        r = await s.wake("moss-image", by="late@x.com")
        assert r.joined and r.profile == "tiny"
        assert len([c for c in colab.calls if c.startswith("new:")]) == 1


async def test_all_viewers_get_the_same_broadcast(tmp_path):
    gate = asyncio.Event()
    s = make(tmp_path, FakeColab(exec_gate=gate))
    q1, q2 = s.bus.subscribe(), s.bus.subscribe()
    await s.wake(None, by="a@x.com")
    gate.set()
    await wait_for(lambda: s.machine.state == State.READY)
    def drain(q):
        out = []
        while not q.empty():
            out.append(q.get_nowait())
        return out
    e1, e2 = drain(q1), drain(q2)
    assert e1 == e2 and len(e1) > 5
    states = [d["state"] for k, d in e1 if k == "state"]
    assert states[0] == "allocating" and states[-1] == "ready"
    assert any(k == "log" and "KIT_READY" in d for k, d in e1)
    assert s.status()["progress"]["download"]["total_gb"] == 2


async def test_state_persisted_and_restored_no_duplicate_vm(tmp_path):
    gate = asyncio.Event()
    colab = FakeColab(exec_gate=gate)
    s = make(tmp_path, colab)
    await s.wake(None, by="a@x.com")
    await wait_for(lambda: "exec" in colab.calls)
    saved = json.loads((tmp_path / "session.json").read_text())
    assert saved["state"] == "installing" and saved["profile"] == "tiny"
    s._task.cancel()
    # simulate gate restart: new Session object, same state dir, VM still alive
    s2 = make(tmp_path, colab)
    s2.restore()
    await s2.reconcile()
    assert "touch_heartbeat" in colab.calls
    assert s2.machine.state == State.INSTALLING
    r = await s2.wake(None, by="b@x.com")
    assert r.joined
    assert len([c for c in colab.calls if c.startswith("new:")]) == 1


async def test_restore_when_vm_gone_goes_to_sleep(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps({"state": "ready", "profile": "tiny",
                                                       "session_started": 1, "since": 1}))
    s = make(tmp_path, FakeColab())
    s.restore()
    await s.reconcile()
    assert s.machine.state == State.SLEEPING


async def test_stop_releases_vm_and_accrues_cu(tmp_path):
    t = [1_000_000.0]
    colab = FakeColab()
    s = make(tmp_path, colab)
    s.clock = s.machine.clock = lambda: t[0]
    s._last_accrual = t[0]
    await s.wake(None, by="a@x.com")
    await wait_for(lambda: s.machine.state == State.READY)
    t[0] += 3600
    await s.stop("test")
    assert s.machine.state == State.SLEEPING and "stop" in colab.calls
    assert sum(s.ledger.per_day.values()) == pytest.approx(1.71, rel=1e-3)


async def test_stop_when_vm_already_unassigned_goes_to_sleep(tmp_path):
    colab = FakeColab()
    async def fake_stop(name):
        raise ColabError("colab stop failed (1): ColabRequestError: 404: Not Found")
    colab.stop = fake_stop
    s = make(tmp_path, colab)
    await s.wake(None)
    await wait_for(lambda: s.machine.state == State.READY)
    await s.stop("user shutdown")
    assert s.machine.state == State.SLEEPING


async def test_setup_failure_marks_failed_then_retry_restarts(tmp_path):
    colab = FakeColab(lines=["KIT_STAGE download start", "KIT_STAGE download fail 3.0", "KIT_FAILED stage=download"])
    s = make(tmp_path, colab)
    await s.wake(None)
    await wait_for(lambda: s.machine.state == State.FAILED)
    colab.lines = ['KIT_READY {}']
    r = await s.wake(None)
    assert not r.joined
    await wait_for(lambda: s.machine.state == State.READY)
    # Setup failure keeps the live GPU attached for the 3-minute grace window and retries in place.
    assert "stop" not in colab.calls


@pytest.mark.parametrize("action", ["retry", "switch"])
async def test_setup_handoff_ignores_previous_stream_tail(tmp_path, action):
    reported = asyncio.Event()
    release_tail = asyncio.Event()
    ready = "KIT_READY {}"
    signal = "KIT_STAGE download fail 3.0" if action == "retry" else ready

    class DelayedSetup(FakeColab):
        async def exec_stream(self, name, code, timeout_s):
            async for line in super().exec_stream(name, code, timeout_s):
                yield line
                if line == signal and not reported.is_set():
                    # The UI already offers retry/switch, but the old CLI is still streaming.
                    reported.set()
                    await release_tail.wait()

    colab = DelayedSetup(lines=["KIT_STAGE download start", signal, "KIT_FAILED stage=download"], new_delay=0)
    s = make(tmp_path, colab)
    await s.wake(None)
    await asyncio.wait_for(reported.wait(), timeout=2)
    previous = s._task
    assert s.machine.state == (State.FAILED if action == "retry" else State.READY)
    colab.lines = [ready]
    try:
        handoff = s.wake(None) if action == "retry" else s.switch("moss-image")
        result = await asyncio.wait_for(handoff, timeout=2)
        assert previous.done()
    finally:
        release_tail.set()
    await asyncio.wait_for(s._task, timeout=2)

    assert not result.joined and not result.refused
    assert s.machine.state == State.READY
    assert s.machine.profile == ("tiny" if action == "retry" else "moss-image")
    assert len(colab.new_kwargs) == 1
    assert colab.calls.count("exec") == 2
    assert "stop" not in colab.calls


async def test_wake_refused_by_budget(tmp_path):
    s = make(tmp_path, FakeColab(), DAILY_CU_BUDGET="1")
    s.ledger.add(2.0)
    r = await s.wake(None)
    assert r.refused == "daily_budget" and s.machine.state == State.SLEEPING


async def test_secrets_go_through_stdin_not_argv(tmp_path):
    tok = tmp_path / "tunnel"
    tok.write_text("tunnel-token-value")
    colab = FakeColab()
    s = make(tmp_path, colab, CF_TUNNEL_TOKEN_FILE=str(tok))
    await s.wake(None)
    await wait_for(lambda: s.machine.state == State.READY)
    assert "tunnel-token-value" in colab.exec_code
    assert not any("tunnel-token-value" in c for c in colab.calls)


async def test_extend_limit(tmp_path):
    s = make(tmp_path, FakeColab())
    assert await s.extend() is True
    assert await s.extend() is False


async def test_logs_and_progress_persisted_and_restored(tmp_path):
    colab = FakeColab(lines=[
        "KIT_STAGE download start",
        'KIT_PROGRESS download {"bytes_done": 500, "bytes_total": 1000}',
        "custom log line from setup",
        "KIT_READY {}",
    ])
    s = make(tmp_path, colab)
    await s.wake(None)
    await wait_for(lambda: s.machine.state == State.READY)

    log_file = tmp_path / "session.log"
    assert log_file.exists()
    content = log_file.read_text()
    assert "custom log line from setup" in content
    assert "KIT_READY" in content

    state_file = tmp_path / "session.json"
    saved = json.loads(state_file.read_text())
    assert saved["progress"]["download"]["bytes_done"] == 500

    s2 = make(tmp_path, colab)
    s2.restore()
    assert s2.progress["download"]["bytes_done"] == 500
    assert any("custom log line from setup" in line for line in s2.bus.logs)
    assert any("KIT_READY" in line for line in s2.bus.logs)


async def test_stage_durations_and_log_archiving(tmp_path):
    colab = FakeColab(lines=[
        "KIT_STAGE bootstrap start",
        "KIT_STAGE bootstrap done 2.5",
        "KIT_STAGE download start",
        "KIT_STAGE download done 10.0",
        "KIT_READY {}",
    ])
    s = make(tmp_path, colab)
    await s.wake(None)
    await wait_for(lambda: s.machine.state == State.READY)

    st = s.status()
    assert "stage_durations" in st
    assert st["stage_durations"]["allocating"]["duration"] is not None
    assert st["stage_durations"]["downloading"]["duration"] == 10.0

    state_file = tmp_path / "session.json"
    saved = json.loads(state_file.read_text())
    assert "stage_durations" in saved
    assert saved["stage_durations"]["downloading"]["duration"] == 10.0

    # Wake again after reset to check archive
    s.machine.state = State.SLEEPING
    await s.wake(None)
    history_dir = tmp_path / "history"
    assert history_dir.is_dir()
    archives = list(history_dir.glob("session-*.log"))
    assert len(archives) >= 1


def test_secret_redaction(tmp_path):
    colab = FakeColab()
    s = make(tmp_path, colab)
    fake_hf = "hf_" + "x" * 32
    fake_jwt = "ey" + "J" * 32 + ".ey" + "K" * 25 + "." + "s" * 20
    s.handle_line("downloading with Bearer secret-auth-token-12345678901234567890")
    s.handle_line(f"HF model with {fake_hf}")
    s.handle_line(f"Access token {fake_jwt}")

    lines = list(s.bus.logs)
    assert not any("secret-auth-token" in line for line in lines)
    assert not any(fake_hf in line for line in lines)
    assert not any(fake_jwt in line for line in lines)
    assert all("[REDACTED_SECRET]" in line for line in lines)


def test_smoke_test_setting_plan(tmp_path):
    from gate.plan import build_plan
    prof = load_profile(ROOT / "tests/fixtures/profiles/tiny")
    s_off = Settings.from_env({"AUTH_DISABLED": "true", "ENABLE_SMOKE_TEST": "false"})
    p_off = build_plan(prof, s_off)
    assert p_off["smoke"] is None

    s_on = Settings.from_env({"AUTH_DISABLED": "true", "ENABLE_SMOKE_TEST": "true"})
    p_on = build_plan(prof, s_on)
    # tiny profile does not have smoke, so smoke remains None
    assert p_on["smoke"] is None


def test_zero_clients_tracking_on_ready(tmp_path):
    s = make(tmp_path)
    s.machine.to(State.ALLOCATING)
    s.machine.to(State.INSTALLING)
    s.machine.to(State.DOWNLOADING)
    s.machine.to(State.BOOTING)
    assert s.open_clients == 0
    assert s.clients_zero_since is None
    s.handle_line("KIT_READY {}")
    assert s.machine.state == State.READY
    assert s.clients_zero_since is not None  # tracked immediately since 0 clients were connected
    # Client opens
    s.client_opened("c1")
    assert s.open_clients == 1
    assert s.clients_zero_since is None
    # Client closes
    s.client_closed("c1")
    assert s.open_clients == 0
    assert s.clients_zero_since is not None


async def test_initiator_tracking_and_can_stop_policy(tmp_path):
    s = make(tmp_path, OWNER_ONLY_CONTROL="false", OWNER_EMAILS="boss@x.com")
    assert not s.can_stop(email="alice@x.com", ip="1.2.3.4")

    # Alice wakes session from IP 1.2.3.4
    res = await s.wake(None, by="alice@x.com", ip="1.2.3.4")
    assert not res.joined
    assert s.woken_by == "alice@x.com"
    assert s.woken_by_ip == "1.2.3.4"

    # Alice can stop (by email or IP)
    assert s.can_stop(email="alice@x.com", ip="9.9.9.9", is_owner=False)
    assert s.can_stop(email="other@x.com", ip="1.2.3.4", is_owner=False)

    # Bob cannot stop
    assert not s.can_stop(email="bob@x.com", ip="5.6.7.8", is_owner=False)

    # Boss (super-admin) can always stop
    assert s.can_stop(email="boss@x.com", ip="5.6.7.8", is_owner=True)

    # Persistence preserves initiator
    s.persist()
    s2 = make(tmp_path, OWNER_ONLY_CONTROL="false", OWNER_EMAILS="boss@x.com")
    s2.restore()
    assert s2.woken_by == "alice@x.com"
    assert s2.woken_by_ip == "1.2.3.4"
    assert s2.can_stop(email="alice@x.com", ip="9.9.9.9")
    assert not s2.can_stop(email="bob@x.com", ip="5.6.7.8")

    # Stopping resets initiator
    await s.stop("done")
    assert s.machine.state == State.SLEEPING
    assert s.woken_by == ""
    assert s.woken_by_ip == ""
    assert not s.can_stop(email="alice@x.com", ip="1.2.3.4")


async def test_owner_only_control_session_policy(tmp_path):
    # Mode B (default): Only owners can stop even if non-owner is set as initiator
    s = make(tmp_path, OWNER_ONLY_CONTROL="true", OWNER_EMAILS="boss@x.com")
    res = await s.wake(None, by="boss@x.com", ip="1.2.3.4")
    assert not res.joined

    # Non-owner cannot stop
    assert not s.can_stop(email="alice@x.com", ip="1.2.3.4", is_owner=False)
    # Boss (owner) can stop
    assert s.can_stop(email="boss@x.com", ip="9.9.9.9", is_owner=True)


async def test_on_demand_fetch_resets_download_progress_and_recovers_from_error(tmp_path):
    s = make(tmp_path)
    # Transition directly to ready with stale 100% boot download progress and an on-demand workflow
    s.machine.to(State.ALLOCATING)
    s.machine.to(State.INSTALLING)
    s.machine.to(State.DOWNLOADING)
    s.machine.to(State.BOOTING)
    s.machine.to(State.READY)
    s.machine.profile = next(iter(s.profiles))
    wf_id = next(iter(s.profiles[s.machine.profile].workflows))
    s.on_demand = [wf_id]
    s.fetch_error = "previous timeout"
    s.progress["download"] = {
        "bytes_done": 999999, "bytes_total": 999999, "bytes_per_s": 500, "eta_s": 0,
        "files_done": 3, "files_total": 3,
    }

    # 1. Silent stream end without KIT_FETCHED must record fetch_error (not false success)
    refusal = await s.fetch([wf_id])
    assert refusal == ""
    assert s.fetch_error == ""
    assert s.progress["download"]["bytes_done"] == 0
    assert s.progress["download"]["files_done"] == 0
    assert s.progress["download"]["files_total"] >= 1
    if s._fetch_task:
        await s._fetch_task
    assert s.fetch_error == "fetch ended without KIT_FETCHED"
    assert wf_id in s.on_demand

    # 2. Retry with real KIT_PROGRESS + KIT_FETCHED clears on_demand and fetch_error
    async def _ok_exec_stream(name, code, timeout_s=600):
        yield 'KIT_PROGRESS download {"bytes_done": 500, "bytes_total": 1000, "bytes_per_s": 250, "eta_s": 2, "files_done": 0, "files_total": 1}'
        yield f'KIT_FETCHED {{"workflows": ["{wf_id}"]}}'

    s.colab.exec_stream = _ok_exec_stream
    refusal2 = await s.fetch([wf_id])
    assert refusal2 == ""
    if s._fetch_task:
        await s._fetch_task
    assert s.fetch_error == ""
    assert wf_id not in s.on_demand
    assert s.progress["download"]["bytes_done"] == 500
    assert s.progress["download"]["bytes_per_s"] == 250


async def test_upload_transient_retry_and_proxy_token_redaction(tmp_path, monkeypatch):
    import sys as _sys
    from gate.colab import (
        ColabCLI,
        ColabError,
        clip_redacted,
        is_fatal_alloc_error,
        is_retryable_upload_error,
        is_transient_network_error,
        redact_secrets,
    )

    fake_jwt = "ey" + ("J" * 38) + "." + ("a" * 82) + "." + ("b" * 86)
    raw_cli_output = (
        "HTTPSConnectionPool(host='8080-gpu-g4-s-euw4a0-test.prod.colab.dev', port=443): "
        "Max retries exceeded with url: /api/contents/content/kit.tgz?colab-runtime-proxy-token="
        + fake_jwt
        + " (Caused by ConnectTimeoutError(<HTTPSConnection>, 'Connection timed out. (connect timeout=60)'))"
    )
    redacted = redact_secrets(raw_cli_output)
    assert fake_jwt not in redacted
    assert "eyJJJJ" not in redacted
    assert "colab-runtime-proxy-token=[REDACTED_SECRET]" in redacted
    assert "ConnectTimeoutError" in redacted
    # Idempotence across repeated redaction passes (ColabCLI -> Broadcaster -> Machine.to -> restore)
    assert redact_secrets(redact_secrets(redacted)) == redacted
    assert "[REDACTED_SECRET]]" not in redact_secrets(redacted)

    # Rich box-wrapped JWT, opaque Bearer split at word boundary, and Base64 `+`/`/` split at border
    wrapped_jwt = (
        "│ /api/contents/kit.tgz?colab-runtime-proxy-token=" + fake_jwt[:60] + " │\n"
        "│ " + fake_jwt[60:140] + " │\n"
        "│ " + fake_jwt[140:] + " (Caused by ConnectTimeoutError) │"
    )
    redacted_wrapped = redact_secrets(wrapped_jwt)
    assert fake_jwt[:20] not in redacted_wrapped
    assert fake_jwt[70:90] not in redacted_wrapped
    assert fake_jwt[150:170] not in redacted_wrapped

    opaque_tok = "opAqUe_ToKeN+" + ("z" * 16) + "/" + ("q" * 16)
    wrapped_bearer = (
        "│ Authorization: Bearer │\n"
        "│ " + opaque_tok[:14] + " │\n"
        "│ " + opaque_tok[14:] + " │"
    )
    redacted_bearer = redact_secrets(wrapped_bearer)
    assert "opAqUe" not in redacted_bearer
    assert "zzzzzz" not in redacted_bearer
    assert "qqqqqq" not in redacted_bearer

    # Named secret inside JSON payload must preserve valid JSON delimiters
    json_line = 'KIT_FETCH_FAILED {"error": "bad token", "HF_TOKEN": "' + ("t" * 28) + '"}'
    clean_json_line = redact_secrets(json_line)
    assert ("t" * 10) not in clean_json_line
    parsed_payload = json.loads(clean_json_line.split(" ", 1)[1])
    assert parsed_payload["HF_TOKEN"] == "[REDACTED_SECRET]"

    # Deterministic local OSErrors must never be misclassified as transient network errors
    assert is_transient_network_error(FileNotFoundError("no colab binary")) is False
    assert is_transient_network_error(PermissionError("permission denied")) is False
    assert is_transient_network_error(OSError(22, "Invalid argument")) is False  # EINVAL
    assert is_retryable_upload_error(FileNotFoundError("missing kit.tgz")) is False
    assert is_retryable_upload_error(ColabError("colab upload failed: HTTP 503 Service Unavailable")) is True
    assert is_retryable_upload_error(ColabError("colab upload failed: 429 Too Many Requests")) is True

    # Normal words wrapped across Rich borders must NOT be glued without spaces (preserving error classification)
    wrapped_words = "│ connection │\n│ timed out │\n│ status │\n│ 401 │\n│ token │\n│ expired │"
    clean_words = redact_secrets(wrapped_words)
    assert "connectiontimed" not in clean_words and "status401" not in clean_words and "tokenexpired" not in clean_words
    assert is_fatal_alloc_error(clean_words) is True
    assert is_retryable_upload_error("│ connection │\n│ timed out │") is True

    # URL-encoded `%3D`, closing brace `}`, and `clip_redacted` placeholder boundary integrity
    brace_tok = redact_secrets("{access_token%3D" + ("s" * 28) + "}")
    assert brace_tok == "{access_token%3D[REDACTED_SECRET]}"
    clipped = clip_redacted("x" * 170 + "[REDACTED_SECRET] trailing", 180)
    assert clipped.endswith("[REDACTED_SECRET]")

    # Direct ColabCLI._run non-zero exit redaction & ColabCLI.upload timeout=150 contract
    cli = ColabCLI(binary=_sys.executable)
    with pytest.raises(ColabError) as cli_exc:
        await cli._run("-c", f"import sys; sys.stderr.write('oxy-token={fake_jwt}\\n'); sys.exit(1)")
    assert fake_jwt not in str(cli_exc.value) and "[REDACTED_SECRET]" in str(cli_exc.value)
    recorded_timeouts = []

    async def _spy_run(*args, **kwargs):
        recorded_timeouts.append((args, kwargs.get("timeout")))
        return ""

    monkeypatch.setattr(cli, "_run", _spy_run)
    await cli.upload("sess", "a.tgz", "/content/kit.tgz")
    assert recorded_timeouts == [(("upload", "-s", "sess", "a.tgz", "/content/kit.tgz"), 150)]

    # 1) Transient ConnectTimeoutError on switch upload retries and recovers without dropping into FAILED
    s = make(tmp_path)
    s._upload_retry_base_s = 0.0
    # Machine.to idempotent note redaction & _force listener Event redaction
    idem_ev = s.machine.to(State.SLEEPING, f"oxy-token={fake_jwt}")
    assert fake_jwt not in idem_ev.note and "[REDACTED_SECRET]" in idem_ev.note

    pids = list(s.profiles.keys())
    first_pid, second_pid = pids[0], pids[-1]
    await s.wake(first_pid, accelerator="G4")
    await s._task
    assert s.machine.state == State.READY
    assert s.active_accelerator == "G4"

    upload_attempts = 0

    async def _flaky_upload(name, src, dst):
        nonlocal upload_attempts
        upload_attempts += 1
        if upload_attempts < 3:
            clean_tail = redact_secrets(raw_cli_output)[-500:]
            raise ColabError(f"colab upload failed (1): {clean_tail}")

    s.colab.upload = _flaky_upload
    res = await s.switch(second_pid, by="boss@x.com")
    assert res.mode == "in_place"
    await s._task
    assert upload_attempts == 3
    assert s.machine.state == State.READY
    assert s.machine.profile == second_pid

    # 2) Persistent upload failure transitions to FAILED with fully redacted reason & preserved ConnectTimeoutError
    async def _always_fail_upload(name, src, dst):
        raise ColabError(f"colab upload failed (1): oxy-token={fake_jwt} (Caused by ConnectTimeoutError(<HTTPSConnection>))")

    s.colab.upload = _always_fail_upload
    await s.switch(first_pid, by="boss@x.com")
    await s._task
    assert s.machine.state == State.FAILED
    assert s.active_accelerator == "G4"
    assert fake_jwt not in s.machine.reason
    assert "[REDACTED_SECRET]]" not in s.machine.reason
    assert "eyJJJJ" not in s.machine.reason
    assert "ConnectTimeoutError" in s.machine.reason
    assert all(fake_jwt not in ln and "eyJJJJ" not in ln for ln in s.bus.logs)
    persisted_text = s.state_file.read_text(encoding="utf-8")
    assert fake_jwt not in persisted_text

    # _force listener Event & restore() historical log/progress redaction
    observed_events = []
    s.machine.listeners.append(observed_events.append)
    s._force(State.SLEEPING, f"forced stop proxy-token={fake_jwt}")
    assert observed_events and fake_jwt not in observed_events[-1].note
    s.log_file.write_text(f"legacy unredacted line oxy-token={fake_jwt}\n{wrapped_jwt}\n", encoding="utf-8")
    s.state_file.write_text(
        json.dumps({"state": "failed", "reason": f"oxy-token={fake_jwt}", "progress": {"err": f"proxy-token={fake_jwt}"}}),
        encoding="utf-8",
    )
    s2 = make(tmp_path)
    s2.restore()
    assert fake_jwt not in s2.machine.reason and "[REDACTED_SECRET]]" not in s2.machine.reason
    assert fake_jwt not in json.dumps(s2.progress)
    assert all(fake_jwt not in ln and fake_jwt[70:90] not in ln for ln in s2.bus.logs)

    # 3) Fatal 401 auth failure & deterministic FileNotFoundError must NOT retry upload
    auth_attempts = 0

    async def _auth_fail_upload(name, src, dst):
        nonlocal auth_attempts
        auth_attempts += 1
        raise ColabError("colab upload failed (1): HTTP 401 Unauthorized - please re-authenticate")

    s.colab.upload = _auth_fail_upload
    await s.wake(second_pid)
    await s._task
    assert auth_attempts == 1
    assert s.machine.state == State.FAILED

    fnf_attempts = 0

    async def _fnf_upload(name, src, dst):
        nonlocal fnf_attempts
        fnf_attempts += 1
        raise FileNotFoundError("colab binary missing")

    s.colab.upload = _fnf_upload
    await s.wake(second_pid)
    await s._task
    assert fnf_attempts == 1
    assert s.machine.state == State.FAILED

    # 4) Failed switch("B") from running "A" preserves `_vm_installed_profile == "A"`:
    # retrying "B" sets `in_place_switch=True`, whereas waking "A" back sets `in_place_switch=False`.
    await s.stop("reset-for-switch-test")
    s.colab = FakeColab(new_delay=0)
    await s.wake(first_pid, accelerator="G4")
    await s._task
    assert s.machine.state == State.READY
    s.colab.upload = _always_fail_upload
    await s.switch(second_pid, by="boss@x.com")
    await s._task
    assert s.machine.state == State.FAILED
    captured_plans = []

    async def _capture_tgz_upload(name, src, dst):
        import tarfile as _tarfile
        if dst == "/content/kit.tgz":
            with _tarfile.open(src, "r:gz") as tf:
                captured_plans.append(json.loads(tf.extractfile("plan.json").read().decode("utf-8")))

    s.colab.upload = _capture_tgz_upload
    await s.wake(second_pid)
    await s._task
    assert captured_plans[-1]["profile"] == second_pid
    assert captured_plans[-1]["in_place_switch"] is True


async def test_kit_failed_replaces_generic_stage_fail_reason_and_fetch_injects_hf_token(tmp_path):
    hf_file = tmp_path / "hf_tok"
    fake_hf = "hf_" + ("x" * 28)
    hf_file.write_text(fake_hf, encoding="utf-8")
    colab = FakeColab(
        lines=[
            "KIT_STAGE download start",
            "KIT_STAGE download fail 231.4",
            f"KIT_FAILED stage=download error=RuntimeError('403 on flux-2-klein token={fake_hf}')",
        ],
        new_delay=0,
    )
    s = make(tmp_path, colab, HF_TOKEN_FILE=str(hf_file))
    refined_events = []
    s.machine.listeners.append(refined_events.append)
    await s.wake(None)
    await s._task
    assert s.machine.state == State.FAILED
    assert s.machine.reason != "stage download failed"
    assert "403 on flux-2-klein" in s.machine.reason
    assert fake_hf not in s.machine.reason
    assert "[REDACTED_SECRET]" in s.machine.reason
    assert s.machine.history[-1].note == s.machine.reason
    assert any("403 on flux-2-klein" in ev.note and fake_hf not in ev.note for ev in refined_events)

    # Verify on-demand fetch also injects HF_TOKEN into the kernel exec environment
    await s.stop("reset")
    colab.lines = ["KIT_READY {}"]
    await s.wake("moss-image")
    await s._task
    assert s.machine.state == State.READY
    assert "chinoll-edit-single" in s.on_demand

    captured_fetch_code = []

    async def _capture_exec_stream(name, code, timeout_s=600):
        captured_fetch_code.append(code)
        yield 'KIT_FETCHED {"workflows": ["chinoll-edit-single"]}'

    s.colab.exec_stream = _capture_exec_stream
    assert await s.fetch(["chinoll-edit-single"]) == ""
    if s._fetch_task:
        await s._fetch_task
    assert len(captured_fetch_code) == 1
    assert "HF_TOKEN" in captured_fetch_code[0]
    assert fake_hf in captured_fetch_code[0]
    assert "_kit_prev_plan" in captured_fetch_code[0]
    assert "chinoll-edit-single" not in s.on_demand

    # Empty KIT_FAILED must NOT overwrite specific "stage download failed" with generic "setup failed"
    s.colab = FakeColab(
        lines=["KIT_STAGE download start", "KIT_STAGE download fail 12.0", "KIT_FAILED   "],
        new_delay=0,
    )
    await s.stop("reset-empty-kit-failed")
    await s.wake(None)
    await s._task
    assert s.machine.state == State.FAILED
    assert s.machine.reason == "stage download failed"

    # Emptying HF_TOKEN_FILE makes subsequent `_fetch()` pop stale `HF_TOKEN` from kernel env
    hf_file.write_text("", encoding="utf-8")
    await s.stop("reset-pop-hf")
    s.colab.lines = ["KIT_READY {}"]
    await s.wake("moss-image")
    await s._task
    captured_fetch_code.clear()
    s.colab.exec_stream = _capture_exec_stream
    assert await s.fetch(["chinoll-edit-single"]) == ""
    if s._fetch_task:
        await s._fetch_task
    assert "os.environ.pop('HF_TOKEN', None)" in captured_fetch_code[0]







