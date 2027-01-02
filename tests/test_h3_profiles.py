import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from gate.app import SESSION, build_app
from gate.config import Settings
from gate.plan import build_fetch_plan, build_plan, estimate_switch_delta
from gate.profiles import expand_profile_variants, hf_to_https, load_profile, parse_profile
from gate.session import Session
from gate.state import State
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parents[1]
IMAGE = load_profile(ROOT / "profiles/examples/minimax-h3-image")
VIDEO = load_profile(ROOT / "profiles/examples/minimax-h3-video")
PROFILES = {p.id: p for base in (IMAGE, VIDEO) for p in expand_profile_variants(base)}
SETTINGS = Settings.from_env({"AUTH_DISABLED": "true"})
FETCH = "@h3-enhancer"


def test_shared_weights_match_upstream_and_use_the_same_cache_paths():
    for mid, digest in {
        "pe-gptq": "4cc6a1543ad2061806da46f35f90cadb4801dcba246c44782cf42ec0feb6407c",
        "pe-27b": "296e29695661323009f220a52eef0f58e981400b4c324fc8e8a19f46cdbf0fac",
        "pe-heretic-9b": "38c5bbba05c0d1c40a208094f3bd83c55688e88e16c8949d161368e0c6041ac9",
        "pe-heretic-27b": "50c23f888a835b10ad8e5227d13953643bbf4bc4e8d2fc747a6ad26b98abb224",
    }.items():
        a, b = IMAGE.models[mid], VIDEO.models[mid]
        assert a.sha256 == b.sha256 == digest
        assert (a.dest, a.url, a.size_gb, a.license) == (b.dest, b.url, b.size_gb, b.license)


@pytest.mark.parametrize("pid,expected", [
    ("minimax-h3-image", "pe-gptq"),
    ("minimax-h3-image-int8", "pe-27b"),
    ("minimax-h3-image-nvfp4", "pe-27b"),
    ("minimax-h3-image-bf16", "pe-27b"),
    ("minimax-h3-image-heretic-w4a8", "pe-heretic-9b"),
    ("minimax-h3-image-heretic-int8", "pe-heretic-27b"),
    ("minimax-h3-image-heretic-nvfp4", "pe-heretic-27b"),
    ("minimax-h3-image-heretic-bf16", "pe-heretic-27b"),
    ("minimax-h3-video", "pe-27b"),
    ("minimax-h3-video-w4a8", "pe-gptq"),
    ("minimax-h3-video-heretic-w4a8", "pe-heretic-9b"),
    ("minimax-h3-video-heretic", "pe-heretic-27b"),
    ("minimax-h3-video-heretic-bf16", "pe-heretic-27b"),
])
def test_h3_public_catalog_installer_and_downloader_agree(pid, expected):
    p = PROFILES[pid]
    video = p.family == VIDEO.family
    summary = p.summary()
    assert FETCH not in p.workflows
    for gpu in ("A100", "H100", "L4", "G4"):
        mid = expected
        if video and gpu == "L4":
            mid = "pe-heretic-9b" if "heretic" in pid else "pe-gptq"
        model = p.models[mid]
        label = "Qwen3.8 27B" if "27b" in mid else "Qwen3.5 9B"
        info = {"id": mid, "label": label, "dest": model.dest, "filename": model.dest.split("/")[1],
                "heretic": "heretic" in pid, "size_gb": model.size_gb}
        workflows = summary.get("workflows_by_gpu", {}).get(gpu, summary["workflows"])
        public = {w["id"]: w for w in workflows}
        plan = build_plan(p, SETTINGS, list(p.workflows), gpu)
        assert plan["h3_enhancer"] == info
        assert public.keys() == p.workflows.keys() == {w["id"] for w in plan["workflows"]}
        for w in plan["workflows"]:
            assert w["h3_enhancer"] == public[w["id"]]["h3_enhancer"] == info
            assert w["app_inputs"] == public[w["id"]]["app_inputs"]
        downloads = [m for m in plan["models"] if m["id"].startswith("pe-")]
        if video:
            assert not downloads and plan["on_demand"] == {FETCH: [mid]}
            fetch = build_fetch_plan(p, SETTINGS, [FETCH], gpu)
            assert fetch["fetch_ids"] == [FETCH] and fetch["h3_enhancer"] == info
            assert fetch["fetch_only"] and not fetch["workflows"] and not fetch["custom_nodes"]
            assert fetch["models"] == [{"id": mid, "dest": model.dest, "url": hf_to_https(model.url),
                                        "sha256": model.sha256, "size_gb": model.size_gb, "core": False}]
        else:
            assert [m["id"] for m in downloads if m["core"]] == [mid]
            assert FETCH not in plan["on_demand"]
            source = "qwen3.5_9b_w4a8_gptq.safetensors"
            assert plan["model_aliases"].get(source, source) == info["filename"]


