import importlib.util
import json
import struct
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
colab_setup = ROOT / "packages/colab/setup.py" if (ROOT / "packages/colab/setup.py").is_file() else ROOT / "colab/setup.py"
spec = importlib.util.spec_from_file_location("kit_setup", colab_setup)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)

GRAPH = {"nodes": [{"id": 12, "type": "LoraLoaderModelOnly", "widgets_values": ["a.safetensors", 1.0]},
                   {"id": 9, "type": "SaveImage", "widgets_values": ["x"]}], "extra": {"ds": {}}}
WF = {"id": "w", "format": "json", "app_inputs": [[3, "text"]], "app_outputs": [9],
      "overrides": [{"node": 12, "widget_index": 0, "value": "b.safetensors"}]}


def test_prepare_workflow_sets_app_mode_and_override():
    g = setup.prepare_workflow(WF, json.dumps(GRAPH).encode(), "app")
    assert g["extra"]["linearMode"] is True
    assert g["extra"]["linearData"] == {"inputs": [[3, "text"]], "outputs": [9]}
    assert g["nodes"][0]["widgets_values"][0] == "b.safetensors"
    assert g["extra"]["ds"] == {}
    g = setup.prepare_workflow(WF, json.dumps(GRAPH).encode(), "graph")
    assert g["extra"]["linearMode"] is False


def test_override_on_missing_node_fails_loudly():
    wf = {**WF, "overrides": [{"node": 99, "widget_index": 0, "value": "x"}]}
    with pytest.raises(RuntimeError, match="upstream workflow changed"):
        setup.prepare_workflow(wf, json.dumps(GRAPH).encode(), "app")


def test_prepare_workflow_preserves_node_cleanliness():
    wf = {
        "id": "w",
        "format": "json",
        "app_inputs": [
            [3, "text"],
            [4, "text", "自定义负向词 (Custom Negative)"]
        ],
        "app_outputs": [9]
    }
    graph = {
        "nodes": [
            {"id": 3, "type": "CLIPTextEncode", "title": "Prompt", "widgets_values": ["prompt"], "inputs": []},
            {"id": 4, "type": "CLIPTextEncode", "title": "Negative", "widgets_values": ["neg"], "inputs": []},
            {"id": 9, "type": "SaveImage", "widgets_values": ["x"]}
        ],
        "extra": {}
    }
    g = setup.prepare_workflow(wf, json.dumps(graph).encode(), "app")
    node3 = g["nodes"][0]
    node4 = g["nodes"][1]

    # Invariant: node["widgets"] MUST NOT be created in serialization JSON
    assert "widgets" not in node3, "Must never serialize 'widgets' key on nodes (clobbers live LiteGraph widgets)"
    assert "widgets" not in node4, "Must never serialize 'widgets' key on nodes"

    # Canonical backing input slots in node["inputs"] for widget labels
    assert len(node3.get("inputs", [])) == 1
    slot3 = node3["inputs"][0]
    assert slot3.get("widget", {}).get("name") == "text"
    assert slot3.get("label") == "提示词"
    assert slot3.get("link") is None

    assert len(node4.get("inputs", [])) == 1
    slot4 = node4["inputs"][0]
    assert slot4.get("widget", {}).get("name") == "text"
    assert slot4.get("label") == "自定义负向词 (Custom Negative)"
    assert slot4.get("link") is None

    # extra.linearData.inputs must stay clean 2-tuples [nid, wname]
    assert g["extra"]["linearData"]["inputs"] == [[3, "text"], [4, "text"]]


def _png_with(text_chunks):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    body = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    for k, v in text_chunks:
        body += chunk(b"tEXt", k.encode() + b"\0" + v.encode())
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


def test_png_embedded_workflow():
    png = _png_with([("prompt", "{}"), ("workflow", json.dumps(GRAPH))])
    assert setup.png_workflow(png)["nodes"][1]["id"] == 9
    with pytest.raises(RuntimeError):
        setup.png_workflow(_png_with([("prompt", "{}")]))


def test_comfy_cmd_uses_profile_args(monkeypatch):
    monkeypatch.setattr(setup, "PLAN", {"comfyui": {"args": ["--fast"], "extra_model_paths": None}})
    cmd = setup.comfy_cmd()
    assert cmd[:2] == ["python", "main.py"] and cmd[-1] == "--fast"
    assert cmd.count("--listen") == 1


def test_smoke_prompt_unwraps_request_body():
    import importlib.util, pathlib
    p = pathlib.Path(__file__).parent.parent / "packages/colab/setup.py"
    if not p.is_file():
        p = pathlib.Path(__file__).parent.parent / "colab/setup.py"
    spec = importlib.util.spec_from_file_location("kit_setup", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    g = {"1": {"class_type": "X", "inputs": {}}}
    assert m.smoke_prompt({"prompt": g, "presets": []}) == g
    assert m.smoke_prompt(g) == g



def test_remap_models_rewrites_nodes_subgraphs_and_api_inputs():
    al = {"moss_image_sft_int8_convrot.safetensors": "moss_image_sft_bf16.safetensors"}
    g = {"nodes": [{"id": 1, "widgets_values": ["moss_image_sft_int8_convrot.safetensors", "default"]}],
         "definitions": {"subgraphs": [{"nodes": [{"id": 2, "widgets_values": ["moss_image_sft_int8_convrot.safetensors"]}]}]}}
    assert setup.remap_models(g, al) == 2
    assert g["nodes"][0]["widgets_values"][0] == "moss_image_sft_bf16.safetensors"
    api = {"3": {"class_type": "UNETLoader", "inputs": {"unet_name": "moss_image_sft_int8_convrot.safetensors"}}}
    setup.remap_models(api, al)
    assert api["3"]["inputs"]["unet_name"] == "moss_image_sft_bf16.safetensors"


def _fake_models(tmp_path, monkeypatch, script):
    monkeypatch.setattr(setup, "COMFY", str(tmp_path / "ComfyUI"))
    monkeypatch.setattr(setup, "HF_DL_SCRIPT", script)
    monkeypatch.setattr(setup, "HF_TMP", str(tmp_path / "hf"))
    return [{"id": "a", "dest": "x/a.bin", "url": "https://huggingface.co/o/r/resolve/main/a.bin",
             "size_gb": 0.000001, "core": True}]


import pathlib  # noqa: E402


def test_stalled_file_is_restarted(tmp_path, monkeypatch):
    # first attempt writes nothing and hangs; the second attempt (marker present) succeeds
    script = r"""
import os, sys, time
d = sys.argv[4]; os.makedirs(d, exist_ok=True)
marker = d + '.tried'
if not os.path.exists(marker):
    open(marker, 'w').close(); time.sleep(60)
p = os.path.join(d, 'a.bin'); open(p, 'wb').write(b'x' * 1000); print(p)
"""
    models = _fake_models(tmp_path, monkeypatch, script)
    dl = setup.Downloads(models, 2, busy=lambda: False, stall_s=4)
    try:
        dl.start()
        dl.wait(["a"])
        assert dl.restarts == 1 and dl.files_done == 1
        assert (tmp_path / "ComfyUI/models/x/a.bin").exists()
        p = dl.progress(0)
        assert p["bytes_total"] == 1000 and p["core_done"] is True
    finally:
        dl.stop()


def test_prepare_controlnet_workflow_attaches_ref_image(monkeypatch):
    from gate.config import Settings
    from gate.plan import build_fetch_plan
    from gate.profiles import load_profile

    profile = load_profile(ROOT / "profiles/examples/minimax-h3-video")
    plan = build_fetch_plan(profile, Settings.from_env({"AUTH_DISABLED": "true"}), ["h3-controlnet"], "A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    orig_app_inputs = [list(x) for x in wf["app_inputs"]]
    g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")

    # Caller's wf dict/app_inputs must not be mutated in-place
    assert wf["app_inputs"] == orig_app_inputs

    nodes_by_id = {n["id"]: n for n in g["nodes"]}
    ref_node = nodes_by_id[136]
    assert ref_node["type"] == "MiniMaxH3ReferenceToVideo"
    ref_slot_idx, ref_slot = next(
        (i, s) for i, s in enumerate(ref_node["inputs"]) if s.get("name") == "ref_images.ref_image_0"
    )
    new_lid = ref_slot["link"]
    assert isinstance(new_lid, int)

    link_entry = next(l for l in g["links"] if l and l[0] == new_lid)
    new_nid = link_entry[1]
    assert link_entry == [new_lid, new_nid, 0, 136, ref_slot_idx, "IMAGE"]
    assert new_nid == 718

    # Node IDs and link IDs are unique and bounded by last_node_id / last_link_id
    node_ids = [n["id"] for n in g["nodes"]]
    link_ids = [l[0] for l in g["links"] if l]
    assert len(node_ids) == len(set(node_ids))
    assert len(link_ids) == len(set(link_ids))
    assert max(int(nid) for nid in node_ids) <= g["last_node_id"]
    assert max(int(lid) for lid in link_ids) <= g["last_link_id"]

    load_node = nodes_by_id[new_nid]
    assert load_node["type"] == "LoadImage"
    assert load_node["title"] == "参考角色图 (Reference Character)"
    assert load_node["widgets_values"] == ["", "image"]
    assert new_lid in load_node["outputs"][0]["links"]
    assert {link[3] for link in g["links"] if link[1] == new_nid} == {136, 115, 9101}
    assert any(
        s.get("widget", {}).get("name") == "image" and s.get("label") == "参考角色图"
        for s in load_node.get("inputs", [])
    )

    linear_inputs = g["extra"]["linearData"]["inputs"]
    assert linear_inputs.count([new_nid, "image"]) == 1
    assert linear_inputs[0] == [new_nid, "image"]
    assert linear_inputs[1] == [174, "file"]

    # ZERO nodes (top-level or subgraph) may contain a "widgets" key
    all_nodes = list(g.get("nodes", []))
    for sg in (g.get("definitions") or {}).get("subgraphs") or []:
        all_nodes.extend(sg.get("nodes", []))
    assert all("widgets" not in n for n in all_nodes)


def test_dl_script_partial_chunk_retry_preserves_exact_bytes_and_sha256(tmp_path, monkeypatch, capsys):
    import hashlib
    import random
    import sys
    import time
    import urllib.request

    # 36 MiB payload with 16 MiB chunks -> 3 chunks (16 MiB, 16 MiB, 4 MiB)
    # Chunk 0: attempt 1 flushes 8 MiB then raises mid-buffer (tests 8 MiB pwrite on retry + trailing pwrite on retry)
    # Chunk 1: attempt 1 closes early after 9 MiB (tests EOF resume via trailing pwrite then retry pwrite)
    # Chunk 2: clean single-shot transfer
    chunk_bytes = 16 * 1024 * 1024
    payload = random.Random(42).randbytes(36 * 1024 * 1024 + 777)
    expect_sha = hashlib.sha256(payload).hexdigest()
    seen_chunks = {}

    class _FakeResp:
        def __init__(self, data, start, end, total, cut_at=None, fail_after=None):
            self._data = data
            self._pos = 0
            self._cut_at = cut_at
            self._fail_after = fail_after
            self.status = 206
            self.headers = {"Content-Range": f"bytes {start}-{end}/{total}", "ETag": '"test"'}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            if self._fail_after is not None and self._pos >= self._fail_after:
                raise ConnectionResetError("simulated mid-chunk reset")
            limit = len(self._data) if self._cut_at is None else min(len(self._data), self._cut_at)
            if self._pos >= limit:
                return b""
            step = limit - self._pos if n < 0 else min(n, limit - self._pos)
            out = self._data[self._pos:self._pos + step]
            self._pos += step
            return out

    class _FakeOpener:
        def open(self, req, timeout=60):
            rng = req.get_header("Range")
            assert rng and rng.startswith("bytes=")
            start, end = (int(x) for x in rng.split("=", 1)[1].split("-", 1))
            if start == 0 and end == 0:
                return _FakeResp(payload[:1], 0, 0, len(payload))
            chunk_idx = start // chunk_bytes
            seen_chunks[chunk_idx] = seen_chunks.get(chunk_idx, 0) + 1
            attempt = seen_chunks[chunk_idx]
            data = payload[start:end + 1]
            if chunk_idx == 0 and attempt == 1:
                # 8 MiB flushed + 2 MiB uncommitted in buf -> ConnectionResetError
                return _FakeResp(data, start, end, len(payload), fail_after=10 * 1024 * 1024)
            if chunk_idx == 1 and attempt == 1:
                # 8 MiB flushed + 1 MiB flushed on premature EOF -> resume from start + 9 MiB
                return _FakeResp(data, start, end, len(payload), cut_at=9 * 1024 * 1024)
            return _FakeResp(data, start, end, len(payload))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FakeOpener())
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setenv("KIT_DL_CHUNK_MB", "16")
    monkeypatch.setenv("KIT_DL_CONNS", "3")
    monkeypatch.setenv("KIT_VERIFY_SHA", "1")
    monkeypatch.setattr(sys, "argv", ["dl", "o/r", "weights.safetensors", "main", str(tmp_path), expect_sha])

    ns = {}
    exec(compile(setup.DL_SCRIPT, "DL_SCRIPT", "exec"), ns)

    out_path = tmp_path / "weights.safetensors"
    captured = capsys.readouterr().out
    assert "range download failed" not in captured
    assert seen_chunks[0] == 2 and seen_chunks[1] == 2 and seen_chunks[2] == 1
    assert out_path.read_bytes() == payload
    assert hashlib.sha256(out_path.read_bytes()).hexdigest() == expect_sha

    # Verify incomplete chunk across all retries fails loudly rather than writing a zero-padded file
    class _TruncatedOpener:
        def open(self, req, timeout=60):
            rng = req.get_header("Range")
            start, end = (int(x) for x in rng.split("=", 1)[1].split("-", 1))
            return _FakeResp(payload[start:start + 1024], start, end, len(payload), cut_at=1024)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _TruncatedOpener())
    with pytest.raises(RuntimeError, match="incomplete"):
        ns["fetch_range"]("https://huggingface.co/o/r/resolve/main/trunc.bin", 1024 * 1024, str(tmp_path / "trunc.bin"))


