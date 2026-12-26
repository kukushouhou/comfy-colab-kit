import asyncio
import copy
import json
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock

import jsonschema
import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from gate.app import SESSION, build_app
from gate.colab import (
    ColabCLI,
    ColabError,
    is_retryable_alloc_error,
    parse_session_details,
)
from gate.config import DEFAULT_CU_RATES, Settings
from gate.plan import build_fetch_plan, build_plan
from gate.profiles import ProfileError, load_profile, parse_profile
from gate.session import Session
from gate.state import State
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_FILE = ROOT / "packages/schemas/profile.schema.json"
SCHEMA = json.loads(SCHEMA_FILE.read_text())


async def wait_for(pred, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise TimeoutError
        await asyncio.sleep(0.01)


def test_colab_cli_env_defaults_and_high_mem(monkeypatch):
    monkeypatch.delenv("REQUEST_TIMEOUT", raising=False)
    monkeypatch.delenv("COLAB_CLI_REQUEST_TIMEOUT", raising=False)
    monkeypatch.delenv("COLAB_CLI_ASSIGN_RETRIES", raising=False)
    monkeypatch.delenv("COLAB_CLI_RETRY_BACKOFF", raising=False)
    cli = ColabCLI()
    assert cli.env["REQUEST_TIMEOUT"] == "60"
    assert cli.env["COLAB_CLI_REQUEST_TIMEOUT"] == "60"
    assert cli.env["COLAB_CLI_ASSIGN_RETRIES"] == "1"
    assert cli.env["COLAB_CLI_RETRY_BACKOFF"] == "6"

    monkeypatch.setenv("REQUEST_TIMEOUT", "90")
    cli2 = ColabCLI()
    assert cli2.env["REQUEST_TIMEOUT"] == "90"
    assert cli2.env["COLAB_CLI_REQUEST_TIMEOUT"] == "90"


async def test_colab_cli_new_passes_high_mem_only_when_supported(monkeypatch):
    calls = []

    async def fake_run(self, *args, stdin=None, timeout=600):
        calls.append((args, timeout))
        return ""

    monkeypatch.setattr(ColabCLI, "_run", fake_run)
    cli = ColabCLI()

    await cli.new("comfy", "A100", high_mem=True, timeout=150)
    await cli.new("comfy", "T4", high_mem=True, timeout=120)
    await cli.new("comfy", "L4", high_mem=True, timeout=150)
    await cli.new("comfy", "G4", high_mem=True, timeout=150)
    await cli.new("comfy", "A100", high_mem=False, timeout=150)

    assert calls == [
        (("new", "-s", "comfy", "--gpu", "A100", "--high-mem"), 150),
        (("new", "-s", "comfy", "--gpu", "T4", "--high-mem"), 120),
        (("new", "-s", "comfy", "--gpu", "L4"), 150),
        (("new", "-s", "comfy", "--gpu", "G4"), 150),
        (("new", "-s", "comfy", "--gpu", "A100"), 150),
    ]


def test_parse_session_details_including_webui():
    out = (
        "[comfy] gpu-a100-s-abc | Hardware: NVIDIA A100-SXM4-80GB | Shape: High-RAM | Variant: GPU\n"
        "[?] gpu-l4-s-xyz | Hardware: NVIDIA L4 | Shape: Standard | Variant: GPU\n"
        "[blackwell] gpu-g4-s-999 | Hardware: NVIDIA RTX PRO 6000 | Shape: Standard | Variant: GPU\n"
    )
    parsed = parse_session_details(out)
    assert parsed["comfy"]["endpoint"] == "gpu-a100-s-abc"
    assert parsed["comfy"]["hardware"] == "NVIDIA A100-SXM4-80GB"
    assert parsed["comfy"]["shape"] == "High-RAM"
    assert parsed["comfy"]["variant"] == "GPU"
    assert parsed["comfy"]["accelerator"] == "A100"

    assert parsed["?"]["accelerator"] == "L4"
    assert parsed["blackwell"]["accelerator"] == "G4"


async def test_session_details_handles_no_active_session(monkeypatch):
    async def fake_run(self, *args, stdin=None, timeout=600):
        raise ColabError("colab sessions failed (1): No active sessions found on server.")

    monkeypatch.setattr(ColabCLI, "_run", fake_run)
    assert await ColabCLI().session_details() == {}


@pytest.mark.parametrize("err,expected", [
    (ColabError("colab new failed (1): HTTP 503 Service Unavailable"), True),
    ("No GPU capacity available right now", True),
    ("Resource unavailable; try again", True),
    ("colab new timed out", True),
    ("Request timeout waiting for assignment", True),
    ("quota temporarily unavailable", True),
    (asyncio.TimeoutError(), True),
    ("401 Unauthorized", False),
    ("403 Forbidden: quota exceeded", False),
    ("Please re-authenticate using colab login", False),
    ("OAuth token expired: invalid_grant", False),
    ("invalid accelerator BOGUS", False),
])
def test_is_retryable_alloc_error(err, expected):
    assert is_retryable_alloc_error(err) is expected


def test_config_resilience_defaults_and_cu_rates():
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    assert "profiles/examples/minimax-h3-video" in s.profiles
    assert s.colab_fallback_accelerators == ()
    assert s.colab_alloc_retries == 1
    assert s.colab_alloc_timeout_s == 95
    assert s.colab_alloc_backoff_s == 5.0
    assert s.cu_rates_by_gpu == DEFAULT_CU_RATES
    assert s.cu_rate_for("T4") == 1.15
    assert s.cu_rate_for("L4") == 1.71
    assert s.cu_rate_for("A100", high_mem=False) == 5.4
    assert s.cu_rate_for("A100", high_mem=True) == 7.2
    assert s.cu_rate_for("G4") == 9.4
    assert s.cu_rate_for("H100") == 18.0

    s2 = Settings.from_env({
        "AUTH_DISABLED": "true",
        "CU_PER_HOUR": "1.90",
        "COLAB_FALLBACK_ACCELERATORS": "G4, L4",
        "COLAB_ALLOC_RETRIES": "3",
        "COLAB_ALLOC_TIMEOUT_S": "120",
        "COLAB_ALLOC_BACKOFF_S": "5.5",
    })
    assert s2.colab_fallback_accelerators == ("G4", "L4")
    assert s2.colab_alloc_retries == 3
    assert s2.colab_alloc_timeout_s == 120
    assert s2.colab_alloc_backoff_s == 5.5
    assert s2.cu_rate_for("L4") == 1.90


def _triprism_like_profile_dict():
    base = yaml.safe_load((ROOT / "tests/fixtures/profiles/tiny/profile.yaml").read_text())
    base["id"] = "triprism-test"
    base["accelerator"] = "A100"
    base["fallback_accelerators"] = ["G4", "L4"]
    base["high_mem"] = True
    base["model_aliases"] = {
        "upstream_dit.safetensors": "dit-triprism-int8",
    }
    base["model_aliases_by_gpu"] = {
        "L4": {
            "upstream_dit.safetensors": "dit-triprism-tiny",
            "triprism_int8.safetensors": "dit-triprism-tiny",
        }
    }
    base["models"] = [
        {
            "id": "dit-triprism-int8",
            "dest": "diffusion_models/triprism_int8.safetensors",
            "url": "hf://org/repo/triprism_int8.safetensors",
            "size_gb": 19.6,
            "license": "apache-2.0",
            "core": True,
        },
        {
            "id": "dit-triprism-tiny",
            "dest": "diffusion_models/triprism_tiny.safetensors",
            "url": "hf://org/repo/triprism_tiny.safetensors",
            "size_gb": 8.2,
            "license": "apache-2.0",
        },
        {
            "id": "latent-up",
            "dest": "latent_upscale_models/upscaler.safetensors",
            "url": "hf://org/repo/upscaler.safetensors",
            "size_gb": 0.8,
            "license": "apache-2.0",
        },
    ]
    base["workflows"][0]["models"] = ["dit-triprism-int8"]
    return base


def test_profile_schema_and_plan_gpu_alias_substitution():
    d = _triprism_like_profile_dict()
    jsonschema.validate(d, SCHEMA)
    p = parse_profile(d, ROOT)
    assert p.accelerator == "A100"
    assert p.fallback_accelerators == ("G4", "L4")
    assert p.high_mem is True
    assert p.summary()["fallback_accelerators"] == ["G4", "L4"]
    assert p.summary()["high_mem"] is True

    s = Settings.from_env({"AUTH_DISABLED": "true"})

    plan_a100 = build_plan(p, s, actual_accelerator="A100")
    assert [m["id"] for m in plan_a100["models"]] == ["dit-triprism-int8"]
    assert plan_a100["models"][0]["core"] is True
    assert plan_a100["model_aliases"]["upstream_dit.safetensors"] == "triprism_int8.safetensors"

    plan_l4 = build_plan(p, s, actual_accelerator="L4")
    l4_ids = [m["id"] for m in plan_l4["models"]]
    assert l4_ids == ["dit-triprism-tiny"]
    assert plan_l4["models"][0]["core"] is True
    assert "dit-triprism-int8" not in l4_ids
    assert plan_l4["model_aliases"]["upstream_dit.safetensors"] == "triprism_tiny.safetensors"

    fetch_l4 = build_fetch_plan(p, s, ["examples-img2img"], actual_accelerator="L4")
    assert [m["id"] for m in fetch_l4["models"]] == ["dit-triprism-tiny"]

    bad = copy.deepcopy(d)
    bad["model_aliases_by_gpu"]["L4"]["x.safetensors"] = "missing-model"
    with pytest.raises(ProfileError, match="unknown model"):
        parse_profile(bad, ROOT)


def _make_session(tmp_path, colab, profile_dict=None, **env):
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "COLAB_ALLOC_RETRIES": "2",
        "COLAB_ALLOC_BACKOFF_S": "0",
        **env,
    })
    p = parse_profile(profile_dict or _triprism_like_profile_dict(), ROOT)
    return Session(s, {p.id: p}, colab)


