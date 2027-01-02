import importlib.util
import json
import math
import shutil
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from gate.config import Settings
from gate.plan import build_fetch_plan, build_plan
from gate.profiles import expand_profile_variants, load_profile
from packages.colab import h3_nodes, setup


ROOT = Path(__file__).resolve().parents[1]
VIDEO = load_profile(ROOT / "profiles/examples/minimax-h3-video")
IMAGE = load_profile(ROOT / "profiles/examples/minimax-h3-image")
SETTINGS = Settings.from_env({"AUTH_DISABLED": "true"})
REFERENCES = {"h3-i2v": [114], "h3-extend": [114], "h3-controlnet": [718], "h3-r2v": [137, 139], "h3-character-swap": [137]}


def _check_links(g, nodes):
    links = {link[0]: link for link in g["links"]}
    assert len(nodes) == len(g["nodes"]) and max(nodes) <= g["last_node_id"]
    assert len(links) == len(g["links"]) and max(links) <= g["last_link_id"]
    for lid, src, out, dst, slot, _ in g["links"]:
        assert lid in nodes[src]["outputs"][out]["links"]
        assert nodes[dst]["inputs"][slot]["link"] == lid
    for nid, node in nodes.items():
        for idx, item in enumerate(node.get("inputs", [])):
            if item.get("link") is not None:
                assert links[item["link"]][3:5] == [nid, idx]
        for idx, item in enumerate(node.get("outputs", [])):
            for lid in item.get("links") or []:
                assert links[lid][1:3] == [nid, idx]

    def source(nid, name):
        slot = next(slot for slot in nodes[nid]["inputs"] if slot["name"] == name)
        return links[slot["link"]][1:3]

    return source


@pytest.mark.parametrize("gpu,mp", [("L4", 0.4), ("A100", 0.8), ("G4", 0.9), ("H100", 0.9)])
def test_real_video_templates_expose_the_same_live_inputs_in_both_views(monkeypatch, gpu, mp):
    plan = build_plan(VIDEO, SETTINGS, list(VIDEO.workflows), gpu)
    monkeypatch.setattr(setup, "PLAN", plan)
    for wf in plan["workflows"]:
        wid = wf["id"]
        raw = wf["inline"].encode()
        g = setup.prepare_workflow(wf, raw, "app")
        pro = setup.prepare_workflow(wf, raw, "graph")
        assert pro["extra"].pop("linearMode") is False
        assert g["extra"].pop("linearMode") is True
        assert pro == g
        assert g["extra"]["kit_h3"] == {"id": wid, "enhancer": plan["h3_enhancer"]}
        assert g["extra"]["linearData"] == {"inputs": [x[:2] for x in wf["app_inputs"]],
                                            "outputs": wf["app_outputs"]}
        nodes = {n["id"]: n for n in g["nodes"]}
        source = _check_links(g, nodes)
        for nid, name, label in wf["app_inputs"]:
            slot = next(s for s in nodes[nid]["inputs"] if s["name"] == name)
            assert slot["widget"] == {"name": name} and slot["label"] == label and slot["link"] is None
        for graph in [g, *g.get("definitions", {}).get("subgraphs", [])]:
            for n in graph["nodes"]:
                assert "widgets" not in n
                if n["type"] in ("LoadImage", "LoadVideo", "MiniMaxH3ImageToVideo"):
                    assert n["widgets_values"][0] == ""
                if n.get("widgets_values_named"):
                    assert list(n["widgets_values_named"].values()) == n["widgets_values"]
        assert nodes[9101]["type"] == "KitH3Prompt"
        assert nodes[9101]["widgets_values"] == ["", False, plan["h3_enhancer"]["filename"]]
        assert next(s for s in nodes[9101]["inputs"] if s["name"] == "enhance")["type"] == "BOOLEAN"
        for i, nid in enumerate(REFERENCES.get(wid, []), 1):
            assert source(115, f"image_{i}") == source(9101, f"image_{i}") == [nid, 0]
        if wid in REFERENCES:
            assert nodes[115]["type"] == "KitH3Resolution"
            ratio = "16:9 (Widescreen)" if wid == "h3-controlnet" else "original"
            assert nodes[115]["widgets_values"] == [ratio, mp]
        if wid in ("h3-r2v", "h3-controlnet", "h3-character-swap"):
            assert source(136, "prompt") == [9101, 0] and 138 not in nodes
            assert nodes[132]["widgets_values"] == [5]
            assert source(136, "length") == [131, 1]
        elif wid in ("h3-i2v", "h3-extend", "h3-t2v"):
            nid = 140 if wid == "h3-t2v" else 105
            if wid == "h3-t2v":
                assert nodes[115]["type"] == "ResolutionSelector"
                assert nodes[115]["widgets_values"] == ["16:9 (Widescreen)", mp, 32]
            else:
                assert source(nid, "first_frame") == [114, 0]
            assert source(nid, "prompt") == [9101, 0]
            assert source(nid, "width") == [115, 0] and source(nid, "height") == [115, 1]
            sg, = g["definitions"]["subgraphs"]
            assert [i["name"] for i in nodes[nid]["inputs"]] == [i["name"] for i in sg["inputs"]]
            assert nodes[nid]["widgets_values"][0] == ""
            assert next(n for n in sg["nodes"] if n["type"] == "PrimitiveFloat")["widgets_values"] == [5]
            for name in ("prompt", "width", "height"):
                index = next(i for i, inp in enumerate(sg["inputs"]) if inp["name"] == name)
                link = next(l for l in sg["links"] if l["id"] in sg["inputs"][index]["linkIds"])
                target = next(n for n in sg["nodes"] if n["id"] == link["target_id"])
                assert link["origin_id"] == -10 and link["origin_slot"] == index
                assert target["inputs"][link["target_slot"]]["name"] == name
        else:
            assert g["extra"]["linearData"]["outputs"] == [9103]
            assert [2, "filename_prefix"] in g["extra"]["linearData"]["inputs"]
            assert nodes[13]["mode"] == 4 and source(1, "model") == [13, 0]
            assert [source(1, name)[0] for name in ("clip", "vae", "audio_vae")] == [4, 5, 6]
            assert nodes[2]["type"] == "MiniMaxH3MotionContextDiskFinalDecode" and source(2, "cache") == [1, 0]
            assert source(9103, "video") == [2, 0] and nodes[9103]["type"] == "KitH3VideoOutput"
            assert "h3_project_name" not in nodes[1]["properties"]
            if wid == "h3-continue":
                assert nodes[1]["type"] == "KitH3Continue" and not ({28, 29, 30} & nodes.keys())
                assert nodes[1]["widgets_values"] == [5, 22, mp, False, 8, 0, "randomize"]
                assert source(1, "continue_existing_video") == [27, 0]
                assert source(1, "prompt_text") == [9101, 0]
                assert all("ref_video" not in i["name"] for i in nodes[1]["inputs"])
            else:
                assert wid == "h3-extender-latent" and nodes[1]["type"] == "MiniMaxH3Extender"
                assert [slot["name"] for slot in nodes[1]["inputs"][:5]] == [
                    "model", "clip", "vae", "fl2va_model", "audio_vae"]
                assert source(1, "ref_video_1") == [30, 0] and nodes[30]["widgets_values"][1] == mp
                assert source(1, "ref_video_audio_1") == [28, 1] and source(1, "ref_video_fps_1") == [28, 2]
                assert source(1, "prompt_pack") == [9102, 0] and source(9102, "text") == [9101, 0]
                assert not json.loads(nodes[1]["widgets_values"][13])["refs"]
                assert not json.loads(nodes[1]["widgets_values"][10])["clips"][0]["prompt"]


