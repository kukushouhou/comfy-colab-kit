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


def test_prepare_controlnet_workflow_attaches_ref_image():
    import yaml

    profile_dir = ROOT / "profiles/examples/minimax-h3-video"
    profile_data = yaml.safe_load((profile_dir / "profile.yaml").read_text())
    wf_cfg = next(w for w in profile_data["workflows"] if w["id"] == "h3-controlnet")
    wf = {
        "id": wf_cfg["id"],
        "format": "json",
        "overrides": list(wf_cfg.get("overrides") or []),
        "app_inputs": [list(x) for x in wf_cfg["app"]["inputs"]],
        "app_outputs": list(wf_cfg["app"]["outputs"]),
    }
    orig_app_inputs = [list(x) for x in wf["app_inputs"]]
    raw = (profile_dir / wf_cfg["file"]).read_bytes()

    g = setup.prepare_workflow(wf, raw, "app")

    # Caller's wf dict/app_inputs must not be mutated in-place
    assert wf["app_inputs"] == orig_app_inputs

    nodes_by_id = {n["id"]: n for n in g["nodes"]}
    ref_node = nodes_by_id[136]
    assert ref_node["type"] == "MiniMaxH3ReferenceToVideo"
    ref_slot_idx, ref_slot = next(
        (i, s) for i, s in enumerate(ref_node["inputs"]) if s.get("name") == "ref_images.ref_image_0"
    )
    new_lid = ref_slot["link"]
    assert isinstance(new_lid, int) and new_lid == g["last_link_id"]

    link_entry = next(l for l in g["links"] if l and l[0] == new_lid)
    new_nid = link_entry[1]
    assert link_entry == [new_lid, new_nid, 0, 136, ref_slot_idx, "IMAGE"]
    assert new_nid == g["last_node_id"]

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
    assert load_node["widgets_values"] == ["example.png", "image"]
    assert load_node["outputs"][0]["links"] == [new_lid]
    assert any(
        s.get("widget", {}).get("name") == "image" and s.get("label") == "参考角色图 (Reference Character)"
        for s in load_node.get("inputs", [])
    )

    linear_inputs = g["extra"]["linearData"]["inputs"]
    assert [new_nid, "image"] in linear_inputs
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
    assert by_id[5]["widgets_values"][0] == "minimax_h3_video_vae_fp16.safetensors"
    assert by_id[3]["widgets_values"][0] == "Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors"
    assert by_id[13]["mode"] == 4
    assert all("widgets" not in n for n in g["nodes"])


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
    assert slot_61["label"] == "提示词增强"
    assert slot_61["widget"] == {"name": "value"}

    # Node 43 is PrimitiveStringMultiline: backing slot stays STRING
    slot_43 = next(s for s in by_id[43]["inputs"] if s.get("name") == "value")
    assert slot_43["type"] == "STRING"
    assert slot_43["label"] == "提示词"

    # Node 56 (ResizeImageMaskNode) resize_type.megapixels MUST stay FLOAT (not INT even though default is 4)
    slot_56 = next(s for s in by_id[56]["inputs"] if s.get("name") == "resize_type.megapixels")
    assert slot_56["type"] == "FLOAT"

    # Node 45 (LoadImage) image filename picker slot MUST be COMBO (not STRING or IMAGE tensor link)
    slot_45 = next(s for s in by_id[45]["inputs"] if s.get("name") == "image")
    assert slot_45["type"] == "COMBO"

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


