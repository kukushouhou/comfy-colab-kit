"""Exercise the Colab graph installer with real plans and local Comfy-Org templates."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from gate.config import Settings
from gate.plan import build_fetch_plan
from gate.profiles import load_profile
from packages.colab import setup


PROFILE = Path(__file__).resolve().parents[1] / "profiles/examples/hunyuan-video"
SETTINGS = Settings.from_env({"AUTH_DISABLED": "true"})


@pytest.fixture(scope="module")
def profile():
    return load_profile(PROFILE)


def _lora_input(task):
    """Emulate only the URL-only template's relevant differences, without fetching or vendoring it."""
    graph = json.loads((PROFILE / f"workflows/official_video_hunyuan_video_1.5_720p_{task}.json").read_bytes())
    nodes = {n["id"]: n for n in graph["nodes"]}
    links = {link[0]: link for link in graph["links"]}
    t2v = task == "t2v"
    lora = 148 if t2v else 142
    upstream = nodes[105]["inputs"][0]["link"]
    after = graph["last_link_id"] + 1
    links[upstream][3] = lora
    graph["nodes"].append({
        "id": lora, "type": "LoraLoaderModelOnly", "mode": 0,
        "inputs": [{"name": "model", "type": "MODEL", "link": upstream}],
        "outputs": [{"name": "MODEL", "type": "MODEL", "links": [after]}],
        "widgets_values": ["placeholder.safetensors", 0.5],
    })
    graph["links"].append([after, lora, 0, 105, 0, "MODEL"])
    nodes[105]["inputs"][0]["link"] = after
    graph.update(last_node_id=lora, last_link_id=after)
    nodes[124 if t2v else 78]["widgets_values"][2] = 61
    nodes[104]["widgets_values"][0] = nodes[104]["widgets_values"][0].replace(" (15.51 GB)", "")
    if not t2v:
        nodes[80]["widgets_values"][0] = "ai-server-2.png"
    image = nodes[101]["inputs"][0]["link"]
    nodes[8]["outputs"][0]["links"] = []
    nodes[120]["mode"] = 0
    nodes[120]["outputs"][0]["links"] = [image]
    links[image][1] = 120
    return json.dumps(graph).encode()


def _check_connections(graph, nodes):
    edges = {link[0]: link for link in graph["links"]}
    assert len(edges) == len(graph["links"])
    for lid, src, out, dst, slot, _ in graph["links"]:
        assert nodes[src]["outputs"][out]["links"].count(lid) == 1
        assert nodes[dst]["inputs"][slot]["link"] == lid
    for nid, node in nodes.items():
        for i, output in enumerate(node["outputs"]):
            for lid in output.get("links") or []:
                assert edges[lid][1:3] == [nid, i]
        for i, inp in enumerate(node["inputs"]):
            if inp.get("link") is not None:
                assert edges[inp["link"]][3:5] == [nid, i]
    return edges