def test_prepare_continuation_workflow_attaches_color_transfer(monkeypatch):
    from gate.config import Settings
    from gate.plan import build_plan
    from gate.profiles import load_profile

    profile = load_profile(ROOT / "profiles/examples/minimax-h3-video")
    plan = build_plan(profile, Settings.from_env({"AUTH_DISABLED": "true"}), ["h3-extend"], actual_accelerator="A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf = next(w for w in plan["workflows"] if w["id"] == "h3-extend")

    g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")

    sg = g["definitions"]["subgraphs"][0]
    nodes_by_id = {n["id"]: n for n in sg["nodes"]}
    ct_nodes = [n for n in sg["nodes"] if n.get("type") == "ColorTransfer"]
    assert len(ct_nodes) == 1
    ct = ct_nodes[0]
    assert ct["widgets_values"] == ["reinhard_lab", "uniform", 0.85]
    assert ct["id"] == sg["state"]["lastNodeId"]

    links_by_id = {l["id"]: l for l in sg["links"]}
    target_link = links_by_id[ct["inputs"][0]["link"]]
    ref_link = links_by_id[ct["inputs"][1]["link"]]
    out_link = links_by_id[ct["outputs"][0]["links"][0]]
    assert nodes_by_id[target_link["origin_id"]]["type"] == "VAEDecode"
    assert ref_link["origin_id"] == -10 and ref_link["origin_slot"] == 0
    assert ref_link["id"] in sg["inputs"][0]["linkIds"]
    assert nodes_by_id[out_link["target_id"]]["type"] == "CreateVideo"
    assert nodes_by_id[out_link["target_id"]]["inputs"][0]["link"] == out_link["id"]

    node_ids = [n["id"] for n in sg["nodes"]]
    link_ids = [l["id"] for l in sg["links"]]
    assert len(node_ids) == len(set(node_ids)) and max(node_ids) <= sg["state"]["lastNodeId"]
    assert len(link_ids) == len(set(link_ids)) and max(link_ids) <= sg["state"]["lastLinkId"]

    all_nodes = list(g.get("nodes", []))
    for s in (g.get("definitions") or {}).get("subgraphs") or []:
        all_nodes.extend(s.get("nodes", []))
    assert all("widgets" not in n for n in all_nodes)


def test_prepare_extender_latent_workflow(monkeypatch):
    from gate.config import Settings
    from gate.plan import build_plan
    from gate.profiles import load_profile

    profile = load_profile(ROOT / "profiles/examples/minimax-h3-video")
    plan = build_plan(profile, Settings.from_env({"AUTH_DISABLED": "true"}), ["h3-extender-latent"], actual_accelerator="A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf = next(w for w in plan["workflows"] if w["id"] == "h3-extender-latent")

    g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
    by_id = {n["id"]: n for n in g["nodes"]}

    assert by_id[1]["widgets_values"][4] == 8
    assert by_id[30]["widgets_values"][1] == 0.8
    assert by_id[4]["widgets_values"][0] == "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
    assert by_id[5]["widgets_values"][0] == "minimax_h3_sol_vae_fp16.safetensors"
    assert by_id[5]["title"] == "画面解码方式"
    assert by_id[3]["widgets_values"][0] == "Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors"
    assert by_id[13]["mode"] == 4
    assert all("widgets" not in n for n in g["nodes"])


def test_prepare_wan22_14b_workflows_and_fp16_variant(monkeypatch):
    from gate.config import Settings
    from gate.plan import build_plan
    from gate.profiles import expand_profile_variants, load_profile

    base = load_profile(ROOT / "profiles/examples/wan22-14b")
    variants = {p.id: p for p in expand_profile_variants(base)}
    s = Settings.from_env({"AUTH_DISABLED": "true"})

    # FP8 accelerated tier: verify i2v + t2v (proxyWidgets) 4-step LoRA overrides and animate2 wiring
    plan_fp8 = build_plan(variants["wan22-14b"], s, ["wan22-14b-i2v", "wan22-14b-t2v", "wan22-14b-flf2v", "wan-animate2"], actual_accelerator="A100")
    monkeypatch.setattr(setup, "PLAN", plan_fp8)
    wfs_fp8 = {w["id"]: w for w in plan_fp8["workflows"]}

    g_i2v = setup.prepare_workflow(wfs_fp8["wan22-14b-i2v"], wfs_fp8["wan22-14b-i2v"]["inline"].encode(), "app")
    n129 = next(n for n in g_i2v["nodes"] if n["id"] == 129)
    assert n129["widgets_values"][11] is True
    sg_i2v_nodes = {n["id"]: n for n in g_i2v["definitions"]["subgraphs"][0]["nodes"]}
    assert sg_i2v_nodes[131]["widgets_values"] == [True]

    g_t2v = setup.prepare_workflow(wfs_fp8["wan22-14b-t2v"], wfs_fp8["wan22-14b-t2v"]["inline"].encode(), "app")
    sg_t2v_nodes = {n["id"]: n for n in g_t2v["definitions"]["subgraphs"][0]["nodes"]}
    assert sg_t2v_nodes[129]["widgets_values"] == [True]

    g_flf = setup.prepare_workflow(wfs_fp8["wan22-14b-flf2v"], wfs_fp8["wan22-14b-flf2v"]["inline"].encode(), "app")
    assert g_flf["extra"]["linearData"]["outputs"] == [83]

    g_anim = setup.prepare_workflow(wfs_fp8["wan-animate2"], wfs_fp8["wan-animate2"]["inline"].encode(), "app")
    assert g_anim["extra"]["linearData"]["outputs"] == [246, 292]

    # FP16 full-precision variant: verify model_aliases rewrite all diffusion models + text encoder
    plan_fp16 = build_plan(variants["wan22-14b-fp16"], s, ["wan22-14b-i2v", "wan22-14b-t2v", "wan-animate2"], actual_accelerator="A100")
    monkeypatch.setattr(setup, "PLAN", plan_fp16)
    wfs_fp16 = {w["id"]: w for w in plan_fp16["workflows"]}

    g_i2v_16 = setup.prepare_workflow(wfs_fp16["wan22-14b-i2v"], wfs_fp16["wan22-14b-i2v"]["inline"].encode(), "app")
    sg_i2v_16 = {n["id"]: n for n in g_i2v_16["definitions"]["subgraphs"][0]["nodes"]}
    assert sg_i2v_16[95]["widgets_values"][0] == "wan2.2_i2v_high_noise_14B_fp16.safetensors"
    assert sg_i2v_16[96]["widgets_values"][0] == "wan2.2_i2v_low_noise_14B_fp16.safetensors"
    assert sg_i2v_16[84]["widgets_values"][0] == "umt5_xxl_fp16.safetensors"

    g_t2v_16 = setup.prepare_workflow(wfs_fp16["wan22-14b-t2v"], wfs_fp16["wan22-14b-t2v"]["inline"].encode(), "app")
    sg_t2v_16 = {n["id"]: n for n in g_t2v_16["definitions"]["subgraphs"][0]["nodes"]}
    assert sg_t2v_16[75]["widgets_values"][0] == "wan2.2_t2v_high_noise_14B_fp16.safetensors"
    assert sg_t2v_16[76]["widgets_values"][0] == "wan2.2_t2v_low_noise_14B_fp16.safetensors"
    assert sg_t2v_16[71]["widgets_values"][0] == "umt5_xxl_fp16.safetensors"

    g_anim_16 = setup.prepare_workflow(wfs_fp16["wan-animate2"], wfs_fp16["wan-animate2"]["inline"].encode(), "app")
    sg_anim_16 = {n["id"]: n for n in g_anim_16["definitions"]["subgraphs"][0]["nodes"]}
    assert sg_anim_16[239]["widgets_values"][0] == "wan_animate_2_distill_bf16.safetensors"
    assert sg_anim_16[9]["widgets_values"][0] == "umt5_xxl_fp16.safetensors"


def test_decorate_app_nodes_preserves_primitive_boolean_and_int_types(monkeypatch):
    from gate.config import Settings
    from gate.plan import build_plan
    from gate.profiles import load_profile

    h3_prof = load_profile(ROOT / "profiles/examples/minimax-h3-image")
    h3_plan = build_plan(h3_prof, Settings.from_env({"AUTH_DISABLED": "true"}), ["h3-t2i", "h3-edit"], actual_accelerator="L4")
    monkeypatch.setattr(setup, "PLAN", h3_plan)
    wf_edit = next(w for w in h3_plan["workflows"] if w["id"] == "h3-edit")
    g_edit = setup.prepare_workflow(wf_edit, wf_edit["inline"].encode(), "app")
    by_id = {n["id"]: n for n in g_edit["nodes"]}

    # Node 61 is PrimitiveBoolean (value = True): backing slot MUST be BOOLEAN, never STRING
    slot_61 = next(s for s in by_id[61]["inputs"] if s.get("name") == "value")
    assert slot_61["type"] == "BOOLEAN"
    assert slot_61["label"] == "自动润色提示词"
    assert slot_61["widget"] == {"name": "value"}

    # Node 43 is PrimitiveStringMultiline: backing slot stays STRING
    slot_43 = next(s for s in by_id[43]["inputs"] if s.get("name") == "value")
    assert slot_43["type"] == "STRING"
    assert slot_43["label"] == "提示词"

    # Node 115 (KitH3Resolution) aspect_ratio -> COMBO, megapixels MUST stay FLOAT (not INT even though default is 4)
    assert next(s for s in by_id[115]["inputs"] if s.get("name") == "aspect_ratio")["type"] == "COMBO"
    assert next(s for s in by_id[115]["inputs"] if s.get("name") == "megapixels")["type"] == "FLOAT"

    # Legacy custom h3-edit still exposing Node 56 (ResizeImageMaskNode): resize_type.megapixels MUST stay FLOAT
    legacy_edit = {**wf_edit, "app_inputs": [[45, "image", "参考图"], [56, "resize_type.megapixels", "画面清晰度"]]}
    g_legacy = setup.prepare_workflow(legacy_edit, wf_edit["inline"].encode(), "app")
    legacy_by_id = {n["id"]: n for n in g_legacy["nodes"]}
    slot_56 = next(s for s in legacy_by_id[56]["inputs"] if s.get("name") == "resize_type.megapixels")
    assert slot_56["type"] == "FLOAT"

    # Nodes 45, 63..66 (LoadImage) image filename picker slots MUST be COMBO (not STRING or IMAGE tensor link)
    for ref_nid in (45, 63, 64, 65, 66):
        slot_ref = next(s for s in by_id[ref_nid]["inputs"] if s.get("name") == "image")
        assert slot_ref["type"] == "COMBO"

    # h3-t2i Node 14 (ResolutionSelector): aspect_ratio -> COMBO, megapixels -> FLOAT
    wf_t2i = next(w for w in h3_plan["workflows"] if w["id"] == "h3-t2i")
    g_t2i = setup.prepare_workflow(wf_t2i, wf_t2i["inline"].encode(), "app")
    t2i_by_id = {n["id"]: n for n in g_t2i["nodes"]}
    assert next(s for s in t2i_by_id[14]["inputs"] if s.get("name") == "aspect_ratio")["type"] == "COMBO"
    assert next(s for s in t2i_by_id[14]["inputs"] if s.get("name") == "megapixels")["type"] == "FLOAT"

    # Flux2-Klein node 75 (PrimitiveInt / multi-int width & height): backing slots are INT
    fk_prof = load_profile(ROOT / "profiles/examples/flux-klein")
    fk_plan = build_plan(fk_prof, Settings.from_env({"AUTH_DISABLED": "true"}), ["flux2-klein-t2i"], actual_accelerator="L4")
    monkeypatch.setattr(setup, "PLAN", fk_plan)
    wf_fk = next(w for w in fk_plan["workflows"] if w["id"] == "flux2-klein-t2i")
    g_fk = setup.prepare_workflow(wf_fk, wf_fk["inline"].encode(), "app")
    fk_by_id = {n["id"]: n for n in g_fk["nodes"]}
    for s in fk_by_id[75].get("inputs") or []:
        if s.get("name") in ("value", "value_1"):
            assert s["type"] == "INT"

    # KIT_JS must check window.__kitLoadedWf + graph nodes so F5 reload never skips loadGraphData
    assert "window.__kitLoadedWf === info.default_workflow" in setup.KIT_JS


def test_overlay_bridge_subgraph_penetration_f5_reload_and_legacy_vm_sanitization(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("node"):
        pytest.skip("node binary not available")

    overlay_path = ROOT / "apps/gate/web/overlay.js"
    t2i_path = ROOT / "profiles/examples/minimax-h3-image/workflows/official_minimax_h3_image_t2i.json"
    edit_path = ROOT / "profiles/examples/minimax-h3-image/workflows/official_minimax_h3_image_edit.json"

    node_script = r"""
const fs = require("fs");
const [overlayPath, t2iPath, editPath] = process.argv.slice(2);
const rawT2i = JSON.parse(fs.readFileSync(t2iPath, "utf8"));
const legacyEdit = JSON.parse(fs.readFileSync(editPath, "utf8"));
// Simulate an already-running pre-0.7.5 Colab VM where node 61 had a mis-typed STRING slot injected
const n61 = legacyEdit.nodes.find((n) => n.id === 61);
n61.inputs = [{ name: "value", type: "STRING", widget: { name: "value" }, label: "提示词增强", link: null }];

const postedBodies = [];
const sessionStore = new Map([["kit.loaded_wf", "h3-t2i.json"]]); // Simulate stale sessionStorage across F5 reload!

function hydrateFakeLiteGraph(wfJson) {
  const sgDefs = new Map();
  for (const sg of (wfJson.definitions?.subgraphs || [])) {
    sgDefs.set(sg.id, sg);
  }
  const makeWidgets = (n, isSg) => {
    const named = n.widgets_values_named || {};
    const out = [];
    for (const [k, v] of Object.entries(named)) {
      if (isSg && (k === "width" || k === "height")) continue; // Linked slots omitted from outer widgets!
      const w = {
        name: k,
        type: typeof v === "boolean" ? "toggle" : (typeof v === "number" ? "number" : "customtext"),
        value: v,
        storeValue: v,
        setValue(next) {
          this.storeValue = next;
          this.value = next;
        },
      };
      out.push(w);
      if (k === "seed") {
        // Virtual control_after_generate widget shifts node.widgets indices relative to widgets_values!
        out.push({ name: "control_after_generate", type: "combo", value: "randomize" });
      }
    }
    return out;
  };
  const buildGraph = (nodesArr, linksArr) => {
    const liveNodes = nodesArr.map((raw) => {
      const n = JSON.parse(JSON.stringify(raw));
      const sgDef = sgDefs.get(n.type);
      n.widgets = makeWidgets(n, Boolean(sgDef));
      if (sgDef) {
        const innerG = buildGraph(sgDef.nodes, sgDef.links);
        innerG.inputs = JSON.parse(JSON.stringify(sgDef.inputs));
        innerG.links = JSON.parse(JSON.stringify(sgDef.links));
        n.subgraph = innerG;
      }
      return n;
    });
    return {
      _nodes: liveNodes,
      nodes: liveNodes,
      links: linksArr || [],
      setDirtyCanvas() {},
      getNodeById(id) {
        return liveNodes.find((x) => String(x.id) === String(id)) || null;
      },
    };
  };
  return buildGraph(wfJson.nodes || [], wfJson.links || []);
}

let loadCount = 0;
// Pre-populate graph with a stale localStorage-restored sibling workflow (same outer node IDs!)
const fakeApp = {
  canvas: {},
  graph: hydrateFakeLiteGraph(rawT2i),
  api: { clientId: "cid-test", addEventListener() {} },
  async loadGraphData(wf) {
    loadCount += 1;
    this.graph = hydrateFakeLiteGraph(wf);
  },
  async graphToPrompt() {
    // Simulate ComfyUI 1.59 store-backed compilation: reads inner subgraph node storeValue (NOT outer w.value!)
    const out = {};
    for (const n of this.graph._nodes) {
      if (n.subgraph) {
        for (const innerN of n.subgraph._nodes) {
          const inpObj = {};
          for (const iw of innerN.widgets) {
            if (iw.name !== "control_after_generate") inpObj[iw.name] = iw.storeValue;
          }
          out[`${n.id}:${innerN.id}`] = { class_type: innerN.type, inputs: inpObj };
        }
      } else {
        const inpObj = {};
        for (const w of n.widgets) {
          if (w.name !== "control_after_generate") inpObj[w.name] = w.storeValue;
        }
        out[String(n.id)] = { class_type: n.type, inputs: inpObj };
      }
    }
    return { output: out, workflow: {} };
  },
};

global.window = global;
global.self = global;
global.top = global;
global.document = { querySelector: () => null, querySelectorAll: () => [] };
global.sessionStorage = {
  getItem: (k) => sessionStore.has(k) ? sessionStore.get(k) : null,
  setItem: (k, v) => sessionStore.set(k, String(v)),
};
global.app = fakeApp;
global.fetch = async (url, opts) => {
  if (url.startsWith("/kit/info")) {
    return { ok: true, json: async () => ({ default_workflow: "h3-t2i.json", default_view: "app" }) };
  }
  if (url.includes("h3-t2i")) {
    return { ok: true, json: async () => JSON.parse(JSON.stringify(rawT2i)) };
  }
  if (url.includes("h3-edit")) {
    return { ok: true, json: async () => JSON.parse(JSON.stringify(legacyEdit)) };
  }
  if (url === "/prompt") {
    const parsed = JSON.parse(opts.body);
    postedBodies.push(parsed);
    return { ok: true, status: 200, json: async () => ({ prompt_id: "pid-1", job_id: "job-1" }) };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};

// Intercept initial 800ms openDefault timer so we can await it deterministically
let openDefaultFn = null;
const origSetTimeout = global.setTimeout;
global.setTimeout = (fn, ms) => {
  if (ms === 800 && !openDefaultFn) {
    openDefaultFn = fn;
    return 0;
  }
  return origSetTimeout(fn, ms);
};

require(overlayPath);

(async () => {
  const bridge = global.window.__kitBridge;
  // Before openDefault completes, bridge.isReady() MUST be false even though fakeApp.graph has localStorage nodes!
  if (bridge.isReady() !== false) {
    throw new Error("Expected bridge.isReady() to be false before openDefault workflowReady");
  }
  // 1. Verify F5 reload loads fresh h3-t2i even when sessionStorage had "h3-t2i.json" and localStorage had stale nodes!
  await openDefaultFn();
  if (loadCount !== 1) throw new Error("Expected openDefault to load workflow on F5 graph, got " + loadCount);
  if (bridge.isReady() !== true) throw new Error("Expected bridge.isReady() to be true after openDefault");
  const n23 = fakeApp.graph.getNodeById(23);
  const origModelSlot = n23.widgets_values[7]; // Must never be corrupted by index-shifted writes!

  // 1b. With Enhancer ON and randomizeSeeds=true, inner TextGenerateV2 sampling_mode.seed MUST escape 0!
  await bridge.compileAndSubmit({
    widgetValues: [
      { nodeId: 23, widgetName: "replace", requestedName: "replace", value: "A golden dragon" },
      { nodeId: 23, widgetName: "switch", requestedName: "switch", value: true },
    ],
    disableEnhancer: false,
    randomizeSeeds: true,
    seedTargets: [{ nodeId: 23, widgetName: "seed" }],
  });
  const enhOnBody = postedBodies.shift();
  if (!enhOnBody.prompt["23:15"] || !(enhOnBody.prompt["23:15"].inputs["sampling_mode.seed"] > 0)) {
    throw new Error("Expected inner TextGenerateV2 23:15 sampling_mode.seed > 0, got " + JSON.stringify(enhOnBody.prompt["23:15"]));
  }
  if (enhOnBody.disable_enhancer) {
    throw new Error("Expected disable_enhancer to be falsy when enhancer is ON");
  }

  // 2. Turn OFF Prompt Enhancer on SubgraphNode 23 and compile!
  await bridge.compileAndSubmit({
    widgetValues: [
      { nodeId: 23, widgetName: "replace", requestedName: "replace", value: "A red sports car" },
      { nodeId: 23, widgetName: "switch", requestedName: "switch", value: false },
    ],
    disableEnhancer: true,
    randomizeSeeds: true,
    seedTargets: [{ nodeId: 23, widgetName: "seed" }],
  });

  if (n23.widgets_values[7] !== origModelSlot) {
    throw new Error("widgets_values model slot corrupted: " + n23.widgets_values[7]);
  }
  const subPrompt = postedBodies[0].prompt;
  if (subPrompt["23:22"].inputs.switch !== false) {
    throw new Error("Inner ComfySwitchNode 23:22 switch was NOT false: " + JSON.stringify(subPrompt["23:22"]));
  }
  if (subPrompt["23:24"].inputs.value !== "A red sports car") {
    throw new Error("Inner user_prompt 23:24 value mismatch: " + JSON.stringify(subPrompt["23:24"]));
  }

  // 3. Load legacy VM's h3-edit.json: verify PrimitiveBoolean slot sanitization & auto-bound restoreValue!
  await bridge.loadWorkflow("h3-edit");
  const live61 = fakeApp.graph.getNodeById(61);
  if (live61.inputs[0].type !== "BOOLEAN") {
    throw new Error("Legacy VM PrimitiveBoolean slot was NOT sanitized to BOOLEAN: " + live61.inputs[0].type);
  }

  await bridge.compileAndSubmit({
    widgetValues: [
      {
        nodeId: 43,
        widgetName: "value",
        requestedName: "value",
        value: "Edit <Picture 1>. 换成浅米色针织开衫",
        restoreValue: "换成浅米色针织开衫",
      },
      { nodeId: 61, widgetName: "value", requestedName: "value", value: false },
    ],
    disableEnhancer: true,
    randomizeSeeds: false,
    seedTargets: [],
  });

  if (postedBodies[1].disable_enhancer !== true) {
    throw new Error("Expected disable_enhancer: true in /prompt body when enhancer OFF");
  }
  const editPrompt = postedBodies[1].prompt;
  if (editPrompt["61"].inputs.value !== false) {
    throw new Error("h3-edit node 61 switch was NOT false: " + JSON.stringify(editPrompt["61"]));
  }
  if (editPrompt["43"].inputs.value !== "Edit <Picture 1>. 换成浅米色针织开衫") {
    throw new Error("h3-edit node 43 compiled prompt mismatch: " + JSON.stringify(editPrompt["43"]));
  }
  const live43 = fakeApp.graph.getNodeById(43);
  const w43 = live43.widgets.find((w) => w.name === "value");
  if (w43.value !== "换成浅米色针织开衫") {
    throw new Error("restoreValue did NOT restore clean user text on live widget: " + w43.value);
  }
  console.log("OVERLAY_BRIDGE_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    script_file = tmp_path / "run_overlay_test.js"
    script_file.write_text(node_script, encoding="utf-8")
    res = subprocess.run(
        ["node", str(script_file), str(overlay_path), str(t2i_path), str(edit_path)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, f"overlay bridge test failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "OVERLAY_BRIDGE_OK" in res.stdout


@pytest.mark.asyncio
async def test_job_manager_records_node_type_and_exception_type_on_execution_error(tmp_path):
    from aiohttp import web
    from gate.config import Settings
    from gate.db import GateDB
    from gate.profiles import load_all
    from gate.proxy import Proxy
    from gate.queue import JobManager
    from gate.session import Session
    from gate.state import State
    from gate.storage import LocalArchiveStore
    from tests.fakes import FakeColab

    async def fake_comfy_prompt(request):
        body = await request.json()
        return web.json_response({"prompt_id": body.get("prompt_id") or "pid-err"})

    async def fake_comfy_history(request):
        pid = request.match_info["pid"]
        return web.json_response({
            pid: {
                "outputs": {},
                "status": {
                    "status_str": "error",
                    "completed": False,
                    "messages": [
                        [
                            "execution_error",
                            {
                                "node_id": "44",
                                "node_type": "JsonExtractString",
                                "exception_type": "JSONDecodeError",
                                "exception_message": "Expecting value: line 1 column 1 (char 0)",
                            },
                        ]
                    ],
                },
            }
        })

    backend_app = web.Application()
    backend_app.router.add_post("/prompt", fake_comfy_prompt)
    backend_app.router.add_get("/history/{pid}", fake_comfy_history)
    runner = web.AppRunner(backend_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        settings = Settings.from_env({
            "AUTH_DISABLED": "true",
            "STATE_DIR": str(tmp_path / "state"),
            "COLAB_TUNNEL_HOST": f"http://127.0.0.1:{port}",
        })
        profs = load_all(settings.profiles, ROOT)
        sess = Session(settings, FakeColab(), profs)
        sess.machine.profile = "minimax-h3-image"
        sess.machine.to(State.ALLOCATING)
        sess.machine.to(State.INSTALLING)
        sess.machine.to(State.READY)

        proxy = Proxy(f"http://127.0.0.1:{port}", "", lambda: None, lambda: None, lambda: None)
        db = GateDB(tmp_path / "state" / "gate.db")
        store = LocalArchiveStore(tmp_path / "archive")
        jm = JobManager(settings, sess, proxy, db, store, thumbs_dir=tmp_path / "thumbs", poll_interval_s=0.05)

        job = await jm.enqueue_prompt(
            {"43": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "Edit <Picture 1>. 换装"}}},
            profile_id="minimax-h3-image",
            workflow_id="h3-edit",
        )
        assert job["prompt_text"] == "Edit <Picture 1>. 换装"
        await jm._execute_job(job)

        failed = db.get_job(job["id"])
        assert failed is not None
        assert failed["status"] == "failed"
        assert failed["error_node"] == "44 (JsonExtractString)"
        assert failed["error_message"] == "JSONDecodeError: Expecting value: line 1 column 1 (char 0)"

        # Now test retry_job(..., disable_enhancer=True) on an h3-edit-shaped graph with an unrelated custom_size switch!
        edit_job = await jm.enqueue_prompt(
            {
                "45": {"class_type": "LoadImage", "inputs": {"image": "portrait.png"}},
                "43": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "换成深色西装"}},
                "61": {"class_type": "PrimitiveBoolean", "inputs": {"value": True}},
                "34": {"class_type": "TextGenerateV2", "inputs": {"prompt": ["43", 0]}},
                "44": {"class_type": "JsonExtractString", "inputs": {"json_string": ["34", 0]}},
                "41": {"class_type": "ComfySwitchNode", "inputs": {"on_false": ["43", 0], "on_true": ["44", 0], "switch": ["61", 0]}},
                "99": {"class_type": "ComfySwitchNode", "inputs": {"on_false": 1024, "on_true": 2048, "switch": True}},
            },
            profile_id="minimax-h3-image",
            workflow_id="h3-edit",
        )
        db.update_job_status(edit_job["id"], "failed", error_node="44 (JsonExtractString)", error_message="JSONDecodeError")
        retried, code = await jm.retry_job(edit_job["id"], disable_enhancer=True)
        assert code == "" and retried is not None and retried["status"] == "queued"
        rp = db.get_job(edit_job["id"], include_prompt=True)["prompt"]
        assert rp["61"]["inputs"]["value"] is False
        # MiniMax-H3-Image prompt must remain clean without bogus 4B 'Edit <Picture 1>. ' prefix!
        assert rp["43"]["inputs"]["value"] == "换成深色西装"
        # Unrelated non-enhancer switch 99 must stay untouched!
        assert rp["99"]["inputs"]["switch"] is True

        # Qwen-Image disable_enhancer DOES auto-bind <image1> when missing
        qwen_job = await jm.enqueue_prompt(
            {
                "45": {"class_type": "LoadImage", "inputs": {"image": "portrait.png"}},
                "43": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "换成深色西装"}},
                "34": {"class_type": "TextGenerateV2", "inputs": {"prompt": ["43", 0], "sampling_mode.seed": 0}},
                "41": {"class_type": "ComfySwitchNode", "inputs": {"on_false": ["43", 0], "on_true": ["34", 0], "switch": True}},
            },
            profile_id="qwen-image",
            workflow_id="qwen-edit",
        )
        db.update_job_status(qwen_job["id"], "failed", error_message="err")
        await jm.retry_job(qwen_job["id"], disable_enhancer=True)
        qp = db.get_job(qwen_job["id"], include_prompt=True)["prompt"]
        assert qp["41"]["inputs"]["switch"] is False
        assert qp["43"]["inputs"]["value"] == "<image1> 换成深色西装"

        # Retrying with disable_enhancer=False randomizes TextGenerateV2 sampling_mode.seed away from 0!
        db.update_job_status(qwen_job["id"], "failed", error_message="err")
        await jm.retry_job(qwen_job["id"], disable_enhancer=False)
        qp2 = db.get_job(qwen_job["id"], include_prompt=True)["prompt"]
        assert qp2["34"]["inputs"]["sampling_mode.seed"] > 0
        await proxy.close()
    finally:
        await runner.cleanup()


def test_verify_downloaded_models_rejects_missing_and_empty_files(tmp_path, monkeypatch):
    comfy_dir = tmp_path / "ComfyUI"
    ok_file = comfy_dir / "models" / "vae" / "ok.safetensors"
    ok_file.parent.mkdir(parents=True, exist_ok=True)
    ok_file.write_bytes(b"weights")
    empty_file = comfy_dir / "models" / "vae" / "empty.safetensors"
    empty_file.write_bytes(b"")

    monkeypatch.setattr(setup, "COMFY", str(comfy_dir))
    setup._verify_downloaded_models([{"id": "ok", "dest": "vae/ok.safetensors"}])

    with pytest.raises(RuntimeError, match="vae/empty.safetensors"):
        setup._verify_downloaded_models([{"id": "empty", "dest": "vae/empty.safetensors"}])

    with pytest.raises(RuntimeError, match="diffusion_models/missing.safetensors"):
        setup._verify_downloaded_models([{"id": "miss", "dest": "diffusion_models/missing.safetensors"}])


def test_default_model_store_is_disk_across_configs():
    import yaml
    from gate.config import Settings

    assert Settings().model_store == "disk"
    assert Settings.from_env({}).model_store == "disk"

    nas_cfg = yaml.safe_load((ROOT / "deploy/docker-compose.nas.yml").read_text(encoding="utf-8"))
    assert nas_cfg["services"]["comfy-gate"]["environment"]["MODEL_STORE"] == "disk"

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nMODEL_STORE=disk\n" in env_example
    assert "MODEL_STORE=ram" not in env_example


def test_setup_model_store_ram_headroom_and_evacuation_rollback(tmp_path, monkeypatch):
    import os
    import shutil
    from collections import namedtuple
    from gate.config import Settings
    from gate.plan import build_plan
    from gate.profiles import load_all

    ram_dir = tmp_path / "mnt_ram"
    comfy_dir = tmp_path / "ComfyUI"
    disk_hf = tmp_path / "disk_hf"
    (comfy_dir / "models" / "vae").mkdir(parents=True)

    monkeypatch.delenv("KIT_MODEL_STORE", raising=False)
    monkeypatch.setattr(setup, "RAM_STORE_DIR", str(ram_dir))
    monkeypatch.setattr(setup, "COMFY", str(comfy_dir))
    monkeypatch.setattr(setup, "DISK_HF_TMP", str(disk_hf))
    monkeypatch.setattr(setup, "HF_TMP", str(disk_hf))
    monkeypatch.setattr(setup, "STORE_ROOT", None)

    profs, errs = load_all(["profiles/examples/minimax-h3-video", "profiles/examples/flux-klein"], ROOT)
    assert not errs

    # 1. On an 83.5 GB RAM Colab A100 (~80 GB MemAvailable), even if model_store="ram" is manually requested,
    #    40-50 GB video profiles (and 29.5 GB w4a8 video variant) MUST fall back to disk.
    monkeypatch.setattr(setup, "mem_available", lambda: 80 * 1000 ** 3)
    s_ram = Settings.from_env({"AUTH_DISABLED": "true", "MODEL_STORE": "ram"})
    for vid in ("minimax-h3-video", "minimax-h3-video-w4a8", "minimax-h3-video-heretic"):
        vplan = build_plan(profs[vid], s_ram, actual_accelerator="A100")
        assert setup.setup_model_store(vplan) is None
        assert setup.STORE_ROOT is None

    # 2. A small ~12 GB profile IS admitted when 80 GB MemAvailable leaves >32 GB runtime reserve.
    Usage = namedtuple("Usage", ["total", "used", "free"])
    monkeypatch.setattr(setup, "sh", lambda cmd, check=True, quiet=False, env=None: 0)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(80 * 1000 ** 3, 0, 80 * 1000 ** 3))
    small_plan = {"model_store": "ram", "models": [{"id": "m1", "dest": "vae/small.safetensors", "size_gb": 12.0}]}
    chosen = setup.setup_model_store(small_plan)
    assert chosen == str(ram_dir)
    setup.point_models_to(chosen)
    assert setup.STORE_ROOT == str(ram_dir)

    # 3. Simulate a shared model left in /mnt/ram/models symlinked from COMFY/models;
    #    when a subsequent hot-switch falls back to disk, evacuate_ram_models_to_disk reclaims tmpfs RAM,
    #    and on mid-copy OSError it cleans up .evac and preserves the original symlink + RAM file intact.
    ram_file = ram_dir / "models" / "vae" / "shared.safetensors"
    ram_file.parent.mkdir(parents=True, exist_ok=True)
    payload = b"shared-vae-weights-payload"
    ram_file.write_bytes(payload)
    comfy_link = comfy_dir / "models" / "vae" / "shared.safetensors"
    try:
        os.symlink(str(ram_file), str(comfy_link))
        has_symlink = True
    except OSError:
        # Windows without Developer Mode symlink privilege: write a regular file mismatch to test evacuation
        has_symlink = False

    orig_copyfile = shutil.copyfile

    def _boom_copy(src, dst, *a, **kw):
        Path(dst).write_bytes(b"partial")
        raise OSError("simulated disk write error")

    monkeypatch.setattr(shutil, "copyfile", _boom_copy)
    assert setup.evacuate_ram_models_to_disk(str(ram_dir)) == 0
    assert not Path(str(comfy_link) + ".evac").exists()
    assert ram_file.exists() and ram_file.read_bytes() == payload
    if has_symlink:
        assert comfy_link.is_symlink() and comfy_link.read_bytes() == payload

    # During live fetch_only=True, disk fallback MUST NOT evacuate live /mnt/ram/models while ComfyUI is running
    monkeypatch.setattr(shutil, "copyfile", orig_copyfile)
    monkeypatch.setattr(setup, "mem_available", lambda: 10 * 1000 ** 3)
    fetch_plan = {"model_store": "ram", "fetch_only": True, "models": [{"id": "m2", "dest": "vae/extra.safetensors", "size_gb": 5.0}]}
    assert setup.setup_model_store(fetch_plan) is None
    assert ram_file.exists()

    # On non-fetch switch / disk mode, evacuation moves the file to COMFY/models on disk, purges /mnt/ram/hf shards, and removes the RAM copy
    stranded_shard = ram_dir / "hf" / "partial_model" / "chunk.part"
    stranded_shard.parent.mkdir(parents=True, exist_ok=True)
    stranded_shard.write_bytes(b"stranded")
    node_cache = ram_dir / "hf" / "node_keep" / "marker"
    node_cache.parent.mkdir(parents=True, exist_ok=True)
    node_cache.write_bytes(b"keep")

    switch_plan = {"model_store": "disk", "in_place_switch": True, "models": []}
    assert setup.setup_model_store(switch_plan) is None
    assert setup.STORE_ROOT is None and setup.HF_TMP == str(disk_hf)
    assert not ram_file.exists()
    assert not stranded_shard.parent.exists()
    assert node_cache.exists()
    assert comfy_link.is_file() and not comfy_link.is_symlink()
    assert comfy_link.read_bytes() == payload


def test_downloads_ram_target_falls_back_to_disk_tmp_when_runtime_ram_tight(tmp_path, monkeypatch):
    import shutil
    from collections import namedtuple

    ram_dir = tmp_path / "mnt_ram"
    comfy_dir = tmp_path / "ComfyUI"
    disk_hf = tmp_path / "disk_hf"
    (ram_dir / "models").mkdir(parents=True)
    (ram_dir / "hf").mkdir(parents=True)

    script = r"""
import os, sys
d = sys.argv[4]; os.makedirs(d, exist_ok=True)
open(d + ".where", "w").write(d)
p = os.path.join(d, "extra.bin"); open(p, "wb").write(b"ok" * 64); print(p)
"""
    monkeypatch.setattr(setup, "COMFY", str(comfy_dir))
    monkeypatch.setattr(setup, "STORE_ROOT", str(ram_dir))
    monkeypatch.setattr(setup, "DISK_HF_TMP", str(disk_hf))
    monkeypatch.setattr(setup, "HF_TMP", str(ram_dir / "hf"))
    monkeypatch.setattr(setup, "HF_DL_SCRIPT", script)

    Usage = namedtuple("Usage", ["total", "used", "free"])
    # tmpfs itself claims 20 GB free, yet physical MemAvailable dropped to 15 GB (< 32 GB runtime reserve)!
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(40 * 1000 ** 3, 20 * 1000 ** 3, 20 * 1000 ** 3))
    monkeypatch.setattr(setup, "mem_available", lambda: 15 * 1000 ** 3)

    models = [{"id": "extra", "dest": "vae/extra.bin", "url": "https://huggingface.co/o/r/resolve/main/extra.bin",
               "size_gb": 1.0, "core": True}]
    dl = setup.Downloads(models, 1, busy=lambda: False)
    try:
        # If a model ALREADY sits in /mnt/ram/models, _ram_target reuses it instead of re-downloading onto disk
        pre_cached = ram_dir / "models" / "vae" / "cached.bin"
        pre_cached.parent.mkdir(parents=True, exist_ok=True)
        pre_cached.write_bytes(b"cached")
        assert dl._ram_target({"id": "c", "dest": "vae/cached.bin", "size_gb": 10.0}) == f"{ram_dir}/models/vae/cached.bin"

        assert dl._ram_target(models[0]) is None
        dl.start()
        dl.wait(["extra"])
        # Must land directly on disk (not symlinked to ram_dir) AND stage via disk_hf (never ram_dir/hf)!
        landed = comfy_dir / "models" / "vae" / "extra.bin"
        assert landed.is_file() and not landed.is_symlink()
        assert not (ram_dir / "models" / "vae" / "extra.bin").exists()
        assert Path((disk_hf / "extra.where").read_text()) == disk_hf / "extra"
        assert not (ram_dir / "hf" / "extra.where").exists()
    finally:
        dl.stop()


def test_minimax_h3_video_dual_vae_prepare_across_top_and_subgraph_workflows(monkeypatch):
    from gate.config import Settings
    from gate.plan import build_plan
    from gate.profiles import load_profile

    profile = load_profile(ROOT / "profiles/examples/minimax-h3-video")
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    all_wids = list(profile.workflows.keys())

    for accel, expected_sol in (
        ("A100", "minimax_h3_sol_vae_fp16.safetensors"),
        ("L4", "minimax_h3_sol_vae_int8_convrot.safetensors"),
    ):
        plan = build_plan(profile, s, all_wids, actual_accelerator=accel)
        monkeypatch.setattr(setup, "PLAN", plan)
        for wf in plan["workflows"]:
            g = setup.prepare_workflow(wf, wf["inline"].encode(), "app")
            by_id = {n["id"]: n for n in g["nodes"]}
            linear_inputs = g["extra"]["linearData"]["inputs"]
            wid = wf["id"]
            if wid in ("h3-r2v", "h3-controlnet", "h3-extender-latent", "h3-continue", "h3-character-swap"):
                vae_nid = 5 if wid in ("h3-extender-latent", "h3-continue") else 119
                vnode = by_id[vae_nid]
                assert vnode["widgets_values"][0] == expected_sol, (wid, accel)
                assert vnode["title"] == "画面解码方式", (wid, accel)
                assert [vae_nid, "vae_name"] in linear_inputs, (wid, accel)
                assert any(
                    sl.get("widget", {}).get("name") == "vae_name"
                    and sl.get("label") == "画面解码方式"
                    and sl.get("type") == "COMBO"
                    for sl in vnode.get("inputs", [])
                ), (wid, accel)
            else:
                sg_nid = 140 if wid == "h3-t2v" else 105
                snode = by_id[sg_nid]
                assert snode["widgets_values"][7] == expected_sol, (wid, accel)
                assert [sg_nid, "vae_name"] in linear_inputs, (wid, accel)
                sg = g["definitions"]["subgraphs"][0]
                vae_inp = next(inp for inp in sg["inputs"] if inp.get("name") == "vae_name")
                assert vae_inp["label"] == "画面解码方式", (wid, accel)
                inner_id = 119 if wid == "h3-t2v" else 11
                inner_vae = next(sn for sn in sg["nodes"] if sn["id"] == inner_id)
                assert inner_vae["widgets_values"][0] == expected_sol, (wid, accel)
            # Audio VAE node must remain untouched
            if wid in ("h3-r2v", "h3-controlnet", "h3-character-swap"):
                assert by_id[120]["widgets_values"][0] == "minimax_h3_audio_vae_fp32.safetensors"
            elif wid in ("h3-extender-latent", "h3-continue"):
                assert by_id[6]["widgets_values"][0] == "minimax_h3_audio_vae_fp32.safetensors"
            else:
                sg_nid = 140 if wid == "h3-t2v" else 105
                assert by_id[sg_nid]["widgets_values"][8] == "minimax_h3_audio_vae_fp32.safetensors"


def test_studio_js_video_decoder_filtering_and_precision_snapping():
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    # Extract the helper block between isVideoDecoderWidget and renderWorkflowTabs
    start = studio_src.index("function isVideoDecoderWidget(w)")
    end = studio_src.index("function renderWorkflowTabs()")
    helpers_js = studio_src[start:end]

    harness = f"""
    const isZh = () => true;
    const st = {{ enhancerPref: null }};
    let mockProf = {{ id: "minimax-h3-video-w4a8", family: "MiniMax-H3-Video", quant: "W4A8", accelerator: "L4" }};
    let mockGpu = "A100";
    const activeProfileObj = () => mockProf;
    const currentStatus = () => ({{ accelerator: mockGpu }});
    {helpers_js}
    // 1. Standard A100 directory containing audio_vae + relayvsr_vae + both FP16 video decoders
    const rawA100 = [
      "minimax_h3_audio_vae_fp32.safetensors",
      "relayvsr_flash_vae_x2_fp32.safetensors",
      "minimax_h3_video_vae_fp16.safetensors",
      "minimax_h3_sol_vae_fp16.safetensors"
    ];
    const itemsA100 = buildVideoDecoderOptionItems(rawA100, "minimax_h3_sol_vae_fp16.safetensors");
    if (itemsA100.length !== 2) throw new Error("Expected 2 video decoders, got " + itemsA100.length);
    if (itemsA100[0].value !== "minimax_h3_sol_vae_fp16.safetensors") throw new Error("Sol-VAE must sort first");
    if (itemsA100[0].shortLabel !== "高速解码 (Sol-VAE)" || itemsA100[0].badge !== "Sol-VAE · FP16") {{
      throw new Error("Unexpected Sol label/badge: " + JSON.stringify(itemsA100[0]));
    }}
    if (itemsA100[1].shortLabel !== "原版精细解码" || itemsA100[1].badge !== "标准 VAE · FP16") {{
      throw new Error("Unexpected Stock label/badge: " + JSON.stringify(itemsA100[1]));
    }}

    // 1b. Uninstalled external filename must NOT be injected into disk-backed rawValues
    const itemsDropped = buildVideoDecoderOptionItems(rawA100, "minimax_h3_video_vae_int8_convrot.safetensors");
    if (itemsDropped.some(x => x.value === "minimax_h3_video_vae_int8_convrot.safetensors")) {{
      throw new Error("Uninstalled VAE filename leaked into options!");
    }}
    if (matchInstalledVideoDecoderValue("minimax_h3_video_vae_int8_convrot.safetensors", itemsDropped.map(x => x.value)) !== "minimax_h3_video_vae_fp16.safetensors") {{
      throw new Error("Uninstalled stock INT8 did not snap to installed stock FP16");
    }}

    // 2. Post-hot-switch VM containing BOTH FP16 and INT8 decoders + custom user VAE
    const rawMulti = [
      ...rawA100,
      "minimax_h3_sol_vae_int8_convrot.safetensors",
      "minimax_h3_video_vae_int8_convrot.safetensors",
      "custom_cinema_hdr_bf16.safetensors"
    ];
    const itemsMulti = buildVideoDecoderOptionItems(rawMulti, "minimax_h3_sol_vae_fp16.safetensors");
    if (itemsMulti.length !== 5) throw new Error("Expected 5 items, got " + itemsMulti.length);
    const shortSet = new Set(itemsMulti.map(x => x.shortLabel));
    if (shortSet.size !== 5) throw new Error("Multi-precision shortLabels must be unique: " + JSON.stringify(itemsMulti));

    // 3. Pre-bridge fallback precision respects W4A8 on A100 fallback AND BF16 on L4
    const fbW4OnA100 = fallbackInputsFromProfile({{ app_inputs: [[119, "vae_name", "视频解码器 (Video Decoder)"]] }});
    if (fbW4OnA100[0].value !== "minimax_h3_sol_vae_int8_convrot.safetensors") {{
      throw new Error("W4A8 fallback on A100 must default to INT8 decoder, got " + fbW4OnA100[0].value);
    }}
    mockProf = {{ id: "minimax-h3-video-heretic-bf16", family: "MiniMax-H3-Video", quant: "BF16", accelerator: "G4" }};
    mockGpu = "L4";
    const fbBf16OnL4 = fallbackInputsFromProfile({{ app_inputs: [[119, "vae_name", "视频解码器 (Video Decoder)"]] }});
    if (fbBf16OnL4[0].value !== "minimax_h3_sol_vae_fp16.safetensors") {{
      throw new Error("BF16 variant must default to FP16 decoder, got " + fbBf16OnL4[0].value);
    }}
    mockProf = {{ id: "minimax-h3-video", family: "MiniMax-H3-Video", quant: "INT8", accelerator: "A100" }};
    mockGpu = "L4";
    const fbBaseOnL4 = fallbackInputsFromProfile({{ app_inputs: [[119, "vae_name", "视频解码器 (Video Decoder)"]] }});
    if (fbBaseOnL4[0].value !== "minimax_h3_sol_vae_int8_convrot.safetensors") {{
      throw new Error("Base profile fallen back to L4 (status.accelerator='L4') must default to INT8 decoder, got " + fbBaseOnL4[0].value);
    }}

    // 4. Audio VAE widget itself is never treated as video decoder widget
    if (isVideoDecoderWidget({{ requestedName: "vae_name", label: "音频解码器 (Audio VAE)" }})) {{
      throw new Error("Audio VAE widget misclassified");
    }}
    if (!isVideoDecoderWidget({{ requestedName: "vae_name", label: "视频解码器 (Video Decoder)" }})) {{
      throw new Error("Video Decoder widget not recognized");
    }}
    console.log("JS_HARNESS_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "JS_HARNESS_OK" in res.stdout


def test_heartbeat_node_incremental_log_reader_and_watchdog_auto_revive(tmp_path, monkeypatch):
    import json
    import time

    # 1. Extract _read_incremental_lines directly from HEARTBEAT_NODE
    hb_src = setup.HEARTBEAT_NODE
    fn_start = hb_src.index("def _read_incremental_lines")
    fn_end = hb_src.index("@PromptServer.instance.routes.post")
    ns = {"os": __import__("os"), "json": json, "time": time}
    exec(compile(hb_src[fn_start:fn_end], "HEARTBEAT_NODE_HELPERS", "exec"), ns)
    read_inc = ns["_read_incremental_lines"]

    log_file = tmp_path / "comfyui.log"
    log_file.write_bytes(b"Starting server\nSampling 1/8\rSampling 8/8\nPartial without newline")
    lines1, off1 = read_inc(str(log_file), 0)
    assert lines1 == ["Starting server", "Sampling 8/8"]
    # Partial trailing line without \n must wait until newline lands
    log_file.write_bytes(log_file.read_bytes() + b" finished\nVAE Decode done\n")
    lines2, off2 = read_inc(str(log_file), off1)
    assert lines2 == ["Partial without newline finished", "VAE Decode done"]
    assert off2 == log_file.stat().st_size

    # File truncation/rotation recovery when off > current file size
    log_file.write_bytes(b"Fresh boot line\n")
    lines3, off3 = read_inc(str(log_file), off2)
    assert lines3 == ["Fresh boot line"] and off3 == log_file.stat().st_size

    # 2. Test watchdog check_and_revive_comfyui: switch mutex, OOM diagnosis, append-preserve, and 3-in-5m rate limit
    switch_lock = tmp_path / ".kit_switching"
    crash_file = tmp_path / ".kit_last_crash.json"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    comfy_log = log_dir / "comfyui.log"
    comfy_log.write_text(
        "Traceback (most recent call last):\nRuntimeError: DefaultCPUAllocator: can't allocate memory: 11612585984 bytes\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(setup, "SWITCH_LOCK_FILE", str(switch_lock))
    monkeypatch.setattr(setup, "LAST_CRASH_FILE", str(crash_file))
    monkeypatch.setattr(setup, "LOG", str(log_dir))
    monkeypatch.setattr(setup, "mem_available", lambda: 1 * 1024 ** 3)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    revives: list[float] = []
    # 2a. Switch lock active -> never interferes
    switch_lock.write_text("1")
    assert setup.check_and_revive_comfyui(revives) == "switching"
    switch_lock.unlink()

    # 2b. Process alive -> no-op
    monkeypatch.setattr(setup, "_comfy_proc_alive", lambda: True)
    assert setup.check_and_revive_comfyui(revives) == "alive"

    # 2c. Process died with OOM -> diagnoses OOM, preserves pre-crash traceback, revives ComfyUI
    spawned = []
    up_state = {"ok": False}
    monkeypatch.setattr(setup, "_comfy_proc_alive", lambda: False)
    monkeypatch.setattr(setup, "up", lambda: up_state["ok"])

    def _fake_launch(append_log=False):
        spawned.append(append_log)
        if append_log:
            with open(comfy_log, "a", encoding="utf-8") as fh:
                fh.write("--- restarted ---\n")
        up_state["ok"] = True

    monkeypatch.setattr(setup, "_launch_comfy_background", _fake_launch)
    fake_now = [1000.0]
    assert setup.check_and_revive_comfyui(revives, now_fn=lambda: fake_now[0]) == "revived"
    assert spawned == [True]
    assert "DefaultCPUAllocator" in comfy_log.read_text(encoding="utf-8")
    crash_meta = json.loads(crash_file.read_text(encoding="utf-8"))
    assert "系统内存耗尽" in crash_meta["reason"] and crash_meta["revive_attempt"] == 1

    # 2d. 2nd & 3rd crashes within 300s revive, 4th crash within 300s hits rate_limited (prevents infinite spin)
    for t_val in (1050.0, 1100.0):
        up_state["ok"] = False
        fake_now[0] = t_val
        assert setup.check_and_revive_comfyui(revives, now_fn=lambda: fake_now[0]) == "revived"
    up_state["ok"] = False
    fake_now[0] = 1150.0
    assert setup.check_and_revive_comfyui(revives, now_fn=lambda: fake_now[0]) == "rate_limited"
    assert len(spawned) == 3


def test_studio_js_runtime_log_parser_and_filters():
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    p_start = studio_src.index("function parseRuntimeLogEntry(")
    p_end = studio_src.index("function appendRuntimeLogLine(")
    f_start = studio_src.index("function filterRuntimeLogs(")
    f_end = studio_src.index("function renderSessionLogSectionInPlace(")

    harness = f"""
    const isZh = () => true;
    const st = {{ _logSeq: 0, sessLogFilter: "all", sessLogQuery: "" }};
    {studio_src[p_start:p_end]}
    {studio_src[f_start:f_end]}

    const e1 = parseRuntimeLogEntry("[21:49:10] [comfyui] Sampling 8/8 [100%]", true);
    const e2 = parseRuntimeLogEntry("[21:49:45] [watchdog] ERROR ComfyUI 进程异常退出 (SIGKILL)", true);
    const e3 = parseRuntimeLogEntry("[21:49:46] [comfyui] RuntimeError: DefaultCPUAllocator: can't allocate memory", true);
    const e4 = parseRuntimeLogEntry("KIT_STAGE bootstrap done 1.2", false);
    if (e1.src !== "comfyui" || e1.lvl !== "INFO" || e1.ts !== "21:49:10") throw new Error("Bad e1: " + JSON.stringify(e1));
    if (e2.src !== "watchdog" || e2.lvl !== "ERROR") throw new Error("Bad e2: " + JSON.stringify(e2));
    if (e3.src !== "comfyui" || e3.lvl !== "ERROR") throw new Error("Bad e3: " + JSON.stringify(e3));
    if (e4.src !== "system" || e4.ts !== "启动") throw new Error("Bad e4: " + JSON.stringify(e4));

    const all = [e1, e2, e3, e4];
    st.sessLogFilter = "err";
    if (filterRuntimeLogs(all).length !== 2) throw new Error("Expected 2 error entries");
    st.sessLogFilter = "comfyui";
    if (filterRuntimeLogs(all).length !== 2) throw new Error("Expected 2 comfyui entries");
    st.sessLogFilter = "all";
    st.sessLogQuery = "allocator";
    if (filterRuntimeLogs(all).length !== 1) throw new Error("Expected 1 search match");
    console.log("LOG_PARSER_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "LOG_PARSER_OK" in res.stdout


def test_studio_pipeline_stages_monotonic_progress_and_video_mp():
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")

    cp_start = studio_src.index("function currentProfiles(")
    cp_end = studio_src.index("function currentSelectedProfileId(")
    v_start = studio_src.index("function isVideoWorkflowContext(")
    v_end = studio_src.index("function renderWorkflowTabs(")
    p_start = studio_src.index("function resolvePromptBool(")
    p_end = studio_src.index("function isEnhancerRelatedFailure(")

    harness = f"""
    const isZh = () => true;
    const esc = (s) => String(s ?? "");
    const _serverClockOffset = 0;
    let activeProf = {{ id: "minimax-h3-video", family: "MiniMax-H3-Video", accelerator: "A100", workflows: [] }};
    let curStatus = {{ state: "ready", accelerator: "A100" }};
    let projectsList = [
      {{ id: "default", mode: "open" }},
      {{ id: "vault-1", mode: "vault" }},
    ];
    // Real SSR shape of window.__INIT__.profiles (object wrapping `profiles` array + `default`)
    global.window = {{
      __INIT__: {{
        profiles: {{
          profiles: [
            {{ id: "minimax-h3-video", family: "MiniMax-H3-Video", accelerator: "A100", workflows: [{{ id: "h3-i2v", title: "首帧有声视频", app_inputs: [[114, "image", "首帧"]] }}] }},
            {{ id: "qwen-image", family: "Qwen-Image", accelerator: "L4", workflows: [{{ id: "qwen21-t2i", title: "文生图", app_inputs: [] }}] }},
          ],
          default: "minimax-h3-video",
        }},
      }},
      kitProjects: {{
        getProjects: () => projectsList,
        getActiveProjectId: () => "default",
      }},
    }};
    {studio_src[cp_start:cp_end]}
    const activeProfileObj = () => activeProf;
    const currentStatus = () => curStatus;
    const currentActiveProjectId = () => "default";
    const isVideoDecoderWidget = (w) => w && w.widgetName === "vae_name";
    const isEnhancerWidget = (w) => w && w.widgetName === "switch";
    const scheduleProgressRender = () => {{}};
    let fetchCalls = 0;
    const gateApi = async () => {{ fetchCalls += 1; return {{}}; }};

    const st = {{
      activeWorkflowId: "h3-i2v",
      widgets: [],
      enhancerPref: null,
      jobs: [],
      liveProgress: null,
      liveStage: null,
      livePreviewUrl: "",
      livePreviewPid: "",
      jobPipelines: {{}},
      liveExecByPid: {{}},
      latestExecPid: "",
      _fetchingJobPipelines: new Set(),
    }};

    {studio_src[v_start:v_end]}
    {studio_src[p_start:p_end]}

    // 0. Fallback plan with real SSR object window.__INIT__.profiles (page refresh / CLI submit)
    const coldJob = {{ id: "cold-1", client_prompt_id: "cpid-1", profile_id: "minimax-h3-video", workflow_id: "h3-i2v", status: "running" }};
    const coldFb = fallbackPipelinePlanForJob(coldJob);
    if (!coldFb || coldFb.stages.length !== 4 || coldFb.stages[0].labelZh !== "提示词与参考素材编码") {{
      throw new Error("Cold fallback failed on SSR profiles object: " + JSON.stringify(coldFb));
    }}

    // 1. Video vs Image fallback megapixel defaults
    const vidFb = fallbackInputsFromProfile({{
      id: "h3-r2v",
      title: "主体参考有声视频",
      app_inputs: [[115, "megapixels", "分辨率百万像素 (Megapixels)"], [132, "value", "视频时长秒数 (Duration Seconds)"]],
    }});
    if (vidFb[0].value !== 0.8 || vidFb[0].options.min !== 0.2 || vidFb[0].options.step !== 0.05) {{
      throw new Error("Bad A100 video MP fallback: " + JSON.stringify(vidFb[0]));
    }}
    if (vidFb[1].kind !== "number" || vidFb[1].value !== 5) {{
      throw new Error("Duration should be number=5, got: " + JSON.stringify(vidFb[1]));
    }}
    curStatus = {{ state: "ready", accelerator: "L4" }};
    const l4VidFb = fallbackInputsFromProfile({{
      id: "h3-r2v",
      title: "主体参考有声视频",
      app_inputs: [[115, "megapixels", "分辨率百万像素 (Megapixels)"]],
    }});
    if (l4VidFb[0].value !== 0.4) throw new Error("Expected 0.4 MP on L4, got " + l4VidFb[0].value);

    activeProf = {{ id: "qwen-image", family: "Qwen-Image", accelerator: "L4", workflows: [] }};
    const imgFb = fallbackInputsFromProfile({{
      id: "qwen21-t2i",
      title: "文生图",
      app_inputs: [[13, "megapixels", "画面清晰度 (百万像素 MP)"]],
    }});
    if (isVideoWorkflowContext(activeProf, {{ id: "qwen21-t2i", title: "文生图", app_inputs: [[13, "megapixels", "MP"]] }}, null)) {{
      throw new Error("Image workflow misclassified as video");
    }}
    if (imgFb[0].value !== 4) throw new Error("Expected image fallback MP=4, got " + imgFb[0].value);

    // 2. Simple T2I with disabled enhancer switch omits prompt_llm stage
    const t2iPrompt = {{
      "1": {{ class_type: "TextGenerate", inputs: {{ prompt: "cat" }} }},
      "2": {{ class_type: "PrimitiveStringMultiline", inputs: {{ value: "cat" }} }},
      "3": {{ class_type: "PrimitiveBoolean", inputs: {{ value: false }} }},
      "4": {{ class_type: "ComfySwitchNode", inputs: {{ switch: ["3", 0], on_true: ["1", 0], on_false: ["2", 0] }} }},
      "5": {{ class_type: "CLIPTextEncode", inputs: {{ text: ["4", 0] }} }},
      "6": {{ class_type: "KSampler", inputs: {{ positive: ["5", 0], steps: 20, latent_image: ["7", 0] }} }},
      "7": {{ class_type: "EmptyLatentImage", inputs: {{ width: 1024, height: 1024 }} }},
      "8": {{ class_type: "VAEDecode", inputs: {{ samples: ["6", 0] }} }},
      "9": {{ class_type: "SaveImage", inputs: {{ images: ["8", 0] }} }},
    }};
    const t2iPlan = buildPipelinePlanFromPrompt(t2iPrompt, {{ profileId: "qwen-image" }});
    const t2iKeys = t2iPlan.stages.map((s) => s.key);
    if (JSON.stringify(t2iKeys) !== JSON.stringify(["encode", "sampler", "decode", "archive"])) {{
      throw new Error("Unexpected T2I stages: " + JSON.stringify(t2iKeys));
    }}
    if (t2iPlan.stages[1].expectedSteps !== 20) {{
      throw new Error("Expected 20 steps, got " + t2iPlan.stages[1].expectedSteps);
    }}

    // 3. Audio-Video Subgraph workflow (MiniMax-H3 I2V): 0/1 pre-step, monotonic %, no backward jumps, no cross-node 8/8 leak
    const h3Prompt = {{
      "114": {{ class_type: "LoadImage", inputs: {{ image: "ref.png" }} }},
      "105:126": {{ class_type: "PrimitiveBoolean", inputs: {{ value: true }} }},
      "105:124": {{ class_type: "PrimitiveInt", inputs: {{ value: 20 }} }},
      "105:125": {{ class_type: "PrimitiveInt", inputs: {{ value: 8 }} }},
      "105:123": {{ class_type: "ComfySwitchNode", inputs: {{ switch: ["105:126", 0], on_false: ["105:124", 0], on_true: ["105:125", 0] }} }},
      "105:9": {{ class_type: "BasicScheduler", inputs: {{ steps: ["105:123", 0] }} }},
      "105:17": {{ class_type: "KSamplerSelect", inputs: {{ sampler_name: "res_multistep" }} }},
      "105:104": {{ class_type: "MiniMaxH3ImageToVideo", inputs: {{ first_frame: ["114", 0], prompt: "ocean" }} }},
      "105:16": {{ class_type: "BasicGuider", inputs: {{ conditioning: ["105:104", 0] }} }},
      "105:14": {{ class_type: "SamplerCustomAdvanced", inputs: {{ guider: ["105:16", 0], sampler: ["105:17", 0], sigmas: ["105:9", 0], latent_image: ["105:104", 1] }} }},
      "105:10": {{ class_type: "VAEDecode", inputs: {{ samples: ["105:14", 0] }} }},
      "105:23": {{ class_type: "VAEDecodeAudio", inputs: {{ samples: ["105:14", 0] }} }},
      "105:91": {{ class_type: "CreateVideo", inputs: {{ images: ["105:10", 0], audio: ["105:23", 0] }} }},
      "92": {{ class_type: "SaveVideo", inputs: {{ video: ["105:91", 0] }} }},
    }};
    const h3Plan = buildPipelinePlanFromPrompt(h3Prompt, {{ profileId: "minimax-h3-video", workflowId: "h3-i2v", retries: 0 }});
    cacheJobPipelinePlan(["job-1", "pid-1"], h3Plan);
    if (h3Plan.stages.find((s) => s.key === "sampler").expectedSteps !== 8) {{
      throw new Error("Failed to resolve 8 turbo steps via ComfySwitchNode");
    }}

    const job1 = {{ id: "job-1", client_prompt_id: "pid-1", comfy_prompt_id: "pid-1", status: "running", retries: 0, project_id: "default", accelerator: "A100", started_at: 1000 }};
    const job2 = {{ id: "job-2", client_prompt_id: "pid-2", comfy_prompt_id: "", status: "queued", retries: 0, project_id: "vault-1", created_at: 1005 }};
    cacheJobPipelinePlan(["job-2", "pid-2"], h3Plan);
    st.jobs = [job1, job2];

    const exec = ensureLiveExecBucket("pid-1");
    exec.finishedNodes.add("114");
    exec.finishedNodes.add("105:104");
    // Mid-workflow PreviewAny / PreviewImage must NOT jump active stage to decode!
    exec.runningNodeId = "105:999";
    exec.stageInfo = {{ nodeId: "105:999", stageKind: "preview" }};
    const vMidPreview = evaluateJobStagePipeline(job1);
    if (vMidPreview.rows[1].state === "done" || vMidPreview.rows[2].state === "active") {{
      throw new Error("Mid-workflow preview prematurely jumped to decode: " + JSON.stringify(vMidPreview.rows));
    }}

    exec.runningNodeId = "105:14";
    exec.stageInfo = {{ nodeId: "105:14", stageKind: "sampler" }};
    exec.liveStep = null;

    const vPreStep = evaluateJobStagePipeline(job1);
    if (vPreStep.rows[0].state !== "done" || vPreStep.rows[0].rightText !== "100%") {{
      throw new Error("Encode stage should be 100% done: " + JSON.stringify(vPreStep.rows[0]));
    }}
    if (vPreStep.rows[1].state !== "active" || vPreStep.rows[1].rightText !== "0%" || !vPreStep.rows[1].detail.includes("1 / 8")) {{
      throw new Error("Sampler pre-step should show 0% and 1 / 8, never 0 / 1: " + JSON.stringify(vPreStep.rows[1]));
    }}
    if (vPreStep.thumbBarPct > 15) {{
      throw new Error("Weighted global bar jumped too high before sampling started: " + vPreStep.thumbBarPct);
    }}
    if (vPreStep.rows[2].state !== "pending" || vPreStep.rows[2].rightText !== "0%") {{
      throw new Error("Decode stage should stay 0% pending");
    }}

    // Step 3 / 8 -> 38%, then out-of-order 2 / 8 must NOT regress below 38%
    exec.liveStep = {{ nodeId: "105:14", value: 3, max: 8 }};
    const vStep3 = evaluateJobStagePipeline(job1);
    if (vStep3.rows[1].rightText !== "38%" || vStep3.rows[1].detail !== "第 3 / 8 步") {{
      throw new Error("Expected 38% step 3/8, got: " + JSON.stringify(vStep3.rows[1]));
    }}
    if (vStep3.thumbBarPct < 25 || vStep3.thumbBarPct > 45) {{
      throw new Error("Weighted global bar at 38% sampling should be ~34%, got: " + vStep3.thumbBarPct);
    }}
    exec.liveStep = {{ nodeId: "105:14", value: 2, max: 8 }};
    const vNoRegress = evaluateJobStagePipeline(job1);
    if (vNoRegress.rows[1].rightText !== "38%") {{
      throw new Error("Stage percentage regressed backwards: " + vNoRegress.rows[1].rightText);
    }}

    // Sampler hits 8/8, then node switches to 105:10 (VAEDecode) with stale liveStep from 105:14: must NOT pollute decode with 100%!
    exec.liveStep = {{ nodeId: "105:14", value: 8, max: 8 }};
    evaluateJobStagePipeline(job1);
    exec.finishedNodes.add("105:14");
    exec.runningNodeId = "105:10";
    exec.stageInfo = {{ nodeId: "105:10", stageKind: "vae_decode" }};
    const vDecode = evaluateJobStagePipeline(job1);
    if (vDecode.rows[2].state !== "active" || vDecode.rows[2].rightText !== "进行中" || vDecode.rows[2].pct !== null) {{
      throw new Error("Stale 8/8 sampler progress leaked into decode stage: " + JSON.stringify(vDecode.rows[2]));
    }}

    // Queued job2 must stay isolated at 0% queued (and reflect vault archive stage name)
    const vQueued = evaluateJobStagePipeline(job2);
    if (vQueued.thumbTxt !== "排队" || vQueued.rows.some((r) => r.state !== "pending" || r.rightText !== "0%")) {{
      throw new Error("Queued job leaked running job progress: " + JSON.stringify(vQueued));
    }}
    if (vQueued.rows[3].label !== "离线加密写入与归档") {{
      throw new Error("Expected vault archive label on vault project, got " + vQueued.rows[3].label);
    }}

    // Cross-project sequential run: after job1 completes (`allComputeDone = true`), a new running job in project B (`pid-b`)
    // before ComfyUI emits `execution_start` must NOT borrow `pid-1` (`allComputeDone`) or `pid-1`'s preview blob!
    exec.allComputeDone = true;
    st.latestExecPid = "pid-1";
    st.livePreviewUrl = "blob:http://localhost/lat-1";
    st.livePreviewPid = "pid-1";
    const jobProjB = {{ id: "job-b", client_prompt_id: "pid-b", comfy_prompt_id: "", status: "running", retries: 0, project_id: "vault-1" }};
    st.jobs = [jobProjB]; // Project switched: job1 is no longer in st.jobs
    cacheJobPipelinePlan(["job-b", "pid-b"], h3Plan);
    if (getLiveExecForJob(jobProjB) !== null) {{
      throw new Error("New project job falsely borrowed previous project's finished liveExec");
    }}
    if (getLivePreviewUrlForJob(jobProjB) !== "") {{
      throw new Error("New project job leaked previous project's latent preview URL");
    }}

    // Image width/height fallback on value & value_1 (flux2-klein-t2i): must be number=1024, not multiline or video 5s!
    activeProf = {{ id: "flux-klein", family: "FLUX-Klein", accelerator: "L4", workflows: [] }};
    const imgDimFb = fallbackInputsFromProfile({{
      id: "flux2-klein-t2i",
      title: "文生图",
      app_inputs: [[76, "value", "提示词"], [75, "value", "图像宽度 (Width)"], [75, "value_1", "图像高度 (Height)"]],
    }});
    if (imgDimFb[0].kind !== "multiline" || imgDimFb[1].kind !== "number" || imgDimFb[1].value !== 1024 || imgDimFb[2].kind !== "number" || imgDimFb[2].value !== 1024) {{
      throw new Error("flux2-klein-t2i width/height fallback wrong: " + JSON.stringify(imgDimFb));
    }}
    activeProf = {{ id: "minimax-h3-video", family: "MiniMax-H3-Video", accelerator: "A100", workflows: [] }};

    // Pure-frontend retry detection via `started_at` change (without any backend comfy_prompt_id rotation):
    const beforeStartedCalls = fetchCalls;
    h3Plan.startedAt = 1000;
    cacheJobPipelinePlan(["job-st", "pid-st"], h3Plan);
    const jobRetrySamePid = {{ id: "job-st", client_prompt_id: "pid-st", comfy_prompt_id: "pid-st", status: "running", retries: 0, started_at: 2000, project_id: "default" }};
    ensureLiveExecBucket("pid-st");
    resolveJobPipelinePlan(jobRetrySamePid);
    if (fetchCalls <= beforeStartedCalls || st.liveExecByPid["pid-st"]) {{
      throw new Error("Pure-frontend started_at change failed to invalidate stale cached plan and liveExecByPid");
    }}

    // Same-ID retry (comfy_prompt_id rotated by backend retry_job even when retries stays 0):
    // invalidates old cached plan & old `pid-1` exec, while PRESERVING live WS progress that already arrived for new `pid-1-retried`!
    if (getLiveExecForJob({{ ...job1, comfy_prompt_id: "pid-1-retried" }}) !== null) {{
      throw new Error("Reconnecting to a retry must not show the last attempt's progress");
    }}
    const earlyRetryExec = ensureLiveExecBucket("pid-1-retried");
    earlyRetryExec.runningNodeId = "105:14";
    earlyRetryExec.liveStep = {{ nodeId: "105:14", value: 2, max: 8 }};
    st.livePreviewUrl = "blob:http://localhost/lat-retried";
    st.livePreviewPid = "pid-1-retried";
    const beforeCalls = fetchCalls;
    job1.comfy_prompt_id = "pid-1-retried";
    resolveJobPipelinePlan(job1);
    if (fetchCalls <= beforeCalls || st.liveExecByPid["pid-1"]) {{
      throw new Error("Same-ID retry with rotated comfy_prompt_id failed to invalidate stale cached plan and old liveExecByPid");
    }}
    if (!st.liveExecByPid["pid-1-retried"] || st.liveExecByPid["pid-1-retried"].liveStep?.value !== 2) {{
      throw new Error("invalidateJobExecutionCache wrongly wiped new attempt's liveExecByPid['pid-1-retried']");
    }}
    if (st.livePreviewUrl !== "blob:http://localhost/lat-retried") {{
      throw new Error("invalidateJobExecutionCache wrongly wiped new attempt's livePreviewUrl");
    }}

    // Fallback control_extract rank parity: encode running before control_extract during fallback must NOT lock control_extract done!
    const ctrlJob = {{
      id: "job-ctrl-fb",
      client_prompt_id: "pid-ctrl-fb",
      comfy_prompt_id: "pid-ctrl-fb",
      profile_id: "minimax-h3-video",
      workflow_id: "h3-pose-controlnet",
      status: "running",
      project_id: "default",
    }};
    const fbCtrlPlan = fallbackPipelinePlanForJob(ctrlJob);
    const fbCtrlStage = fbCtrlPlan.stages.find((s) => s.key === "control_extract");
    const fbEncStage = fbCtrlPlan.stages.find((s) => s.key === "encode");
    if (!fbCtrlStage || !fbEncStage || fbCtrlStage.orderRank !== fbEncStage.orderRank) {{
      throw new Error("Fallback control_extract and encode must share orderRank 20: " + JSON.stringify(fbCtrlPlan.stages));
    }}
    const execCtrlFb = ensureLiveExecBucket("pid-ctrl-fb");
    execCtrlFb.runningNodeId = "99";
    execCtrlFb.stageInfo = {{ nodeId: "99", stageKind: "text_encode" }};
    evaluateJobStagePipeline(ctrlJob);
    if (execCtrlFb.doneStageKeys.has("control_extract")) {{
      throw new Error("Text encoding prematurely marked sibling control_extract done in fallback plan");
    }}

    // 4. Complex 7-stage 2-pass upscale WITH intermediate VAEDecode -> Upscale -> VAEEncode + TextGenerateQwenVL + Vault
    const complexPrompt = {{
      "1": {{ class_type: "TextGenerateQwenVL", inputs: {{ prompt: "dance" }} }},
      "2": {{ class_type: "LoadVideo", inputs: {{ file: "pose.mp4" }} }},
      "3": {{ class_type: "SDPoseKeypointExtractor", inputs: {{ image: ["2", 0] }} }},
      "4": {{ class_type: "MiniMaxH3ReferenceToVideo", inputs: {{ prompt: ["1", 0] }} }},
      "5": {{ class_type: "MiniMaxH3FunControlNetApply", inputs: {{ conditioning: ["4", 0], image: ["3", 0] }} }},
      "6": {{ class_type: "SamplerCustomAdvanced", inputs: {{ guider: ["5", 0], steps: 8 }} }},
      "6b": {{ class_type: "VAEDecode", inputs: {{ samples: ["6", 0] }} }},
      "6c": {{ class_type: "VAEEncode", inputs: {{ pixels: ["6b", 0] }} }},
      "7": {{ class_type: "SamplerCustomAdvanced", inputs: {{ latent_image: ["6c", 0], steps: 4 }} }},
      "8": {{ class_type: "VAEDecode", inputs: {{ samples: ["7", 0] }} }},
      "9": {{ class_type: "VAEDecodeAudio", inputs: {{ samples: ["7", 0] }} }},
      "10": {{ class_type: "SaveVideo", inputs: {{ images: ["8", 0], audio: ["9", 0] }} }},
    }};
    const complexPlan = buildPipelinePlanFromPrompt(complexPrompt, {{ profileId: "minimax-h3-video" }});
    const complexKeys = complexPlan.stages.map((s) => s.key);
    const expected7 = ["prompt_llm", "control_extract", "encode", "sampler_1", "sampler_2", "decode", "archive"];
    if (JSON.stringify(complexKeys) !== JSON.stringify(expected7)) {{
      throw new Error("Expected 7 stages, got: " + JSON.stringify(complexKeys));
    }}
    if (complexPlan.nodeStageMap["6b"] !== "sampler_2" || complexPlan.nodeStageMap["6c"] !== "sampler_2") {{
      throw new Error("Inter-pass VAEDecode/VAEEncode must map to sampler_2, not decode/encode: " + JSON.stringify(complexPlan.nodeStageMap));
    }}
    // Sibling rank-20 stages (control_extract & encode): running control_extract must NOT mark encode 100%,
    // and unmapped helper node ("2" LoadVideo) with wrong-workflow stageKind="save" must NOT hijack fromPrompt plan!
    cacheJobPipelinePlan(["job-c", "pid-c"], complexPlan);
    const jobC = {{ id: "job-c", client_prompt_id: "pid-c", comfy_prompt_id: "pid-c", status: "running", project_id: "vault-1" }};
    st.jobs = [jobC];
    const execC = ensureLiveExecBucket("pid-c");
    execC.runningNodeId = "2";
    execC.stageInfo = {{ nodeId: "2", stageKind: "save" }}; // Wrong workflow tab in overlay.js a.graph!
    const vWrongTab = evaluateJobStagePipeline(jobC);
    if (vWrongTab.rows[0].state !== "active" || vWrongTab.rows[5].state === "active") {{
      throw new Error("Wrong workflow tab stageKind polluted fromPrompt pipeline: " + JSON.stringify(vWrongTab.rows));
    }}
    execC.finishedNodes.add("1");
    execC.runningNodeId = "3";
    execC.stageInfo = {{ nodeId: "3", stageKind: "control_extract" }};
    execC.liveStep = {{ nodeId: "3", value: 60, max: 120 }};
    const vc = evaluateJobStagePipeline(jobC);
    if (vc.rows[0].state !== "done" || vc.rows[1].state !== "active" || vc.rows[1].rightText !== "50%" || vc.rows[2].state !== "pending") {{
      throw new Error("Sibling stage state mismatch: " + JSON.stringify(vc.rows));
    }}
    // Mid VAEDecode ("6b") between pass1 and pass2 must keep sampler_2 active at 0% instead of jumping to decode!
    execC.finishedNodes.add("3");
    execC.finishedNodes.add("4");
    execC.finishedNodes.add("5");
    execC.finishedNodes.add("6");
    execC.runningNodeId = "6b";
    execC.liveStep = null;
    const vInter = evaluateJobStagePipeline(jobC);
    if (vInter.rows[3].state !== "done" || vInter.rows[4].state !== "active" || vInter.rows[5].state !== "pending") {{
      throw new Error("Inter-pass VAEDecode prematurely jumped past sampler_2: " + JSON.stringify(vInter.rows));
    }}
    console.log("PIPELINE_AND_VIDEO_MP_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "PIPELINE_AND_VIDEO_MP_OK" in res.stdout


def test_overlay_progress_state_filters_zero_of_one_and_prefers_inner_node_id():
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    overlay_src = (ROOT / "apps/gate/web/overlay.js").read_text(encoding="utf-8")
    d_start = overlay_src.index("function resolveNodeAnyDepth(")
    d_end = overlay_src.index("function linear(")

    harness = f"""
    const posted = [];
    let currentExecNodeId = "";
    let currentPromptId = "";
    let apiBound = false;
    const listeners = {{}};
    const fakeSubgraph = {{
      _nodes: [
        {{ id: 14, type: "SamplerCustomAdvanced", title: "自定义采样器（高级）" }},
        {{ id: 17, type: "KSamplerSelect", title: "KSamplerSelect" }},
        {{ id: 18, type: "PreviewAny", title: "Preview Expanded Prompt" }},
      ],
    }};
    const fakeGraph = {{
      _nodes: [
        {{ id: 10, type: "CLIPLoader", title: "Load Qwen3.5 text encoder (type moss_image)" }},
        {{ id: 105, type: "4c314f31-ecda-4b08-ae98-faaba1bf613f", title: "Image to Video", subgraph: fakeSubgraph }},
        {{ id: 92, type: "SaveVideo", title: "Save Video" }},
      ],
    }};
    const findNode = (g, id) => (g?._nodes || []).find((n) => String(n.id) === String(id)) || null;
    const comfy = () => ({{ graph: fakeGraph }});
    const comfyApi = () => ({{
      addEventListener: (name, fn) => {{ listeners[name] = fn; }},
    }});
    const notifyParent = (type, detail) => posted.push({{ type, detail }});

    {overlay_src[d_start:d_end]}

    if (describeNodeStage("10").stageKind !== "model_load") {{
      throw new Error("CLIPLoader titled Qwen3.5 must be model_load, not prompt_llm: " + JSON.stringify(describeNodeStage("10")));
    }}
    if (describeNodeStage("105:18").stageKind !== "preview") {{
      throw new Error("PreviewAny must be preview, not save: " + JSON.stringify(describeNodeStage("105:18")));
    }}
    if (describeNodeStage("92").stageKind !== "save") {{
      throw new Error("SaveVideo must be save");
    }}
    if (describeNodeStage("105:17").stageKind !== "sampler_prep") {{
      throw new Error("KSamplerSelect must be sampler_prep, not sampler");
    }}
    if (describeNodeStage("105:14").stageKind !== "sampler") {{
      throw new Error("Inner SamplerCustomAdvanced must resolve to sampler");
    }}

    bindApiEvents();
    listeners.progress_state({{
      detail: {{
        prompt_id: "pid-sub",
        nodes: {{
          "105:17": {{ node_id: "105:17", display_node_id: "105", state: "finished", value: 1, max: 1 }},
          "105:14": {{ node_id: "105:14", display_node_id: "105", state: "running", value: 0, max: 1 }},
        }},
      }},
    }});
    const ev1 = posted.pop().detail.data;
    if (ev1.nodeId !== "105:14" || ev1.stage?.stageKind !== "sampler") {{
      throw new Error("Expected inner node_id 105:14 sampler, got: " + JSON.stringify(ev1));
    }}
    if (ev1.value !== null || ev1.max !== null) {{
      throw new Error("0/1 placeholder must not be emitted as step progress: " + JSON.stringify(ev1));
    }}
    if (!ev1.finishedNodeIds.includes("105:17")) {{
      throw new Error("Missing finishedNodeIds: " + JSON.stringify(ev1));
    }}

    // When all listed nodes are finished and no runningEntry is active, nodeId must reset to ""
    listeners.progress_state({{
      detail: {{
        prompt_id: "pid-sub",
        nodes: {{
          "105:14": {{ node_id: "105:14", display_node_id: "105", state: "finished", value: 8, max: 8 }},
        }},
      }},
    }});
    const evBetween = posted.pop().detail.data;
    if (evBetween.nodeId !== "" || evBetween.stage !== null) {{
      throw new Error("Expected cleared nodeId when no runningEntry exists, got: " + JSON.stringify(evBetween));
    }}

    // Concurrent running entries (e.g. outer subgraph wrapper "105" at 0/1 alongside inner "105:14" at 3/8):
    // inner multi-step entry MUST win regardless of key enumeration order!
    listeners.progress_state({{
      detail: {{
        prompt_id: "pid-sub",
        nodes: {{
          "105:14": {{ node_id: "105:14", display_node_id: "105", state: "running", value: 3, max: 8 }},
          "999": {{ node_id: "999", display_node_id: "999", state: "running", value: 0, max: 1 }},
        }},
      }},
    }});
    const ev2 = posted.pop().detail.data;
    if (ev2.nodeId !== "105:14" || ev2.value !== 3 || ev2.max !== 8) {{
      throw new Error("Multi-step running node should beat 0/1 wrapper: " + JSON.stringify(ev2));
    }}

    // Subgraph wrapper "105" set as currentExecNodeId by `executing` (`display_node`), followed by
    // progress_state where BOTH outer "105" (0/1) and inner single-step/pre-step "105:14" (0/1) are running:
    // inner "105:14" (depth 2) MUST beat outer "105" (depth 1)!
    listeners.executing({{ detail: {{ prompt_id: "pid-sub", node: "105", display_node: "105" }} }});
    listeners.progress_state({{
      detail: {{
        prompt_id: "pid-sub",
        nodes: {{
          "105": {{ node_id: "105", display_node_id: "105", state: "running", value: 0, max: 1 }},
          "105:14": {{ node_id: "105:14", display_node_id: "105", state: "running", value: 0, max: 1 }},
        }},
      }},
    }});
    const ev3 = posted.pop().detail.data;
    if (ev3.nodeId !== "105:14" || ev3.stage?.stageKind !== "sampler") {{
      throw new Error("Inner subgraph node 105:14 (0/1) was shadowed by outer display_node 105: " + JSON.stringify(ev3));
    }}
    console.log("OVERLAY_PROGRESS_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "OVERLAY_PROGRESS_OK" in res.stdout


def test_studio_upload_rollback_blob_revoke_and_reset_epoch_isolation():
    """Verify failed file upload rolls back without mutating slot thumb or leaking blob:, and resetProfileStudioState isolates in-flight fetches."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    thumb_start = studio_src.index("function setSlotUploadedThumb(")
    thumb_end = studio_src.index("function toggleAssetPickerForSlot(")
    reset_start = studio_src.index("function resetProfileStudioState(")
    reset_end = studio_src.index("window.kitStudio = {")
    ensure_start = studio_src.index("function invalidateJobExecutionCache(")
    ensure_end = studio_src.index("function ensureLiveExecBucket(")

    harness = f"""
    const createdBlobs = [];
    const revokedBlobs = [];
    let blobSeq = 0;
    const URL = {{
      createObjectURL: () => {{
        const u = `blob:http://localhost/up-${{++blobSeq}}`;
        createdBlobs.push(u);
        return u;
      }},
      revokeObjectURL: (u) => revokedBlobs.push(u),
    }};
    let shouldFailUpload = true;
    const alerts = [];
    const alert = (m) => alerts.push(m);
    const uploadFileToComfy = async () => {{
      if (shouldFailUpload) throw new Error("423 project_locked");
      return "fresh_ref.png";
    }};
    const st = {{
      uploadedThumbs: {{ "12:image": "blob:http://localhost/old-valid" }},
      openAssetSlotIdx: 0,
      mobilePickerSlotIdx: -1,
      jobPipelines: {{}},
      liveExecByPid: {{}},
      latestExecPid: "",
      livePreviewUrl: "",
      livePreviewPid: "",
      _fetchingJobPipelines: new Set(),
      _pipelineReqEpoch: 0,
      _jobPipelineSeq: {{}},
      _jobsReqSeq: 0,
      _libReqSeq: 0,
      jobs: [],
      widgets: [],
      activeWorkflowId: "",
    }};
    let gateLocked = false;
    const currentActiveProjectId = () => "default";
    const currentStatus = () => ({{ private_task_gate: {{ locked: gateLocked }} }});
    const currentProfiles = () => [];
    const activeProfileObj = () => null;
    const isVideoWorkflowContext = () => false;
    const isEnhancerWidget = () => false;
    const setWidgetVal = (mw, v) => {{ mw.value = v; }};
    const refreshAssetLibrary = () => {{}};
    const cancelPendingBridgeWrites = () => {{}};
    const clearLivePreviewBlob = () => {{ st.livePreviewUrl = ""; st.livePreviewPid = ""; }};
    const stopEasyAudio = () => {{}};
    const scheduleProgressRender = () => {{}};
    const buildPipelinePlanFromPrompt = (_p, opts) => ({{
      stages: [{{ key: "sampler", kind: "sampler", orderRank: 30 }}],
      fromPrompt: true,
      retries: opts.retries ?? 0,
      comfyPid: opts.comfyPid || "",
    }});
    let pendingPipelineResolvers = [];
    const gateApi = () => new Promise((resolve) => pendingPipelineResolvers.push(resolve));

    {studio_src[thumb_start:thumb_end]}
    {studio_src[ensure_start:ensure_end]}
    let paused=false;
    const video={{pause:()=>{{paused=true;}},removeAttribute(){{}},load(){{}}}};
    const hero={{innerHTML:"video",querySelector:()=>video}}, strip={{innerHTML:"thumbs"}};
    const $=id=>id==="easy-hero-viewport"?hero:id==="easy-filmstrip"?strip:null;
    {studio_src[reset_start:reset_end]}

    (async () => {{
      // 1) Failed upload MUST NOT revoke existing slot thumb, MUST NOT create/leak a new blob:, and MUST keep mw.value intact
      const mw = {{ nodeId: 12, widgetName: "image", value: "existing_ok.png" }};
      st.widgets = [mw];
      await handleDirectFileUploadForSlot(mw, {{ name: "fail.png" }});
      if (mw.value !== "existing_ok.png" || st.uploadedThumbs["12:image"] !== "blob:http://localhost/old-valid") {{
        throw new Error("Failed upload corrupted existing slot state: " + JSON.stringify({{ mw, thumbs: st.uploadedThumbs }}));
      }}
      if (createdBlobs.length !== 0 || revokedBlobs.length !== 0 || alerts.length !== 1) {{
        throw new Error("Failed upload should not allocate/revoke blobs: " + JSON.stringify({{ createdBlobs, revokedBlobs, alerts }}));
      }}

      // 2) Successful upload creates new blob: and revokes replaced old blob:; switching to archive/comfy revokes that blob: too!
      shouldFailUpload = false;
      await handleDirectFileUploadForSlot(mw, {{ name: "ok.png" }});
      if (mw.value !== "fresh_ref.png" || st.uploadedThumbs["12:image"] !== "blob:http://localhost/up-1") {{
        throw new Error("Successful upload did not update slot");
      }}
      if (!revokedBlobs.includes("blob:http://localhost/old-valid")) {{
        throw new Error("Replaced blob URL was not revoked: " + JSON.stringify(revokedBlobs));
      }}
      setSlotUploadedThumb("12:image", "/_gate/archive/thumbs/ast_1");
      if (!revokedBlobs.includes("blob:http://localhost/up-1")) {{
        throw new Error("Switching slot from local upload to archived thumb leaked blob:http://localhost/up-1");
      }}

      // 3) In-flight ensureJobPipelinePlan before resetProfileStudioState() / private-task gate lock MUST be ignored on late arrival!
      ensureJobPipelinePlan({{ id: "job-priv", client_prompt_id: "cp-1", comfy_prompt_id: "cp-1" }});
      if (pendingPipelineResolvers.length !== 1) throw new Error("Expected in-flight pipeline request");
      const seqBefore = st._jobsReqSeq;
      const libBefore = st._libReqSeq;
      resetProfileStudioState();
      if (!paused || hero.innerHTML || strip.innerHTML) throw new Error("Private media survived studio reset");
      if (st._jobsReqSeq <= seqBefore || st._libReqSeq <= libBefore) {{
        throw new Error("resetProfileStudioState failed to increment _jobsReqSeq / _libReqSeq");
      }}
      gateLocked = true;
      pendingPipelineResolvers[0]({{ id: "job-priv", client_prompt_id: "cp-1", comfy_prompt_id: "cp-1", prompt: {{ "1": {{}} }} }});
      await new Promise((r) => setTimeout(r, 10));
      if (Object.keys(st.jobPipelines).length !== 0) {{
        throw new Error("Late in-flight pipeline response polluted st.jobPipelines after reset/gate lock!");
      }}
      console.log("UPLOAD_AND_EPOCH_OK");
    }})().catch((e) => {{
      console.error(e);
      process.exit(1);
    }});
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "UPLOAD_AND_EPOCH_OK" in res.stdout


def test_easy_mode_beginner_controls_optional_media_bypass_and_validation():
    """Verify beginner-friendly controls, frame<->second conversion, optional 2nd image bypass pruning, and empty-required interception."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    overlay_src = (ROOT / "apps/gate/web/overlay.js").read_text(encoding="utf-8")

    ov_cls_start = overlay_src.index("function classifyWidget(")
    ov_cls_end = overlay_src.index("function getRegisteredNodeTypes(")
    ov_prune_start = overlay_src.index("function pruneBypassedSourceNodes(")
    ov_prune_end = overlay_src.index("async function fetchWorkflowJson(")

    st_enh_start = studio_src.index("function isEnhancerWidget(")
    st_enh_end = studio_src.index("async function uploadFileToComfy(")
    st_lbl_start = studio_src.index("function isMegapixelWidget(")
    st_lbl_end = studio_src.index("function renderEasyControls(")
    st_run_start = studio_src.index("async function runEasyGeneration(")
    st_run_end = studio_src.index("// ── Easy Mode: Hero Preview Stage")
    loading_start = studio_src.index("function isolatingCanvas(")
    loading_end = studio_src.index("function renderStudioLoading(")

    harness = f"""
    const isZh = () => true;
    const esc = (s) => String(s ?? "");
    const $ = () => null;
    let activeProf = {{ id: "qwen-image", family: "Qwen-Image 2.1", workflows: [] }};
    let curStatus = {{ state: "ready", models: {{ fetching: [], on_demand: [] }} }};
    const activeProfileObj = () => activeProf;
    const currentStatus = () => curStatus;
    const currentActiveProjectId = () => "default";
    const isVideoDecoderWidget = (w) => w && w.widgetName === "vae_name";
    const flushPendingBridgeWrites = () => {{}};
    const triggerOnDemandFetch = async () => {{}};
    const buildPipelinePlanFromPrompt = () => ({{ stages: [] }});
    const cacheJobPipelinePlan = () => {{}};
    const refreshEasyJobs = async () => {{}};
    let renderCalls = 0;
    const renderEasyControls = () => {{ renderCalls += 1; }};
    let submittedPayload = null;
    const bridge = {{
      getActiveWorkflowId: () => "qwen21-edit",
      isReady: () => true,
      compileAndSubmit: async (opts) => {{
        submittedPayload = opts;
        return {{ job_id: "j-1", prompt_id: "p-1", compiled_prompt: {{}} }};
      }},
    }};
    const getBridge = () => bridge;
    {studio_src[loading_start:loading_end]}
    const window = {{ showToast: () => {{}} }};
    const st = {{
      submitting: false,
      activeWorkflowId: "qwen21-edit",
      widgets: [],
      seedLocked: {{}},
      easyFormWarn: "",
      missingReqSlotKey: "",
      mobileDrawerOpen: false,
      mobilePickerSlotIdx: -1,
      openAssetSlotIdx: -1,
      selectedJobId: "",
    }};

    {overlay_src[ov_cls_start:ov_cls_end]}
    {overlay_src[ov_prune_start:ov_prune_end]}
    {studio_src[st_enh_start:st_enh_end]}
    {studio_src[st_lbl_start:st_lbl_end]}
    {studio_src[st_run_start:st_run_end]}

    // 1) overlay.js classifyWidget: LoadAudio -> audio, PrimitiveInt titled Seed -> seed
    const audW = classifyWidget({{ id: 548, type: "LoadAudio" }}, {{ name: "audio", value: "song.mp3", options: {{ values: ["song.mp3"] }} }}, "audio", "配乐音频");
    if (audW.kind !== "audio") throw new Error("Expected audio kind, got " + JSON.stringify(audW));
    const seedPrim = classifyWidget({{ id: 14, type: "PrimitiveInt", title: "Seed" }}, {{ name: "value", value: 7 }}, "value", "固定画面编号");
    if (seedPrim.kind !== "seed") throw new Error("Expected seed kind on PrimitiveInt Seed, got " + JSON.stringify(seedPrim));

    // 2) overlay.js pruneBypassedSourceNodes: cleans both dotted keys and nested autogrow dicts
    const compiled = {{
      "470": {{ class_type: "LoadImage", inputs: {{ image: "ref1.png" }} }},
      "475": {{ class_type: "LoadImage", inputs: {{ image: "" }} }},
      "459:474": {{
        class_type: "TextEncodeQwenImage21",
        inputs: {{
          prompt: "hello",
          "images.image_1": ["470", 0],
          "images.image_2": ["475", 0],
        }},
      }},
      "459:485": {{
        class_type: "BatchImagesNode",
        inputs: {{
          images: {{
            image0: ["470", 0],
            image1: ["475", 0],
          }},
        }},
      }},
    }};
    pruneBypassedSourceNodes(compiled, [475]);
    if ("475" in compiled) throw new Error("Bypassed node 475 still in compiled output");
    if ("images.image_2" in compiled["459:474"].inputs || !("images.image_1" in compiled["459:474"].inputs)) {{
      throw new Error("Dotted link scrub failed: " + JSON.stringify(compiled["459:474"].inputs));
    }}
    if ("image1" in compiled["459:485"].inputs.images || !("image0" in compiled["459:485"].inputs.images)) {{
      throw new Error("Nested link scrub failed: " + JSON.stringify(compiled["459:485"].inputs));
    }}

    // 3) Frame <-> Second alignment satisfies 8n+1 (and 4n+1) across 16fps and 24fps
    for (const [sec, fps, expFrames] of [[5, 16, 81], [3, 16, 49], [8, 16, 129], [5, 24, 121], [3, 24, 73], [8, 24, 193]]) {{
      const fr = secondsToAlignedFrames(sec, fps);
      if (fr !== expFrames || (fr - 1) % 8 !== 0) throw new Error(`Bad frame math for ${{sec}}s@${{fps}}fps: ${{fr}}`);
      if (framesToDisplaySeconds(fr, fps) !== sec) throw new Error(`Roundtrip sec mismatch for ${{fr}}@${{fps}}fps`);
    }}

    // 4) Plain-Chinese label & combo translators
    if (cleanEasyLabel("起始帧参考图 (Start Image)") !== "起始帧参考图") throw new Error("Failed stripping English suffix");
    if (cleanEasyLabel("启用 4步加速 LoRA (4-Step LoRA)") !== "生成模式") throw new Error("Failed mapping 4-step LoRA label");
    if (formatComboOptionDisplay({{ requestedName: "choice" }}, "DeBand Fast · 10 steps") !== "快速出图（10步）") {{
      throw new Error("Failed translating MOSS combo option");
    }}

    // 4b) Follow-reference sizing keeps the photo's aspect ratio (no center-crop) at the chosen clarity area
    const sdTier = {{ dims: {{ "1:1": [640, 640] }} }};
    const wW = {{ options: {{}} }};
    const hW = {{ options: {{}} }};
    const [pw, ph] = computeRefFollowDims({{ w: 768, h: 1024 }}, sdTier, 16, wW, hW);
    if (pw % 16 || ph % 16 || Math.abs(pw / ph - 0.75) > 0.04 || ph <= pw) {{
      throw new Error(`Portrait follow dims wrong: ${{pw}}x${{ph}}`);
    }}
    if (nativeVideoSeconds({{ id: "wan22-14b" }}, {{ id: "wan22-14b-i2v" }}) !== 5) throw new Error("Wan native 5s");
    if (nativeVideoSeconds({{ id: "ltx-video" }}, {{ id: "ltx23-i2v" }}) !== 8) throw new Error("LTX native 8s");

    // 5) Optional vs Required media slots + runEasyGeneration validation & bypass
    const wfEdit = {{ id: "qwen21-edit", title: "双图编辑" }};
    activeProf.workflows = [wfEdit];
    const m1 = {{ nodeId: 470, widgetName: "image", kind: "image", label: "参考图 1", value: "" }};
    const m2 = {{ nodeId: 475, widgetName: "image", kind: "image", label: "参考图 2", value: "" }};
    const pW = {{ nodeId: 459, widgetName: "prompt", kind: "multiline", label: "提示词", value: "swap outfit" }};
    st.widgets = [m1, m2, pW];
    if (isOptionalMediaSlot(activeProf, wfEdit, [m1, m2], m1) !== false) throw new Error("Slot 1 must be required");
    if (isOptionalMediaSlot(activeProf, wfEdit, [m1, m2], m2) !== true) throw new Error("Slot 2 must be optional");

    const wfFlf = {{ id: "wan22-14b-flf2v", title: "首尾帧过渡视频" }};
    const flfEnd = {{ nodeId: 89, widgetName: "image", kind: "image", label: "尾帧参考图", value: "" }};
    if (isOptionalMediaSlot({{ id: "wan22-14b" }}, wfFlf, [m1, flfEnd], flfEnd) !== false) {{
      throw new Error("End frame in FLF2V must be required, never optional!");
    }}

    (async () => {{
      // The server can be ready while the form is still disconnected.
      m1.value = "portrait.png";
      await runEasyGeneration();
      if (submittedPayload || renderCalls) throw new Error("Submitted before the first form was ready");
      st.preparedBridge = bridge;
      m1.value = "";
      // 5a) Empty required Slot 1 blocks submission with friendly warning
      await runEasyGeneration();
      if (submittedPayload !== null) throw new Error("Should not submit when required reference image is empty");
      if (!st.easyFormWarn.includes("参考图 1") || st.missingReqSlotKey !== "470:image") {{
        throw new Error("Missing friendly required-slot warning: " + JSON.stringify(st));
      }}

      // 5b) Filled Slot 1 + Cleared Optional Slot 2 submits cleanly with bypassNodeIds=[475]
      m1.value = "portrait.png";
      m2.value = "";
      await runEasyGeneration();
      if (!submittedPayload || JSON.stringify(submittedPayload.bypassNodeIds) !== JSON.stringify([475])) {{
        throw new Error("Expected bypassNodeIds=[475], got " + JSON.stringify(submittedPayload));
      }}
      if (submittedPayload.widgetValues.some((x) => x.nodeId === 475)) {{
        throw new Error("Bypassed empty optional media node 475 should not be written in widgetValues");
      }}
      if (st.easyFormWarn !== "" || st.missingReqSlotKey !== "") {{
        throw new Error("Warning was not cleared after valid run");
      }}
      console.log("EASY_BEGINNER_CONTROLS_OK");
    }})().catch((e) => {{
      console.error(e);
      process.exit(1);
    }});
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "EASY_BEGINNER_CONTROLS_OK" in res.stdout


@pytest.mark.parametrize("wf_file,bool_id,sampler_ids", [
    ("official_video_wan2_2_14B_i2v.json", 131, (103, 104)),
    ("official_video_wan2_2_14B_t2v.json", 129, (82, 86)),
])
def test_wan22_turbo_toggle_also_switches_shift(wf_file, bool_id, sampler_ids):
    raw = (ROOT / "profiles/examples/wan22-14b/workflows" / wf_file).read_text(encoding="utf-8")
    g = json.loads(raw)
    assert setup._link_turbo_shift_switch(g) == 1
    sg = g["definitions"]["subgraphs"][0]
    nodes = {n["id"]: n for n in sg["nodes"]}
    links = {l["id"]: l for l in sg["links"]}
    sw = next(n for n in sg["nodes"] if n.get("title") == "Switch (Shift)")
    on_false, on_true, switch = (s["link"] for s in sw["inputs"])
    assert nodes[links[on_false]["origin_id"]]["widgets_values"] == [8.0]
    assert nodes[links[on_true]["origin_id"]]["widgets_values"] == [5.0]
    assert links[switch]["origin_id"] == bool_id and switch in nodes[bool_id]["outputs"][0]["links"]
    for sid in sampler_ids:
        shift_slot = next(s for s in nodes[sid]["inputs"] if s["name"] == "shift")
        lk = links[shift_slot["link"]]
        assert lk["origin_id"] == sw["id"] and lk["target_id"] == sid
        assert lk["target_slot"] == nodes[sid]["inputs"].index(shift_slot)
    assert len(links) == len(sg["links"])  # unique link ids
    assert sg["state"]["lastNodeId"] == max(nodes) and sg["state"]["lastLinkId"] == max(links)
    # idempotent: second pass finds the samplers already linked
    assert setup._link_turbo_shift_switch(g) == 0
    # graphs without the turbo boolean shape are untouched
    flf = json.loads((ROOT / "profiles/examples/wan22-14b/workflows/official_video_wan2_2_14B_flf2v.json").read_text(encoding="utf-8"))
    before = json.dumps(flf, sort_keys=True)
    assert setup._link_turbo_shift_switch(flf) == 0 and json.dumps(flf, sort_keys=True) == before










def test_dancer_trim_audio_start_is_promoted_to_subgraph_input():
    wf_path = ROOT / "profiles/examples/wan22-14b/workflows/official_video_wan_dancer.json"
    g = json.loads(wf_path.read_text(encoding="utf-8"))
    assert setup._promote_trim_audio_start(g) == 1
    inst = next(n for n in g["nodes"] if n["id"] == 696)
    sg = next(s for s in g["definitions"]["subgraphs"] if s["id"] == inst["type"])
    links = {l["id"]: l for l in sg["links"]}
    idx = next(i for i, s in enumerate(sg["inputs"]) if s["name"] == "start_index")
    sg_inp = sg["inputs"][idx]
    lk = links[sg_inp["linkIds"][0]]
    trim = next(n for n in sg["nodes"] if n["id"] == lk["target_id"])
    assert trim["type"] == "TrimAudioDuration"
    assert lk["origin_id"] == -10 and lk["origin_slot"] == idx and lk["type"] == "FLOAT"
    assert trim["inputs"][lk["target_slot"]]["name"] == "start_index"
    assert trim["inputs"][lk["target_slot"]]["link"] == lk["id"]
    assert sg["state"]["lastLinkId"] == max(links)
    assert any(s.get("name") == "start_index" and s.get("widget") == {"name": "start_index"} for s in inst["inputs"])
    assert [str(trim["id"]), "start_index"] in inst["properties"]["proxyWidgets"]
    # idempotent and inert on graphs without the trim shape
    assert setup._promote_trim_audio_start(g) == 0
    i2v = json.loads((ROOT / "profiles/examples/wan22-14b/workflows/official_video_wan2_2_14B_i2v.json").read_text(encoding="utf-8"))
    before = json.dumps(i2v, sort_keys=True)
    assert setup._promote_trim_audio_start(i2v) == 0 and json.dumps(i2v, sort_keys=True) == before


def test_easy_audio_segment_spec_and_writeback():
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    a = studio_src.index("function isTypingInEasyForm(")
    b = studio_src.index("let easyAudioCtx = null;")
    d1 = studio_src.index("function isDurationSecondsWidget(")
    d2 = studio_src.index("function isUnitStrengthWidget(")
    harness = f"""
    const $ = () => null;
    const document = {{ activeElement: null }};
    const isFrameLengthWidget = (w, v) => Boolean(v && w && w.kind === "number" && (w.requestedName === "length"));
    let renders = 0;
    const renderEasyControls = () => {{ renders += 1; }};
    const setWidgetVal = (w, v) => {{ w.value = v; }};
    {studio_src[d1:d2]}
    {studio_src[a:b]}

    if (parseClockSec("1:35") !== 95 || parseClockSec("12") !== 12 || fmtClock(95) !== "1:35" || fmtClock(0) !== "0:00") {{
      throw new Error("clock helpers wrong");
    }}
    // Wan Dancer: start_index (number) + hidden trim duration synced to final duration combo
    const dAudio = {{ kind: "audio", requestedName: "audio", value: "song.mp3" }};
    const dStart = {{ kind: "number", requestedName: "start_index", label: "音乐起始位置（秒）", value: 0 }};
    const dTrim = {{ kind: "number", requestedName: "duration", label: "截取音乐时长（秒）", value: 25 }};
    const dLen = {{ kind: "combo", requestedName: "choice_2", label: "视频时长", value: "10" }};
    const dSpec = findAudioSegmentSpec([dAudio, dStart, dTrim, dLen], [dAudio]);
    if (!dSpec || dSpec.trimW !== dTrim || dSpec.lengthW !== dLen || segLenSec(dSpec) !== 10) throw new Error("dancer spec wrong");
    writeAudioSegment(dSpec, 45.4, segLenSec(dSpec), false);
    if (dStart.value !== 45 || dTrim.value !== 10) throw new Error("dancer writeback wrong: " + JSON.stringify([dStart, dTrim]));

    // LTX image+audio: start_index + video duration seconds, no trim widget
    const lAudio = {{ kind: "audio", requestedName: "audio", value: "a.mp3" }};
    const lStart = {{ kind: "number", requestedName: "start_index", label: "音频起始位置（秒）", value: 3 }};
    const lDur = {{ kind: "number", requestedName: "value_4", label: "视频时长", value: 8 }};
    const lSpec = findAudioSegmentSpec([lAudio, lStart, lDur], [lAudio]);
    if (!lSpec || lSpec.lengthW !== lDur || lSpec.trimW || segLenSec(lSpec) !== 8 || segStartSec(lSpec) !== 3) throw new Error("ltx spec wrong");

    // LongCat: start_time / end_time clock strings; length derived from end - start
    const cAudio = {{ kind: "audio", requestedName: "audio", value: "v.wav" }};
    const cStart = {{ kind: "text", requestedName: "start_time", value: "0:27" }};
    const cEnd = {{ kind: "text", requestedName: "end_time", value: "0:53" }};
    const cSpec = findAudioSegmentSpec([cAudio, cStart, cEnd], [cAudio]);
    if (!cSpec || cSpec.endW !== cEnd || segLenSec(cSpec) !== 26) throw new Error("longcat spec wrong");
    writeAudioSegment(cSpec, 65, 10, true);
    if (cStart.value !== "1:05" || cEnd.value !== "1:15" || renders !== 1) throw new Error("longcat writeback wrong");

    // No start widget -> no picker
    if (findAudioSegmentSpec([cAudio], [cAudio]) !== null) throw new Error("spec without start widget");
    console.log("AUDIO_SEGMENT_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "AUDIO_SEGMENT_OK" in res.stdout


def test_running_vm_reuse_checks_profile_and_installed_workflows(tmp_path, monkeypatch):
    comfy = tmp_path / "ComfyUI"
    wf_dir = comfy / "user" / "default" / "workflows"
    model_dir = comfy / "models" / "diffusion_models"
    wf_dir.mkdir(parents=True)
    model_dir.mkdir(parents=True)
    monkeypatch.setattr(setup, "COMFY", str(comfy))

    qwen_plan = {
        "profile": "qwen-image-bf16",
        "fast_start": True,
        "workflows": [
            {"id": "qwen21-turbo-t2i", "title": "极速文生图", "default": True},
            {"id": "qwen21-turbo-edit", "title": "极速图像编辑", "default": False},
        ],
        "models": [
            {"id": "qwen_core", "dest": "diffusion_models/qwen_bf16.safetensors", "core": True},
            {"id": "qwen_opt", "dest": "diffusion_models/qwen_opt.safetensors", "core": False},
        ],
    }

    # 1) Old preset running on VM (e.g. after failed switch upload + kept-GPU retry): must NOT match!
    (wf_dir / "flux-t2i.json").write_text("{}", encoding="utf-8")
    (comfy / "user" / "default" / "kit.json").write_text(
        json.dumps({"profile": "flux-klein", "default_workflow": "flux-t2i.json",
                    "workflows": [{"id": "flux-t2i", "file": "flux-t2i.json"}]}),
        encoding="utf-8",
    )
    assert setup._running_vm_matches_plan(qwen_plan) is False

    # 2) Legacy kit.json without `profile` field and mismatched workflows: must NOT match!
    (comfy / "user" / "default" / "kit.json").write_text(
        json.dumps({"default_workflow": "flux-t2i.json",
                    "workflows": [{"id": "flux-t2i", "file": "flux-t2i.json"}]}),
        encoding="utf-8",
    )
    assert setup._running_vm_matches_plan(qwen_plan) is False

    # 3) Matching profile in kit.json, but missing workflow JSON or core model file: must NOT match!
    (comfy / "user" / "default" / "kit.json").write_text(
        json.dumps({
            "profile": "qwen-image-bf16",
            "default_workflow": "qwen21-turbo-t2i.json",
            "workflows": [
                {"id": "qwen21-turbo-t2i", "file": "qwen21-turbo-t2i.json"},
                {"id": "qwen21-turbo-edit", "file": "qwen21-turbo-edit.json"},
            ],
        }),
        encoding="utf-8",
    )
    (wf_dir / "qwen21-turbo-t2i.json").write_text('{"nodes":[]}', encoding="utf-8")
    assert setup._running_vm_matches_plan(qwen_plan) is False
    (wf_dir / "qwen21-turbo-edit.json").write_text('{"nodes":[]}', encoding="utf-8")
    assert setup._running_vm_matches_plan(qwen_plan) is False

    # 4) Once core model & all planned workflow JSONs exist (optional non-core model not required when fast_start=True): matches!
    (model_dir / "qwen_bf16.safetensors").write_bytes(b"weights")
    assert setup._running_vm_matches_plan(qwen_plan) is True

    # 5) fast_start=False requires non-core models too; custom_nodes, loras, and default_workflow mismatch reject reuse
    assert setup._running_vm_matches_plan({**qwen_plan, "fast_start": False}) is False
    assert setup._running_vm_matches_plan({**qwen_plan, "custom_nodes": [{"id": "moss-image-edit"}]}) is False
    (comfy / "custom_nodes" / "moss-image-edit").mkdir(parents=True)
    assert setup._running_vm_matches_plan({**qwen_plan, "custom_nodes": [{"id": "moss-image-edit"}]}) is True
    lora_plan = {
        **qwen_plan,
        "workflows": [
            {**qwen_plan["workflows"][0], "loras": ["https://huggingface.co/x/y/resolve/main/style.safetensors"]},
            qwen_plan["workflows"][1],
        ],
    }
    assert setup._running_vm_matches_plan(lora_plan) is False
    (comfy / "models" / "loras").mkdir(parents=True)
    (comfy / "models" / "loras" / "style.safetensors").write_bytes(b"lora")
    assert setup._running_vm_matches_plan(lora_plan) is True

    # Same profile ID with changed default_workflow in kit.json must NOT falsely match
    (comfy / "user" / "default" / "kit.json").write_text(
        json.dumps({
            "profile": "qwen-image-bf16",
            "default_workflow": "qwen21-turbo-edit.json",
            "workflows": [
                {"id": "qwen21-turbo-t2i", "file": "qwen21-turbo-t2i.json"},
                {"id": "qwen21-turbo-edit", "file": "qwen21-turbo-edit.json"},
            ],
        }),
        encoding="utf-8",
    )
    assert setup._running_vm_matches_plan(qwen_plan) is False

    # Legacy kit.json without `profile` field: positive reuse match AND same-profile retry detection
    (comfy / "user" / "default" / "kit.json").write_text(
        json.dumps({
            "default_workflow": "qwen21-turbo-t2i.json",
            "workflows": [
                {"id": "qwen21-turbo-t2i", "file": "qwen21-turbo-t2i.json"},
                {"id": "qwen21-turbo-edit", "file": "qwen21-turbo-edit.json"},
            ],
        }),
        encoding="utf-8",
    )
    assert setup._running_vm_matches_plan(qwen_plan) is True
    assert setup._is_same_profile_retry(qwen_plan) is True
    assert setup._is_same_profile_retry({**qwen_plan, "profile": "other", "workflows": [{"id": "other-wf", "default": True}]}) is False


def test_download_fallback_resets_child_bytes_and_same_profile_retry_keeps_staging(tmp_path, monkeypatch):
    comfy = tmp_path / "ComfyUI"
    hf_tmp = tmp_path / "hf"
    (comfy / "models" / "diffusion_models").mkdir(parents=True)
    hf_tmp.mkdir(parents=True)
    monkeypatch.setattr(setup, "COMFY", str(comfy))
    monkeypatch.setattr(setup, "DISK_HF_TMP", str(hf_tmp))
    monkeypatch.setattr(setup, "HF_TMP", str(hf_tmp))
    monkeypatch.setattr(setup, "STORE_ROOT", None)

    # Simulate Attempt 1 reporting 500 MB then failing with 503, followed by Attempt 2 starting
    # silent for 1.6s (exceeding stall_s=1 if stale 500 MB watermark were inherited or DL_ALIVE ignored)
    # while emitting DL_ALIVE, then reporting 10 MB -> 20 MB and landing the file.
    attempt_marker = tmp_path / "attempt.txt"
    mock_dl_script = f"""
import os, sys, time
repo, fname, rev, tmp = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
os.makedirs(tmp, exist_ok=True)
marker = {repr(str(attempt_marker))}
n = int(open(marker).read()) + 1 if os.path.exists(marker) else 1
open(marker, "w").write(str(n))
if n == 1:
    print("DL_PROGRESS 500000000 1000000000", flush=True)
    time.sleep(0.2)
    sys.stderr.write("403 Client Error: Forbidden for url: https://huggingface.co/x/y\\n")
    sys.exit(1)
for _ in range(3):
    print("DL_ALIVE", flush=True)
    time.sleep(0.5)
out = os.path.join(tmp, os.path.basename(fname))
print("DL_PROGRESS 10000000 1000000000", flush=True)
open(out, "wb").write(b"ok-weights")
print("DL_PROGRESS 20000000 1000000000", flush=True)
print(out, flush=True)
"""
    monkeypatch.setattr(setup, "HF_DL_SCRIPT", mock_dl_script)
    models = [{
        "id": "flux2-klein-base-9b-bf16",
        "dest": "diffusion_models/flux-2-klein-base-9b.safetensors",
        "url": "https://huggingface.co/unsloth/FLUX.2-klein-base-9B/resolve/main/flux-2-klein-base-9b.safetensors",
        "size_gb": 1.0,
        "core": True,
    }]
    dl = setup.Downloads(models, 1, busy=lambda: False, stall_s=1)
    watermarks_on_spawn = []
    orig_popen = setup.subprocess.Popen

    def _spy_popen(*args, **kwargs):
        proc = orig_popen(*args, **kwargs)
        watermarks_on_spawn.append(dl.child_bytes.get("flux2-klein-base-9b-bf16"))
        return proc

    monkeypatch.setattr(setup.subprocess, "Popen", _spy_popen)
    orig_wait = dl._stopped.wait
    monkeypatch.setattr(dl._stopped, "wait", lambda timeout=None: orig_wait(0.15 if timeout and timeout >= 2 else timeout))
    try:
        dl.start()
        dl.wait(["flux2-klein-base-9b-bf16"])
    finally:
        dl.stop()
    assert watermarks_on_spawn == [None, None]
    assert dl.restarts == 0
    landed = comfy / "models" / "diffusion_models" / "flux-2-klein-base-9b.safetensors"
    assert landed.is_file() and landed.read_bytes() == b"ok-weights"

    # Verify _prune_unused_models preserves target profile's /content/hf staging chunks on same-profile retry
    keep_stage = hf_tmp / "flux2-klein-base-9b-bf16"
    other_stage = hf_tmp / "stale-other-model"
    node_stage = hf_tmp / "node_moss-image-edit"
    for d in (keep_stage, other_stage, node_stage):
        d.mkdir(parents=True)
        (d / "part.chunks").write_text("0\n", encoding="utf-8")
    setup._prune_unused_models(
        {"diffusion_models/flux-2-klein-base-9b.safetensors"},
        preserve_staging_ids={"flux2-klein-base-9b-bf16"},
    )
    assert keep_stage.is_dir() and (keep_stage / "part.chunks").is_file()
    assert node_stage.is_dir()
    assert not other_stage.exists()


def test_fetch_only_restarts_idle_comfyui_when_new_custom_nodes_installed(tmp_path, monkeypatch, capsys):
    comfy = tmp_path / "ComfyUI"
    wf_dir = comfy / "user" / "default" / "workflows"
    wf_dir.mkdir(parents=True)
    (comfy / "models" / "model_patches").mkdir(parents=True)
    (comfy / "models" / "model_patches" / "moss_image_edit.safetensors").write_bytes(b"patch")
    (wf_dir / "chinoll-edit-single.json").write_text(
        json.dumps({"nodes": [{"id": 5, "type": "ApplyMossImageEdit", "mode": 0}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(setup, "COMFY", str(comfy))
    lock_path = tmp_path / ".switch_lock"
    monkeypatch.setattr(setup, "SWITCH_LOCK_FILE", str(lock_path))
    monkeypatch.setattr(setup.time, "sleep", lambda _s: None)

    restarts = []
    registered = {"LoadImage": {}}
    monkeypatch.setattr(setup, "install_custom_nodes", lambda: ["moss-image-edit"])
    monkeypatch.setattr(setup, "install_workflows", lambda update_default=False: None)
    monkeypatch.setattr(setup, "setup_model_store", lambda plan: None)
    monkeypatch.setattr(setup, "up", lambda path="/system_stats": True)
    monkeypatch.setattr(setup, "_is_comfy_busy", lambda: False)
    monkeypatch.setattr(setup, "fetch", lambda url, timeout=10: json.dumps(registered).encode("utf-8"))
    monkeypatch.setattr(setup, "_stop_comfyui_for_switch", lambda: restarts.append("stop"))

    def _start_and_register(append_log=False):
        restarts.append(("start", append_log))
        registered["ApplyMossImageEdit"] = {}

    monkeypatch.setattr(setup, "_launch_comfy_background", _start_and_register)
    base_plan = {
        "fetch_only": True,
        "workflows": [{"id": "chinoll-edit-single", "title": "单图指令编辑"}],
        "custom_nodes": [{"id": "moss-image-edit", "url": "https://github.com/Chenkin-x/ComfyUI-Moss-Image-Edit"}],
        "models": [{"id": "chinoll-edit-patch", "dest": "model_patches/moss_image_edit.safetensors",
                    "url": "https://huggingface.co/chinoll/Moss-Image-Edit/resolve/main/adapter_model.safetensors",
                    "size_gb": 0.3, "core": False}],
    }
    monkeypatch.setattr(setup, "PLAN", base_plan)
    setup.fetch_only()
    out = capsys.readouterr().out
    assert restarts == ["stop", ("start", True)]
    assert 'KIT_FETCHED {"workflows": ["chinoll-edit-single"]}' in out

    # Retry after earlier partial fetch where custom_nodes folder already exists (`install_custom_nodes` -> [])
    # but running ComfyUI still has not registered `ApplyMossImageEdit` in `/object_info`: MUST still restart!
    restarts.clear()
    registered.pop("ApplyMossImageEdit", None)
    monkeypatch.setattr(setup, "install_custom_nodes", lambda: [])
    setup.fetch_only()
    out_retry = capsys.readouterr().out
    assert restarts == ["stop", ("start", True)]
    assert 'KIT_FETCHED {"workflows": ["chinoll-edit-single"]}' in out_retry

    # When `_is_comfy_busy()` returns True or None (probe timeout), NEVER kill ComfyUI and report KIT_FETCH_FAILED
    for busy_val in (True, None):
        restarts.clear()
        registered.pop("ApplyMossImageEdit", None)
        monkeypatch.setattr(setup, "_is_comfy_busy", lambda b=busy_val: b)
        setup.fetch_only()
        out_busy = capsys.readouterr().out
        assert restarts == []
        assert "KIT_FETCH_FAILED" in out_busy
        assert "KIT_FETCHED" not in out_busy

    # If ComfyUI restarts but the plugin failed to import (`ApplyMossImageEdit` still absent), fail instead of KIT_FETCHED
    restarts.clear()
    registered.pop("ApplyMossImageEdit", None)
    monkeypatch.setattr(setup, "_is_comfy_busy", lambda: False)
    monkeypatch.setattr(setup, "_launch_comfy_background", lambda append_log=False: restarts.append(("start", append_log)))
    setup.fetch_only()
    out_missing_cls = capsys.readouterr().out
    assert restarts == ["stop", ("start", True)]
    assert "KIT_FETCH_FAILED" in out_missing_cls and "ApplyMossImageEdit" in out_missing_cls

    # Live `/object_info` check on `_running_vm_matches_plan(..., check_live=True)` rejects unloaded nodes
    (comfy / "user" / "default" / "kit.json").write_text(
        json.dumps({
            "profile": "moss-image",
            "default_workflow": "chinoll-edit-single.json",
            "workflows": [{"id": "chinoll-edit-single", "file": "chinoll-edit-single.json"}],
        }),
        encoding="utf-8",
    )
    (comfy / "custom_nodes" / "moss-image-edit").mkdir(parents=True, exist_ok=True)
    live_plan = {
        "profile": "moss-image",
        "fast_start": True,
        "custom_nodes": [{"id": "moss-image-edit"}],
        "workflows": [{"id": "chinoll-edit-single", "title": "单图指令编辑", "default": True}],
        "models": [{"id": "chinoll-edit-patch", "dest": "model_patches/moss_image_edit.safetensors", "core": True}],
    }
    assert setup._running_vm_matches_plan(live_plan, check_live=True) is False
    registered["ApplyMossImageEdit"] = {}
    assert setup._running_vm_matches_plan(live_plan, check_live=True) is True


def test_real_dl_script_anonymous_fallback_on_403_and_gated_fast_fail(tmp_path):
    import http.server
    import socketserver
    import subprocess
    import sys
    import threading

    payload = b"real-model-weights-" * 64
    auth_headers = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            auth = self.headers.get("Authorization") or ""
            auth_headers.append((self.path, auth))
            if "/gated/" in self.path:
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Gated repo: accept license")
                return
            if auth:
                # Simulate expired/invalid HF_TOKEN rejected with 403 on a public repo
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Invalid token")
                return
            rng = self.headers.get("Range") or ""
            if rng.startswith("bytes="):
                s_str, e_str = rng[len("bytes="):].split("-", 1)
                s_i, e_i = int(s_str), int(e_str)
                chunk = payload[s_i : e_i + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {s_i}-{s_i + len(chunk) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as httpd:
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            env = {**setup.os.environ, "HF_TOKEN": "hf_" + ("b" * 24), "KIT_DL_CONNS": "2"}
            script_local = setup.DL_SCRIPT.replace("https://huggingface.co", f"http://127.0.0.1:{port}")
            pub_tmp = tmp_path / "pub"
            res_pub = subprocess.run(
                [sys.executable, "-c", script_local, "public/repo", "weights.safetensors", "main", str(pub_tmp), ""],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert res_pub.returncode == 0, res_pub.stdout + res_pub.stderr
            landed = Path(res_pub.stdout.strip().splitlines()[-1])
            assert landed.read_bytes() == payload

            gated_tmp = tmp_path / "gated"
            res_gated = subprocess.run(
                [sys.executable, "-c", script_local, "gated/repo", "weights.safetensors", "main", str(gated_tmp), "", "1"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert res_gated.returncode == 2
            assert "Fatal: HTTP 403" in (res_gated.stdout + res_gated.stderr)
        finally:
            httpd.shutdown()


def _compile_vendored_workflow_for_test(wf_path: Path) -> dict:
    """Compile a vendored ComfyUI UI workflow JSON (including 1-level subgraphs) into API prompt_dict.

    Tradeoff: intentionally scoped to the 1-level subgraph topology of vendored test workflows without
    re-implementing full LiteGraph bypass/nested-subgraph compilation inside pytest helpers.
    """
    wf = json.loads(wf_path.read_text(encoding="utf-8"))
    prompt: dict = {}
    subdefs = {sg["id"]: sg for sg in ((wf.get("definitions") or {}).get("subgraphs") or [])}
    top_links = {
        link[0]: (str(link[1]), link[2])
        for link in (wf.get("links") or [])
        if isinstance(link, list) and len(link) >= 5
    }
    top_nodes = {str(n["id"]): n for n in (wf.get("nodes") or [])}

    for nid, n in top_nodes.items():
        ntype = n.get("type")
        if ntype in subdefs:
            sg = subdefs[ntype]
            sg_links = {}
            for link in (sg.get("links") or []):
                if isinstance(link, dict):
                    sg_links[link["id"]] = (link["origin_id"], link["origin_slot"])
                elif isinstance(link, list) and len(link) >= 5:
                    sg_links[link[0]] = (link[1], link[2])
            sg_in_vals = {}
            wvals = list(n.get("widgets_values") or [])
            sgin_list = list(sg.get("inputs") or [])
            n_inputs_by_name = {inp.get("name"): inp for inp in (n.get("inputs") or [])}
            w_cursor = 0
            same_len = len(wvals) == len(sgin_list)
            for idx, sgin in enumerate(sgin_list):
                ninp = n_inputs_by_name.get(sgin.get("name"))
                lid = ninp.get("link") if ninp else None
                if lid in top_links:
                    sg_in_vals[idx] = list(top_links[lid])
                    if (
                        not same_len
                        and str(sgin.get("type") or "").upper()
                        not in ("IMAGE", "VIDEO", "AUDIO", "LATENT", "MODEL", "CLIP", "VAE")
                        and w_cursor < len(wvals)
                    ):
                        w_cursor += 1
                elif same_len:
                    sg_in_vals[idx] = wvals[idx]
                elif str(sgin.get("type") or "").upper() in ("IMAGE", "VIDEO", "AUDIO", "LATENT", "MODEL", "CLIP", "VAE"):
                    continue
                elif w_cursor < len(wvals):
                    sg_in_vals[idx] = wvals[w_cursor]
                    w_cursor += 1
                else:
                    sg_in_vals[idx] = False if sgin.get("type") == "BOOLEAN" else ""
            for sn in (sg.get("nodes") or []):
                snid = f"{nid}:{sn['id']}"
                sinps = {}
                sw = list(sn.get("widgets_values") or [])
                w_idx = 0
                for sinp in (sn.get("inputs") or []):
                    slid = sinp.get("link")
                    if slid in sg_links:
                        oid, oslot = sg_links[slid]
                        if oid == -10:
                            if oslot in sg_in_vals:
                                sinps[sinp["name"]] = sg_in_vals[oslot]
                        else:
                            sinps[sinp["name"]] = [f"{nid}:{oid}", oslot]
                    elif sinp.get("widget") and w_idx < len(sw):
                        sinps[sinp["name"]] = sw[w_idx]
                        w_idx += 1
                if sn.get("type") in ("PrimitiveBoolean", "PrimitiveStringMultiline", "PrimitiveString", "PrimitiveInt", "PrimitiveFloat") and "value" not in sinps and sw:
                    sinps["value"] = sw[0]
                prompt[snid] = {"class_type": sn.get("type"), "inputs": sinps}
        else:
            inps = {}
            wv = list(n.get("widgets_values") or [])
            w_idx = 0
            for inp in (n.get("inputs") or []):
                lid = inp.get("link")
                if lid in top_links:
                    oid, oslot = top_links[lid]
                    onode = top_nodes.get(str(oid))
                    if onode and onode.get("type") in subdefs:
                        sg = subdefs[onode["type"]]
                        sg_links = {
                            (link["id"] if isinstance(link, dict) else link[0]): (
                                (link["origin_id"], link["origin_slot"]) if isinstance(link, dict) else (link[1], link[2])
                            )
                            for link in (sg.get("links") or [])
                        }
                        for olid in (sg["outputs"][oslot].get("linkIds") or []):
                            if olid in sg_links:
                                so_id, so_slot = sg_links[olid]
                                inps[inp["name"]] = [f"{oid}:{so_id}", so_slot]
                                break
                    else:
                        inps[inp["name"]] = [str(oid), oslot]
                elif inp.get("widget") and w_idx < len(wv):
                    inps[inp["name"]] = wv[w_idx]
                    w_idx += 1
            if ntype in ("PrimitiveBoolean", "PrimitiveStringMultiline", "PrimitiveString", "PrimitiveInt", "PrimitiveFloat") and "value" not in inps and wv:
                inps["value"] = wv[0]
            prompt[nid] = {"class_type": ntype, "inputs": inps}
    return prompt


@pytest.mark.asyncio
async def test_sensenova_and_krea_disable_enhancer_preserves_sampling_and_peer_switches(tmp_path):
    from gate.config import Settings
    from gate.db import GateDB
    from gate.profiles import load_all
    from gate.proxy import Proxy
    from gate.queue import (
        JobManager,
        _collect_enhancer_switch_ids,
        _is_static_bool_switch_source,
        _resolve_linked_bool,
        detect_enhancer_empty_output,
        extract_enhanced_prompt,
    )
    from gate.session import Session
    from gate.storage import LocalArchiveStore
    from tests.fakes import FakeColab

    assert _collect_enhancer_switch_ids({}) == set()

    # Verify depth > 8 symmetry + ComfyUI real Reroute empty key "" across both _resolve_linked_bool and _is_static_bool_switch_source
    deep_bool_graph = {
        "b0": {"class_type": "PrimitiveBoolean", "inputs": {"value": False}},
        "b1": {"class_type": "Reroute", "inputs": {"": ["b0", 0]}},
        "b2": {"class_type": "Reroute", "inputs": {"": ["b1", 0]}},
        "b3": {"class_type": "Reroute", "inputs": {"": ["b2", 0]}},
        "b4": {"class_type": "Reroute", "inputs": {"": ["b3", 0]}},
        "b5": {"class_type": "Reroute", "inputs": {"": ["b4", 0]}},
        "b6": {"class_type": "Reroute", "inputs": {"": ["b5", 0]}},
        "b7": {"class_type": "Reroute", "inputs": {"": ["b6", 0]}},
        "57": {"class_type": "TextGenerateV2", "inputs": {"prompt": "hi"}},
        "sw": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["b7", 0], "on_true": ["57", 0], "on_false": "raw"}},
    }
    assert _resolve_linked_bool(deep_bool_graph, ["b7", 0]) is False
    assert _is_static_bool_switch_source(deep_bool_graph, ["b7", 0]) is True
    assert _collect_enhancer_switch_ids(deep_bool_graph) == {"sw"}

    # Runtime-linked Boolean.value AND non-primitive BooleanNot/BooleanAnd nodes must be rejected
    dyn_bool_graph = {
        "14": {"class_type": "SenseNovaConditioning", "inputs": {}},
        "60": {"class_type": "Boolean", "inputs": {"value": ["14", 3]}},
        "62": {"class_type": "BooleanNot", "inputs": {"value": True}},
        "57": {"class_type": "TextGenerateV2", "inputs": {"prompt": "hi"}},
        "61": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["60", 0], "on_true": ["57", 0], "on_false": "raw"}},
        "63": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["62", 0], "on_true": ["57", 0], "on_false": "raw"}},
    }
    assert _is_static_bool_switch_source(dyn_bool_graph, ["60", 0]) is False
    assert _is_static_bool_switch_source(dyn_bool_graph, ["62", 0]) is False
    assert _collect_enhancer_switch_ids(dyn_bool_graph) == set()

    # Deep >8-hop pure-text DAG on `on_false` reaching the same LLM must NOT asymmetrically misclassify a downstream switch
    deep_false_dag = {
        "b": {"class_type": "PrimitiveBoolean", "inputs": {"value": True}},
        "llm": {"class_type": "TextGenerateV2", "inputs": {"prompt": "x"}},
        "t0": {"class_type": "PreviewAny", "inputs": {"source": ["llm", 0]}},
    }
    for hop in range(1, 12):
        deep_false_dag[f"t{hop}"] = {"class_type": "PreviewAny", "inputs": {"source": [f"t{hop - 1}", 0]}}
    deep_false_dag["downstream_sw"] = {
        "class_type": "ComfySwitchNode",
        "inputs": {"switch": ["b", 0], "on_true": ["t0", 0], "on_false": ["t11", 0]},
    }
    assert _collect_enhancer_switch_ids(deep_false_dag) == set()

    # Verify shared PrimitiveBoolean is NOT mutated globally when a non-enhancer node OR non-switch slot also consumes it
    shared_bool_graph = {
        "shared": {"class_type": "PrimitiveBoolean", "inputs": {"value": True}},
        "57": {"class_type": "TextGenerateV2", "inputs": {"prompt": "hi"}},
        "enh_sw": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["shared", 0], "on_true": ["57", 0], "on_false": "raw"}},
        "other_sw": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["shared", 0], "on_true": "fast", "on_false": "slow"}},
    }
    patched_shared = JobManager._patch_prompt_disable_enhancer(shared_bool_graph, profile_id="custom", has_ref_inputs=False)
    assert patched_shared["shared"]["inputs"]["value"] is True
    assert patched_shared["enh_sw"]["inputs"]["switch"] is False
    assert patched_shared["other_sw"]["inputs"]["switch"] == ["shared", 0]

    self_slot_bool_graph = {
        "b": {"class_type": "PrimitiveBoolean", "inputs": {"value": True}},
        "57": {"class_type": "TextGenerateV2", "inputs": {"prompt": ["b", 0]}},
        "enh_sw": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["b", 0], "on_true": ["57", 0], "on_false": ["b", 0]}},
    }
    patched_self_slot = JobManager._patch_prompt_disable_enhancer(self_slot_bool_graph, profile_id="custom", has_ref_inputs=False)
    assert patched_self_slot["b"]["inputs"]["value"] is True
    assert patched_self_slot["enh_sw"]["inputs"]["switch"] is False
    assert patched_self_slot["enh_sw"]["inputs"]["on_false"] == ["b", 0]

    # Multi-switch graph where sw1=False and sw2 resolves to None must NOT drop sw2's real caption
    from unittest.mock import patch as _mock_patch
    multi_sw_unresolved = {
        "57": {"class_type": "TextGenerateV2", "inputs": {"prompt": "cat"}},
        "b_off": {"class_type": "PrimitiveBoolean", "inputs": {"value": False}},
        "sw1": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["b_off", 0], "on_true": ["57", 0], "on_false": "cat"}},
        "sw2": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["unlinked_dyn", 0], "on_true": ["57", 0], "on_false": "cat"}},
    }
    with _mock_patch("gate.queue._collect_enhancer_switch_ids", return_value={"sw1", "sw2"}):
        assert extract_enhanced_prompt(
            multi_sw_unresolved,
            {"outputs": {"57": {"text": ["A sunlit ginger cat sleeping peacefully on a wooden windowsill"]}}},
            raw_prompt="cat",
        ) == "A sunlit ginger cat sleeping peacefully on a wooden windowsill"

    # Verify extract_enhanced_prompt does NOT drop real LLM output when no enhancer switch exists and unrelated switches are False
    unswitched_enh_graph = {
        "10": {"class_type": "TextGenerateV2", "inputs": {"prompt": "cat"}},
        "20": {"class_type": "ComfySwitchNode", "inputs": {"switch": False, "on_true": "lora_a", "on_false": "lora_b"}},
    }
    assert extract_enhanced_prompt(
        unswitched_enh_graph,
        {"outputs": {"10": {"text": ["A fluffy ginger cat resting on a sunlit wooden windowsill"]}}},
        raw_prompt="cat",
    ) == "A fluffy ginger cat resting on a sunlit wooden windowsill"

    sn_edit = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/sensenova-u1/workflows/official_image_sensenova_u16_image_edit.json"
    )
    sn_edit["34"]["inputs"]["value"] = True  # profile override: 8-step turbo
    assert _collect_enhancer_switch_ids(sn_edit) == {"61"}

    sn_t2i = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/sensenova-u1/workflows/official_image_sensenova_u16_t2i.json"
    )
    sn_t2i["34"]["inputs"]["value"] = True
    assert _collect_enhancer_switch_ids(sn_t2i) == {"128:61", "128:94"}

    krea_t2i = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/krea-2/workflows/official_image_krea2_turbo_t2i_int8.json"
    )
    krea_t2i["30:23"]["inputs"]["value"] = True  # user explicitly enabled Style LoRA
    assert _collect_enhancer_switch_ids(krea_t2i) == {"30:21"}

    settings = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "state"),
        "COLAB_TUNNEL_HOST": "http://127.0.0.1:9",
    })
    profs = load_all(settings.profiles, ROOT)
    sess = Session(settings, FakeColab(), profs)
    proxy = Proxy("http://127.0.0.1:9", "", lambda: None, lambda: None, lambda: None)
    db = GateDB(tmp_path / "state" / "gate.db")
    store = LocalArchiveStore(tmp_path / "archive")
    jm = JobManager(settings, sess, proxy, db, store, thumbs_dir=tmp_path / "thumbs", poll_interval_s=0.05)

    try:
        # 1) SenseNova-U1 image edit with disable_enhancer=True MUST preserve Keep Sample switch 45 -> ["14", 3]
        sn_edit_job = await jm.enqueue_prompt(
            sn_edit,
            profile_id="sensenova-u1",
            workflow_id="sensenova-u16-edit",
            disable_enhancer=True,
        )
        saved_edit = db.get_job(sn_edit_job["id"], include_prompt=True)["prompt"]
        assert saved_edit["60"]["inputs"]["value"] is False
        assert saved_edit["45"]["inputs"]["switch"] == ["14", 3]
        assert saved_edit["45"]["inputs"]["on_true"] == ["16", 0]
        assert "16" in saved_edit and "23" in saved_edit
        assert saved_edit["34"]["inputs"]["value"] is True
        assert saved_edit["75"]["inputs"]["value"] is True
        assert extract_enhanced_prompt(
            saved_edit,
            {"outputs": {"54": {"text": ["stale expanded caption that should be ignored"]}}},
            raw_prompt="换成落日海滩",
        ) == ""
        assert detect_enhancer_empty_output(
            saved_edit,
            {"outputs": {"54": {"text": [""]}}},
            raw_prompt="换成落日海滩",
        ) is False

        # 1b) retry_job(..., disable_enhancer=True) on a failed enhancer-enabled job MUST symmetrically preserve Keep Sample 45
        sn_edit_on_job = await jm.enqueue_prompt(
            sn_edit,
            profile_id="sensenova-u1",
            workflow_id="sensenova-u16-edit",
            disable_enhancer=False,
        )
        db.update_job_status(sn_edit_on_job["id"], "failed", error_message="oom")
        retried_job, retry_err = await jm.retry_job(sn_edit_on_job["id"], disable_enhancer=True)
        assert retry_err == "" and retried_job is not None
        retried_prompt = db.get_job(sn_edit_on_job["id"], include_prompt=True)["prompt"]
        assert retried_prompt["60"]["inputs"]["value"] is False
        assert retried_prompt["45"]["inputs"]["switch"] == ["14", 3]
        assert retried_prompt["34"]["inputs"]["value"] is True
        assert retried_prompt["75"]["inputs"]["value"] is True

        # 2) SenseNova-U1 T2I disable_enhancer=True MUST preserve subordinate classifier switch 123 (128:124/128:126) and RegexMatch 128:122
        sn_t2i_job = await jm.enqueue_prompt(
            sn_t2i,
            profile_id="sensenova-u1",
            workflow_id="sensenova-u16-t2i",
            disable_enhancer=True,
        )
        saved_t2i = db.get_job(sn_t2i_job["id"], include_prompt=True)["prompt"]
        assert saved_t2i["60"]["inputs"]["value"] is False
        assert saved_t2i["123"]["inputs"]["value"] is True
        assert saved_t2i["128:124"]["inputs"]["switch"] == ["123", 0]
        assert saved_t2i["128:126"]["inputs"]["switch"] == ["123", 0]
        assert saved_t2i["128:122"]["inputs"]["switch"] == ["128:121", 0]
        assert saved_t2i["45"]["inputs"]["switch"] == ["14", 3]
        assert extract_enhanced_prompt(
            saved_t2i,
            {"outputs": {"128:131": {"text": ["stale expanded t2i caption"]}}},
            raw_prompt="一只橘猫",
        ) == ""
        assert detect_enhancer_empty_output(
            saved_t2i,
            {"outputs": {"128:131": {"text": [""]}}},
            raw_prompt="一只橘猫",
        ) is False

        # 3) Krea-2 T2I disable_enhancer=True MUST NOT turn off user's Style LoRA switch 30:23
        krea_job = await jm.enqueue_prompt(
            krea_t2i,
            profile_id="krea-2",
            workflow_id="krea2-t2i",
            disable_enhancer=True,
        )
        saved_krea = db.get_job(krea_job["id"], include_prompt=True)["prompt"]
        assert saved_krea["30:24"]["inputs"]["value"] is False
        assert saved_krea["30:23"]["inputs"]["value"] is True
        assert extract_enhanced_prompt(
            saved_krea,
            {"outputs": {"30:20": {"text": ["muted minimalist sketch style raw prompt"]}}},
            raw_prompt="raw prompt",
        ) == ""
        assert detect_enhancer_empty_output(
            saved_krea,
            {"outputs": {"30:20": {"text": [""]}}},
            raw_prompt="raw prompt",
        ) is False
    finally:
        await proxy.close()