async def test_session_fallback_chain_and_l4_plan_and_cu(tmp_path):
    uploaded_plans = []

    class FallbackColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}:hm={high_mem}")
            if accelerator in ("A100", "G4"):
                raise ColabError("colab new failed (1): HTTP 503 Service Unavailable")
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

        async def upload(self, name, src, dst):
            self.calls.append("upload")
            with tarfile.open(src, "r:gz") as tar:
                uploaded_plans.append(json.loads(tar.extractfile("plan.json").read()))

    t = [1_000_000.0]
    colab = FallbackColab()
    sess = _make_session(tmp_path, colab)
    sess.clock = sess.machine.clock = lambda: t[0]
    sess._last_accrual = t[0]

    await sess.wake("triprism-test")
    await wait_for(lambda: sess.machine.state == State.READY)

    assert colab.calls.count("new:comfy:A100:hm=True") == 2
    assert colab.calls.count("new:comfy:G4:hm=False") == 2
    assert colab.calls.count("new:comfy:L4:hm=False") == 1
    assert sess.status()["accelerator"] == "L4"
    assert sess.status()["cu"]["per_hour"] == 1.71
    assert any("falling back to G4" in line for line in sess.bus.logs)
    assert any("falling back to L4" in line for line in sess.bus.logs)

    # Plan uploaded to VM must use L4-appropriate checkpoint only
    assert [m["id"] for m in uploaded_plans[0]["models"]] == ["dit-triprism-tiny"]
    assert uploaded_plans[0]["models"][0]["core"] is True

    # Verify accrual uses 1.71 for L4 and resets active_accelerator on stop
    t[0] += 3600
    await sess.stop("done")
    assert sum(sess.ledger.per_day.values()) == pytest.approx(1.71, rel=1e-3)
    assert sess.status()["accelerator"] == ""