def test_video_sources_and_promoted_inputs_for_each_boot_selection():
    raw = {w["id"]: w for w in VIDEO.raw["workflows"]}
    assert VIDEO.app_default == "h3-r2v"
    assert len(raw) == 8 and VIDEO.total_size_gb(accelerator="A100") == 49.11
    assert raw["h3-extend"]["title"] == "末帧续拍（图片）"
    assert raw["h3-continue"]["title"] == "视频续接"
    assert raw["h3-extender-latent"]["title"] == "视频动作参考"
    for key in ("file", "models", "source", "upstream_url", "upstream_sha256", "license"):
        assert raw["h3-continue"][key] == raw["h3-extender-latent"][key]
    cont = VIDEO.workflows["h3-continue"]
    assert cont.file == "workflows/minimax_h3_extender_latent.json"
    for wid in ("h3-continue", "h3-extender-latent"):
        wf = VIDEO.workflows[wid]
        assert wf.app_outputs == (9103,) and (2, "filename_prefix") in {x[:2] for x in wf.app_inputs}
        assert build_fetch_plan(VIDEO, SETTINGS, [wid])["workflows"][0]["app_outputs"] == [9103]
    assert {(27, "file"), (1, "seconds"), (1, "context_length"), (1, "megapixels"),
            (1, "original_size"), (1, "seed"), (5, "vae_name")} <= {x[:2] for x in cont.app_inputs}
    assert VIDEO.workflows["h3-extend"].app_inputs[0][:2] == (114, "image")
    assert [x[:2] for x in VIDEO.workflows["h3-controlnet"].app_inputs[:2]] == [(718, "image"), (174, "file")]
    for wid, wf in VIDEO.workflows.items():
        assert {(9101, "text"), (9101, "enhance")} <= {x[:2] for x in wf.app_inputs}
        plan = build_plan(VIDEO, SETTINGS, [wid], "A100")
        assert [node["id"] for node in plan["custom_nodes"]] == ["minimax-h3-extender"]
        assert all(m["core"] for m in plan["models"])
        fetch = build_fetch_plan(VIDEO, SETTINGS, [wid], "A100")
        assert [w["id"] for w in fetch["workflows"]] == [wid]
        assert fetch["workflows"][0]["h3_enhancer"] == plan["h3_enhancer"]
        forbidden = {"relayvsr-x2", "relayvsr-vae", "pe-27b"} | (
            set() if wid == "h3-character-swap" else {"h3-latent-upscaler"}
        )
        assert not forbidden & {m["id"] for m in fetch["models"]}
    for p, ids in ((VIDEO, [FETCH, "unknown"]), (VIDEO, ["h3-enhancer"]), (IMAGE, [FETCH])):
        with pytest.raises(ValueError):
            build_fetch_plan(p, SETTINGS, ids)


def settings_for(tmp_path):
    return Settings.from_env({
        "AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path), "AGENT_TOKEN_FILE": "",
        "PROFILES": f"{IMAGE.path},{VIDEO.path}", "DEFAULT_PROFILE": VIDEO.id,
    })