def test_frontend_pipeline_plan_preserves_sensenova_sampler_and_interleave_decode():
    import shutil
    import subprocess

    from gate.queue import JobManager

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    overlay_src = (ROOT / "apps/gate/web/overlay.js").read_text(encoding="utf-8")

    p_start = studio_src.index("function resolvePromptBool(")
    p_end = studio_src.index("function cacheJobPipelinePlan(")
    ov_start = overlay_src.index("function describeNodeStage(")
    ov_end = overlay_src.index("function bindApiEvents(")

    sn_edit_raw = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/sensenova-u1/workflows/official_image_sensenova_u16_image_edit.json"
    )
    sn_edit_raw["34"]["inputs"]["value"] = True
    # Keep node 60 True in rawPrompt so `disableEnhancer: true` genuinely exercises `collectEnhancerSwitchIds` override!
    sn_edit_raw["60"]["inputs"]["value"] = True
    sn_edit_patched = JobManager._patch_prompt_disable_enhancer(
        sn_edit_raw, profile_id="sensenova-u1", has_ref_inputs=True
    )

    sn_t2i_raw = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/sensenova-u1/workflows/official_image_sensenova_u16_t2i.json"
    )
    sn_t2i_raw["34"]["inputs"]["value"] = True
    sn_t2i_raw["60"]["inputs"]["value"] = True
    sn_t2i_raw["123"]["inputs"]["value"] = True

    krea_t2i_raw = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/krea-2/workflows/official_image_krea2_turbo_t2i_int8.json"
    )
    krea_t2i_raw["30:24"]["inputs"]["value"] = True
    krea_t2i_raw["30:23"]["inputs"]["value"] = True

    harness = f"""
    const resolveNodeAnyDepth = (id) => id === "23" ? {{ type: "SenseNovaInterleaveDecode", title: "Decode" }} : null;
    const findWidget = () => null;
    {overlay_src[ov_start:ov_end]}
    {studio_src[p_start:p_end]}

    const rawPrompt = {json.dumps(sn_edit_raw)};
    const patchedPrompt = {json.dumps(sn_edit_patched)};
    const snT2iRaw = {json.dumps(sn_t2i_raw)};
    const kreaT2iRaw = {json.dumps(krea_t2i_raw)};

    // Immediate pre-enqueue plan (from compiled_prompt with node 60 still true & disableEnhancer: true)
    const planImmediate = buildPipelinePlanFromPrompt(rawPrompt, {{
      disableEnhancer: true,
      profileId: "sensenova-u1",
      workflowId: "sensenova-u16-edit",
    }});
    const immLabels = planImmediate.stages.map((s) => s.labelZh);
    const expectedOff = ["提示词与参考素材编码", "画面采样生成", "画面高清解码", "成品归档保存"];
    if (JSON.stringify(immLabels) !== JSON.stringify(expectedOff)) {{
      throw new Error("Immediate plan lost sampler stage: " + JSON.stringify(immLabels));
    }}
    const immSampler = planImmediate.stages.find((s) => s.key === "sampler");
    if (!immSampler || !immSampler.coreNodeIds.includes("16") || immSampler.expectedSteps !== 8) {{
      throw new Error("Expected KSampler 16 (8 steps), got: " + JSON.stringify(immSampler));
    }}
    if (planImmediate.nodeStageMap["23"] !== "decode") {{
      throw new Error("Expected SenseNovaInterleaveDecode (23) mapped to decode, got: " + planImmediate.nodeStageMap["23"]);
    }}

    // Reloaded plan from GET /_gate/jobs/<id> after backend _patch_prompt_disable_enhancer
    const planReloaded = buildPipelinePlanFromPrompt(patchedPrompt, {{
      disableEnhancer: false,
      profileId: "sensenova-u1",
      workflowId: "sensenova-u16-edit",
    }});
    if (JSON.stringify(planReloaded.stages.map((s) => s.labelZh)) !== JSON.stringify(expectedOff)) {{
      throw new Error("Reloaded plan mismatch: " + JSON.stringify(planReloaded.stages.map((s) => s.labelZh)));
    }}

    // With Auto-Polish ON -> 5 stages including 提示词扩写推理 + 画面采样生成 + SenseNovaInterleaveDecode
    const planOn = buildPipelinePlanFromPrompt(rawPrompt, {{
      disableEnhancer: false,
      profileId: "sensenova-u1",
      workflowId: "sensenova-u16-edit",
    }});
    const expectedOnKeys = ["prompt_llm", "encode", "sampler", "decode", "archive"];
    if (JSON.stringify(planOn.stages.map((s) => s.key)) !== JSON.stringify(expectedOnKeys) || planOn.nodeStageMap["23"] !== "decode") {{
      throw new Error("Expected 5 stages + decode map when PE is ON, got: " + JSON.stringify(planOn));
    }}

    // Subgraph workflows: SenseNova-U1 T2I (128:61, 128:94) and Krea-2 T2I (30:21, preserving LoRA 30:23 / 30:15)
    const snT2iIds = Array.from(collectEnhancerSwitchIds(snT2iRaw)).sort();
    if (JSON.stringify(snT2iIds) !== JSON.stringify(["128:61", "128:94"])) {{
      throw new Error("Unexpected SenseNova T2I enhancer switch IDs: " + JSON.stringify(snT2iIds));
    }}
    const planT2iOff = buildPipelinePlanFromPrompt(snT2iRaw, {{
      disableEnhancer: true,
      profileId: "sensenova-u1",
      workflowId: "sensenova-u16-t2i",
    }});
    const expectedT2iOff = ["提示词语义编码", "画面采样生成", "画面高清解码", "成品归档保存"];
    if (JSON.stringify(planT2iOff.stages.map((s) => s.labelZh)) !== JSON.stringify(expectedT2iOff) || planT2iOff.nodeStageMap["69"] !== "decode") {{
      throw new Error("SenseNova T2I disableEnhancer plan mismatch: " + JSON.stringify(planT2iOff.stages.map((s) => s.labelZh)));
    }}
    const snT2iRefineRaw = JSON.parse(JSON.stringify(snT2iRaw));
    snT2iRefineRaw["75"].inputs.value = true;
    const planT2iRefineOff = buildPipelinePlanFromPrompt(snT2iRefineRaw, {{
      disableEnhancer: true,
      profileId: "sensenova-u1",
      workflowId: "sensenova-u16-t2i",
    }});
    if (JSON.stringify(planT2iRefineOff.stages.map((s) => s.labelZh)) !== JSON.stringify(expectedT2iOff) || planT2iRefineOff.nodeStageMap["23"] !== "decode") {{
      throw new Error("SenseNova T2I (Self-Correction ON + Auto-Polish OFF) plan mismatch: " + JSON.stringify(planT2iRefineOff));
    }}
    // SenseNova T2I with Auto-Polish ON (60=true) and subordinate classifier OFF (123=false) -> 5 stages preserving prompt_llm & sampler
    const snT2iTopicOff = JSON.parse(JSON.stringify(snT2iRaw));
    snT2iTopicOff["60"].inputs.value = true;
    snT2iTopicOff["123"].inputs.value = false;
    const planT2iOnTopicOff = buildPipelinePlanFromPrompt(snT2iTopicOff, {{
      disableEnhancer: false,
      profileId: "sensenova-u1",
      workflowId: "sensenova-u16-t2i",
    }});
    if (JSON.stringify(planT2iOnTopicOff.stages.map((s) => s.key)) !== JSON.stringify(expectedOnKeys)) {{
      throw new Error("SenseNova T2I (Auto-Polish ON + Topic OFF) expected 5 stages, got: " + JSON.stringify(planT2iOnTopicOff));
    }}

    const kreaIds = Array.from(collectEnhancerSwitchIds(kreaT2iRaw));
    if (JSON.stringify(kreaIds) !== JSON.stringify(["30:21"])) {{
      throw new Error("Unexpected Krea-2 enhancer switch IDs: " + JSON.stringify(kreaIds));
    }}
    const kreaActive = collectActivePromptNodes(kreaT2iRaw, {{ disableEnhancer: true }});
    if (!kreaActive.has("30:15") || kreaActive.has("30:18")) {{
      throw new Error("Krea-2 disableEnhancer failed to preserve Style LoRA 30:15 or prune TextGenerate 30:18");
    }}

    // Verify JS 8-hop Reroute "" key resolution & static check, plus rejection of runtime-linked Boolean and BooleanNot
    const deepRerouteGraph = {{
      "b0": {{ class_type: "PrimitiveBoolean", inputs: {{ value: false }} }},
      "b1": {{ class_type: "Reroute", inputs: {{ "": ["b0", 0] }} }},
      "b2": {{ class_type: "Reroute", inputs: {{ "": ["b1", 0] }} }},
      "b3": {{ class_type: "Reroute", inputs: {{ "": ["b2", 0] }} }},
      "b4": {{ class_type: "Reroute", inputs: {{ "": ["b3", 0] }} }},
      "b5": {{ class_type: "Reroute", inputs: {{ "": ["b4", 0] }} }},
      "b6": {{ class_type: "Reroute", inputs: {{ "": ["b5", 0] }} }},
      "b7": {{ class_type: "Reroute", inputs: {{ "": ["b6", 0] }} }},
      "57": {{ class_type: "TextGenerateV2", inputs: {{ prompt: "x" }} }},
      "sw": {{ class_type: "ComfySwitchNode", inputs: {{ switch: ["b7", 0], on_true: ["57", 0], on_false: "raw" }} }},
    }};
    if (resolvePromptBool(deepRerouteGraph, ["b7", 0]) !== false ||
        !isStaticBoolSwitchSource(deepRerouteGraph, ["b7", 0]) ||
        !collectEnhancerSwitchIds(deepRerouteGraph).has("sw")) {{
      throw new Error("JS 8-hop Reroute empty-key boolean resolution failed");
    }}
    const dynGraph = {{
      "14": {{ class_type: "SenseNovaConditioning", inputs: {{}} }},
      "60": {{ class_type: "Boolean", inputs: {{ value: ["14", 3] }} }},
      "62": {{ class_type: "BooleanNot", inputs: {{ value: true }} }},
      "57": {{ class_type: "TextGenerateV2", inputs: {{ prompt: "x" }} }},
      "61": {{ class_type: "ComfySwitchNode", inputs: {{ switch: ["60", 0], on_true: ["57", 0], on_false: "raw" }} }},
      "63": {{ class_type: "ComfySwitchNode", inputs: {{ switch: ["62", 0], on_true: ["57", 0], on_false: "raw" }} }},
    }};
    if (isStaticBoolSwitchSource(dynGraph, ["60", 0]) || isStaticBoolSwitchSource(dynGraph, ["62", 0]) || collectEnhancerSwitchIds(dynGraph).size !== 0) {{
      throw new Error("JS static bool check failed to reject runtime-linked Boolean.value or BooleanNot");
    }}

    const stg23 = describeNodeStage("23");
    if (!stg23 || stg23.stageKind !== "vae_decode") {{
      throw new Error("overlay describeNodeStage missed SenseNovaInterleaveDecode: " + JSON.stringify(stg23));
    }}

    // Unswitched mandatory TextGenerate workflow (e.g. FastPAN2) MUST keep prompt_llm visible even if disableEnhancer: true,
    // whereas H3 KitH3Prompt (enhance: true) MUST hide prompt_llm when disableEnhancer: true.
    const unswitchedLlmPrompt = {{
      "6": {{ class_type: "TextGenerateV2", inputs: {{ prompt: "camera pan" }} }},
      "10": {{ class_type: "CLIPTextEncode", inputs: {{ text: ["6", 0] }} }},
      "17": {{ class_type: "KSampler", inputs: {{ positive: ["10", 0], latent_image: ["16", 0], steps: 8 }} }},
      "16": {{ class_type: "EmptyHunyuanLatentVideo", inputs: {{}} }},
      "19": {{ class_type: "VAEDecode", inputs: {{ samples: ["17", 0] }} }},
      "20": {{ class_type: "SaveVideo", inputs: {{ video: ["19", 0] }} }},
    }};
    const unswitchedPlan = buildPipelinePlanFromPrompt(unswitchedLlmPrompt, {{
      disableEnhancer: true,
      profileId: "pan2-video",
      workflowId: "fastpan2-i2v",
    }});
    if (!unswitchedPlan.stages.some((s) => s.key === "prompt_llm") || unswitchedPlan.nodeStageMap["6"] !== "prompt_llm") {{
      throw new Error("Unswitched active TextGenerate node must retain prompt_llm stage and nodeStageMap");
    }}
    const h3VideoPrompt = {{
      "9101": {{ class_type: "KitH3Prompt", inputs: {{ text: "ocean", enhance: true }} }},
      "10": {{ class_type: "MiniMaxH3ImageToVideo", inputs: {{ prompt: ["9101", 0] }} }},
      "20": {{ class_type: "KSampler", inputs: {{ positive: ["10", 0], latent_image: ["10", 1], steps: 20 }} }},
      "30": {{ class_type: "MiniMaxH3MotionContextDiskFinalDecode", inputs: {{ samples: ["20", 0] }} }},
    }};
    const h3PlanOff = buildPipelinePlanFromPrompt(h3VideoPrompt, {{
      disableEnhancer: true,
      profileId: "minimax-h3-video",
      workflowId: "h3-t2v",
    }});
    if (h3PlanOff.stages.some((s) => s.key === "prompt_llm")) {{
      throw new Error("KitH3Prompt must hide prompt_llm stage when disableEnhancer is true");
    }}
    const h3PlanOn = buildPipelinePlanFromPrompt(h3VideoPrompt, {{
      disableEnhancer: false,
      profileId: "minimax-h3-video",
      workflowId: "h3-t2v",
    }});
    if (!h3PlanOn.stages.some((s) => s.key === "prompt_llm")) {{
      throw new Error("KitH3Prompt with enhance: true must show prompt_llm when disableEnhancer is false");
    }}
    console.log("SENSENOVA_PIPELINE_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "SENSENOVA_PIPELINE_OK" in res.stdout


def test_easy_mode_parent_child_ui_linkage_expand_collapse_and_preserve_values():
    import shutil
    import subprocess
    import yaml

    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")

    fb_start = studio_src.index("function isVideoWorkflowContext(")
    fb_end = studio_src.index("function wfShortTitle(")
    enh_start = studio_src.index("function flushPendingBridgeWrites(")
    enh_end = studio_src.index("async function uploadFileToComfy(")
    hlp_start = studio_src.index("function isMegapixelWidget(")
    hlp_end = studio_src.index("async function handleDirectFileUploadForSlot(")
    run_start = studio_src.index("async function runEasyGeneration(")
    run_end = studio_src.index("async function refreshEasyJobs(")
    plan_start = studio_src.index("function resolvePromptBool(")
    plan_end = studio_src.index("function fallbackPipelinePlanForJob(")

    sn_t2i_compiled = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/sensenova-u1/workflows/official_image_sensenova_u16_t2i.json"
    )
    krea_style_ref_compiled = _compile_vendored_workflow_for_test(
        ROOT / "profiles/examples/krea-2/workflows/official_image_krea2_turbo_int8_image_style_reference.json"
    )
    assert krea_style_ref_compiled["30:15"]["inputs"]["strength_model"] == 1

    sn_prof = yaml.safe_load((ROOT / "profiles/examples/sensenova-u1/profile.yaml").read_text(encoding="utf-8"))
    krea_prof = yaml.safe_load((ROOT / "profiles/examples/krea-2/profile.yaml").read_text(encoding="utf-8"))
    sv_prof = yaml.safe_load((ROOT / "profiles/examples/seedvr2-upscale/profile.yaml").read_text(encoding="utf-8"))

    def _to_summary(p):
        return {
            "id": p["id"],
            "family": p["family"],
            "quant": p.get("quant", "INT8"),
            "accelerator": p.get("accelerator", "L4"),
            "workflows": [
                {
                    "id": w["id"],
                    "title": w["title"],
                    "app_inputs": (w.get("app") or {}).get("inputs") or [],
                }
                for w in (p.get("workflows") or [])
            ],
        }

    harness = f"""
    const isZh = () => true;
    const isMobileViewport = () => false;
    const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const cssEsc = (s) => String(s ?? "");
    let activeProf = null;
    let mockBridge = null;
    var activeProfileObj = () => activeProf;
    var currentStatus = () => ({{ state: "ready", accelerator: "L4" }});
    var currentActiveProjectId = () => "default";
    var getBridge = () => mockBridge;
    var currentWorkflowError = () => false;
    var isWorkflowLoading = () => false;
    var preparingStudio = () => false;
    var emptyEditorReady = () => false;
    var renderOnDemandFetchUi = () => {{}};
    var syncEasyRunButtonStatus = () => {{}};
    var refreshEasyJobs = async () => {{}};
    var selectJob = () => {{}};
    var writeWidgetToBridge = () => false;
    var saveEnhancerPref = () => {{}};
    var syncEasyFormWarnBanner = () => {{}};
    var syncMobileQuickBar = () => {{}};
    var isVideoDecoderWidget = () => false;
    var buildVideoDecoderOptionItems = () => [];
    var formatComboOptionDisplay = (_w, v) => String(v);
    var renderAssetLibraryBodyHtml = () => ({{ html: "", filtered: [] }});
    var bindAssetLibraryEvents = () => {{}};
    var bindSlotFileInputs = () => {{}};
    var stopEasyAudio = () => {{}};
    var window = {{ kitProjects: {{ getProjects: () => [] }}, kitH3: {{ RATIOS: [] }} }};

    function toCamelAttr(dashName) {{
      return dashName.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    }}
    function parseInteractiveDom(html) {{
      const els = [];
      const tagRe = /<(button|input|span|select|textarea)\\b([^>]*)>([\\s\\S]*?)<\\/\\1>|<(input)\\b([^>]*?)\\/?>/gi;
      let m;
      while ((m = tagRe.exec(html)) !== null) {{
        const tag = (m[1] || m[4] || "").toLowerCase();
        const attrStr = m[2] ?? m[5] ?? "";
        const inner = m[3] ?? "";
        const attrs = {{}};
        const dataset = {{}};
        const attrRe = /([a-zA-Z0-9_:-]+)(?:="([^"]*)")?/g;
        let am;
        while ((am = attrRe.exec(attrStr)) !== null) {{
          const k = am[1];
          const v = am[2] ?? "";
          attrs[k] = v;
          if (k.startsWith("data-")) {{
            dataset[toCamelAttr(k.slice(5))] = v;
          }}
        }}
        els.push({{
          tagName: tag.toUpperCase(),
          attrs,
          dataset,
          value: attrs.value ?? "",
          min: attrs.min ?? "",
          max: attrs.max ?? "",
          step: attrs.step ?? "",
          checked: Object.prototype.hasOwnProperty.call(attrs, "checked"),
          hidden: Object.prototype.hasOwnProperty.call(attrs, "hidden"),
          textContent: inner.replace(/<[^>]+>/g, ""),
          classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }},
          addEventListener(ev, fn) {{ this["_on_" + ev] = fn; }},
        }});
      }}
      return els;
    }}
    function matchSelector(el, sel) {{
      const exactM = sel.match(/^\\[([a-zA-Z0-9_-]+)="([^"]*)"\\]$/);
      if (exactM) return el.attrs[exactM[1]] === exactM[2];
      const hasM = sel.match(/^\\[([a-zA-Z0-9_-]+)\\]$/);
      if (hasM) return Object.prototype.hasOwnProperty.call(el.attrs, hasM[1]);
      return false;
    }}
    const formEl = {{
      _html: "",
      _els: [],
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{
        this._html = String(v ?? "");
        this._els = parseInteractiveDom(this._html);
      }},
      classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }},
      querySelectorAll(sel) {{ return this._els.filter((el) => matchSelector(el, sel)); }},
      querySelector(sel) {{ return this._els.find((el) => matchSelector(el, sel)) || null; }},
      addEventListener() {{}},
    }};
    const $ = (id) => id === "easy-form-scroll" ? formEl : (formEl._els.find((el) => el.attrs.id === id) || null);

    const st = {{
      mode: "easy",
      activeWorkflowId: "",
      widgets: [],
      enhancerPref: null,
      uploadedThumbs: {{}},
      refDimsCache: {{}},
      dimFollowRef: {{}},
      seedLocked: {{}},
      easyAdvOpen: false,
      openAssetSlotIdx: -1,
      mobilePickerSlotIdx: -1,
      preBridgeEdits: {{}},
      _pendingTextWrites: new Map(),
      jobPipelines: {{}},
      _fetchingJobPipelines: new Set(),
      liveExecByPid: {{}},
      jobs: [],
      selectedJobId: "",
      submitting: false,
      plainLoading: null,
      plainError: false,
    }};

    {studio_src[fb_start:fb_end]}
    {studio_src[enh_start:enh_end]}
    {studio_src[hlp_start:hlp_end]}
    {studio_src[run_start:run_end]}
    {studio_src[plan_start:plan_end]}

    const snProf = {json.dumps(_to_summary(sn_prof))};
    const kreaProf = {json.dumps(_to_summary(krea_prof))};
    const svProf = {json.dumps(_to_summary(sv_prof))};
    const snT2iCompiled = {json.dumps(sn_t2i_compiled)};

    (async () => {{
    // 1) SenseNova-U1 T2I: 自动润色提示词 (60:value) -> 按题材匹配润色风格 (123:value) via REAL DOM onclick handlers
    activeProf = snProf;
    st.activeWorkflowId = "sensenova-u16-t2i";
    st.widgets = fallbackInputsFromProfile(snProf.workflows[0]);
    const snEnh = st.widgets.find((w) => Number(w.nodeId) === 60);
    const snTopic = st.widgets.find((w) => Number(w.nodeId) === 123);
    const snTurbo = st.widgets.find((w) => Number(w.nodeId) === 34);
    const snRefine = st.widgets.find((w) => Number(w.nodeId) === 75);
    if (!snEnh || !snTopic || snEnh.kind !== "boolean" || snTopic.kind !== "boolean") {{
      throw new Error("SenseNova boolean widgets misclassified");
    }}
    if (isEnhancerWidget(snTopic)) {{
      throw new Error("Subordinate topic widget must NOT match isEnhancerWidget");
    }}
    snEnh.value = true;
    snTopic.value = true;
    renderEasyControls();
    if (!formEl.innerHTML.includes('data-sub-of="60:value"') || !formEl.innerHTML.includes("按题材匹配润色风格")) {{
      throw new Error("Expected expanded subordinate topic switch when Auto-Polish is ON");
    }}
    if ((formEl.innerHTML.match(/data-bool-key="123:value"/g) || []).length !== 1 || !formEl.innerHTML.includes('aria-label="按题材匹配润色风格"')) {{
      throw new Error("Subordinate topic switch must render once with aria-label");
    }}
    // First verify child=true is preserved across parent OFF -> ON collapse/expand!
    $("easy-enh-btn").onclick();
    if (snTopic.value !== true || formEl.innerHTML.includes("按题材匹配润色风格")) {{
      throw new Error("Expected child=true preserved while collapsed");
    }}
    $("easy-enh-btn").onclick();
    if (formEl.querySelector('[data-bool-key="123:value"]')?.attrs["aria-checked"] !== "true" || snTopic.value !== true) {{
      throw new Error("Re-expanding Auto-Polish failed to restore aria-checked=true on child switch");
    }}
    // Click child switch OFF, then click parent Auto-Polish switch OFF via real bound onclick handlers
    formEl.querySelector('[data-bool-key="123:value"]').onclick();
    $("easy-enh-btn").onclick();
    if (formEl.innerHTML.includes("按题材匹配润色风格") || formEl.innerHTML.includes('data-sub-of="60:value"')) {{
      throw new Error("Expected subordinate topic switch to auto-collapse when Auto-Polish is OFF");
    }}
    if (!formEl.innerHTML.includes("8步加速模式") || !formEl.innerHTML.includes("自我反思精修")) {{
      throw new Error("Independent peer switches (8步加速模式 / 自我反思精修) must remain visible");
    }}
    if (snTopic.value !== false || snTurbo.value !== true || snRefine.value !== false || st.enhancerPref !== false) {{
      throw new Error("Child or peer widget value lost on collapse");
    }}
    $("easy-enh-btn").onclick();
    const reExpandedTopicBtn = formEl.querySelector('[data-bool-key="123:value"]');
    if (!reExpandedTopicBtn || reExpandedTopicBtn.attrs["aria-checked"] !== "false" || snTopic.value !== false) {{
      throw new Error("Re-expanding Auto-Polish failed to restore aria-checked=false on child switch");
    }}
    // End-to-end chain: set child=true, collapse parent Auto-Polish=false, and run `runEasyGeneration()` -> `compileAndSubmit` -> `buildPipelinePlanFromPrompt`
    formEl.querySelector('[data-bool-key="123:value"]').onclick();
    $("easy-enh-btn").onclick();
    let capturedSubmitOpts = null;
    mockBridge = {{
      isReady: () => true,
      getActiveWorkflowId: () => "sensenova-u16-t2i",
      compileAndSubmit: async (opts) => {{
        capturedSubmitOpts = opts;
        return {{ job_id: "job-sn-e2e", prompt_id: "pid-sn-e2e", compiled_prompt: snT2iCompiled }};
      }},
    }};
      await runEasyGeneration();
      if (!capturedSubmitOpts || capturedSubmitOpts.disableEnhancer !== true) {{
        throw new Error("Expected runEasyGeneration to submit disableEnhancer: true when Auto-Polish is OFF");
      }}
      const submittedTopic = capturedSubmitOpts.widgetValues.find((x) => Number(x.nodeId) === 123);
      if (!submittedTopic || submittedTopic.value !== true) {{
        throw new Error("Collapsed child value (123: true) was not preserved in compileAndSubmit payload");
      }}
      const cachedPlan = st.jobPipelines["job-sn-e2e"];
      if (!cachedPlan || cachedPlan.stages.length !== 4 ||
          cachedPlan.stages.some((s) => s.key === "prompt_llm") ||
          !cachedPlan.stages.some((s) => s.key === "sampler")) {{
        throw new Error("runEasyGeneration failed to cache 4-stage pipeline plan with sampler stage");
      }}
    mockBridge = null;
    // Negative isolation: SenseNova-U1 image edit has NO subordinate classifier switch
    st.activeWorkflowId = "sensenova-u16-edit";
    st.widgets = fallbackInputsFromProfile(snProf.workflows[1]);
    renderEasyControls();
    if (formEl.innerHTML.includes("easy-sub-tree") || formEl.innerHTML.includes("按题材匹配润色风格")) {{
      throw new Error("sensenova-u16-edit must NOT render subordinate topic switch");
    }}

    // 2) Krea-2 T2I: 启用风格 LoRA (30:value_3) -> 风格 LoRA 强度 (30:strength_model_1) via REAL slider oninput & onchange
    activeProf = kreaProf;
    st.activeWorkflowId = "krea2-t2i";
    st.widgets = fallbackInputsFromProfile(kreaProf.workflows[0]);
    const kLora = st.widgets.find((w) => w.widgetName === "value_3");
    const kStr = st.widgets.find((w) => w.widgetName === "strength_model_1");
    if (!kLora || kLora.kind !== "boolean" || kLora.value !== false || !kStr || kStr.kind !== "number") {{
      throw new Error("Krea-2 fallback types wrong: " + JSON.stringify([kLora, kStr]));
    }}
    const synthLoraVal = fallbackInputsFromProfile({{
      id: "synth-lora",
      app_inputs: [[30, "value_3", "启用风格 LoRA"], [30, "value_2", "风格 LoRA 强度"], [30, "value", "截取时长（秒）"]],
    }});
    if (synthLoraVal[0]?.kind !== "boolean" || synthLoraVal[1]?.kind !== "number" || synthLoraVal[2]?.kind !== "number") {{
      throw new Error("Subgraph value_N boolean vs numeric disambiguation failed: " + JSON.stringify(synthLoraVal));
    }}
    renderEasyControls();
    if (formEl.innerHTML.includes("风格 LoRA 强度")) {{
      throw new Error("Expected 风格 LoRA 强度 to be collapsed when 启用风格 LoRA is OFF");
    }}
    formEl.querySelector('[data-bool-key="30:value_3"]').onclick();
    const loraSlider = formEl.querySelector('[data-lora-slider="30:strength_model_1"]');
    const loraReadout = formEl.querySelector('[data-lora-readout="30:strength_model_1"]');
    if (!loraSlider || !loraReadout || !formEl.innerHTML.includes('data-sub-of="30:value_3"')) {{
      throw new Error("Expected 风格 LoRA 强度 slider inside easy-sub-tree when 启用风格 LoRA is ON");
    }}
    loraSlider.value = "1.25";
    loraSlider.oninput();
    if (kStr.value !== 1.25 || loraReadout.textContent !== "1.25") {{
      throw new Error("LoRA slider oninput failed to update widget value and readout");
    }}
    loraSlider.value = "1.35";
    loraSlider.onchange();
    if (kStr.value !== 1.35 || loraReadout.textContent !== "1.35" || st.preBridgeEdits["krea2-t2i:30:strength_model_1"] !== 1.35) {{
      throw new Error("LoRA slider onchange failed to persist value");
    }}
    // Toggle OFF and ON -> preserves 1.35; Pro-mode out-of-range value 2.4 -> truthful 2.40 readout & expanded max
    formEl.querySelector('[data-bool-key="30:value_3"]').onclick();
    formEl.querySelector('[data-bool-key="30:value_3"]').onclick();
    if (kStr.value !== 1.35 || formEl.querySelector('[data-lora-readout="30:strength_model_1"]')?.textContent !== "1.35") {{
      throw new Error("Krea-2 LoRA strength value not preserved across off/on toggle");
    }}
    kStr.value = 2.4;
    renderEasyControls();
    if (formEl.querySelector('[data-lora-readout="30:strength_model_1"]')?.textContent !== "2.40" ||
        formEl.querySelector('[data-lora-slider="30:strength_model_1"]')?.max !== "2.4") {{
      throw new Error("Out-of-range Pro mode LoRA strength must display truthful value without silent distortion");
    }}
    // Krea-2 style-ref workflow (no parent boolean toggle): 风格参考强度 must default to 1 (matching upstream JSON) and render top-level!
    st.activeWorkflowId = "krea2-style-ref";
    st.widgets = fallbackInputsFromProfile(kreaProf.workflows[1]);
    const kStyleRefStr = st.widgets.find((w) => w.widgetName === "strength_model_1");
    if (!kStyleRefStr || kStyleRefStr.value !== 1) {{
      throw new Error("Expected krea2-style-ref fallback strength_model_1 default 1, got: " + JSON.stringify(kStyleRefStr));
    }}
    renderEasyControls();
    if (!formEl.innerHTML.includes("风格参考强度") || formEl.innerHTML.includes("easy-sub-tree")) {{
      throw new Error("Standalone 风格参考强度 in krea2-style-ref should remain top-level visible");
    }}

    // 3) SeedVR2 Video: 裁切视频片段 (66:switch) -> 起始时间（秒）(66:start_time) & 截取时长（秒）(66:duration) + bounds rollback
    activeProf = svProf;
    st.activeWorkflowId = "seedvr2-3b-video";
    st.easyAdvOpen = true;
    st.widgets = fallbackInputsFromProfile(svProf.workflows[0]);
    const svTrim = st.widgets.find((w) => w.widgetName === "switch");
    const svStart = st.widgets.find((w) => w.widgetName === "start_time");
    const svDur = st.widgets.find((w) => w.widgetName === "duration");
    const svSplit = st.widgets.find((w) => w.widgetName === "value");
    if (!svTrim || svTrim.kind !== "boolean" || svTrim.value !== false || svStart?.kind !== "number" || svDur?.kind !== "number") {{
      throw new Error("SeedVR2 fallback types wrong: " + JSON.stringify([svTrim, svStart, svDur]));
    }}
    renderEasyControls();
    if (formEl.innerHTML.includes("起始时间（秒）") || formEl.innerHTML.includes("截取时长（秒）")) {{
      throw new Error("Expected SeedVR2 trim children collapsed when 裁切视频片段 is OFF");
    }}
    formEl.querySelector('[data-bool-key="66:switch"]').onclick();
    const startInp = formEl.querySelector('[data-wkey="66:start_time"]');
    const durInp = formEl.querySelector('[data-wkey="66:duration"]');
    if (!startInp || !durInp || !formEl.innerHTML.includes('data-sub-of="66:switch"')) {{
      throw new Error("Expected SeedVR2 trim children expanded inside easy-sub-tree when ON");
    }}
    startInp.value = "12";
    startInp.onchange();
    durInp.value = "95"; // > 60s long-video clip must NOT be artificially blocked
    durInp.onchange();
    if (svStart.value !== 12 || svDur.value !== 95) {{
      throw new Error("Valid SeedVR2 trim inputs failed to commit: " + JSON.stringify([svStart.value, svDur.value]));
    }}
    // Valid duration = 0 ("slice until end of video") MUST be allowed in fallback mode too, while negatives/blanks roll back!
    startInp.value = "-3";
    startInp.onchange();
    if (svStart.value !== 12 || startInp.value !== "12") {{
      throw new Error("Negative start_time failed to roll back: " + startInp.value);
    }}
    durInp.value = "0";
    durInp.onchange();
    if (svDur.value !== 0 || durInp.value !== "0") {{
      throw new Error("Valid duration=0 ('slice to end') was rejected in fallback mode: " + durInp.value);
    }}
    // Verify falsy `0` duration is preserved across collapse & re-expand of parent switch!
    formEl.querySelector('[data-bool-key="66:switch"]').onclick();
    formEl.querySelector('[data-bool-key="66:switch"]').onclick();
    if (svDur.value !== 0 || formEl.querySelector('[data-wkey="66:duration"]')?.value !== "0") {{
      throw new Error("Falsy duration=0 was lost across parent collapse/re-expand");
    }}
    const durInpRe = formEl.querySelector('[data-wkey="66:duration"]');
    durInpRe.value = "95";
    durInpRe.onchange();
    durInpRe.value = "-2";
    durInpRe.onchange();
    if (svDur.value !== 95 || durInpRe.value !== "95") {{
      throw new Error("Negative duration failed to roll back: " + durInpRe.value);
    }}
    durInpRe.value = "";
    durInpRe.onchange();
    if (svDur.value !== 95 || durInpRe.value !== "95") {{
      throw new Error("Empty duration failed to roll back: " + durInpRe.value);
    }}
    // Collapse & re-expand parent switch: child input DOM values & peer 分块显存优化 switch (default false matching upstream 105) must stay preserved
    formEl.querySelector('[data-bool-key="66:switch"]').onclick();
    if (!formEl.innerHTML.includes("分块显存优化") || svSplit?.value !== false) {{
      throw new Error("Peer switch 分块显存优化 must remain visible and default false matching upstream JSON");
    }}
    formEl.querySelector('[data-bool-key="66:switch"]').onclick();
    if (formEl.querySelector('[data-wkey="66:start_time"]')?.value !== "12" ||
        formEl.querySelector('[data-wkey="66:duration"]')?.value !== "95") {{
      throw new Error("SeedVR2 trim child DOM values not preserved across off/on toggle");
    }}
    // Live bridge options.min = 0 on Video Slice duration allows 0 ("slice until end of video")
    svDur.options = {{ min: 0, step: 0.5 }};
    renderEasyControls();
    const liveDurInp = formEl.querySelector('[data-wkey="66:duration"]');
    liveDurInp.value = "0";
    liveDurInp.onchange();
    if (svDur.value !== 0) {{
      throw new Error("Live bridge Video Slice options.min=0 must allow duration=0");
    }}
    // Negative isolation: SeedVR2 image upscale workflow has NO `.easy-sub-tree`
    st.activeWorkflowId = "seedvr2-3b-image";
    st.widgets = fallbackInputsFromProfile(svProf.workflows[1]);
    renderEasyControls();
    if (formEl.innerHTML.includes("easy-sub-tree")) {{
      throw new Error("seedvr2-3b-image must NOT render easy-sub-tree");
    }}

    console.log("PARENT_CHILD_LINKAGE_OK");
    }})().catch((err) => {{
      console.error(err);
      process.exit(1);
    }});
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "PARENT_CHILD_LINKAGE_OK" in res.stdout