async def test_session_a100_high_mem_cu_and_g4_override(tmp_path):
    t = [1_000_000.0]
    colab = FakeColab()
    sess = _make_session(tmp_path, colab)
    sess.clock = sess.machine.clock = lambda: t[0]
    sess._last_accrual = t[0]

    await sess.wake("triprism-test")
    await wait_for(lambda: sess.machine.state == State.READY)
    assert sess.status()["accelerator"] == "A100"
    assert sess.status()["cu"]["per_hour"] == 7.2
    assert colab.new_kwargs[0]["high_mem"] is True

    t[0] += 3600
    await sess.stop("done")
    assert sum(sess.ledger.per_day.values()) == pytest.approx(7.2, rel=1e-3)

    # Now force G4 via wake accelerator override
    await sess.wake("triprism-test", accelerator="G4")
    await wait_for(lambda: sess.machine.state == State.READY)
    assert sess.status()["accelerator"] == "G4"
    assert sess.status()["cu"]["per_hour"] == 9.4
    t[0] += 3600
    await sess.stop("done")
    assert sum(sess.ledger.per_day.values()) == pytest.approx(7.2 + 9.4, rel=1e-3)


async def test_allocation_reconciliation_adopts_vm_after_timeout(tmp_path):
    class TimeoutButLiveColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            self.live.add(name)
            self.live_details[name] = {"hardware": "NVIDIA A100-SXM4-80GB", "shape": "High-RAM", "accelerator": "A100"}
            raise ColabError("colab new timed out")

    colab = TimeoutButLiveColab()
    sess = _make_session(tmp_path, colab)
    await sess.wake("triprism-test")
    await wait_for(lambda: sess.machine.state == State.READY)
    assert [c for c in colab.calls if c.startswith("new:")] == ["new:comfy:A100"]
    assert sess.status()["accelerator"] == "A100"
    assert sess.status()["cu"]["per_hour"] == 7.2