def test_image_enhancement_uses_native_loaders_and_the_paired_file(monkeypatch):
    for profile in expand_profile_variants(IMAGE):
        plan = build_plan(profile, SETTINGS, list(profile.workflows), "A100")
        assert plan["h3_image_adapter"] is True
        monkeypatch.setattr(setup, "PLAN", plan)
        for wf in plan["workflows"]:
            g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
            assert g["extra"]["kit_h3"] == {"id": wf["id"], "enhancer": plan["h3_enhancer"]}
            nodes = [n for graph in [g, *g.get("definitions", {}).get("subgraphs", [])] for n in graph["nodes"]]
            if wf["id"] == "h3-t2i":
                assert all(not n["type"].startswith("KitH3") for n in nodes)
            else:
                assert [n["type"] for n in nodes if n["type"].startswith("KitH3")] == ["KitH3Resolution"]
            assert all(n["type"] != "KitH3Prompt" for n in nodes)
            pe = next(n for n in nodes if n["type"] == "CLIPLoader" and n["id"] in (16, 35))
            assert pe["widgets_values"][0] == pe["widgets_values_named"]["clip_name"] == plan["h3_enhancer"]["filename"]
            assert any(n["type"] == "TextGenerateV2" for n in nodes)


def test_h3_image_edit_wires_five_references_and_resolution_while_preserving_legacy_copy(monkeypatch):
    plan = build_plan(IMAGE, SETTINGS, ["h3-edit"], "A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf = next(w for w in plan["workflows"] if w["id"] == "h3-edit")
    app_graph = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
    pro_graph = setup.prepare_workflow(wf, wf["inline"].encode(), "graph")
    assert pro_graph["extra"].pop("linearMode") is False
    assert app_graph["extra"].pop("linearMode") is True
    assert pro_graph == app_graph
    assert app_graph["extra"]["linearData"] == {
        "inputs": [x[:2] for x in wf["app_inputs"]],
        "outputs": wf["app_outputs"],
    }
    nodes = {n["id"]: n for n in app_graph["nodes"]}
    source = _check_links(app_graph, nodes)
    assert 50 not in nodes and {48, 56, 67, 68, 69, 70, 71, 72, 73, 74} <= nodes.keys()
    assert nodes[115]["type"] == "KitH3Resolution"
    assert nodes[115]["widgets_values"] == ["original", 4]
    assert source(32, "width") == [115, 0] and source(32, "height") == [115, 1]
    assert source(56, "input") == [45, 0] and source(48, "input") == [56, 0]
    assert source(32, "images.image_1") == [48, 0]
    assert source(34, "images.image1") == [48, 0]
    assert source(62, "image_a") == [48, 0]
    assert source(115, "image_1") == [45, 0]
    assert nodes[45]["type"] == "LoadImage" and nodes[45]["widgets_values"][0] == ""
    for offset, nid in enumerate([63, 64, 65, 66], 1):
        i = offset + 1
        up_id, al_id = 65 + 2 * offset, 66 + 2 * offset
        assert nodes[nid]["type"] == "LoadImage"
        assert nodes[nid]["widgets_values"][0] == ""
        assert nodes[up_id]["type"] == nodes[al_id]["type"] == "ResizeImageMaskNode"
        assert nodes[up_id]["widgets_values"] == ["scale total pixels", 4, "area"]
        assert nodes[al_id]["widgets_values"] == ["scale to multiple", 32, "area"]
        assert source(up_id, "input") == [nid, 0]
        assert source(al_id, "input") == [up_id, 0]
        assert source(32, f"images.image_{i}") == [al_id, 0]
        assert source(34, f"images.image{i}") == [al_id, 0]
        assert source(115, f"image_{i}") == [nid, 0]
    assert source(34, "system_prompt") == [36, 0]
    assert source(34, "prompt") == [40, 0]
    for nid, name, label in wf["app_inputs"]:
        slot = next(s for s in nodes[nid]["inputs"] if s["name"] == name)
        assert slot["widget"] == {"name": name} and slot["label"] == label and slot["link"] is None
    for n in app_graph["nodes"]:
        assert "widgets" not in n
        if n.get("widgets_values_named"):
            assert list(n["widgets_values_named"].values()) == n["widgets_values"]

    # Missing required official template nodes fail loudly instead of writing broken linearData.
    broken_raw = json.loads(wf["inline"])
    broken_raw["nodes"] = [n for n in broken_raw["nodes"] if n["id"] != 48]
    with pytest.raises(RuntimeError, match="missing required H3 image edit template nodes"):
        setup.prepare_workflow(wf, json.dumps(broken_raw).encode(), "app")

    # Numeric string app IDs produce the exact same decorated graph.
    str_wf = {
        **wf,
        "app_inputs": [[str(nid), *rest] for nid, *rest in wf["app_inputs"]],
        "app_outputs": [str(nid) for nid in wf["app_outputs"]],
    }
    str_graph = setup.prepare_workflow(str_wf, wf["inline"].encode(), "app")
    str_graph["extra"].pop("linearMode")
    assert str_graph == app_graph

    # Custom copies still referencing legacy node 56 and single node 45 stay untouched.
    legacy_wf = {**wf, "app_inputs": [[45, "image", "参考图"], [56, "resize_type.megapixels", "画面清晰度"]]}
    legacy_graph = setup.prepare_workflow(legacy_wf, wf["inline"].encode(), "app")
    legacy_nodes = {n["id"]: n for n in legacy_graph["nodes"]}
    assert 56 in legacy_nodes and 115 not in legacy_nodes and 63 not in legacy_nodes


def test_original_aspect_ratio_never_guesses_between_different_sources():
    res = h3_nodes.KitH3Resolution()
    portrait = SimpleNamespace(shape=(1, 1500, 1200, 3))
    same = SimpleNamespace(shape=(1, 1000, 800, 3))
    wide = SimpleNamespace(shape=(1, 720, 1280, 3))
    square = SimpleNamespace(shape=(1, 1024, 1024, 3))
    ultra = SimpleNamespace(shape=(1, 900, 2100, 3))
    assert res.INPUT_TYPES()["required"]["aspect_ratio"] == (
        ["original", "original_1", "original_2", "original_3", "original_4", "original_5", *res.RATIOS],
    )
    assert res.INPUT_TYPES()["required"]["megapixels"] == (
        "FLOAT", {"default": 0.8, "min": 0.1, "max": 16.0, "step": 0.01},
    )
    assert list(res.INPUT_TYPES()["optional"]) == ["image_1", "image_2", "image_3", "image_4", "image_5"]
    assert res.resolve("1:1 (Square)", 0.1) == (320, 320)
    assert res.resolve("1:1 (Square)", 16.0) == (4096, 4096)
    assert res.resolve("original", 0.8, portrait) == (832, 1024)
    assert res.resolve("original", 0.8, portrait, same, None, same) == (832, 1024)
    assert res.resolve("original", 0.8, None, wide) == (1216, 672)
    assert res.resolve("original_1", 0.8, portrait, wide) == (832, 1024)
    assert res.resolve("original_2", 0.8, portrait, wide) == (1216, 672)
    assert res.resolve("original_4", 4, portrait, wide, None, square, ultra) == (2048, 2048)
    assert res.resolve("original_5", 4, portrait, wide, None, square, ultra) == (3136, 1344)
    with pytest.raises(ValueError, match="比例不同"):
        res.resolve("original", 0.8, portrait, wide)
    with pytest.raises(ValueError, match="比例不同"):
        res.resolve("original", 4, portrait, same, same, same, wide)
    with pytest.raises(ValueError, match="参考图"):
        res.resolve("original_3", 4, portrait, wide, None, square)
    with pytest.raises(ValueError, match="参考图"):
        res.resolve("original_2", 0.8, portrait)
    with pytest.raises(ValueError, match="参考图"):
        res.resolve("original_01", 0.8, portrait)
    with pytest.raises(ValueError, match="参考图"):
        res.resolve("original", 0.8)
    assert len(res.RATIOS) == 8
    for name in res.RATIOS:
        assert res.resolve(name, 0.9) == res.resolve(name, 0.9, portrait, wide)


@pytest.fixture
def extender(monkeypatch):
    plugin = SimpleNamespace(FPS=24, calls=[], manifest={"segments": []})

    def manifest(owner, fps):
        assert owner == "kit_continue_1" and fps == 24
        return "data", "kit_continue_1.json", plugin.manifest

    plugin._manifest_for_extender = manifest

    class Extender:
        __module__ = "kit_test_extender"

        def extend(self, **kwargs):
            plugin.calls.append(kwargs)
            return {"result": ("native cache", 1, 0, "done", 0, "build")}

    plugin.Extender = Extender
    monkeypatch.setitem(sys.modules, Extender.__module__, plugin)
    monkeypatch.setitem(sys.modules, "nodes", SimpleNamespace(NODE_CLASS_MAPPINGS={"MiniMaxH3Extender": Extender}))
    return plugin


def _continue_args(video):
    return dict(model="model", clip="clip", vae="video", audio_vae="audio", continue_existing_video=video,
                prompt_text="继续沿河走，能听到脚步声。", seconds=5, context_length=22, megapixels=0.9,
                original_size=False, steps=8, seed=777, unique_id="1", prompt={
                    "2": {"class_type": "MiniMaxH3MotionContextDiskFinalDecode", "inputs": {"cache": ["1", 0]}}})


@pytest.mark.parametrize("context", [5, 22, 39, 56])
@pytest.mark.parametrize("seconds,added", [(1, 17), (3, 68), (5, 119), (8, 187), (10, 238), (15, 357), (18, 425)])
def test_continue_passes_one_native_video_and_only_counts_new_frames(extender, context, seconds, added):
    adapter = h3_nodes.KitH3Continue()
    video = object()
    kwargs = dict(_continue_args(video), seconds=seconds, context_length=context, original_size=context == 22)
    assert adapter.extend(**kwargs) == ("native cache",)
    call, = extender.calls
    assert call["continue_existing_video"] is video and call["prompt"] is kwargs["prompt"] and call["unique_id"] != "1"
    assert call["audio_vae"] == "audio" and call["audio_context_length"] == 0 and call["context_length"] == str(context)
    assert call["run_mode"] == "full_batch" and call["generation_mode"] == "ref2va"
    assert call["motion_context"] is True and call["refine_enabled"] is False
    assert call["steps"] == 8 and call["sampler_name"] == "euler" and call["scheduler"] == "simple"
    config = json.loads(call["clips_json"])
    assert config["continue_video_resize"] == {"mode": "original" if context == 22 else "auto", "megapixels": 0.9}
    clip, = config["clips"]
    assert clip["prompt"] == kwargs["prompt_text"] and clip["seed"] == 777 and clip["seed_mode"] == "fixed"
    assert round(clip["duration"] * 24) == context + added
    with pytest.raises(ValueError, match="150"):
        adapter.extend(**{**kwargs, "seconds": 150})
    with pytest.raises(ValueError, match="参考长度"):
        adapter.extend(**{**kwargs, "context_length": 7})
    assert len(extender.calls) == 1


def test_interrupted_private_batch_does_not_reuse_an_old_candidate(extender):
    adapter = h3_nodes.KitH3Continue()
    args = _continue_args(object())
    source = {"id": "source", "width": 1280, "height": 720}
    sampled = []

    def finish(path, manifest):
        assert path == "kit_continue_1.json" and manifest["batch_in_progress"]
        manifest.pop("batch_in_progress")
        manifest["segments"][0].pop("computed")

    def sample(self, **kwargs):
        manifest = extender.manifest
        if manifest["segments"] and manifest["segments"][0].get("computed"):
            pytest.fail("the previous unvalidated sample would be reused")
        sampled.append(json.loads(kwargs["clips_json"])["clips"][0])
        if len(sampled) == 1:
            manifest.update(batch_in_progress=True, source_video=source,
                            segments=[{"computed": True, "validated": False, "generation_seed": 777}])
            raise InterruptedError("interrupted during decode")
        assert manifest["source_video"] is source and manifest["segments"][0]["generation_seed"] == 777
        return {"result": ("new cache",)}

    extender.Extender.extend = sample
    extender._finish_batch_checkpoint = finish
    with pytest.raises(InterruptedError):
        adapter.extend(**args)
    assert adapter.extend(**dict(args, prompt_text="停下脚步", seed=778, seconds=8)) == ("new cache",)
    assert sampled[1]["prompt"] == "停下脚步" and sampled[1]["seed"] == 778
    assert sampled[1]["duration"] > sampled[0]["duration"]


@pytest.mark.parametrize("segments", [
    [{"computed": True, "validated": True}], [{"validated": False}],
    [{"computed": True}, {"validated": True}],
])
def test_continue_leaves_locked_complete_and_multi_clip_checkpoints_alone(extender, segments):
    extender.manifest["segments"] = segments
    extender._finish_batch_checkpoint = lambda *_: pytest.fail("must not change these checkpoints")
    assert h3_nodes.KitH3Continue().extend(**_continue_args(object())) == ("native cache",)


@pytest.fixture
def routes(monkeypatch):
    table = web.RouteTableDef()
    server = SimpleNamespace(PromptServer=SimpleNamespace(instance=SimpleNamespace(routes=table)))
    monkeypatch.setitem(sys.modules, "server", server)
    return table


async def _probe(routes, filename):
    async def body():
        return {"file": filename}

    route, = routes
    assert (route.method, route.path) == ("POST", "/kit/h3/video-probe")
    return await route.handler(SimpleNamespace(json=body))


async def test_probe_uses_extender_input_resolver_and_never_returns_a_path(extender, routes):
    def refuse(file):
        assert file == "../other.mp4"
        raise ValueError("outside input tree: /vm/other.mp4")

    extender._resolve_continue_video_selected_file = refuse
    extender._probe_media_file = lambda *_: pytest.fail("do not inspect files outside the input tree")
    h3_nodes.register_video_probe()
    response = await _probe(routes, "../other.mp4")
    assert response.status == 400 and json.loads(response.text) == {"ok": False}


@pytest.mark.parametrize("angle,original", [(90, True), (270, False), (180, True), (0, False)])
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for video orientation integration")
async def test_continue_uses_display_orientation_from_real_video_metadata(extender, tmp_path, routes, angle, original):
    ffmpeg = shutil.which("ffmpeg")
    raw = tmp_path / "raw.mp4"
    source = tmp_path / "phone.mp4"
    cmd = [ffmpeg, "-nostdin", "-loglevel", "error"]
    subprocess.run([*cmd, "-f", "lavfi", "-i", "color=c=black:s=320x192:r=24:d=1",
                    "-c:v", "mpeg4", str(raw)], check=True)
    options = subprocess.check_output([*cmd, "-h", "full"], stderr=subprocess.STDOUT)
    if b"-display_rotation" in options:
        rotation = ["-display_rotation:v:0", str(angle), "-i", str(raw)]
    else:  # FFmpeg before 6 uses the rotate tag to write the same MP4 display matrix.
        rotation = ["-i", str(raw), "-metadata:s:v:0", f"rotate={angle}"]
    subprocess.run([*cmd, *rotation, "-c", "copy", str(source)], check=True)
    before = source.read_bytes()
    video = SimpleNamespace(get_stream_source=lambda: str(source))
    descriptor = {"id": "source", "width": 320, "height": 192, "has_audio": False}
    extender._find_ffmpeg = lambda: ffmpeg
    loop_thread = threading.get_ident()

    def resolve(file):
        assert file == source.name and threading.get_ident() != loop_thread
        return source

    def probe(path, kind):
        assert path == source and kind == "video" and threading.get_ident() != loop_thread
        return dict(descriptor, path=str(path), duration=1, frame_count=24, fps=24)

    extender._resolve_continue_video_selected_file = resolve
    extender._probe_media_file = probe
    h3_nodes.register_video_probe()
    response = await _probe(routes, source.name)
    assert response.status == 200
    extender._continue_video_from_native_input = lambda _: descriptor
    args = dict(_continue_args(video), original_size=original)
    h3_nodes.KitH3Continue().extend(**args)
    call, = extender.calls
    state = json.loads(call["clips_json"])
    assert state["continue_video_resize"]["mode"] == ("original" if original else "auto")
    if angle in (90, 270):
        assert call.get("continue_existing_video") is None
        assert state["continue_existing_video"] == {**descriptor, "width": 192, "height": 320}
    else:
        assert call["continue_existing_video"] is video and "continue_existing_video" not in state
    geometry = state.get("continue_existing_video", descriptor)
    assert json.loads(response.text) == {"ok": True, "video": {
        "width": geometry["width"], "height": geometry["height"], "has_audio": False,
        "duration": 1, "fps": 24, "frame_count": 24,
    }}
    assert descriptor["width"] == 320 and descriptor["height"] == 192
    assert source.read_bytes() == before and set(tmp_path.iterdir()) == {raw, source}


def test_continue_probe_failure_or_another_stream_keeps_native_video(extender, tmp_path, monkeypatch):
    path = tmp_path / "phone.mp4"
    path.touch()
    video = SimpleNamespace(get_stream_source=lambda: str(path))
    extender._find_ffmpeg = lambda: "ffmpeg"
    for info in (b"Stream #0:0: Video: raw\nStream #0:1: Video: other\ndisplaymatrix: rotation of 90.00 degrees",
                 b"Stream #0:0: Video: raw\ndisplaymatrix: rotation of 45.00 degrees"):
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stderr=info))
        assert not h3_nodes._quarter_turn(video, extender)

    def unavailable(*args, **kwargs):
        raise OSError("probe unavailable")

    monkeypatch.setattr(subprocess, "run", unavailable)
    h3_nodes.KitH3Continue().extend(**_continue_args(video))
    assert extender.calls[0]["continue_existing_video"] is video