@pytest.mark.asyncio
async def test_retry_ref_scan_partial_history_guard_and_cancel_interrupt_warning(tmp_path, caplog):
    import asyncio
    import logging
    from aiohttp import web

    from gate.config import Settings
    from gate.db import GateDB
    from gate.profiles import load_all
    from gate.proxy import Proxy
    from gate.queue import JobManager
    from gate.session import Session
    from gate.state import State
    from gate.storage import LocalArchiveStore
    from tests.fakes import FakeColab

    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    poll_counts: dict[str, int] = {}
    interrupt_hits = 0
    interrupt_mode = "http500"
    prompt_gate: asyncio.Event | None = None
    prompt_entered = asyncio.Event()
    interrupt_gate: asyncio.Event | None = None
    interrupt_entered = asyncio.Event()
    dispatched_pids: list[str] = []

    async def fake_prompt(req: web.Request) -> web.Response:
        body = await req.json()
        pid = str(body.get("prompt_id") or "pid-x")
        dispatched_pids.append(pid)
        if pid.startswith("00000000-0000-0000-0000-000000000006") and prompt_gate is not None:
            prompt_entered.set()
            await prompt_gate.wait()
        return web.json_response({"prompt_id": pid})

    async def fake_interrupt(req: web.Request) -> web.Response:
        nonlocal interrupt_hits
        interrupt_hits += 1
        if interrupt_gate is not None:
            interrupt_entered.set()
            await interrupt_gate.wait()
        if interrupt_mode == "ok":
            return web.json_response({})
        if interrupt_mode == "drop" and req.transport is not None:
            req.transport.abort()
            await asyncio.sleep(0.1)
        raise web.HTTPInternalServerError(text="simulated interrupt HTTP 500")

    async def fake_history(req: web.Request) -> web.Response:
        pid = req.match_info["pid"]
        poll_counts[pid] = poll_counts.get(pid, 0) + 1
        c = poll_counts[pid]
        if pid.startswith("00000000-0000-0000-0000-000000000002"):
            # Legacy minimal response without `status` dict -> fallback archives via `outputs`
            return web.json_response({
                pid: {
                    "outputs": {
                        "9": {"images": [{"filename": "legacy.png", "subfolder": "", "type": "output"}]},
                    },
                }
            })
        if (
            pid.startswith("00000000-0000-0000-0000-000000000003")
            or pid.startswith("00000000-0000-0000-0000-000000000004")
            or pid.startswith("00000000-0000-0000-0000-000000000006")
        ):
            # Keep running so cancel path can fire
            return web.json_response({})
        if pid.startswith("00000000-0000-0000-0000-000000000005"):
            # Non-success terminal status (`interrupted` with `completed=True`) MUST NOT archive as `completed`!
            return web.json_response({
                pid: {
                    "outputs": {
                        "1": {"images": [{"filename": "partial.png", "subfolder": "", "type": "output"}]},
                    },
                    "status": {"status_str": "interrupted", "completed": True, "messages": []},
                }
            })
        if c == 1:
            # Explicit `completed: False` even with `status_str: "success"` + partial outputs -> MUST NOT prematurely archive!
            return web.json_response({
                pid: {
                    "outputs": {
                        "1": {"images": [{"filename": "part1.png", "subfolder": "", "type": "output"}]},
                    },
                    "status": {"status_str": "success", "completed": False, "messages": []},
                }
            })
        return web.json_response({
            pid: {
                "outputs": {
                    "1": {"images": [{"filename": "part1.png", "subfolder": "", "type": "output"}]},
                    "9": {"images": [{"filename": "part2.png", "subfolder": "", "type": "output"}]},
                },
                "status": {"status_str": "success", "completed": True, "messages": []},
            }
        })

    async def fake_view(_req: web.Request) -> web.Response:
        return web.Response(body=png_bytes, content_type="image/png")

    backend_app = web.Application()
    backend_app.router.add_post("/prompt", fake_prompt)
    backend_app.router.add_post("/interrupt", fake_interrupt)
    backend_app.router.add_get("/history/{pid}", fake_history)
    backend_app.router.add_get("/view", fake_view)
    runner = web.AppRunner(backend_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    settings = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path / "state"),
        "COLAB_TUNNEL_HOST": f"http://127.0.0.1:{port}",
    })
    profs = load_all(settings.profiles, ROOT)
    sess = Session(settings, FakeColab(), profs)
    sess.machine.profile = "qwen-image"
    sess.machine.to(State.ALLOCATING)
    sess.machine.to(State.INSTALLING)
    sess.machine.to(State.READY)
    proxy = Proxy(f"http://127.0.0.1:{port}", "", lambda: None, lambda: None, lambda: None)
    db = GateDB(tmp_path / "state" / "gate.db")
    store = LocalArchiveStore(tmp_path / "archive")
    jm = JobManager(settings, sess, proxy, db, store, thumbs_dir=tmp_path / "thumbs", poll_interval_s=0.04)

    worker: asyncio.Task | None = None
    try:
        # 1) retry_job(..., disable_enhancer=True) scans prompt strings for registered project input assets even if job["inputs"] is empty
        db.upsert_input_asset(
            sha256="a" * 64,
            filename="custom_source_photo.png",
            mime="image/png",
            size_bytes=len(png_bytes),
            storage_backend="local",
            storage_key="inputs/custom_source_photo.png",
            project_id="default",
        )
        qwen_no_loadimage = {
            "2": {"class_type": "CustomImageReader", "inputs": {"path": "custom_source_photo.png"}},
            "10": {"class_type": "PrimitiveBoolean", "inputs": {"value": True}},
            "11": {"class_type": "TextGenerateV2", "inputs": {"prompt": "add sunglasses"}},
            "12": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "add sunglasses"}},
            "13": {"class_type": "ComfySwitchNode", "inputs": {"switch": ["10", 0], "on_true": ["11", 0], "on_false": ["12", 0]}},
        }
        created_qwen = db.create_job(
            client_prompt_id="00000000-0000-0000-0000-000000000099",
            profile_id="qwen-image",
            prompt_json=qwen_no_loadimage,
            status="queued",
        )
        db.update_job_status(created_qwen["id"], "failed", error_message="llm error")
        assert db.get_job(created_qwen["id"])["inputs"] == []
        retried, err = await jm.retry_job(created_qwen["id"], disable_enhancer=True)
        assert err == "" and retried is not None
        retried_p = db.get_job(created_qwen["id"], include_prompt=True)["prompt"]
        assert retried_p["10"]["inputs"]["value"] is False
        assert retried_p["12"]["inputs"]["value"] == "<image1> add sunglasses"

        # Cancel that queued retry before starting worker loop so we test streaming & cancel cleanly
        db.update_job_status(created_qwen["id"], "canceled")

        # 2) _execute_job waits for completed=True when `status` dict exists (archiving both part1.png and part2.png),
        #    and falls back to `outputs` when legacy response omits `status`.
        worker = asyncio.create_task(jm.run())
        j_stream = await jm.enqueue_prompt(
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            profile_id="qwen-image",
            client_prompt_id="00000000-0000-0000-0000-000000000001",
        )
        j_legacy = await jm.enqueue_prompt(
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            profile_id="qwen-image",
            client_prompt_id="00000000-0000-0000-0000-000000000002",
        )
        for _ in range(60):
            s1 = db.get_job(j_stream["id"])
            s2 = db.get_job(j_legacy["id"])
            if s1["status"] == "completed" and s2["status"] == "completed":
                break
            await asyncio.sleep(0.03)
        s1_final = db.get_job(j_stream["id"])
        s2_final = db.get_job(j_legacy["id"])
        assert s1_final["status"] == "completed"
        assert len(s1_final["outputs"]) == 2
        assert poll_counts.get("00000000-0000-0000-0000-000000000001", 0) >= 2
        assert s2_final["status"] == "completed"
        assert len(s2_final["outputs"]) == 1

        # 2b) Non-success `status_str="interrupted"` with `completed=True` transitions to terminal `failed` (even with default queue_auto_retry=True!)
        j_intr = await jm.enqueue_prompt(
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            profile_id="qwen-image",
            client_prompt_id="00000000-0000-0000-0000-000000000005",
        )
        for _ in range(40):
            if db.get_job(j_intr["id"])["status"] == "failed" and jm._active_job_id is None:
                break
            await asyncio.sleep(0.03)
        assert db.get_job(j_intr["id"])["status"] == "failed"
        assert dispatched_pids.count("00000000-0000-0000-0000-000000000005") == 1

        # 3a) Cancel running job when `/interrupt` returns HTTP 500 -> called ONCE (no duplicate from _execute_job), logs HTTP 500 warning
        caplog.set_level(logging.WARNING, logger="gate.queue")
        j_cancel = await jm.enqueue_prompt(
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            profile_id="qwen-image",
            client_prompt_id="00000000-0000-0000-0000-000000000003",
        )
        for _ in range(40):
            if poll_counts.get("00000000-0000-0000-0000-000000000003", 0) >= 1:
                break
            await asyncio.sleep(0.02)
        await jm.cancel_job(j_cancel["id"])
        for _ in range(40):
            if jm._active_job_id is None:
                break
            await asyncio.sleep(0.02)
        assert db.get_job(j_cancel["id"])["status"] == "canceled"
        assert interrupt_hits == 1
        assert any("returned HTTP 500" in r.message and j_cancel["id"] in r.message for r in caplog.records)

        # 3b) Cancel running job when `/interrupt` drops TCP connection -> covers `except Exception:` warning branch too
        interrupt_mode = "drop"
        caplog.clear()
        j_cancel_net = await jm.enqueue_prompt(
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            profile_id="qwen-image",
            client_prompt_id="00000000-0000-0000-0000-000000000004",
        )
        for _ in range(40):
            if poll_counts.get("00000000-0000-0000-0000-000000000004", 0) >= 1:
                break
            await asyncio.sleep(0.02)
        await jm.cancel_job(j_cancel_net["id"])
        for _ in range(40):
            if jm._active_job_id is None:
                break
            await asyncio.sleep(0.02)
        assert db.get_job(j_cancel_net["id"])["status"] == "canceled"
        assert interrupt_hits == 2
        assert any("request failed while canceling job" in r.message and j_cancel_net["id"] in r.message for r in caplog.records)

        # 3c) Cancel during `POST /prompt` in-flight window + slow `/interrupt`: sends `/interrupt` once after admit,
        #     and holds `_active_job_id` until `/interrupt` finishes so the next job is never killed by a late `/interrupt`!
        #     Also canceling an `"archiving"` job does NOT fire `/interrupt`.
        interrupt_mode = "ok"
        prompt_gate = asyncio.Event()
        interrupt_gate = asyncio.Event()
        j_inflight = await jm.enqueue_prompt(
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            profile_id="qwen-image",
            client_prompt_id="00000000-0000-0000-0000-000000000006",
        )
        await asyncio.wait_for(prompt_entered.wait(), timeout=2.0)
        await jm.cancel_job(j_inflight["id"])
        assert interrupt_hits == 2  # deferred until POST /prompt completes
        prompt_gate.set()
        await asyncio.wait_for(interrupt_entered.wait(), timeout=2.0)
        assert interrupt_hits == 3
        assert jm._active_job_id == j_inflight["id"]  # slot held while /interrupt is still in flight!
        interrupt_gate.set()
        for _ in range(40):
            if jm._active_job_id is None:
                break
            await asyncio.sleep(0.02)
        assert jm._active_job_id is None

        j_arch = db.create_job(
            client_prompt_id="00000000-0000-0000-0000-000000000007",
            profile_id="qwen-image",
            prompt_json={"9": {"class_type": "SaveImage", "inputs": {}}},
            status="archiving",
        )
        await jm.cancel_job(j_arch["id"])
        assert interrupt_hits == 3  # archiving cancel must NOT send global /interrupt
    finally:
        await jm.wait_stopped()
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await proxy.close()
        await runner.cleanup()