def test_custom_video_profiles_keep_their_own_prompt_controls(tmp_path):
    old = replace(VIDEO.workflows["h3-r2v"], app_inputs=((138, "value"),))
    legacy = replace(VIDEO, workflows={old.id: old})
    assert "h3_enhancer" not in legacy.summary()["workflows"][0]
    assert "h3_enhancer" not in build_plan(legacy, SETTINGS)
    no_shelf = replace(VIDEO, models={k: v for k, v in VIDEO.models.items() if not k.startswith("pe-")})
    assert FETCH not in build_plan(no_shelf, SETTINGS)["on_demand"]
    explicit = build_plan(no_shelf, SETTINGS, ["h3-controlnet"], "A100")
    assert all(m["core"] for m in explicit["models"])
    assert {"fun-controlnet-union", "sdpose-wholebody", "rtdetr-hgnet"} <= {m["id"] for m in explicit["models"]}
    with pytest.raises(ValueError):
        build_fetch_plan(no_shelf, SETTINGS, [FETCH])
    session = Session(settings_for(tmp_path), {no_shelf.id: no_shelf}, FakeColab())
    assert set(session._unverified_workflows(no_shelf.id, [])) == set(no_shelf.workflows)


@pytest.mark.parametrize("default", ["h3-r2v", "h3-i2v"])
def test_mixed_video_graphs_and_a_real_enhancer_named_workflow(tmp_path, default):
    raw = {w["id"]: w for w in VIDEO.raw["workflows"]}
    legacy = {**raw["h3-r2v"], "app": {"inputs": [[138, "value"]]}, "overrides_by_gpu": {}}
    adapted = {**raw["h3-i2v"], "app": {"inputs": [["9101", "text"], ["9101", "enhance"]]},
               "overrides_by_gpu": {}}
    custom = {**legacy, "id": "h3-enhancer", "optional": True, "models": ["relayvsr-x2"]}
    p = parse_profile({**VIDEO.raw, "app_default": default, "model_aliases_by_gpu": {},
                       "workflows": [legacy, adapted, custom]}, VIDEO.path)
    public = {w["id"]: w for w in p.summary()["workflows_by_gpu"]["L4"]}
    plan = build_plan(p, SETTINGS, actual_accelerator="L4")
    installed = {w["id"]: w for w in plan["workflows"]}
    for catalog in (public, installed):
        assert "h3_enhancer" not in catalog["h3-r2v"]
        assert catalog["h3-i2v"]["h3_enhancer"]["id"] == "pe-gptq"
        assert catalog["h3-i2v"]["app_inputs"] == [[9101, "text"], [9101, "enhance"]]
    assert "h3_enhancer" not in build_fetch_plan(p, SETTINGS, ["h3-r2v"], "L4")
    assert set(Session._initial_on_demand_workflows(p, plan)) == {FETCH, "h3-enhancer"}
    session = Session(settings_for(tmp_path), {p.id: p}, FakeColab())
    pending = {FETCH, "h3-i2v", "h3-enhancer"}
    if default != "h3-r2v":
        pending.add("h3-r2v")
    assert set(session._unverified_workflows(p.id, [], "L4")) == pending
    graph = build_fetch_plan(p, SETTINGS, ["h3-enhancer"], "L4")
    assert [w["id"] for w in graph["workflows"]] == ["h3-enhancer"]
    assert [m["id"] for m in graph["models"]] == ["relayvsr-x2"]
    both = build_fetch_plan(p, SETTINGS, ["h3-enhancer", FETCH], "L4")
    assert both["fetch_ids"] == ["h3-enhancer", FETCH]
    assert [m["id"] for m in both["models"]] == ["relayvsr-x2", "pe-gptq"]