class _DynamicPrompt:
    def __init__(self, prompt):
        self.original = prompt
        self.overrides = {}

    def all_node_ids(self):
        return self.original.keys()

    def get_node(self, nid):
        return self.overrides.get(nid, self.original[nid])

    def override_node(self, nid, node):
        self.overrides[nid] = node


def test_motion_reference_keeps_later_clip_prompts_and_empty_editor_cards():
    node = h3_nodes.KitH3MotionPrompt()
    assert math.isnan(node.IS_CHANGED(dynprompt=None, unique_id="9102"))
    assert node.INPUT_TYPES()["hidden"]["dynprompt"] == "DYNPROMPT"
    assert node.INPUT_TYPES()["optional"]["studio_submit"] == ("BOOLEAN", {"forceInput": True, "default": False})
    inputs = {"prompt_pack": ["9102", 0]}
    prompt = _DynamicPrompt({"1": {"class_type": "MiniMaxH3Extender", "inputs": inputs}})
    assert node.pack("first", prompt, "9102") == ({"prompts": ["first"]},)
    inputs["clips_json"] = json.dumps({"clips": [{"prompt": "old"}, {"prompt": "second"}]})
    assert node.pack("first", prompt, "9102") == ({"prompts": ["first", "second"]},)
    assert node.pack("", prompt, "9102") == (None,)
    assert not prompt.overrides