async def test_fatal_auth_error_stops_immediately_without_retry_or_fallback(tmp_path):
    class AuthFailColab(FakeColab):
        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            raise ColabError("colab new failed (1): 401 Unauthorized: please re-authenticate")

    colab = AuthFailColab()
    sess = _make_session(tmp_path, colab)
    await sess.wake("triprism-test")
    await wait_for(lambda: sess.machine.state == State.FAILED)
    assert [c for c in colab.calls if c.startswith("new:")] == ["new:comfy:A100"]


async def test_wake_endpoint_accepts_and_validates_accelerator(tmp_path):
    s = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "DEFAULT_PROFILE": "triprism-test"})
    p = parse_profile(_triprism_like_profile_dict(), ROOT)
    colab = FakeColab()
    app = build_app(s, colab, {p.id: p}, run_background=False)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        bad = await c.post("/_gate/wake", json={"profile": "triprism-test", "accelerator": "BOGUS"})
        assert bad.status == 400
        assert (await bad.json())["error"] == "invalid_accelerator"

        ok = await c.post("/_gate/wake", json={"profile": "triprism-test", "accelerator": "G4"})
        assert ok.status == 202
        sess = app[SESSION]
        await wait_for(lambda: sess.machine.state == State.READY)
        assert sess.status()["accelerator"] == "G4"
        assert sess.status()["cu"]["per_hour"] == 9.4
    finally:
        await c.close()


def test_overrides_by_gpu_merging_and_validation():
    d = _triprism_like_profile_dict()
    d["workflows"][0]["overrides"] = [
        {"node": 3, "widget_index": 0, "value": 8},
        {"node": 4, "widget_index": 1, "value": "euler"},
    ]
    d["workflows"][0]["overrides_by_gpu"] = {
        "L4": [{"node": 3, "widget_index": 0, "value": 4}, {"node": 115, "widget_index": 1, "value": 0.4}],
        "A100": [{"node": 115, "widget_index": 1, "value": 0.8}],
    }
    jsonschema.validate(d, SCHEMA)
    p = parse_profile(d, ROOT)
    s = Settings.from_env({"AUTH_DISABLED": "true"})

    # No actual_accelerator -> keeps base overrides untouched (backward compatibility)
    plan_default = build_plan(p, s)
    assert plan_default["workflows"][0]["overrides"] == [
        {"node": 3, "widget_index": 0, "value": 8},
        {"node": 4, "widget_index": 1, "value": "euler"},
    ]

    # L4 overrides duplicate (3, 0) in place and appends (115, 1)
    plan_l4 = build_plan(p, s, actual_accelerator="L4")
    assert plan_l4["workflows"][0]["overrides"] == [
        {"node": 3, "widget_index": 0, "value": 4},
        {"node": 4, "widget_index": 1, "value": "euler"},
        {"node": 115, "widget_index": 1, "value": 0.4},
    ]

    # A100 keeps base overrides and appends (115, 1)=0.8
    plan_a100 = build_plan(p, s, actual_accelerator="A100")
    assert plan_a100["workflows"][0]["overrides"] == [
        {"node": 3, "widget_index": 0, "value": 8},
        {"node": 4, "widget_index": 1, "value": "euler"},
        {"node": 115, "widget_index": 1, "value": 0.8},
    ]

    bad_gpu = copy.deepcopy(d)
    bad_gpu["workflows"][0]["overrides_by_gpu"]["B200"] = []
    with pytest.raises(ProfileError, match="unknown accelerator"):
        parse_profile(bad_gpu, ROOT)

    bad_item = copy.deepcopy(d)
    bad_item["workflows"][0]["overrides_by_gpu"]["L4"] = [{"node": True, "widget_index": 0, "value": 1}]
    with pytest.raises(ProfileError, match="node must be an integer or string"):
        parse_profile(bad_item, ROOT)