def test_mixed_h3_boot_and_fetch_have_distinct_node_and_weight_requirements():
    raw = {w["id"]: w for w in VIDEO.raw["workflows"]}
    legacy = {**raw["h3-r2v"], "app": {"inputs": [[138, "value"]]}, "custom_nodes": ["legacy-base"]}
    control = {**raw["h3-controlnet"], "app": {"inputs": [[174, "file"], [138, "value"]]},
               "custom_nodes": ["legacy-control"], "optional": True}
    nodes = VIDEO.raw["custom_nodes"] + [
        {"id": nid, "url": f"https://example.com/{nid}"} for nid in ("legacy-base", "legacy-control", "unused")
    ]
    adapted = raw["h3-continue"]
    p = parse_profile({**VIDEO.raw, "workflows": [legacy, control, adapted], "custom_nodes": nodes}, VIDEO.path)

    boot = build_plan(p, SETTINGS, [legacy["id"]], "A100")
    assert boot["h3_video_adapter"] is True
    assert [w["id"] for w in boot["workflows"]] == ["h3-r2v"]
    assert {n["id"] for n in boot["custom_nodes"]} == {"legacy-base", "legacy-control", "minimax-h3-extender"}
    assert {m["id"] for m in boot["models"]} == set(legacy["models"])
    assert set(Session._initial_on_demand_workflows(p, boot)) == {FETCH, "h3-controlnet", "h3-continue"}

    for requested in (["h3-controlnet"], ["h3-continue"], ["h3-controlnet", "h3-continue"]):
        plan = build_fetch_plan(p, SETTINGS, requested, "A100")
        assert plan["h3_video_adapter"] is True
        assert [w["id"] for w in plan["workflows"]] == requested
        assert {n["id"] for n in plan["custom_nodes"]} == {
            nid for wid in requested for nid in p.workflows[wid].custom_nodes
        }
        for wf in plan["workflows"]:
            assert wf["custom_nodes"] == list(p.workflows[wf["id"]].custom_nodes)
        assert not any(m["id"].startswith("pe-") for m in plan["models"])

    legacy_only = replace(p, workflows={wid: p.workflows[wid] for wid in ("h3-r2v", "h3-controlnet")})
    for profile in (p, legacy_only):
        plan = build_plan(profile, SETTINGS, ["h3-controlnet"], "A100")
        assert {"fun-controlnet-union", "sdpose-wholebody", "rtdetr-hgnet"} <= {
            m["id"] for m in plan["models"] if m["core"]
        }
        if profile is legacy_only:
            assert "h3_video_adapter" not in plan
            assert {n["id"] for n in plan["custom_nodes"]} == {"legacy-base", "legacy-control"}


async def test_restore_mixed_preset_keeps_uninstalled_legacy_graphs_pending_on_both_vms(tmp_path):
    old = replace(VIDEO.workflows["h3-controlnet"], app_inputs=((174, "file"), (138, "value")), optional=True)
    p = replace(VIDEO, workflows={**VIDEO.workflows, old.id: old})
    colab = FakeColab(new_delay=0, lines=['KIT_FETCHED {"workflows":["h3-controlnet"]}'])
    session = Session(settings_for(tmp_path), {p.id: p}, colab)
    session.state_file.write_text(json.dumps({
        "state": "ready", "profile": p.id, "workflows": [p.app_default], "active_accelerator": "L4",
        "upgrade": {"state": "ready", "target_profile": p.id, "allocated_gpu": "A100"},
    }))
    session.restore()
    assert old.id in session.on_demand and old.id in session.upgrade["on_demand"]
    assert await session.fetch([old.id]) == ""
    await session._fetch_task
    assert "/content/kit/colab/fetch-h3.py" in colab.exec_code
    assert old.id not in session.on_demand and old.id in session.upgrade["on_demand"]
    assert "on_demand" not in json.loads(session.state_file.read_text())


async def test_fetch_accepts_the_entire_public_pending_list(tmp_path):
    colab = FakeColab(new_delay=0)
    app = build_app(settings_for(tmp_path), colab, dict(PROFILES), run_background=False)
    async with TestClient(TestServer(app)) as client:
        session = app[SESSION]
        await session.wake(VIDEO.id, accelerator="A100")
        await session._task
        pending = (await (await client.get("/_gate/status")).json())["models"]["on_demand"]
        assert set(pending) == {FETCH, "h3-controlnet", "h3-t2v", "h3-character-swap"}
        plans = []

        async def capture(name, src, dst):
            if dst.endswith("fetch-plan.json"):
                plans.append(json.loads(Path(src).read_bytes()))

        colab.upload = capture
        colab.lines = ["KIT_FETCHED " + json.dumps({"workflows": pending})]
        response = await client.post("/_gate/fetch", json={"workflows": pending})
        assert response.status == 202 and await response.json() == {"fetching": pending}
        await session._fetch_task
        assert not session.on_demand and not session.fetch_error
        plan, = plans
        assert plan["fetch_ids"] == pending
        assert {w["id"] for w in plan["workflows"]} == {"h3-controlnet", "h3-t2v", "h3-character-swap"}
        ids = [m["id"] for m in plan["models"]]
        assert len(ids) == len(set(ids))
        assert set(ids) == {m.id for m in VIDEO.models_for(["h3-controlnet", "h3-t2v", "h3-character-swap"])} | {"pe-27b"}
        await session.stop("test")