@pytest.mark.parametrize("count", [128, 129, 512])
def test_motion_prompt_pack_limit_does_not_shorten_the_editor_timeline(count):
    clips = [{"id": f"clip_{i}", "prompt": f"scene {i}", "duration": 3, "seed": i} for i in range(count)]
    original = json.dumps({"clips": clips})
    inputs = {"prompt_pack": ["9102", 0], "clips_json": original}
    prompt = _DynamicPrompt({"1": {"class_type": "MiniMaxH3Extender", "inputs": inputs}})
    packed, = h3_nodes.KitH3MotionPrompt().pack("first", prompt, "9102")
    if count == 128:
        assert len(packed["prompts"]) == count and not prompt.overrides
    else:
        assert packed is None
        active = json.loads(prompt.get_node("1")["inputs"]["clips_json"])["clips"]
        assert active == [{**clips[0], "prompt": "first"}, *clips[1:]]
    assert inputs["clips_json"] == original


@pytest.mark.parametrize("locked", [False, True])
def test_studio_repeating_prompt_after_advanced_edit_uses_current_text_without_changing_saved_cards(locked):
    state = {"prompt_pack_signature": "previous-import-of-A",
             "clips": [{"prompt": "B", "validated": locked, "seed": 7}, {"prompt": "second", "duration": 5}]}
    inputs = {"prompt_pack": ["9102", 0], "clips_json": json.dumps(state)}
    graph = {"1": {"class_type": "MiniMaxH3Extender", "inputs": inputs}}
    prompt = _DynamicPrompt(graph)
    node = h3_nodes.KitH3MotionPrompt()
    assert node.pack("A", prompt, "9102", studio_submit=True) == (None,)
    cards = json.loads(prompt.get_node("1")["inputs"]["clips_json"])["clips"]
    assert cards == [{"prompt": "B" if locked else "A", "validated": locked, "seed": 7}, state["clips"][1]]
    assert json.loads(inputs["clips_json"]) == state
    advanced = _DynamicPrompt(graph)
    pack, = node.pack("A", advanced, "9102")
    assert pack == (None if locked else {"prompts": ["A", "second"]}) and not advanced.overrides