@pytest.mark.parametrize("task", ["t2v", "i2v"])
@pytest.mark.parametrize("resolution,suffix,gpu", [
    ("480p", "-fast", "L4"), ("720p", "-fast", "L4"), ("720p", "-fine", "L4"),
    ("720p", "-lora", "L4"), ("720p", "", "L4"), ("720p", "", "A100"),
])
def test_hunyuan_graph_and_app_follow_the_fetch_plan(monkeypatch, profile, task, resolution, suffix, gpu):
    wid = f"hy15-{resolution}-{task}{suffix}"
    plan = build_fetch_plan(profile, SETTINGS, [wid], gpu)
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    spec = wf["hy15"]
    t2v = task == "t2v"
    lora = suffix == "-lora" or (resolution == "480p" and t2v)
    assert bool(spec["lora"]) == lora
    raw = _lora_input(task) if lora else wf["inline"].encode()
    original = {n["id"]: n for n in json.loads(raw)["nodes"]}
    graph = setup.prepare_workflow(wf, raw, "app")
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes.keys() == original.keys()
    assert all("widgets" not in n for n in nodes.values())
    edges = _check_connections(graph, nodes)

    def incoming(nid, slot=0):
        return edges[nodes[nid]["inputs"][slot]["link"]][1]

    weight, = [m for m in plan["models"] if m["dest"].startswith("diffusion_models/")]
    assert nodes[12]["widgets_values"] == [weight["dest"].split("/")[-1], "default"]
    assert nodes[12]["properties"]["models"] == [
        {"name": spec["model"], "directory": "diffusion_models", "url": weight["url"]}
    ]
    before = original[104]["widgets_values"][0]
    after = nodes[104]["widgets_values"][0]
    old = original[12]["widgets_values"][0]
    if spec["model"] == old:
        assert after == before
    else:
        link = f"- [{spec['model']}]({weight['url']})"
        if not lora:
            link += f" ({weight['size_gb']} GB)"
        assert link in after.splitlines()
        assert old not in after
        assert after.splitlines() == [
            link if line.startswith(f"- [{old}]") else line.replace(old, spec["model"])
            for line in before.splitlines()
        ]
    latent, seed, sampler = (124, 129, 130) if t2v else (78, 127, 128)
    scheduler, guider, shift = (128, 131, 132) if t2v else (126, 129, 130)
    assert nodes[latent]["widgets_values"] == [spec["width"], spec["height"], 121, 1]
    assert nodes[101]["widgets_values"] == [24]
    assert nodes[seed]["widgets_values"][1] == ("randomize" if suffix else "fixed")
    assert nodes[sampler]["widgets_values"] == ["euler"]
    assert nodes[scheduler]["widgets_values"] == ["simple", spec["steps"], 1]
    assert nodes[guider]["widgets_values"] == [spec["cfg"]]
    assert nodes[shift]["widgets_values"] == [spec["shift"]]
    assert incoming(scheduler) == incoming(guider) == shift
    assert incoming(shift) == 105
    assert nodes[105]["mode"] == (0 if resolution == "720p" and suffix == "-fast" else 4)
    assert nodes[105]["widgets_values"] == [0.2, 0.15, 0.95, False]
    assert graph["extra"]["kit_hy15"] == wid
    cache_note = nodes[121]["widgets_values"][0]
    assert "Ctrl+B" not in cache_note
    assert ("默认开启 EasyCache" if spec["cache"] else "默认关闭 EasyCache") in cache_note
    steps_note = nodes[122]["widgets_values"][0]
    assert steps_note.startswith(f"此工作流默认采样 {spec['steps']} 步。")
    assert "20 steps" not in steps_note
    assert steps_note.endswith(original[122]["widgets_values"][0].split("\n\n", 1)[1])
    # In particular, the second EasyCache, scheduler and guider(s) must remain bypassed.
    for nid, before in original.items():
        if before["mode"] == 4 and nid != 105:
            assert nodes[nid] == before
    if lora:
        lid = 148 if t2v else 142
        assert incoming(105) == lid and incoming(lid) == 12
        assert nodes[lid]["mode"] == 0
        assert nodes[lid]["widgets_values"] == [spec["lora"], 1.0]
        assert incoming(101) == 120
        assert nodes[120]["widgets_values"] == [512, 64, 4096, 8]
    else:
        assert incoming(105) == 12 and incoming(101) == 8
    app = graph["extra"]["linearData"]
    assert graph["extra"]["linearMode"] is True and app["outputs"] == [102]
    assert [44, "text"] in app["inputs"] and [seed, "noise_seed"] in app["inputs"]
    assert ([93, "text"] in app["inputs"]) == (spec["cfg"] != 1)
    assert incoming(guider, 2) == (93 if t2v else 78)
    if not t2v:
        assert incoming(78, 1) == 93 and incoming(78, 3) == 80
        assert [80, "image"] in app["inputs"]
        assert nodes[80]["widgets_values"] == ["video_hunyuan_video_1.5_720p_i2v_input_image.png", "image"]
    # A second pass preserves link IDs and active nodes, including in Graph view.
    again = setup.prepare_workflow(wf, json.dumps(graph).encode(), "graph")
    assert again["extra"]["linearMode"] is False
    assert again["links"] == graph["links"] and again["nodes"] == graph["nodes"]