@pytest.mark.parametrize("pid", [IMAGE.id, "minimax-h3-image-heretic-w4a8"])
async def test_image_graphs_need_current_markers_after_vm_reuse_or_restart(tmp_path, pid):
    settings = settings_for(tmp_path)
    colab = FakeColab(new_delay=0, lines=['KIT_READY {"reused":true}'])
    session = Session(settings, dict(PROFILES), colab)
    await session.wake(pid, accelerator="L4")
    await session._task
    assert set(session.on_demand) == set(IMAGE.workflows)
    colab.lines = ['KIT_FETCHED {"workflows":["h3-t2i"]}']
    assert await session.fetch(["h3-t2i"]) == ""
    await session._fetch_task
    assert session.on_demand == ["h3-edit"]
    restored = Session(settings, dict(PROFILES), colab)
    restored.restore()
    assert set(restored.on_demand) == set(IMAGE.workflows)
    await restored.stop("test")


@pytest.mark.parametrize("primary,standby", [("A100", "L4"), ("L4", "A100")])
def test_restore_resolves_each_gpu_when_only_the_small_enhancer_is_available(tmp_path, primary, standby):
    p = replace(VIDEO, models={k: v for k, v in VIDEO.models.items() if k != "pe-27b"})
    session = Session(settings_for(tmp_path), {p.id: p}, FakeColab())
    session.state_file.write_text(json.dumps({
        "state": "ready", "profile": p.id, "active_accelerator": primary,
        "upgrade": {"state": "ready", "target_profile": p.id, "allocated_gpu": standby, "on_demand": [FETCH]},
    }))
    session.restore()
    assert (FETCH in session.on_demand) == (primary == "L4")
    assert (FETCH in session.upgrade["on_demand"]) == (standby == "L4")
    session._handle_upgrade_setup_line('KIT_READY {"reused":true}')
    assert (FETCH in session.upgrade["on_demand"]) == (standby == "L4")


async def test_enhancer_only_fetch_failure_retry_and_shared_weight_switch_preview(tmp_path):
    colab = FakeColab(new_delay=0)
    app = build_app(settings_for(tmp_path), colab, dict(PROFILES), run_background=False)
    async with TestClient(TestServer(app)) as client:
        session = app[SESSION]
        await session.wake("minimax-h3-video-heretic", accelerator="L4", workflows=["h3-r2v"])
        await session._task
        assert session.machine.state == State.READY
        assert FETCH in session.on_demand and "h3-continue" in session.on_demand
        target = "/_gate/switch/preview?profile=minimax-h3-image-heretic-w4a8"
        before = await (await client.get(target)).json()
        assert before["shared_gb"] == 24.55
        uploads = {}

        async def capture(name, src, dst):
            uploads[dst] = Path(src).read_bytes()

        colab.upload = capture
        colab.exec_gate = asyncio.Event()
        colab.lines = ['KIT_FETCH_FAILED {"error":"interrupted"}']
        body = {"workflows": [FETCH]}
        response = await client.post("/_gate/fetch", json=body)
        assert response.status == 202 and await response.json() == {"fetching": [FETCH]}
        assert (await client.post("/_gate/fetch", json=body)).status == 409
        assert session.status()["models"]["fetching"] == [FETCH]
        assert session.progress["download"]["files_total"] == 1
        colab.exec_gate.set()
        await session._fetch_task
        assert session.fetch_error == "interrupted" and FETCH in session.on_demand
        plan = json.loads(uploads["/content/kit/fetch-plan.json"])
        assert [m["id"] for m in plan["models"]] == ["pe-heretic-9b"]
        assert uploads["/content/kit/colab/fetch-h3.py"] == (ROOT / "packages/colab/setup.py").read_bytes()
        colab.lines = ['KIT_FETCHED {"workflows":[]}']
        assert await session.fetch([FETCH]) == ""
        await session._fetch_task
        assert session.fetch_error and FETCH in session.on_demand
        colab.lines = ['KIT_FETCHED {"workflows":["@h3-enhancer"]}']
        assert await session.fetch([FETCH]) == ""
        await session._fetch_task
        assert not session.fetch_error and not session.fetching
        assert FETCH not in session.on_demand and "h3-continue" in session.on_demand
        after = await (await client.get(target)).json()
        assert after["shared_gb"] == 31.39 and after["download_gb"] == 12.78
        assert estimate_switch_delta(PROFILES["minimax-h3-video-heretic"], IMAGE, "L4",
                                     current_on_demand=session.on_demand)["shared_gb"] == 0
        await session.stop("test")


