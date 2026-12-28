import copy
import json
import os
import runpy
from pathlib import Path

import jsonschema
import pytest

from gate.config import Settings
from gate.plan import build_fetch_plan, build_plan
from gate.profiles import ProfileError, load_profile, parse_profile
from gate.session import Session
from gate.state import State
from tests.fakes import FakeColab


ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "profiles/examples/hunyuan-video"
BASE = load_profile(PROFILE)
FP8 = BASE.variants[0]
SETTINGS = Settings.from_env({"AUTH_DISABLED": "true"})
ENCODERS = {"qwen25-vl-7b-fp8", "byt5-small-fp16", "hy15-vae-fp16"}
LORA = "hunyuanvideo1.5_t2v_480p_lightx2v_4step_lora_rank_32_bf16.safetensors"
LEGACY = {"hy15-720p-t2v", "hy15-720p-i2v"}
T_FAST, T_FINE = "hy15-720p-t2v-fast", "hy15-720p-t2v-fine"
I_FAST, I_FINE = "hy15-720p-i2v-fast", "hy15-720p-i2v-fine"


def test_fixed_models_schema_and_source_files():
    schema = json.loads((ROOT / "packages/schemas/profile.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(BASE.raw, schema)
    invalid = copy.deepcopy(BASE.raw)
    invalid["workflows"][0]["fixed_models"] = "false"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(invalid, schema)
    with pytest.raises(ProfileError, match="fixed_models"):
        parse_profile(invalid, PROFILE)
    assert BASE.models["hy15-480p-i2v-fp8"].sha256 == "302636263ad01e2659a18b78e96e95f44433b92def7cae1dab29b5105eeb63b1"
    assert BASE.models["hy15-480p-i2v-fp8"].size_gb == round(8_335_127_098 / 1024**3, 2) == 7.76
    assert BASE.models["hy15-lightx2v-4step"].sha256 == "8fef6f9b9f2f6aa5259166e78b10a022485391dababc6a8c68585fddd31d5d62"
    assert BASE.models["hy15-lightx2v-4step"].size_gb == 0.32
    assert {w.id for w in BASE.workflows.values() if w.optional} == {
        "hy15-480p-t2v-fast", "hy15-720p-t2v-lora", "hy15-720p-i2v-lora",
    }
    for w in BASE.workflows.values():
        assert w.fixed_models == (w.id not in LEGACY)
        task = w.id.split("-")[2]
        if w.optional:
            assert not w.file and w.source.startswith("https://github.com/kyuz0/") and "URL only" in w.license
            assert w.url == ("https://cdn.jsdelivr.net/gh/kyuz0/amd-strix-halo-comfyui-toolboxes"
                             f"@7e77f04c2926153fdb7265752192a1029503149f/workflows/Hunyuan-Video-1.5_720p_{task}-4-step-lora.json")
            source = next(item for item in BASE.raw["workflows"] if item["id"] == w.id)
            assert source["upstream_sha256"] == {
                "t2v": "f170242545e72cfd49d090eb665ac7c4a7f40716aaa9ef91387cd7a420571ca7",
                "i2v": "706257b7c656d5b08a8204c574b4331fc50f35941a9c94780e36ec4e1e2b646b",
            }[task]
            assert "hy15-lightx2v-4step" in w.models and not w.loras
        else:
            assert w.file == BASE.workflows[f"hy15-720p-{task}"].file


@pytest.mark.parametrize("profile,gpu,distilled", [
    (BASE, "A100", False), (BASE, "G4", False), (BASE, "L4", True),
    (FP8, "L4", True), (FP8, "A100", True), (FP8, "G4", True),
], ids=["base-a100", "base-g4", "base-l4", "fp8-l4", "fp8-a100", "fp8-g4"])
def test_plain_wake_and_legacy_models(profile, gpu, distilled):
    plan = build_plan(profile, SETTINGS, actual_accelerator=gpu)
    assert profile.app_default == "hy15-720p-t2v"
    assert profile.wake_size_gb(gpu) == (19.26 if distilled else 27.01)
    assert {m["id"] for m in plan["models"]} == ENCODERS | {
        "hy15-480p-t2v-fp8" if distilled else "hy15-720p-t2v-fp16"
    }
    assert all(m["core"] for m in plan["models"])
    workflows = {w["id"]: w for w in plan["workflows"]}
    assert set(workflows) == LEGACY | {T_FAST, T_FINE, I_FAST, I_FINE, "hy15-480p-i2v-fast"}
    assert (T_FAST in plan["on_demand"]) == (T_FINE in plan["on_demand"]) == distilled
    assert plan["on_demand"][I_FAST] == plan["on_demand"][I_FINE] == ["hy15-720p-i2v-fp16", "sigclip-vision-384"]
    summary = profile.summary()
    assert summary["size_gb_default"] == (19.26 if profile is FP8 else 27.01)
    assert set(summary.get("workflows_by_gpu", {})) == ({"L4"} if profile is BASE else set())
    actual = summary.get("workflows_by_gpu", {}).get(gpu, summary["workflows"])
    assert [w["id"] for w in actual] == list(profile.workflows)
    assert all("hy15" not in w for w in actual if w["id"] in LEGACY)
    for wid in LEGACY:
        wf = workflows[wid]
        spec = wf["hy15"]
        t2v = wid.endswith("t2v")
        size = "480p" if distilled and t2v else "720p"
        original = f"hunyuanvideo1.5_720p_{wid[-3:]}_fp16.safetensors"
        assert "model_aliases" not in wf
        assert spec["mode"] == "legacy" and not spec["cache"] and not spec["lora"]
        assert spec["resolution"] == size
        if distilled:
            assert spec["model"] == plan["model_aliases"][original] == (
                f"hunyuanvideo1.5_{size}_{wid[-3:]}_cfg_distilled_fp8_scaled.safetensors"
            )
            assert (spec["steps"], spec["cfg"], spec["shift"]) == (50, 1, 5 if t2v else 7)
        else:
            assert spec["model"] == original and not plan["model_aliases"]
            assert (spec["steps"], spec["cfg"], spec["shift"]) == (20, 6, 7)
        assert any(item[0] == 93 for item in wf["app_inputs"]) == (not distilled)
        entry = next(w for w in actual if w["id"] == wid)
        assert entry["app_inputs"] == wf["app_inputs"]
        assert entry["size_gb"] == profile.total_size_gb([wid], gpu)
        assert build_fetch_plan(profile, SETTINGS, [wid], gpu)["workflows"][0]["hy15"] == spec


@pytest.mark.parametrize("wid,mode,steps,cfg,shift", [
    ("hy15-480p-t2v-fast", "preview", 4, 1, 5),
    ("hy15-480p-i2v-fast", "preview", 8, 1, 7),
    (T_FAST, "fast", 20, 6, 7), (I_FAST, "fast", 20, 6, 7),
    (T_FINE, "fine", 50, 6, 9), (I_FINE, "fine", 50, 6, 7),
    ("hy15-720p-t2v-lora", "lora", 4, 1, 5), ("hy15-720p-i2v-lora", "lora", 4, 1, 5),
])
def test_catalog_and_fetch_use_same_fixed_mode(wid, mode, steps, cfg, shift):
    _, res, task, _ = wid.split("-")
    preview = res == "480p"
    suffix = ("cfg" if task == "t2v" else "step") + "_distilled_fp8_scaled" if preview else "fp16"
    model = f"hunyuanvideo1.5_{res}_{task}_{suffix}.safetensors"
    expected = {
        "task": task, "mode": mode, "resolution": res, "model": model,
        "precision": "FP8" if preview else "FP16", "steps": steps, "cfg": cfg, "shift": shift,
        "width": 848 if preview else 1280, "height": 480 if preview else 720, "frames": 121, "fps": 24,
        "sampler": "euler", "scheduler": "simple", "cache": mode == "fast",
        "cache_threshold": 0.2, "cache_start": 0.15, "cache_end": 0.95,
        "lora": LORA if steps == 4 else "", "lora_strength": 1.0,
    }
    for profile in (BASE, FP8):
        summary = next(w for w in profile.summary()["workflows"] if w["id"] == wid)
        assert summary["hy15"] == expected
        legacy = profile.workflows[f"hy15-720p-{task}"]
        assert summary["app_inputs"] == [list(x) for x in legacy.app_inputs if cfg != 1 or x[0] != 93]
        for gpu in ("A100", "L4", "G4"):
            wake = build_plan(profile, SETTINGS, [wid], gpu)
            assert all(m["core"] for m in wake["models"])
            assert {w["id"] for w in wake["workflows"]} == {profile.app_default, wid}
            fetch = build_fetch_plan(profile, SETTINGS, [wid], gpu)
            wf, = fetch["workflows"]
            assert wf["id"] == wid and wf["hy15"] == expected and wf["model_aliases"] == {}
            assert wf["app_inputs"] == summary["app_inputs"] and wf["app_outputs"] == [102]
            ids = {m["id"] for m in fetch["models"]}
            assert ids == ENCODERS | {f"hy15-{res}-{task}-{'fp8' if preview else 'fp16'}"} | (
                {"sigclip-vision-384"} if task == "i2v" else set()
            ) | ({"hy15-lightx2v-4step"} if steps == 4 else set())
            assert f"diffusion_models/{model}" in {m["dest"] for m in fetch["models"]}
            assert all(not m["core"] for m in fetch["models"])


@pytest.mark.parametrize("kind", ["unet", "empty", "missing", "template", "encoder"])
def test_custom_profile_with_matching_ids_keeps_the_generic_picker(kind):
    data = copy.deepcopy(BASE.raw)
    workflow = next(w for w in data["workflows"] if w["id"] == I_FAST)
    if kind == "unet":
        model = next(m for m in data["models"] if m["id"] == "hy15-720p-i2v-fp16")
        model["dest"] = "unet/custom_fp8_model.safetensors"
    elif kind == "empty":
        workflow["models"] = []
    elif kind == "missing":
        data["workflows"].remove(workflow)
    elif kind == "template":
        workflow["file"] = BASE.workflows[T_FAST].file
    else:
        workflow["models"] = ["hy15-720p-i2v-fp16"]
    profile = parse_profile(data, PROFILE)
    assert all("hy15" not in w for w in profile.summary()["workflows"])
    plan = build_plan(profile, SETTINGS, [I_FINE], "L4")
    assert all("hy15" not in w for w in plan["workflows"])
    assert not next(m for m in plan["models"] if m["id"] == "hy15-720p-i2v-fp16")["core"]


def test_custom_gpu_alias_falls_back_to_the_generic_picker_for_that_gpu_only():
    data = copy.deepcopy(BASE.raw)
    data["model_aliases_by_gpu"]["L4"]["hunyuanvideo1.5_720p_t2v_fp16.safetensors"] = "hy15-480p-i2v-fp8"
    profile = parse_profile(data, PROFILE)
    summary = profile.summary()
    assert any(w.get("hy15") for w in summary["workflows"])
    gpu_workflows = summary["workflows_by_gpu"]["L4"]
    assert len(gpu_workflows) == len(profile.workflows)
    assert all("hy15" not in w for w in gpu_workflows)
    plan = build_plan(profile, SETTINGS, actual_accelerator="L4")
    assert all("hy15" not in w for w in plan["workflows"])


def test_extra_workflow_remains_selectable_without_changing_the_built_in_plans():
    data = copy.deepcopy(BASE.raw)
    data["workflows"].append({**data["workflows"][0], "id": "another-graph"})
    profile = parse_profile(data, PROFILE)
    summary = profile.summary()
    for entries in (summary["workflows"], summary["workflows_by_gpu"]["L4"]):
        assert [w["id"] for w in entries] == list(profile.workflows)
        assert all("hy15" not in w for w in entries)
        preview = next(w for w in entries if w["id"] == "hy15-480p-i2v-fast")
        assert not any(x[0] == 93 for x in preview["app_inputs"])
    plan = build_plan(profile, SETTINGS, actual_accelerator="L4")
    workflows = {w["id"]: w for w in plan["workflows"]}
    assert "hy15" not in workflows["another-graph"]
    assert workflows[T_FAST]["hy15"]["cache"] and workflows[T_FINE]["hy15"]["steps"] == 50
    assert workflows["hy15-480p-i2v-fast"]["hy15"]["steps"] == 8


def test_loader_precision_comes_from_the_selected_weight_and_identical_gpu_summaries_are_omitted():
    data = copy.deepcopy(BASE.raw)
    workflow = next(w for w in data["workflows"] if w["id"] == T_FAST)
    filename = BASE.models["hy15-480p-t2v-fp8"].dest.split("/")[-1]
    workflow["overrides_by_gpu"] = {
        "G4": [{"node": 12, "widget_index": 0, "value": filename}],
        "A100": [{"node": 128, "widget_index": 1, "value": 20}],
    }
    profile = parse_profile(data, PROFILE).variants[0]
    summary = profile.summary()
    assert set(summary["workflows_by_gpu"]) == {"G4"}
    entry = next(w for w in summary["workflows_by_gpu"]["G4"] if w["id"] == T_FAST)
    assert entry["hy15"]["precision"] == "FP8" and entry["hy15"]["model"] == filename
    wf, = build_fetch_plan(profile, SETTINGS, [T_FAST], "G4")["workflows"]
    assert wf["hy15"] == entry["hy15"]


@pytest.mark.parametrize("task", ["t2v", "i2v"])
def test_overrides_change_mode_details_and_cfg_inputs(task):
    data = copy.deepcopy(BASE.raw)
    wid = f"hy15-720p-{task}-lora"
    workflow = next(w for w in data["workflows"] if w["id"] == wid)
    latent, scheduler, guider, shift, lora = (124, 128, 131, 132, 148) if task == "t2v" else (78, 126, 129, 130, 142)
    workflow["overrides"] = [
        {"node": n, "widget_index": i, "value": v} for n, i, v in (
            (latent, 0, 960), (latent, 1, 544), (latent, 2, 49), (101, 0, 16),
            (scheduler, 1, 12), (guider, 0, 3), (shift, 0, 4.5), (105, 1, 0.3),
            (lora, 0, "adapter.safetensors"), (lora, 1, 0.8), (12, 0, "checkpoint.safetensors"),
        )
    ]
    workflow["overrides_by_gpu"] = {"L4": [
        {"node": guider, "widget_index": 0, "value": 1},
        {"node": scheduler, "widget_index": 1, "value": 9},
    ]}
    profile = parse_profile(data, PROFILE)
    summary = next(w for w in profile.summary()["workflows"] if w["id"] == wid)
    assert dict(width=960, height=544, frames=49, fps=16, steps=12, cfg=3, shift=4.5, cache_start=0.3,
                lora="adapter.safetensors", lora_strength=0.8, model="checkpoint.safetensors").items() <= summary["hy15"].items()
    assert summary["hy15"]["precision"] == ""
    assert any(x[0] == 93 for x in summary["app_inputs"])
    wf, = build_fetch_plan(profile, SETTINGS, [wid], "L4")["workflows"]
    assert wf["hy15"] == {**summary["hy15"], "cfg": 1, "steps": 9}
    assert not any(x[0] == 93 for x in wf["app_inputs"])
    actual = next(w for w in profile.summary()["workflows_by_gpu"]["L4"] if w["id"] == wid)
    assert actual["hy15"] == wf["hy15"] and actual["app_inputs"] == wf["app_inputs"]


def make_session(tmp_path, colab):
    settings = Settings.from_env({
        "AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "PROFILES": str(PROFILE),
        "DEFAULT_PROFILE": BASE.id,
    })
    return Session(settings, {p.id: p for p in (BASE, FP8)}, colab)


@pytest.mark.parametrize("selection", [None, ["hy15-480p-i2v-fast"]])
async def test_failed_fetch_retry_shares_only_installed_graphs(tmp_path, selection):
    colab = FakeColab(new_delay=0)
    session = make_session(tmp_path, colab)
    await session.wake(BASE.id, accelerator="L4", workflows=selection)
    await session._task
    assert session.machine.state == State.READY
    assert {T_FAST, T_FINE, I_FAST, I_FINE} <= set(session.on_demand)
    colab.lines = ['KIT_FETCH_FAILED {"error": "interrupted"}']
    assert await session.fetch([T_FAST]) == ""
    await session._fetch_task
    assert session.fetch_error == "interrupted"
    assert {T_FAST, T_FINE} <= set(session.on_demand)
    colab.lines = [f'KIT_FETCHED {{"workflows": ["{T_FAST}"]}}']
    assert await session.fetch([T_FAST]) == ""
    await session._fetch_task
    assert T_FAST not in session.on_demand
    assert (T_FINE in session.on_demand) == bool(selection)
    assert {I_FAST, I_FINE, "hy15-720p-t2v-lora"} <= set(session.on_demand)
    assert not {"pending_models", "on_demand"} & json.loads(session.state_file.read_text()).keys()
    restored = make_session(tmp_path, colab)
    restored.restore()
    await restored.reconcile()
    assert set(restored.on_demand) == set(BASE.workflows) - {BASE.app_default}
    assert await restored.fetch([T_FAST]) == ""
    await restored._fetch_task
    assert T_FAST not in restored.on_demand and T_FINE in restored.on_demand
    await restored.stop("test")
    assert not restored.on_demand


@pytest.mark.parametrize("standby", ["fresh", "reused", "restored"])
async def test_standby_uses_its_own_gpu_and_download_state(tmp_path, standby):
    colab = FakeColab(new_delay=0)
    session = make_session(tmp_path, colab)
    await session.wake(BASE.id, accelerator="L4")
    await session._task
    assert T_FAST in session.on_demand
    if standby == "reused":
        colab.lines = ['KIT_READY {"reused": true}']
    await session.start_upgrade(["A100"])
    await session._upgrade_task
    assert "pending_models" not in json.loads(session.state_file.read_text())["upgrade"]
    if standby == "restored":
        session._upgrade_hold_task.cancel()
        session = make_session(tmp_path, colab)
        session.restore()
        session.upgrade["on_demand"] = []  # retained _upgrade_on_demand fallback
    colab.lines = ["KIT_TUNNEL_ACTIVE"]
    await session.switch_to_upgrade()
    assert session.active_accelerator == "A100"
    assert (T_FAST in session.on_demand) == (standby != "fresh")
    assert {I_FAST, I_FINE} <= set(session.on_demand)
    session.handle_line(f'KIT_FETCHED {{"workflows": ["{I_FINE}"]}}')
    assert I_FINE not in session.on_demand
    assert (I_FAST in session.on_demand) == (standby != "fresh")
    assert ("hy15-720p-i2v" in session.on_demand) == (standby != "fresh")
    assert "hy15-720p-i2v-lora" in session.on_demand
    await session.stop("test")


@pytest.mark.parametrize("adopted", [False, True])
async def test_reused_vm_cannot_confirm_new_graphs_or_old_i2v(tmp_path, adopted):
    session = make_session(tmp_path, FakeColab(lines=['KIT_READY {"reused":true}'], new_delay=0))
    await session.wake(BASE.id, accelerator="A100", pre_adopted_vm=("A100", True, "test") if adopted else None)
    await session._task
    assert set(session.status()["models"]["on_demand"]) == set(BASE.workflows) - {BASE.app_default}
    session.handle_line(f'KIT_FETCHED {{"workflows": ["{T_FAST}"]}}')
    assert T_FAST not in session.on_demand and T_FINE in session.on_demand
    session.handle_line(f'KIT_FETCHED {{"workflows": ["{I_FAST}"]}}')
    assert I_FINE in session.on_demand
    await session.stop("test")


async def test_custom_default_is_not_proof_of_install_after_reuse_or_restart(tmp_path, monkeypatch):
    data = copy.deepcopy(BASE.raw)
    data["app_default"] = T_FAST
    profile = parse_profile(data, PROFILE)
    colab = FakeColab(lines=['KIT_READY {"reused": true}'], new_delay=0)
    session = make_session(tmp_path, colab)
    session.profiles[profile.id] = profile
    monkeypatch.setattr(session, "reload_profiles", lambda: {})
    await session.wake(profile.id, accelerator="A100")
    await session._task
    assert set(session.on_demand) == set(profile.workflows)
    restored = make_session(tmp_path, colab)
    restored.profiles[profile.id] = profile
    restored.restore()
    assert set(restored.on_demand) == set(profile.workflows)
    await restored.stop("test")


async def test_old_vm_fetch_runs_matching_installer_without_replacing_boot_plan(tmp_path, monkeypatch):
    colab = FakeColab(lines=[f'KIT_FETCHED {{"workflows": ["{T_FAST}"]}}'])
    session = make_session(tmp_path, colab)
    session.state_file.write_text(json.dumps({"state": "ready", "profile": BASE.id, "active_accelerator": "A100"}))
    session.restore()
    uploads = {}

    async def upload(name, src, dst):
        uploads[dst] = Path(src).read_bytes()

    colab.upload = upload
    assert await session.fetch([T_FAST]) == ""
    await session._fetch_task
    runner = "/content/kit/colab/fetch-hy15.py"
    assert set(uploads) == {"/content/kit/fetch-plan.json", runner}
    assert uploads[runner] == (ROOT / "packages/colab/setup.py").read_bytes()
    assert json.loads(uploads["/content/kit/fetch-plan.json"])["fetch_only"]

    def fail(path, run_name):
        assert path == runner and run_name == "__main__"
        assert os.environ["KIT_PLAN"] == "/content/kit/fetch-plan.json"
        raise RuntimeError("interrupted")

    monkeypatch.setattr(runpy, "run_path", fail)
    monkeypatch.setenv("KIT_PLAN", "/content/kit/plan.json")
    with pytest.raises(RuntimeError, match="interrupted"):
        exec(colab.exec_code, {})
    assert os.environ["KIT_PLAN"] == "/content/kit/plan.json"


async def test_qwen_uses_original_fetch_and_background_download_rules(tmp_path):
    profile = load_profile(ROOT / "profiles/examples/qwen-image")
    assert "workflows_by_gpu" not in profile.summary()
    colab = FakeColab(new_delay=0)
    session = make_session(tmp_path, colab)
    session.profiles[profile.id] = profile
    await session.wake(profile.id, accelerator="L4")
    await session._task
    requested = build_plan(profile, SETTINGS, ["qwen21-edit"], "L4")
    assert not next(m for m in requested["models"] if m["id"] == "q21-int8")["core"]
    colab.calls.clear()
    colab.lines = ['KIT_FETCHED {"workflows":["qwen21-edit"]}']
    assert await session.fetch(["qwen21-edit"]) == ""
    await session._fetch_task
    assert "qwen21-edit" not in session.on_demand and "qwen21-t2i" in session.on_demand
    assert colab.calls.count("upload") == 1 and "/content/kit/colab/setup.py" in colab.exec_code
    await session.stop("test")