@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("blank", [True, False])
def test_motion_timeline_respects_frozen_first_clip_and_keeps_the_archived_prompt(locked, blank):
    clips = [{"id": "first", "prompt": "manual", "validated": locked, "duration": 5, "seed": 9},
             {"id": "second", "prompt": "" if blank else "second", "duration": 3, "seed": 42},
             {"id": "third", "prompt": "third", "duration": 8, "seed": 7}]
    state = {"version": 1, "clips": clips, "prompt_pack_signature": "previous"}
    inputs = {"prompt_pack": ["9102", 0], "clips_json": json.dumps(state), "steps": 8}
    original = {
        "1": {"class_type": "MiniMaxH3Extender", "inputs": inputs},
        "9101": {"class_type": "KitH3Prompt", "inputs": {"text": "original"}},
        "3": {"class_type": "MiniMaxH3Extender", "inputs": {**inputs, "prompt_pack": ["other", 0]}},
    }
    archived = json.dumps(original)
    for text in ("new", "enhanced"):
        prompt = _DynamicPrompt(original)
        packed, = h3_nodes.KitH3MotionPrompt().pack(text, prompt, "9102")
        if locked:
            assert packed is None and not prompt.overrides
        elif blank:
            assert packed is None and set(prompt.overrides) == {"1"}
            active = prompt.get_node("1")["inputs"]
            assert active["steps"] == 8
            assert json.loads(active["clips_json"]) == {**state, "clips": [{**clips[0], "prompt": text}, *clips[1:]]}
        else:
            assert packed == {"prompts": [text, "second", "third"]}
        assert json.dumps(original) == archived