async def test_switch_reuse_and_restart_do_not_assume_installed_nodes_or_weights(tmp_path):
    settings = settings_for(tmp_path)
    colab = FakeColab(new_delay=0)
    session = Session(settings, dict(PROFILES), colab)
    await session.wake(IMAGE.id, accelerator="L4")
    await session._task
    colab.lines = ['KIT_READY {"h3_enhancer_ready":true}']
    await session.switch(VIDEO.id)
    await session._task
    assert session.machine.state == State.READY
    assert FETCH not in session.on_demand and "h3-continue" not in session.on_demand
    restored = Session(settings, dict(PROFILES), colab)
    restored.restore()
    assert set(restored.on_demand) == {*VIDEO.workflows, FETCH}
    colab.lines = ['KIT_FETCH_FAILED {"error":"Restart required"}']
    assert await restored.fetch(["h3-continue"]) == ""
    await restored._fetch_task
    assert restored.fetch_error and "h3-continue" in restored.on_demand
    colab.lines = ['KIT_FETCHED {"workflows":["h3-continue"]}']
    assert await restored.fetch(["h3-continue"]) == ""
    await restored._fetch_task
    assert "h3-continue" not in restored.on_demand
    assert FETCH in restored.on_demand and "h3-extender-latent" in restored.on_demand
    await restored.stop("test")


@pytest.mark.parametrize("reused", [False, True])
async def test_standby_has_independent_workflow_and_weight_readiness(tmp_path, reused):
    colab = FakeColab(new_delay=0)
    session = Session(settings_for(tmp_path), dict(PROFILES), colab)
    await session.wake(VIDEO.id, accelerator="L4")
    await session._task
    colab.lines = ["KIT_READY " + json.dumps({"h3_enhancer_ready": True, "reused": reused})]
    await session.start_upgrade(["A100"])
    await session._upgrade_task
    assert FETCH in session.on_demand
    colab.lines = ["KIT_TUNNEL_ACTIVE"]
    await session.switch_to_upgrade()
    assert session.active_accelerator == "A100"
    assert (FETCH in session.on_demand) == reused
    assert ("h3-continue" in session.on_demand) == reused
    await session.stop("test")