def test_minimax_h3_video_per_gpu_vae_and_megapixels():
    p = load_profile(ROOT / "profiles/examples/minimax-h3-video")
    s = Settings.from_env({"AUTH_DISABLED": "true"})

    def _wf_mp(plan, wid):
        w = next(x for x in plan["workflows"] if x["id"] == wid)
        nid = 30 if wid == "h3-extender-latent" else 115
        return next(o["value"] for o in w["overrides"] if o["node"] == nid and o["widget_index"] == 1)

    plan_a100 = build_plan(p, s, actual_accelerator="A100")
    a100_models = {m["id"] for m in plan_a100["models"]}
    assert {"sol-vae-fp16", "video-vae-fp16"} <= a100_models
    assert not ({"sol-vae-int8", "video-vae-int8"} & a100_models)
    assert plan_a100["model_aliases"]["minimax_h3_video_vae_int8_convrot.safetensors"] == "minimax_h3_video_vae_fp16.safetensors"
    assert plan_a100["model_aliases"]["qwen3vl_32b_minimax_h3_int4_convrot.safetensors"] == "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
    for wid in ("h3-r2v", "h3-i2v", "h3-extend", "h3-extender-latent", "h3-controlnet"):
        assert _wf_mp(plan_a100, wid) == 0.8

    plan_g4 = build_plan(p, s, actual_accelerator="G4")
    assert {"sol-vae-fp16", "video-vae-fp16"} <= {m["id"] for m in plan_g4["models"]}
    for wid in ("h3-r2v", "h3-i2v", "h3-extend", "h3-extender-latent", "h3-controlnet"):
        assert _wf_mp(plan_g4, wid) == 0.9

    plan_l4 = build_plan(p, s, actual_accelerator="L4")
    l4_models = {m["id"] for m in plan_l4["models"]}
    assert {"sol-vae-int8", "video-vae-int8"} <= l4_models
    assert not ({"sol-vae-fp16", "video-vae-fp16"} & l4_models)
    assert "dit-triprism-w6a8" in l4_models and "dit-triprism-int8" not in l4_models
    assert plan_l4["model_aliases"]["minimax_h3_sol_vae_fp16.safetensors"] == "minimax_h3_sol_vae_int8_convrot.safetensors"
    assert plan_l4["model_aliases"]["minimax_h3_video_vae_fp16.safetensors"] == "minimax_h3_video_vae_int8_convrot.safetensors"
    for wid in ("h3-r2v", "h3-i2v", "h3-extend", "h3-extender-latent", "h3-controlnet"):
        assert _wf_mp(plan_l4, wid) == 0.4


def test_file_keyring_roundtrip_and_colab_cli_env(tmp_path, monkeypatch):
    from gate.file_keyring import FileKeyring, PasswordDeleteError, resolve_keyring_path

    kr_file = tmp_path / "colab-cli" / "keyring.json"
    # Pre-populate existing NAS format {"google-colab-cli:oauth_token": "..."}
    kr_file.parent.mkdir(parents=True, exist_ok=True)
    kr_file.write_text(json.dumps({"google-colab-cli:oauth_token": '{"refresh_token":"demo"}'}), encoding="utf-8")

    monkeypatch.setenv("COLAB_TOKEN_DIR", str(kr_file.parent))
    monkeypatch.delenv("COLAB_KEYRING_FILE", raising=False)
    assert resolve_keyring_path() == kr_file

    kr = FileKeyring()
    assert kr.get_password("google-colab-cli", "oauth_token") == '{"refresh_token":"demo"}'
    kr.set_password("google-colab-cli", "oauth_token", '{"refresh_token":"updated"}')
    assert kr.get_password("google-colab-cli", "oauth_token") == '{"refresh_token":"updated"}'
    kr.delete_password("google-colab-cli", "oauth_token")
    assert kr.get_password("google-colab-cli", "oauth_token") is None
    with pytest.raises(PasswordDeleteError):
        kr.delete_password("google-colab-cli", "oauth_token")

    # Corrupt file recovery
    kr_file.write_text("{corrupt-json", encoding="utf-8")
    assert kr.get_password("google-colab-cli", "oauth_token") is None

    # ColabCLI upgrades legacy backend name and injects FileKeyring when keyring.json exists
    kr.set_password("google-colab-cli", "oauth_token", "ok")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "file_keyring.FileKeyring")
    cli_legacy = ColabCLI(token_dir=str(kr_file.parent))
    assert cli_legacy.env["PYTHON_KEYRING_BACKEND"] == "gate.file_keyring.FileKeyring"
    assert cli_legacy.env["COLAB_TOKEN_DIR"] == str(kr_file.parent)

    monkeypatch.delenv("PYTHON_KEYRING_BACKEND", raising=False)
    cli_auto = ColabCLI(token_dir=str(kr_file.parent))
    assert cli_auto.env["PYTHON_KEYRING_BACKEND"] == "gate.file_keyring.FileKeyring"