def test_explicit_and_gpu_overrides_take_precedence(monkeypatch, profile):
    wid = "hy15-720p-t2v-fast"
    custom = replace(profile.workflows[wid], overrides=(
        {"node": 124, "widget_index": 2, "value": 81},
        {"node": 128, "widget_index": 1, "value": 32},
        {"node": 129, "widget_index": 1, "value": "fixed"},
        {"node": 105, "widget_index": 3, "value": True},
    ), overrides_by_gpu={"L4": (
        {"node": 124, "widget_index": 2, "value": 49},
        {"node": 128, "widget_index": 1, "value": 24},
        {"node": 131, "widget_index": 0, "value": 1},
    )})
    updated = replace(profile, workflows={**profile.workflows, wid: custom})
    plan = build_fetch_plan(updated, SETTINGS, [wid], "L4")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    assert (wf["hy15"]["frames"], wf["hy15"]["steps"], wf["hy15"]["cfg"]) == (49, 24, 1)
    # Also exercise the installer independently of the catalog's precomputed defaults.
    wf = {**wf, "hy15": {**wf["hy15"], "frames": 121, "steps": 20}}
    graph = setup.prepare_workflow(wf, wf["inline"], "app")
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes[124]["widgets_values"][2] == 49
    assert nodes[128]["widgets_values"][1] == 24
    assert "默认采样 24 步" in nodes[122]["widgets_values"][0]
    assert nodes[129]["widgets_values"][1] == "fixed"
    assert nodes[105]["widgets_values"][3] is True and nodes[105]["mode"] == 0
    assert nodes[131]["widgets_values"] == [1]
    assert [93, "text"] not in graph["extra"]["linearData"]["inputs"]
    assert nodes[12]["widgets_values"][0] == "hunyuanvideo1.5_720p_t2v_fp16.safetensors"


def test_optional_notes_and_custom_model_metadata(monkeypatch, profile):
    plan = build_fetch_plan(profile, SETTINGS, ["hy15-720p-i2v-fine"], "L4")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    wf["overrides"] = [{"node": 12, "widget_index": 0, "value": "local.safetensors"}]
    source = json.loads(wf["inline"])
    source["nodes"] = [n for n in source["nodes"] if n["id"] not in (121, 122)]
    graph = setup.prepare_workflow(wf, json.dumps(source), "graph")
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert not nodes.keys() & {121, 122}
    assert nodes[12]["widgets_values"][0] == "local.safetensors"
    assert not nodes[12]["properties"]["models"]
    note = nodes[104]["widgets_values"][0]
    assert "- `local.safetensors`" in note
    assert "├── local.safetensors" in note and " (15.51 GB)" not in note
    assert "hunyuanvideo1.5_720p_i2v_fp16.safetensors" not in note
    assert graph["extra"]["kit_hy15"] == wf["id"]
    source = json.loads(wf["inline"])
    next(n for n in source["nodes"] if n["id"] == 121)["type"] = "OtherNote"
    wf["overrides"].append({"node": 122, "widget_index": 0, "value": "Custom instructions"})
    graph = setup.prepare_workflow(wf, json.dumps(source), "graph")
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes[121] == next(n for n in source["nodes"] if n["id"] == 121)
    assert nodes[122]["widgets_values"] == ["Custom instructions"]


def test_same_note_ids_and_types_keep_custom_text(monkeypatch, profile):
    plan = build_fetch_plan(profile, SETTINGS, ["hy15-480p-i2v-fast"], "L4")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    source = json.loads(wf["inline"])
    nodes = {n["id"]: n for n in source["nodes"]}
    old = nodes[12]["widgets_values"][0]
    nodes[104]["widgets_values"] = [f"- [{old}](https://example.org/{old})\nMy reference: {old}"]
    nodes[121]["widgets_values"] = ["EasyCache can speed up this workflow. My custom Ctrl+B instructions."]
    nodes[122]["widgets_values"] = ["My default is 20 steps.\n\n## Original setting from Hunyuan team"]
    graph = setup.prepare_workflow(wf, json.dumps(source), "app")
    updated = {n["id"]: n for n in graph["nodes"]}
    for nid in (104, 121, 122):
        assert updated[nid] == nodes[nid]