async def test_h3_image_adapter_boot_fetch_and_quant_by_gpu(tmp_path, monkeypatch):
    assert VIDEO.summary()["quant_by_gpu"] == {"L4": "W6A8"}
    assert PROFILES["minimax-h3-video-heretic"].summary()["quant_by_gpu"] == {"L4": "W6A8"}
    assert "quant_by_gpu" not in IMAGE.summary()

    # String node IDs in custom h3-edit app.inputs / app.outputs normalize to integers in summary() & build_plan()
    str_id_wfs = [
        (
            {
                **w,
                "app": {
                    "inputs": [[str(nid), *rest] for nid, *rest in w["app"]["inputs"]],
                    "outputs": [str(nid) for nid in w["app"].get("outputs") or [9]],
                },
            }
            if w["id"] == "h3-edit"
            else dict(w)
        )
        for w in IMAGE.raw["workflows"]
    ]
    str_id_prof = parse_profile({**IMAGE.raw, "workflows": str_id_wfs, "variants": []}, IMAGE.path)
    sum_edit = next(w for w in str_id_prof.summary()["workflows"] if w["id"] == "h3-edit")
    assert all(isinstance(it[0], int) for it in sum_edit["app_inputs"])
    assert all(isinstance(oid, int) for oid in sum_edit["app_outputs"])

    # effective_quant ignores auxiliary/optional workflow aliases and directory substrings, and recognizes QTIP
    aux_first = parse_profile(
        {
            **VIDEO.raw,
            "variants": [],
            "models": [
                *VIDEO.raw["models"],
                {
                    "id": "dit-from-fp8-to-qtip2",
                    "dest": "diffusion_models/from_fp8/minimax_h3_qtip2.safetensors",
                    "url": "hf://example/repo/minimax_h3_qtip2.safetensors",
                    "license": "MIT",
                    "sha256": "a" * 64,
                    "size_gb": 10.0,
                },
            ],
            "model_aliases_by_gpu": {
                "L4": {
                    # Auxiliary pose/detector models listed before backbone must not override backbone quant
                    "sdpose_wholebody_fp16.safetensors": "sdpose-wholebody",
                    "Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors": "dit-triprism-w6a8",
                    "minimax_h3_ref2va_pruned_int8_convrot.safetensors": "dit-triprism-w6a8",
                },
                "G4": {
                    # Optional-only relayvsr alias must not alter default workflow quant (INT8)
                    "relayvsr_x2_int8_convrot.safetensors": "sdpose-wholebody",
                },
                "H100": {
                    # Directory "from_fp8/" must not shadow actual filename "minimax_h3_qtip2.safetensors"
                    "Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors": "dit-from-fp8-to-qtip2",
                    "minimax_h3_ref2va_pruned_int8_convrot.safetensors": "dit-from-fp8-to-qtip2",
                },
            },
        },
        VIDEO.path,
    )
    assert aux_first.summary()["quant_by_gpu"] == {"H100": "QTIP-2", "L4": "W6A8"}

    raw_wfs = [dict(w) for w in IMAGE.raw["workflows"]]
    for w in raw_wfs:
        if w["id"] == "h3-edit":
            w["optional"] = True
            w["custom_nodes"] = ["edit-helper"]
    custom_with_nodes = parse_profile(
        {
            **IMAGE.raw,
            "custom_nodes": [{"id": "edit-helper", "url": "https://example.com/edit-helper"}],
            "workflows": raw_wfs,
        },
        IMAGE.path,
    )
    boot_t2i = build_plan(custom_with_nodes, SETTINGS, ["h3-t2i"], "A100")
    assert boot_t2i["h3_image_adapter"] is True
    assert [n["id"] for n in boot_t2i["custom_nodes"]] == ["edit-helper"]
    assert build_fetch_plan(custom_with_nodes, SETTINGS, ["h3-t2i"], "A100")["custom_nodes"] == []
    assert [n["id"] for n in build_fetch_plan(custom_with_nodes, SETTINGS, ["h3-edit"], "A100")["custom_nodes"]] == [
        "edit-helper"
    ]

    no_pe_models = [m for m in IMAGE.raw["models"] if not str(m["id"]).startswith("pe-")]
    no_pe_wfs = [
        {**w, "models": [mid for mid in w["models"] if not str(mid).startswith("pe-")], "optional": w["id"] == "h3-edit"}
        for w in IMAGE.raw["workflows"]
    ]
    no_pe_aliases = {k: v for k, v in (IMAGE.raw.get("model_aliases") or {}).items() if not str(v).startswith("pe-")}
    no_pe = parse_profile(
        {**IMAGE.raw, "models": no_pe_models, "workflows": no_pe_wfs, "model_aliases": no_pe_aliases, "variants": []},
        IMAGE.path,
    )
    colab = FakeColab(new_delay=0, lines=['KIT_FETCHED {"workflows":["h3-edit"]}'])
    session = Session(settings_for(tmp_path), {no_pe.id: no_pe}, colab)
    session.state_file.write_text(
        json.dumps({"state": "ready", "profile": no_pe.id, "workflows": ["h3-t2i"], "active_accelerator": "A100"})
    )
    session.restore()
    assert "h3-edit" in session.on_demand
    assert await session.fetch(["h3-edit"]) == ""
    await session._fetch_task
    assert "/content/kit/colab/fetch-h3.py" in colab.exec_code
    assert "h3-edit" not in session.on_demand and not session.fetch_error

    captured_fds = []
    real_ntf = __import__("tempfile").NamedTemporaryFile

    def spy_ntf(*args, **kwargs):
        f = real_ntf(*args, **kwargs)
        captured_fds.append(f)
        return f

    def fail_dump(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("gate.session.tempfile.NamedTemporaryFile", spy_ntf)
    monkeypatch.setattr("gate.session.json.dump", fail_dump)
    await session._fetch({"workflows": []})
    assert session.fetch_error == "disk full"
    assert len(captured_fds) == 1 and captured_fds[0].closed is True
    assert not Path(captured_fds[0].name).exists()