def test_entrypoint_bootstrap_env_materializes_secrets(tmp_path):
    from gate.entrypoint import bootstrap_env

    env = {
        "DATA_DIR": str(tmp_path),
        "PYTHON_KEYRING_BACKEND": "file_keyring.FileKeyring",
        "INIT_CF_TUNNEL_TOKEN": "tok-123",
        "INIT_CF_SERVICE_ID": "svc-id.access",
        "INIT_CF_SERVICE_SECRET": "svc-sec",
        "INIT_HF_TOKEN": "hf-demo",
        "INIT_AGENT_TOKEN": "agent-demo",
    }
    root = bootstrap_env(env, drop_privs=False)
    assert root == tmp_path
    for sub in ("state", "colab-cli", "home", "secrets", "archive", "thumbs"):
        assert (tmp_path / sub).is_dir()
    assert env["PYTHON_KEYRING_BACKEND"] == "gate.file_keyring.FileKeyring"
    for init_k in ("INIT_CF_TUNNEL_TOKEN", "INIT_CF_SERVICE_ID", "INIT_CF_SERVICE_SECRET", "INIT_HF_TOKEN", "INIT_AGENT_TOKEN"):
        assert init_k not in env
    assert Path(env["CF_TUNNEL_TOKEN_FILE"]).read_text(encoding="utf-8").strip() == "tok-123"
    svc = json.loads(Path(env["CF_SERVICE_TOKEN_FILE"]).read_text(encoding="utf-8"))
    assert svc == {"client_id": "svc-id.access", "client_secret": "svc-sec"}
    assert Path(env["HF_TOKEN_FILE"]).read_text(encoding="utf-8").strip() == "hf-demo"
    assert Path(env["AGENT_TOKEN_FILE"]).read_text(encoding="utf-8").strip() == "agent-demo"


async def test_no_phantom_cu_accrued_while_waiting_in_allocating_or_unallocated_failure(tmp_path):
    alloc_gate = asyncio.Event()

    class SlowAllocColab(FakeColab):
        def __init__(self, should_fail: bool = False):
            super().__init__()
            self.should_fail = should_fail

        async def new(self, name, accelerator, high_mem=False, timeout=180):
            self.calls.append(f"new:{name}:{accelerator}")
            await alloc_gate.wait()
            if self.should_fail:
                raise ColabError("colab new failed (1): 401 Unauthorized")
            self.live.add(name)
            self.live_details[name] = {"hardware": accelerator, "accelerator": accelerator}

    # Case 1: 15 minutes spent queued in ALLOCATING before G4 is assigned -> 0 CU during queue, 9.4 CU for 1h active
    t = [1_000_000.0]
    colab = SlowAllocColab(should_fail=False)
    sess = _make_session(tmp_path / "ok", colab)
    sess.clock = sess.machine.clock = lambda: t[0]
    sess._last_accrual = t[0]

    await sess.wake("triprism-test", accelerator="G4")
    assert sess.machine.state == State.ALLOCATING
    for _ in range(3):
        t[0] += 300  # +5 min per tick = 15 min queued waiting for GPU
        await sess.tick()
    assert sess.ledger.today(t[0]) == 0.0

    alloc_gate.set()
    await wait_for(lambda: sess.machine.state == State.READY)
    assert sess.ledger.today(t[0]) == 0.0

    t[0] += 3600  # 1 hour of actual G4 VM usage
    await sess.stop("done")
    assert sess.ledger.today(t[0]) == pytest.approx(9.4, rel=1e-3)

    # Case 2: Allocation fails without ever obtaining a VM -> 0 CU accrued in FAILED or on stop
    alloc_gate.clear()
    t2 = [2_000_000.0]
    colab_fail = SlowAllocColab(should_fail=True)
    sess_fail = _make_session(tmp_path / "fail", colab_fail)
    sess_fail.clock = sess_fail.machine.clock = lambda: t2[0]
    sess_fail._last_accrual = t2[0]

    await sess_fail.wake("triprism-test", accelerator="G4")
    t2[0] += 600
    await sess_fail.tick()
    alloc_gate.set()
    await wait_for(lambda: sess_fail.machine.state == State.FAILED)
    t2[0] += 600
    await sess_fail.tick()
    await sess_fail.stop("cleanup")
    assert sess_fail.ledger.today(t2[0]) == 0.0