def test_model_note_uses_plain_text_without_a_public_url(monkeypatch, profile):
    plan = build_fetch_plan(profile, SETTINGS, ["hy15-480p-i2v-fast"], "L4")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    weight = next(m for m in plan["models"] if m["dest"].startswith("diffusion_models/"))
    weight["url"] = "https://example.org/model?private=1"
    graph = setup.prepare_workflow(wf, wf["inline"], "app")
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert not nodes[12]["properties"]["models"]
    assert f"- `{wf['hy15']['model']}` ({weight['size_gb']} GB)" in nodes[104]["widgets_values"][0]
    assert weight["url"] not in json.dumps(graph)


def test_override_of_original_model_note_is_preserved(monkeypatch, profile):
    plan = build_fetch_plan(profile, SETTINGS, ["hy15-480p-i2v-fast"], "L4")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    note = next(n for n in json.loads(wf["inline"])["nodes"] if n["id"] == 104)["widgets_values"][0]
    wf["overrides"] = [{"node": 104, "widget_index": 0, "value": note}]
    graph = setup.prepare_workflow(wf, wf["inline"], "app")
    assert next(n for n in graph["nodes"] if n["id"] == 104)["widgets_values"] == [note]


def test_optional_lora_install_preserves_default(monkeypatch, tmp_path, profile):
    wid = "hy15-480p-t2v-fast"
    plan = build_fetch_plan(profile, SETTINGS, [wid], "L4")
    monkeypatch.setattr(setup, "PLAN", plan)
    monkeypatch.setattr(setup, "COMFY", str(tmp_path))
    urls = []

    def fetch(url):
        urls.append(url)
        return _lora_input("t2v")

    monkeypatch.setattr(setup, "fetch", fetch)
    default = tmp_path / "default_workflow.json"
    default.write_text("{}")
    setup.install_workflows(update_default=False)
    assert default.read_text() == "{}"
    assert urls == [plan["workflows"][0]["url"]]
    installed = tmp_path / f"user/default/workflows/{wid}.json"
    graph = json.loads(installed.read_bytes())
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes[148]["mode"] == 0 and nodes[124]["widgets_values"][:3] == [848, 480, 121]
    setup.install_workflows(update_default=False)
    assert json.loads(installed.read_bytes()) == graph
    assert default.read_text() == "{}"


def test_workflow_aliases_apply_to_both_rewriting_and_lora_bypass(monkeypatch):
    monkeypatch.setattr(setup, "PLAN", {"models": [{"dest": "vae/v"}], "model_aliases": {"a": "b"}})
    data = json.dumps({"nodes": [
        {"id": 12, "type": "UNETLoader", "widgets_values": ["a"]},
        {"id": 20, "type": "LoraLoaderModelOnly", "mode": 0, "widgets_values": ["b", 1.0]},
    ]}).encode()
    wf = {"id": "other", "format": "json"}
    for extra, name, mode in [({}, "b", 0), ({"model_aliases": {}}, "a", 4), ({"model_aliases": {"a": "c"}}, "c", 4)]:
        loader, lora = setup.prepare_workflow({**wf, **extra}, data, "graph")["nodes"]
        assert loader["widgets_values"] == [name] and lora["mode"] == mode


def test_hunyuan_changes_require_a_plan_and_matching_node_types(monkeypatch, profile):
    plan = build_fetch_plan(profile, SETTINGS, ["hy15-720p-t2v-fast"], "A100")
    monkeypatch.setattr(setup, "PLAN", plan)
    wf, = plan["workflows"]
    graph = json.loads(wf["inline"])
    assert setup.prepare_workflow({"id": "other", "format": "json"}, wf["inline"], "app") == graph
    next(n for n in graph["nodes"] if n["id"] == 105)["type"] = "OtherCache"
    with pytest.raises(RuntimeError, match="EasyCache at #105"):
        setup.prepare_workflow(wf, json.dumps(graph), "app")