def test_video_output_reuses_the_real_export_and_never_the_preview(tmp_path, monkeypatch):
    output = tmp_path / "output"
    monkeypatch.setitem(sys.modules, "folder_paths", SimpleNamespace(get_output_directory=lambda: str(output)))
    node = h3_nodes.KitH3VideoOutput()
    for subfolder in ("", "video/nested"):
        file = output / subfolder / "complete.mp4"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"single export")
        video = SimpleNamespace(get_stream_source=lambda: str(file))
        assert node.publish(video) == {"ui": {"videos": [
            {"filename": file.name, "type": "output", "subfolder": subfolder}]}}
        assert list(file.parent.iterdir()) == [file] and file.read_bytes() == b"single export"
    preview = SimpleNamespace(get_stream_source=lambda: str(tmp_path / "temp" / "preview.mp4"))
    assert not node.publish(preview)["ui"]["videos"]


def test_new_video_template_without_enhancer_keeps_plain_text_and_legacy_copy_is_untouched(monkeypatch):
    plan = build_fetch_plan(VIDEO, SETTINGS, ["h3-r2v"], "A100")
    plan.pop("h3_enhancer")
    wf, = plan["workflows"]
    wf.pop("h3_enhancer")
    monkeypatch.setattr(setup, "PLAN", plan)
    assert setup._h3_videos() == {"h3-r2v"}
    g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
    assert next(n for n in g["nodes"] if n["id"] == 9101)["widgets_values"] == ["", False, ""]
    wf["app_inputs"] = [[138, "value"]]
    assert not setup._h3_videos()
    g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
    assert "kit_h3" not in g["extra"] and not any(n["id"] == 9101 for n in g["nodes"])