async def test_colab_cli_adopt_unassigned_real_subprocess_and_graceful_fallback(tmp_path):
    """Verify ColabCLI.adopt_unassigned runs against real StateStore/ListedAssignment structures,
    respects bound other sessions + candidate priority, and degrades gracefully on probe errors."""
    import sys

    pkg_root = tmp_path / "fake_site"
    colab_pkg = pkg_root / "colab_cli"
    colab_pkg.mkdir(parents=True)
    sessions_file = tmp_path / "sessions.json"
    assignments_file = tmp_path / "server_assignments.json"

    (colab_pkg / "__init__.py").write_text("", encoding="utf-8")
    (colab_pkg / "state.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        f"STORE_PATH = Path({str(sessions_file)!r})\n"
        "class SessionState:\n"
        "    def __init__(self, **kw):\n"
        "        self.token_expires_at = None\n"
        "        self.__dict__.update(kw)\n"
        "        if self.token_expires_at is not None:\n"
        "            self.token_expires_at = str(self.token_expires_at)\n"
        "class StateStore:\n"
        "    def list(self):\n"
        "        if not STORE_PATH.is_file(): return {}\n"
        "        raw = json.loads(STORE_PATH.read_text(encoding='utf-8'))\n"
        "        return {k: SessionState(**v) for k, v in raw.items()}\n"
        "    def add(self, s):\n"
        "        cur = json.loads(STORE_PATH.read_text(encoding='utf-8')) if STORE_PATH.is_file() else {}\n"
        "        cur[s.name] = dict(s.__dict__)\n"
        "        STORE_PATH.write_text(json.dumps(cur), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (colab_pkg / "common.py").write_text(
        "import json\n"
        "from datetime import datetime, timezone\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from colab_cli.state import StateStore\n"
        f"ASSIGN_PATH = Path({str(assignments_file)!r})\n"
        "class _ProxyInfo:\n"
        "    def __init__(self, token, url):\n"
        "        self.token = token\n"
        "        self.url = url\n"
        "    def expires_at(self):\n"
        "        return datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)\n"
        "class _Client:\n"
        "    def list_assignments(self):\n"
        "        data = json.loads(ASSIGN_PATH.read_text(encoding='utf-8'))\n"
        "        if isinstance(data, dict) and data.get('boom'):\n"
        "            raise RuntimeError('simulated SSL reset')\n"
        "        out = []\n"
        "        for row in data:\n"
        "            out.append(SimpleNamespace(\n"
        "                endpoint=row['endpoint'],\n"
        "                variant=SimpleNamespace(name=row['variant']),\n"
        "                accelerator=SimpleNamespace(value=row['accelerator']),\n"
        "                machine_shape=SimpleNamespace(name=row['shape']),\n"
        "                runtime_proxy_info=_ProxyInfo(row['token'], row['url']),\n"
        "            ))\n"
        "        return out\n"
        "state = SimpleNamespace(store=StateStore(), client=_Client())\n",
        encoding="utf-8",
    )

    wrapper = tmp_path / "fake-colab-bin"
    wrapper.write_text(f"#!/usr/bin/env -S {Path(sys.executable).name}\nprint('ok')\n", encoding="utf-8")
    exe_wrapper = tmp_path / "fake-colab.exe"
    exe_wrapper.write_bytes(
        b"MZ" + (b"\x00" * 8192) + f"#!\"{sys.executable}\"\r\n".encode("utf-8") + b"PK\x03\x04dummy"
    )
    assert Path(ColabCLI(binary=str(exe_wrapper))._resolve_colab_python()).resolve() == Path(sys.executable).resolve()

    cli = ColabCLI(binary=str(exe_wrapper))
    cli.env["PYTHONPATH"] = str(pkg_root) + (";" if sys.platform == "win32" else ":") + cli.env.get("PYTHONPATH", "")

    # Pre-seed another named local session ("other-work") bound to gpu-a100-bound,
    # plus a stale dead entry for "comfy", while server has:
    # 1) gpu-a100-bound (must NOT be stolen!), 2) CPU assignment (must be ignored!),
    # 3) half-connecting H100 with empty proxy token/url (must be skipped until ready!),
    # 4) unassigned T4, 5) unassigned G4. With candidates=["H100", "G4", "T4"], G4 must win!
    sessions_file.write_text(json.dumps({
        "other-work": {"name": "other-work", "endpoint": "gpu-a100-bound", "token": "t0", "url": "https://u0"},
        "comfy": {"name": "comfy", "endpoint": "gpu-dead-old", "token": "old", "url": "https://old"},
    }), encoding="utf-8")
    assignments_file.write_text(json.dumps([
        {"endpoint": "gpu-a100-bound", "variant": "GPU", "accelerator": "A100", "shape": "HIGH_RAM", "token": "sec0", "url": "https://a100"},
        {"endpoint": "cpu-only-1", "variant": "DEFAULT", "accelerator": "NONE", "shape": "STANDARD", "token": "sec1", "url": "https://cpu"},
        {"endpoint": "gpu-h100-connecting", "variant": "GPU", "accelerator": "H100", "shape": "STANDARD", "token": "", "url": ""},
        {"endpoint": "gpu-t4-web", "variant": "GPU", "accelerator": "T4", "shape": "STANDARD", "token": "sec_t4", "url": "https://t4"},
        {"endpoint": "gpu-g4-web", "variant": "GPU", "accelerator": "G4", "shape": "STANDARD", "token": "sec_g4", "url": "https://g4"},
    ]), encoding="utf-8")

    # Read-only dry_run=True must detect G4 without mutating sessions.json!
    peeked = await cli.adopt_unassigned("comfy", candidates=["H100", "G4", "L4"], dry_run=True)
    assert peeked == {
        "adopted": False,
        "available": True,
        "accelerator": "G4",
        "high_mem": False,
        "endpoint": "gpu-g4-web",
    }
    assert json.loads(sessions_file.read_text(encoding="utf-8"))["comfy"]["endpoint"] == "gpu-dead-old"

    adopted = await cli.adopt_unassigned("comfy", candidates=["H100", "G4", "L4"])
    assert adopted == {
        "adopted": True,
        "available": True,
        "accelerator": "G4",
        "high_mem": False,
        "endpoint": "gpu-g4-web",
    }
    saved = json.loads(sessions_file.read_text(encoding="utf-8"))
    assert saved["other-work"]["endpoint"] == "gpu-a100-bound"
    assert saved["comfy"]["endpoint"] == "gpu-g4-web"
    assert saved["comfy"]["token"] == "sec_g4"
    assert saved["comfy"]["variant"] == "GPU"
    assert saved["comfy"]["accelerator"] == "G4"

    # ignore_target_local=True must NOT match the already-bound "comfy" entry (gpu-g4-web),
    # picking the remaining unassigned T4 instead!
    peek_ignore_own = await cli.adopt_unassigned("comfy", candidates=["G4", "T4"], dry_run=True, ignore_target_local=True)
    assert peek_ignore_own == {
        "adopted": False,
        "available": True,
        "accelerator": "T4",
        "high_mem": False,
        "endpoint": "gpu-t4-web",
    }

    # Error path: transient failure inside list_assignments degrades cleanly to None (never raises)
    assignments_file.write_text(json.dumps({"boom": True}), encoding="utf-8")
    assert await cli.adopt_unassigned("comfy", candidates=["G4"]) is None