@pytest.mark.parametrize("wid", ["h3-controlnet", "h3-continue", "h3-extender-latent"])
def test_numeric_string_app_ids_get_the_same_decorated_workflow(monkeypatch, wid):
    plan = build_fetch_plan(VIDEO, SETTINGS, [wid], "A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    expected = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
    wf["app_inputs"] = [[str(nid), *rest] for nid, *rest in wf["app_inputs"]]
    wf["app_outputs"] = list(map(str, wf["app_outputs"]))
    assert setup._h3_videos() == {wid}
    assert setup.prepare_workflow(wf, wf["inline"].encode(), "app") == expected
    assert all(isinstance(item[0], str) for item in wf["app_inputs"])


def _mixed_video_profile():
    legacy = replace(VIDEO.workflows["h3-r2v"], custom_nodes=(), app_inputs=((138, "value"),))
    plugin = replace(VIDEO.custom_nodes["minimax-h3-extender"], id="motion-tools", subdir="nodes")
    motion = replace(VIDEO.workflows["h3-extender-latent"], id="legacy-motion", app_inputs=((27, "file"),),
                     custom_nodes=(plugin.id,), optional=True)
    return replace(VIDEO, workflows={w.id: w for w in (legacy, motion, VIDEO.workflows["h3-continue"])},
                   custom_nodes={**VIDEO.custom_nodes, plugin.id: plugin})


@pytest.mark.parametrize("legacy,switch", [(False, False), (True, False), (True, True)])
def test_installed_package_registers_nodes_and_does_not_require_gpu(tmp_path, monkeypatch, routes, legacy, switch):
    monkeypatch.setattr(setup, "COMFY", str(tmp_path / "ComfyUI"))
    profile = _mixed_video_profile() if legacy else VIDEO
    plan = build_plan(profile, SETTINGS, ["h3-r2v" if legacy else "h3-continue"], "A100", in_place_switch=switch)
    base = tmp_path / "ComfyUI" / "custom_nodes"
    for item in plan["custom_nodes"]:
        (base / item["id"]).mkdir(parents=True)
    monkeypatch.setattr(setup, "PLAN", plan)
    if legacy:
        assert not setup._h3_videos() and plan["h3_video_adapter"]
        assert [w["id"] for w in plan["workflows"]] == ["h3-r2v"]
        assert not any(m["id"].startswith("pe-") for m in plan["models"])
    setup.install_custom_nodes()
    spec = importlib.util.spec_from_file_location("kit_h3", base / "kit_h3" / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "kit_h3", plugin)
    try:
        spec.loader.exec_module(plugin)
        assert [route.path for route in routes] == ["/kit/h3/video-probe"]
        assert set(plugin.NODE_CLASS_MAPPINGS) == {
            "KitH3Prompt", "KitH3Continue", "KitH3Resolution", "KitH3MotionPrompt", "KitH3VideoOutput"}
    finally:
        sys.modules.pop("kit_h3.h3_nodes", None)
        sys.modules.pop("kit_h3.h3_prompt", None)


@pytest.mark.parametrize("missing", ["MiniMaxH3Extender", "MiniMaxH3MotionContextDiskFinalDecode", "KitH3Continue"])
def test_running_instance_must_have_the_python_nodes_before_installing_workflow(monkeypatch, capsys, missing):
    plan = build_fetch_plan(VIDEO, SETTINGS, ["h3-continue"], "A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    monkeypatch.setattr(setup.os, "environ", setup.os.environ.copy())

    def info(url, timeout):
        assert "/object_info/" in url
        name = url.rsplit("/", 1)[1]
        return json.dumps({} if name == missing else {name: {}}).encode()

    monkeypatch.setattr(setup, "fetch", info)
    monkeypatch.setattr(setup, "install_custom_nodes", lambda: pytest.fail("cannot reload Python during fetch"))
    monkeypatch.setattr(setup, "setup_model_store", lambda _: pytest.fail("no downloads for unavailable nodes"))
    setup.fetch_only()
    line = capsys.readouterr().out.strip()
    assert line.startswith("KIT_FETCH_FAILED ")
    result = json.loads(line.split(" ", 1)[1])
    assert result["workflows"] == ["h3-continue"] and "重新启动" in result["error"]


def _local_fetch(tmp_path, monkeypatch, plan):
    monkeypatch.setattr(setup, "PLAN", plan)
    monkeypatch.setattr(setup, "COMFY", str(tmp_path))
    monkeypatch.setattr(setup.os, "environ", setup.os.environ.copy())
    monkeypatch.setattr(setup, "install_custom_nodes", lambda: pytest.fail("cannot reload Python during fetch"))
    monkeypatch.setattr(setup, "setup_model_store", lambda _: None)

    class LocalDownloads:
        def __init__(self, models, concurrency):
            assert models == plan["models"]

        def start(self):
            pass

        def wait(self, ids):
            assert ids == [m["id"] for m in plan["models"]]

        def sync_links(self):
            pass

    monkeypatch.setattr(setup, "Downloads", LocalDownloads)
    for model in plan["models"]:
        file = tmp_path / "models" / model["dest"]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"installed")


@pytest.mark.parametrize("wid", ["@h3-enhancer", "h3-continue"])
def test_live_fetch_installs_only_requested_resources(tmp_path, monkeypatch, capsys, wid):
    plan = build_fetch_plan(VIDEO, SETTINGS, [wid], "A100")
    _local_fetch(tmp_path, monkeypatch, plan)

    def info(url, timeout):
        assert wid == "h3-continue" and "/object_info/" in url
        return json.dumps({url.rsplit("/", 1)[1]: {}}).encode()

    monkeypatch.setattr(setup, "fetch", info)
    setup.fetch_only()
    out = capsys.readouterr().out
    assert out.strip().endswith("KIT_FETCHED " + json.dumps({"workflows": [wid]}))
    if wid == "@h3-enhancer":
        assert not (tmp_path / "user").exists()
        (tmp_path / "models" / plan["models"][0]["dest"]).write_bytes(b"")
        setup.fetch_only()
        out = capsys.readouterr().out
        assert out.startswith("KIT_FETCH_FAILED ") and wid in out and "KIT_FETCHED " not in out
    else:
        installed = json.loads((tmp_path / "user/default/workflows/h3-continue.json").read_text(encoding="utf-8"))
        assert installed["extra"]["kit_h3"]["id"] == wid and not (tmp_path / "default_workflow.json").exists()


@pytest.mark.parametrize("batch,evidence", [
    (True, "missing"), (False, "missing"), (True, "module"), (True, "classes"),
    (False, "installed"), (True, "catalog-unavailable"),
])
def test_mixed_preset_live_fetch_checks_only_requested_legacy_plugins(tmp_path, monkeypatch, capsys, batch, evidence):
    ids = ["legacy-motion", "h3-continue", "@h3-enhancer"] if batch else ["legacy-motion"]
    plan = build_fetch_plan(_mixed_video_profile(), SETTINGS, ids, "A100")
    _local_fetch(tmp_path, monkeypatch, plan)
    monkeypatch.setattr(setup, "_ensure_input_assets", lambda _: None)
    if evidence in ("installed", "catalog-unavailable"):
        (tmp_path / "custom_nodes" / "motion-tools").mkdir(parents=True)

    def info(url, timeout):
        if url.endswith("/object_info"):
            if evidence == "catalog-unavailable":
                raise OSError("catalog unavailable")
            if evidence in ("module", "installed", "classes"):
                graph = json.loads(plan["workflows"][0]["inline"])
                catalog = {n["type"]: {} for n in graph["nodes"]}
                if evidence != "classes":
                    catalog.pop("MiniMaxH3MotionContextDiskFinalDecode")
                if evidence == "module":
                    catalog["MiniMaxH3Extender"]["python_module"] = "custom_nodes.motion-tools"
                return json.dumps(catalog).encode()
            return b'{"LoadVideo":{}}'
        assert batch and "/object_info/" in url
        return json.dumps({url.rsplit("/", 1)[1]: {}}).encode()

    monkeypatch.setattr(setup, "fetch", info)
    setup.fetch_only()
    out = capsys.readouterr().out
    status, payload = out.strip().splitlines()[-1].split(" ", 1)
    result = json.loads(payload)
    assert result["workflows"] == ids
    files = tmp_path / "user/default/workflows"
    if evidence in ("missing", "module", "installed"):
        assert status == "KIT_FETCH_FAILED" and "重新启动" in result["error"]
        assert not (files / "legacy-motion.json").exists() and "KIT_FETCHED " not in out
    else:
        assert status == "KIT_FETCHED"
        assert {p.stem for p in files.glob("*.json")} == set(ids) - {"@h3-enhancer"}


def test_live_registration_check_only_follows_active_subgraphs_and_execution_nodes():
    wf, = build_fetch_plan(VIDEO, SETTINGS, ["h3-extend"], "A100")["workflows"]
    graph = json.loads(wf["inline"])
    outer = next(n for n in graph["nodes"] if n["id"] == 105)
    registry = {"LoadImage": {}, "SaveVideo": {}, "ResolutionSelector": {}}
    for mode in (2, 4):
        outer["mode"] = mode
        assert setup._check_legacy_h3_plugins(wf, graph, registry) is registry
    outer["mode"] = 0
    with pytest.raises(RuntimeError, match="重新启动"):
        setup._check_legacy_h3_plugins(wf, graph, registry)
    registry.update({n["type"]: {} for n in graph["definitions"]["subgraphs"][0]["nodes"]})
    assert setup._check_legacy_h3_plugins(wf, graph, registry) is registry


@pytest.mark.parametrize("old_schema", [False, True])
def test_h3_image_edit_live_fetch_requires_five_slot_resolution_node(tmp_path, monkeypatch, capsys, old_schema):
    plan = build_fetch_plan(IMAGE, SETTINGS, ["h3-edit"], "A100")
    _local_fetch(tmp_path, monkeypatch, plan)
    monkeypatch.setattr(setup, "_ensure_input_assets", lambda _: None)

    def info(url, timeout):
        assert url.endswith("/object_info/KitH3Resolution")
        optional = {"image_1": ["IMAGE"], "image_2": ["IMAGE"]}
        if not old_schema:
            for idx in range(3, 6):
                optional[f"image_{idx}"] = ["IMAGE"]
        return json.dumps({"KitH3Resolution": {"input": {"optional": optional}}}).encode()

    monkeypatch.setattr(setup, "fetch", info)
    setup.fetch_only()
    out = capsys.readouterr().out.strip()
    if old_schema:
        assert out.startswith("KIT_FETCH_FAILED ")
        payload = json.loads(out.split(" ", 1)[1])
        assert payload["workflows"] == ["h3-edit"] and "重新启动" in payload["error"]
    else:
        assert out.endswith("KIT_FETCHED " + json.dumps({"workflows": ["h3-edit"]}))
        installed = json.loads((tmp_path / "user/default/workflows/h3-edit.json").read_text(encoding="utf-8"))
        assert any(n["id"] == 115 and n["type"] == "KitH3Resolution" for n in installed["nodes"])

        # P1-7: Adapted h3-edit declaring custom_nodes must still verify active node registration on live fetch
        plan_with_plugin = {
            **plan,
            "workflows": [{**w, "custom_nodes": ["missing-edit-plugin"]} for w in plan["workflows"]],
        }
        _local_fetch(tmp_path, monkeypatch, plan_with_plugin)

        def plugin_info(url, timeout):
            if url.endswith("/object_info/KitH3Resolution"):
                return info(url, timeout)
            assert url.endswith("/object_info")
            return json.dumps({"LoadImage": {}, "KitH3Resolution": {}}).encode()

        monkeypatch.setattr(setup, "fetch", plugin_info)
        setup.fetch_only()
        out_missing = capsys.readouterr().out.strip()
        assert out_missing.startswith("KIT_FETCH_FAILED ")
        payload_missing = json.loads(out_missing.split(" ", 1)[1])
        assert "重新启动" in payload_missing["error"]

    if old_schema:
        def mixed_info(url, timeout):
            if url.endswith("/object_info/KitH3Prompt"):
                return json.dumps({"KitH3Prompt": {}}).encode()
            return info(url, timeout)

        monkeypatch.setattr(setup, "fetch", mixed_info)
        with pytest.raises(RuntimeError, match="多图编辑节点"):
            setup._check_running_h3_nodes({"h3-r2v"}, {"h3-edit"})


def test_switch_keeps_only_the_matching_optional_enhancer(tmp_path, monkeypatch):
    plan = build_plan(VIDEO, SETTINGS, ["h3-r2v"], "A100", in_place_switch=True)
    monkeypatch.setattr(setup, "PLAN", plan)
    monkeypatch.setattr(setup, "COMFY", str(tmp_path))
    monkeypatch.setattr(setup, "STORE_ROOT", None)
    monkeypatch.setattr(setup, "RAM_STORE_DIR", str(tmp_path / "ram"))
    monkeypatch.setattr(setup, "DISK_HF_TMP", str(tmp_path / "hf"))
    assert setup._h3_enhancer_status() == {"h3_enhancer_ready": False}
    current = tmp_path / "models" / plan["h3_enhancer"]["dest"]
    other = tmp_path / "models" / VIDEO.models["pe-gptq"].dest
    current.parent.mkdir(parents=True)
    current.touch()
    assert setup._h3_enhancer_status() == {"h3_enhancer_ready": False}
    for item in (current, other):
        item.write_bytes(bytes(1 << 20))
    setup._prune_unused_models(setup._switch_model_dests())
    assert current.exists() and not other.exists()
    assert setup._h3_enhancer_status() == {"h3_enhancer_ready": True}
    assert plan["h3_enhancer"]["dest"] not in {m["dest"] for m in plan["models"]}
