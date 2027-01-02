import copy
import datetime
import json
import re
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml

from gate.config import Settings
from gate.plan import build_plan
from gate.profiles import (
    ProfileError,
    hf_to_https,
    load_all,
    load_profile,
    normalize_yaml_for_schema,
    parse_profile,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = ROOT / "profiles/examples" if (ROOT / "profiles/examples").is_dir() else ROOT / "examples/profiles"
EXAMPLES = sorted(EXAMPLES_DIR.glob("*/profile.yaml"))
ALL = EXAMPLES + sorted((ROOT / "tests/fixtures/profiles").glob("*/profile.yaml"))
SCHEMA_FILE = ROOT / "packages/schemas/profile.schema.json" if (ROOT / "packages/schemas/profile.schema.json").is_file() else ROOT / "schemas/profile.schema.json"
SCHEMA = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


FIXTURES = ROOT / "tests/fixtures/profiles"


def raw(name="moss-image"):
    base = FIXTURES if (FIXTURES / name).is_dir() else EXAMPLES_DIR
    return yaml.safe_load((base / name / "profile.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", ALL, ids=lambda p: p.parent.name)
def test_examples_match_json_schema(path):
    jsonschema.validate(normalize_yaml_for_schema(yaml.safe_load(path.read_text(encoding="utf-8"))), SCHEMA)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.parent.name)
def test_examples_parse(path):
    p = load_profile(path.parent)
    assert p.app_default in p.workflows if p.workflows else p.app_default is None
    assert p.vendor and p.summary()["vendor"] == p.vendor, p.id
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.release_date), p.id
    datetime.date.fromisoformat(p.release_date)
    assert p.summary()["release_date"] == p.release_date, p.id
    for v in p.variants:
        assert v.vendor == p.vendor and v.summary()["vendor"] == v.vendor, v.id
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", v.release_date), v.id
        datetime.date.fromisoformat(v.release_date)
        assert v.summary()["release_date"] == v.release_date, v.id
    for w in p.workflows.values():
        assert w.license and w.app_inputs, w.id
    assert (path.parent / "README.md").is_file() and (path.parent / "workflows/README.md").is_file()


def test_three_example_profiles():
    assert sorted(p.parent.name for p in EXAMPLES) == [
        "flux-klein", "flux-klein-9b", "hunyuan-video", "krea-2",
        "longcat-avatar", "ltx-video", "ltx25-video", "magi2-video",
        "ming-image", "minimax-h3-image", "minimax-h3-video", "moss-image",
        "pan2-video", "qwen-image", "sd-latest", "seedvr2-upscale",
        "sensenova-u1", "wan-ltx-video", "wan22-14b", "z-image",
    ]


def test_moss_profile_contents():
    p = load_profile(EXAMPLES_DIR / "moss-image")
    assert p.app_default == "matlowai-presets"  # SFT bf16 + DeBand LoRAs: best quality on the shared base
    assert p.workflows["matlowai-deband-int8"].optional  # needs its own merged checkpoints -> opt-in
    assert {"akhaliq-4step", "official-t2i", "official-layout", "matlowai-presets"} <= set(p.workflows)
    for wid in ("kijai-4step", "chinoll-edit-single", "chinoll-edit-multi"):
        assert p.workflows[wid].optional, wid
    # link-only items (unclear / GPL licences) are never vendored
    for wid in ("kijai-4step", "chinoll-edit-single", "chinoll-edit-multi"):
        assert p.workflows[wid].url and not p.workflows[wid].file, wid
    assert p.workflows["matlowai-deband-int8"].file == "workflows/matlowai_deband_int8.json"
    assert "--preview-method" in p.comfyui_args
    assert p.comfyui_env["PYTORCH_CUDA_ALLOC_CONF"].startswith("expandable")
    assert isinstance(p.comfyui_settings, dict)
    # every model is pulled from its original public repo, never vendored
    assert all(m.url.startswith(("hf://", "https://")) for m in p.models.values())


def test_hf_url_conversion():
    assert hf_to_https("hf://a/b/x/y.safetensors") == "https://huggingface.co/a/b/resolve/main/x/y.safetensors"
    assert hf_to_https("hf://a/b@v1/y.json") == "https://huggingface.co/a/b/resolve/v1/y.json"


@pytest.mark.parametrize("mutate,msg", [
    (lambda d: d.update(hf_token="x"), "forbidden key"),
    (lambda d: d["models"][0].update(url="https://x.example.com/m.safetensors?token=abc"), "url"),
    (lambda d: d["models"][0].update(dest="../etc/passwd"), "dest"),
    (lambda d: d["models"][0].update(sha256="abc"), "sha256"),
    (lambda d: d["workflows"][0].update(models=["nope"]), "unknown model"),
    (lambda d: d["workflows"][0].update(custom_nodes=["nope"]), "unknown custom node"),
    (lambda d: d["workflows"][0].pop("license"), "license"),
    (lambda d: d.update(app_default="nope"), "app_default"),
    (lambda d: d["comfyui"].update(args=["--port", "9999"]), "managed by the kit"),
    (lambda d: d["comfyui"].update(args=["fast"]), "--flag"),
    (lambda d: d["comfyui"].update(env={"HF_TOKEN": "x"}), "forbidden key"),
    (lambda d: d["comfyui"].update(env={"lower": "x"}), "UPPER_CASE"),
    (lambda d: d["comfyui"].update(settings=["x"]), "mapping"),
    (lambda d: d["models"][0].update(license="hf_" + "a" * 30), "credential"),
])
def test_invalid_profiles(mutate, msg):
    d = copy.deepcopy(raw())
    mutate(d)
    with pytest.raises(ProfileError, match=msg):
        parse_profile(d, EXAMPLES_DIR / "moss-image")


def test_schema_rejects_secret_keys_too():
    d = copy.deepcopy(raw("tiny"))
    d["api_key"] = "x"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(d, SCHEMA)
    d = copy.deepcopy(raw("tiny"))
    d["comfyui"]["env"] = {"HF_TOKEN": "x"}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(d, SCHEMA)


def test_load_all_collects_errors(tmp_path):
    ok, errors = load_all(["tests/fixtures/profiles/tiny", "profiles/examples/qwen-image", str(tmp_path / "missing")], ROOT)
    assert {"tiny", "qwen-image"} <= set(ok) and len(errors) == 1


def test_plan_contains_comfy_passthrough_and_dedups_models():
    p = load_profile(EXAMPLES_DIR / "moss-image")
    s = Settings.from_env({"AUTH_DISABLED": "true", "DEFAULT_VIEW": "graph"})
    plan = build_plan(p, s)
    assert plan["comfyui"]["args"] == list(p.comfyui_args)
    assert plan["comfyui"]["settings"] == p.comfyui_settings
    assert plan["default_view"] == "graph"
    ids = [m["id"] for m in plan["models"]]
    assert len(ids) == len(set(ids))
    assert all(m["url"].startswith("https://huggingface.co/") for m in plan["models"])
    assert not any(w["id"] == "kijai-4step" for w in plan["workflows"])  # optional by default
    core = {m["id"] for m in plan["models"] if m["core"]}
    assert {"sft-bf16", "te-int8", "vae", "deband-l37-41", "akhaliq-4step-v2"} <= core
    assert all(m["core"] for m in plan["models"])  # nothing non-core is downloaded unless asked for
    assert "chinoll-edit-patch" not in {m["id"] for m in plan["models"]}  # optional workflow weights stay deferred
    assert plan["on_demand"] == {}
    assert [n["id"] for n in plan["custom_nodes"]] == ["moss-image-edit"]  # Python node plugin pre-installed before ComfyUI starts
    assert build_plan(p, s, [])["custom_nodes"] == plan["custom_nodes"]  # empty workflow list matches None default boot
    assert plan["model_aliases"]["qwen3.5_9b_w4a8_gptq.safetensors"] == "qwen3.5_9b_int8_convrot.safetensors"
    assert plan["model_aliases"]["darask0_moss_sft_4step_dmad_lora.safetensors"] == "moss_image_sft_4step_v2.0.safetensors"
    plan2 = build_plan(p, s, ["kijai-4step"])
    assert {w["id"] for w in plan2["workflows"]} == {"kijai-4step", "matlowai-presets"}
    assert "kijai-4step-v2" in {m["id"] for m in plan2["models"]}
    assert plan2["custom_nodes"] == []
    assert plan2["on_demand"] == {}

    fk = load_profile(EXAMPLES_DIR / "flux-klein-9b")
    fk_plan = build_plan(fk, s, actual_accelerator="L4")
    gated_ids = {m["id"] for m in fk_plan["models"] if m.get("gated")}
    assert "flux2-klein-base-9b-fp8" in gated_ids


def test_workflow_file_and_loras(tmp_path):
    d = copy.deepcopy(raw("tiny"))
    (tmp_path / "workflows").mkdir()
    (tmp_path / "workflows/x.json").write_text('{"nodes": []}')
    d["workflows"][0].pop("url")
    d["workflows"][0]["file"] = "workflows/x.json"
    d["workflows"][0]["loras"] = ["hf://owner/repo/style.safetensors"]
    jsonschema.validate(d, SCHEMA)
    p = parse_profile(d, tmp_path)
    w = p.workflows["examples-img2img"]
    assert w.file == "workflows/x.json" and w.loras == ("hf://owner/repo/style.safetensors",)
    plan = build_plan(p, Settings.from_env({"AUTH_DISABLED": "true"}))
    assert plan["workflows"][0]["inline"] == '{"nodes": []}'
    assert plan["workflows"][0]["loras"] == ["https://huggingface.co/owner/repo/resolve/main/style.safetensors"]
    d["workflows"][0]["file"] = "../x.json"
    with pytest.raises(ProfileError, match="under workflows/"):
        parse_profile(d, tmp_path)


def test_scaffold_profile_without_workflows_plans():
    d = copy.deepcopy(raw("tiny"))
    d["workflows"] = []
    d.pop("app_default", None)
    p = parse_profile(d, ROOT)
    assert p.workflows == {} and p.app_default is None
    plan = build_plan(p, Settings.from_env({"AUTH_DISABLED": "true"}))
    assert plan["workflows"] == []


def test_vendored_workflows_match_upstream_hash():
    import hashlib
    for path in EXAMPLES:
        for w in yaml.safe_load(path.read_text(encoding="utf-8"))["workflows"]:
            if "file" in w:
                data = (path.parent / w["file"]).read_bytes().replace(b"\r\n", b"\n")
                assert hashlib.sha256(data).hexdigest() == w["upstream_sha256"], w["id"]
                assert w["license"].lower().startswith(("apache-2.0", "mit")), w["id"]


def test_moss_shares_one_base_and_text_encoder():
    p = load_profile(EXAMPLES_DIR / "moss-image")
    tes = {m for w in p.workflows.values() for m in w.models if p.models[m].dest.startswith("text_encoders/")}
    vaes = {m for w in p.workflows.values() for m in w.models if p.models[m].dest.startswith("vae/")}
    assert tes == {"te-int8"} and vaes == {"vae"}
    bases = {m for w in p.workflows.values() if not w.optional for m in w.models
             if p.models[m].dest.startswith("diffusion_models/")}
    assert bases == {"sft-bf16"}


def test_prefetch_and_requested_workflows_download_in_background():
    import dataclasses
    p = load_profile(EXAMPLES_DIR / "moss-image")
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    wf = dict(p.workflows)
    wf["kijai-4step"] = dataclasses.replace(wf["kijai-4step"], optional=False, prefetch=True)
    plan = build_plan(dataclasses.replace(p, workflows=wf), s)
    m = {x["id"]: x for x in plan["models"]}
    assert m["kijai-4step-v2"]["core"] is False and m["sft-bf16"]["core"] is True
    assert "kijai-4step" not in plan["on_demand"]


def test_fetch_plan_only_lists_requested_models():
    from gate.plan import build_fetch_plan
    p = load_profile(EXAMPLES_DIR / "moss-image")
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    plan = build_fetch_plan(p, s, ["akhaliq-4step"])
    assert plan["fetch_only"] and plan["smoke"] is None
    assert {x["id"] for x in plan["models"]} == {"sft-bf16", "te-int8", "vae", "akhaliq-4step-v2"}
    assert not any(x["core"] for x in plan["models"])
    assert [w["id"] for w in plan["workflows"]] == ["akhaliq-4step"]
    with pytest.raises(ValueError):
        build_fetch_plan(p, s, ["nope"])


H3_IMAGE_SHELF = {
    "dit-nvfp4", "dit-bf16", "q3vl-bf16", "te-heretic-int8", "te-heretic-bf16",
    "pe-2b", "pe-4b", "pe-9b-int8", "pe-9b-bf16", "pe-27b",
    "tail-heretic-bf16", "tail-stock-int8", "tail-instruct-bf16", "tail-instruct-int8", "tail-instruct-nvfp4",
}
H3_VIDEO_SHELF = {
    "te-heretic-int8", "te-heretic-bf16", "q3vl-bf16",
    "dit-fl2va-pruned-fp8", "dit-ref2va-pruned-fp8", "dit-fl2va-pruned-int8", "dit-ref2va-pruned-int8",
    "dit-fl2va-pruned-bf16", "dit-ref2va-pruned-bf16",
    "dit-triprism-w4a8", "dit-triprism-h3tiny-w4a8",
    "lora-fl2v-turbo-8step", "lora-fl2v-turbo-4step-768p", "lora-pika-fl2va", "lora-pika-ref2va",
    "fun-controlnet-union-2-0-bf16",
}


def test_h3_optional_shelf_declared_and_default_free():
    img = load_profile(EXAMPLES_DIR / "minimax-h3-image")
    vid = load_profile(EXAMPLES_DIR / "minimax-h3-video")
    # key shelf entries with their verified upstream LFS hashes / GiB sizes
    for mid, sha in {
        "dit-nvfp4": "62006e3974873e34e6f80f8fffad67e28843afe9d62a2aa93403bbf530797506",
        "te-heretic-int8": "d84547412144b7c50a6ec77437a889b869d3ace88da77ef1775d3d2a4901c192",
        "te-heretic-bf16": "bbcd92a732e911cfafd86960e0e26aacc6efe949e02f16a9641f201c62984860",
        "pe-27b": "296e29695661323009f220a52eef0f58e981400b4c324fc8e8a19f46cdbf0fac",
        "tail-heretic-bf16": "dac2060bfe1c3a8919878d5a316ca6511e8e6f77db6cd134491ab87b1b39ab83",
    }.items():
        m = img.models[mid]
        assert m.sha256 == sha and m.size_gb and not m.core, mid
    for mid, sha in {
        "dit-triprism-w4a8": "ec237d8f0ea5966a31491604b5f581ffc4dcfb9300f0934e5b30299f87fcc011",
        "dit-ref2va-pruned-bf16": "37c0da793e20ca735272ec2be655f08a2e10f97a3ec8fdfb40f5b39a736ed6fe",
    }.items():
        m = vid.models[mid]
        assert m.sha256 == sha and m.size_gb and not m.core, mid
    for mid, gb in {"te-heretic-int8": 24.55, "pe-2b": 4.24, "tail-instruct-nvfp4": 5.03}.items():
        assert img.models[mid].size_gb == gb, mid
    for mid, gb in {"dit-fl2va-pruned-fp8": 19.52, "dit-triprism-h3tiny-w4a8": 10.12}.items():
        assert vid.models[mid].size_gb == gb, mid
    # a plain wake — on any tier — never downloads a shelf entry
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    for p, shelf in ((img, H3_IMAGE_SHELF), (vid, H3_VIDEO_SHELF)):
        for accel in (None, "L4", "A100", "G4", "H100"):
            plan = build_plan(p, s, actual_accelerator=accel)
            ids = {m["id"] for m in plan["models"]}
            assert not ids & shelf, (p.id, accel, ids & shelf)
            for wf_ids in plan["on_demand"].values():
                assert not set(wf_ids) & shelf, (p.id, accel)
        assert p.wake_size_gb() == p.total_size_gb([p.app_default])  # shelf never inflates wake size
    assert img.wake_size_gb() == 44.9
    assert vid.wake_size_gb() == 42.98
    # the proven per-GPU fallback keeps working with the shelf present and ships dual INT8 decoders
    plan_l4 = build_plan(vid, s, actual_accelerator="L4")
    assert {"dit-triprism-w6a8", "sol-vae-int8", "video-vae-int8"} <= {m["id"] for m in plan_l4["models"]}

    # wan-ltx-video must not force --highvram on 24 GB L4
    wan = load_profile(EXAMPLES_DIR / "wan-ltx-video")
    assert "--highvram" not in wan.comfyui_args

    # every minimax-h3-video workflow exposes vae_name in app_inputs for per-run multi-version selection
    for wid, wf in vid.workflows.items():
        assert any(len(inp) >= 2 and inp[1] == "vae_name" for inp in wf.app_inputs), wid


def test_h3_shelf_alias_switch_activates_per_gpu():
    import dataclasses
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    img = load_profile(EXAMPLES_DIR / "minimax-h3-image")
    img2 = dataclasses.replace(img, model_aliases_by_gpu={
        "L4": {
            "qwen3.5_9b_w4a8_gptq.safetensors": "pe-27b",
            "qwen3vl_32b_minimax_h3_int8_convrot.safetensors": "te-heretic-int8",
        },
    })
    plan = build_plan(img2, s, actual_accelerator="L4")
    ids = {m["id"] for m in plan["models"]}
    assert {"pe-27b", "te-heretic-int8"} <= ids
    assert "pe-gptq" not in ids and "q3vl-int8" not in ids
    assert plan["model_aliases"]["qwen3.5_9b_w4a8_gptq.safetensors"] == "qwen3.8_27b_minimax_h3_image_pe_w4a8_gptq.safetensors"
    assert plan["model_aliases"]["qwen3vl_32b_minimax_h3_int8_convrot.safetensors"] == "qwen3vl_32b_h3_ultra_uncensored_heretic_int8_convrot.safetensors"
    assert {"pe-27b", "te-heretic-int8"} <= {m["id"] for m in plan["models"] if m["core"]}  # fetched at T0
    # an unmodified wake on the same profile copy keeps stock defaults
    assert "pe-27b" not in {m["id"] for m in build_plan(img, s, actual_accelerator="L4")["models"]}

    vid = load_profile(EXAMPLES_DIR / "minimax-h3-video")
    te_lines = {
        "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors": "te-heretic-int8",
        "qwen3vl_32b_minimax_h3_int4_convrot.safetensors": "te-heretic-int8",
    }
    vid2 = dataclasses.replace(vid, model_aliases_by_gpu={**vid.model_aliases_by_gpu, "A100": dict(te_lines)})
    plan_a100 = build_plan(vid2, s, actual_accelerator="A100")
    ids_a100 = {m["id"] for m in plan_a100["models"]}
    assert "te-heretic-int8" in ids_a100 and "q3vl-nvfp4" not in ids_a100
    assert plan_a100["model_aliases"]["qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"] == "qwen3vl_32b_h3_ultra_uncensored_heretic_int8_convrot.safetensors"
    assert plan_a100["model_aliases"]["qwen3vl_32b_minimax_h3_int4_convrot.safetensors"] == "qwen3vl_32b_h3_ultra_uncensored_heretic_int8_convrot.safetensors"
    # tiers without the block stay on stock defaults
    assert "te-heretic-int8" not in {m["id"] for m in build_plan(vid, s, actual_accelerator="A100")["models"]}


def test_qwen_and_moss_shelf_declared_and_default_free():
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    qw = load_profile(EXAMPLES_DIR / "qwen-image")
    mo = load_profile(EXAMPLES_DIR / "moss-image")
    assert qw.models["pe-t2i-w4a8"].size_gb == 6.26 and qw.models["q3vl-8b-bf16"].size_gb == 16.33
    assert mo.models["te-w4a8"].size_gb == 6.84 and mo.models["te-bf16"].size_gb == 17.98
    shelf_q = {"pe-t2i-w4a8", "pe-i2i-w4a8", "q3vl-8b-w4a8", "q3vl-8b-bf16", "q21-omni-int8"}
    shelf_m = {"te-w4a8", "te-bf16", "te-heretic-w4a8"}
    for accel in (None, "L4"):
        assert not {m["id"] for m in build_plan(qw, s, actual_accelerator=accel)["models"]} & shelf_q
        assert not {m["id"] for m in build_plan(mo, s, actual_accelerator=accel)["models"]} & shelf_m
    assert qw.wake_size_gb() == 26.76
    assert mo.wake_size_gb() == 24.89


def test_variants_expand_into_first_class_profiles_and_plans():
    s = Settings.from_env({"AUTH_DISABLED": "true"})
    ok, errors = load_all(s.profiles, ROOT)
    assert not errors
    expected_variants = {
        "minimax-h3-image-int8": ("MiniMax-H3-Image", "INT8", 62.01, {"dit-int8", "q3vl-int8", "pe-27b", "h3-vae"}),
        "minimax-h3-image-nvfp4": ("MiniMax-H3-Image", "NVFP4", 54.15, {"dit-nvfp4", "q3vl-int8", "pe-27b", "h3-vae"}),
        "minimax-h3-image-bf16": ("MiniMax-H3-Image", "BF16", 102.63, {"dit-bf16", "q3vl-bf16", "pe-27b", "h3-vae"}),
        "minimax-h3-image-heretic-w4a8": ("MiniMax-H3-Image", "W4A8", 44.17, {"dit-w4a8", "te-heretic-int8", "pe-heretic-9b", "h3-vae"}),
        "minimax-h3-image-heretic-int8": ("MiniMax-H3-Image", "INT8", 61.85, {"dit-int8", "te-heretic-int8", "pe-heretic-27b", "h3-vae"}),
        "minimax-h3-image-heretic-nvfp4": ("MiniMax-H3-Image", "NVFP4", 53.99, {"dit-nvfp4", "te-heretic-int8", "pe-heretic-27b", "h3-vae"}),
        "minimax-h3-image-heretic-bf16": ("MiniMax-H3-Image", "BF16", 103.2, {"dit-bf16", "te-heretic-bf16", "pe-heretic-27b", "h3-vae"}),
        "minimax-h3-video-w4a8": ("MiniMax-H3-Video", "W4A8", 31.4, {"dit-triprism-w4a8", "q3vl-nvfp4", "sol-vae-int8", "video-vae-int8", "audio-vae"}),
        "minimax-h3-video-heretic-w4a8": ("MiniMax-H3-Video", "W4A8", 41.34, {"dit-triprism-w4a8", "te-heretic-int8", "sol-vae-int8", "video-vae-int8", "audio-vae"}),
        "minimax-h3-video-heretic": ("MiniMax-H3-Video", "INT8", 52.92, {"dit-triprism-int8", "te-heretic-int8", "sol-vae-fp16", "video-vae-fp16", "audio-vae"}),
        "minimax-h3-video-heretic-bf16": ("MiniMax-H3-Video", "BF16", 76.34, {"dit-triprism-int8", "te-heretic-bf16", "sol-vae-fp16", "video-vae-fp16", "audio-vae"}),
        "minimax-h3-video-singularity-v3": ("MiniMax-H3-Video", "INT8", 42.9, {"dit-singularity-v3-int8", "q3vl-nvfp4", "sol-vae-fp16", "video-vae-fp16", "audio-vae"}),
        "minimax-h3-video-singularity-v3-heretic": ("MiniMax-H3-Video", "INT8", 52.84, {"dit-singularity-v3-int8", "te-heretic-int8", "sol-vae-fp16", "video-vae-fp16", "audio-vae"}),
        "moss-image-w4a8": ("MOSS-Image", "W4A8", 21.98, {"sft-bf16", "te-w4a8", "vae", "deband-l37-41", "deband-l32-36", "lodestones-8step-as-lora", "akhaliq-4step-v2"}),
        "moss-image-bf16-full": ("MOSS-Image", "BF16", 33.12, {"sft-bf16", "te-bf16", "vae", "deband-l37-41", "deband-l32-36", "lodestones-8step-as-lora", "akhaliq-4step-v2"}),
        "moss-image-heretic": ("MOSS-Image", "W4A8", 21.98, {"sft-bf16", "te-heretic-w4a8", "vae", "deband-l37-41", "deband-l32-36", "lodestones-8step-as-lora", "akhaliq-4step-v2"}),
        "qwen-image-w4a8": ("Qwen-Image 2.1", "W4A8", 20.08, {"q21-turbo-int8", "q3vl-8b-w4a8", "pe-t2i-w4a8", "q21-vae"}),
        "qwen-image-bf16": ("Qwen-Image 2.1", "BF16", 33.74, {"q21-turbo-int8", "q3vl-8b-bf16", "pe-t2i", "q21-vae"}),
        "qwen-image-uncensored": ("Qwen-Image 2.1", "INT8", 26.26, {"q21-omni-int8", "q3vl-te", "pe-t2i", "q21-vae"}),
        "wan22-14b-fp16": ("Wan 2.2", "FP16", 66.35, {"wan22-i2v-high-fp16", "wan22-i2v-low-fp16", "wan22-i2v-lora-high", "wan22-i2v-lora-low", "umt5-xxl-fp16", "wan21-vae"}),
        "ltx-video-heretic": ("LTX-2.3", "FP8", 40.01, {"ltx23-dev-fp8", "ltx23-distilled-lora", "ltx23-spatial-upscaler", "gemma3-12b-fp4", "gemma-heretic-lora"}),
        "ltx-video-bf16": ("LTX-2.3", "BF16", 69.76, {"ltx23-dev-bf16", "ltx23-distilled-lora", "ltx23-spatial-upscaler", "gemma3-12b-bf16", "gemma-abliterated-lora"}),
        "ltx25-video-heretic": ("LTX-2.5", "INT8", 39.73, {"ltx25-uncensored-int8", "ltx25-gemma4-12b-uncensored-int8", "gemma4-e2b-int8", "ltx25-video-vae", "ltx25-audio-vae", "ltx25-spatial-upscaler"}),
        "ltx25-video-nvfp4": ("LTX-2.5", "NVFP4", 39.24, {"ltx25-distilled-nvfp4", "ltx25-gemma4-12b-int8", "gemma4-e2b-int8", "ltx25-video-vae", "ltx25-audio-vae", "ltx25-spatial-upscaler"}),
        "ltx25-video-bf16": ("LTX-2.5", "BF16", 71.07, {"ltx25-distilled-bf16", "ltx25-gemma4-12b-bf16", "gemma4-e2b-int8", "ltx25-video-vae", "ltx25-audio-vae", "ltx25-spatial-upscaler"}),
        "hunyuan-video-fp8": ("HunyuanVideo 1.5", "FP8", 19.26, {"hy15-480p-t2v-fp8", "qwen25-vl-7b-fp8", "byt5-small-fp16", "hy15-vae-fp16"}),
        "flux-klein-9b-bf16": ("FLUX.2 Klein", "BF16", 32.48, {"flux2-klein-base-9b-bf16", "flux2-vae", "qwen3-8b-bf16"}),
        "flux-klein-9b-heretic": ("FLUX.2 Klein", "BF16", 32.48, {"flux2-klein-base-9b-bf16", "flux2-vae", "qwen3-8b-uncensored"}),
        "krea-2-nvfp4": ("Krea-2", "NVFP4", 12.35, {"krea2-lora-darkbrush", "krea2-turbo-nvfp4", "qwen-image-vae", "qwen3vl-4b-int8"}),
        "krea-2-bf16": ("Krea-2", "BF16", 33.43, {"krea2-lora-darkbrush", "krea2-turbo-bf16", "qwen-image-vae", "qwen3vl-4b-bf16"}),
        "krea-2-uncensored": ("Krea-2", "INT8", 17.75, {"krea2-lora-darkbrush", "krea2-noct-int8", "qwen-image-vae", "qwen3vl-4b-abliterated"}),
        "z-image-bf16": ("Z-Image", "BF16", 19.26, {"flux-ae", "qwen3-4b-bf16", "z-image-turbo-bf16"}),
        "sensenova-u1-bf16": ("SenseNova-U1", "BF16", 42.51, {"sensenova-pe-t2i-int8", "sensenova-u16-8step-lora", "sensenova-u16-bf16"}),
        "ming-image-bf16": ("Ming-Image", "BF16", 45.97, {"ming-design-bf16", "ming-ling-mini-int8", "ming-vae-bf16", "qwen38-27b-w4a8"}),
        "seedvr2-upscale-7b": ("SeedVR2", "INT8", 8.23, {"seedvr2-7b-int8", "seedvr2-ema-vae"}),
        "seedvr2-upscale-7b-fp16": ("SeedVR2", "FP16", 15.82, {"seedvr2-7b-fp16", "seedvr2-ema-vae"}),
        "magi2-video-qtip2": (
            "MAGI-2", "QTIP-2", 146.01,
            {
                "magi2-qtip-2bit", "magi2-audio-stats", "magi2-te-qwen35-27b",
                "qwen35-27b-config", "qwen35-27b-tokenizer", "qwen35-27b-tokenizer-cfg",
                "qwen35-27b-vocab", "qwen35-27b-merges", "qwen35-27b-chat-template",
                "qwen35-27b-gen-cfg", "qwen35-27b-preproc", "qwen35-27b-vid-preproc",
                "magi2-turbo-vae", "magi2-turbo-vae-cfg", "magi2-ear-vae",
                "magi2-ear-vae-cfg", "magi2-ear-vae-model-cfg", "magi2-ear-vae-v2-cfg",
                "magi2-dmd2-lora",
            },
        ),
    }
    for vid, (fam, quant, wake_gb, expected_core_ids) in expected_variants.items():
        assert vid in ok, vid
        vp = ok[vid]
        assert vp.family == fam and vp.quant == quant
        assert vp.wake_size_gb() == wake_gb
        plan = build_plan(vp, s, actual_accelerator=vp.accelerator)
        assert {m["id"] for m in plan["models"] if m["core"]} == expected_core_ids, vid
        # Ensure zero self-alias loops AND zero 2-hop alias chains across primary and all fallback GPUs
        for accel in (vp.accelerator, *vp.fallback_accelerators):
            fplan = build_plan(vp, s, actual_accelerator=accel)
            for src_fname, dst_fname in fplan["model_aliases"].items():
                assert src_fname != dst_fname, (vid, accel, src_fname)
                assert dst_fname not in fplan["model_aliases"], (vid, accel, src_fname, dst_fname)

    # Verify minimax-h3-video-heretic on L4 fallback cleanly resolves both INT8 decoders (no fp16<->int8 cycle)
    p_vid_heretic_l4 = build_plan(ok["minimax-h3-video-heretic"], s, actual_accelerator="L4")
    assert {m["id"] for m in p_vid_heretic_l4["models"]} == {
        "dit-triprism-w6a8", "te-heretic-int8", "sol-vae-int8", "video-vae-int8", "audio-vae",
    }
    assert "minimax_h3_video_vae_int8_convrot.safetensors" not in p_vid_heretic_l4["model_aliases"]
    assert p_vid_heretic_l4["model_aliases"]["minimax_h3_sol_vae_fp16.safetensors"] == "minimax_h3_sol_vae_int8_convrot.safetensors"
    assert p_vid_heretic_l4["model_aliases"]["minimax_h3_video_vae_fp16.safetensors"] == "minimax_h3_video_vae_int8_convrot.safetensors"

    # Verify alias targets on key variants rewrite upstream workflow loader filenames
    p_h3_bf16 = build_plan(ok["minimax-h3-image-heretic-bf16"], s, actual_accelerator="G4")
    assert p_h3_bf16["model_aliases"]["minimax_h3_image_pruned_int8_convrot.safetensors"] == "minimax_h3_image_pruned_bf16.safetensors"
    assert p_h3_bf16["model_aliases"]["qwen3vl_32b_minimax_h3_int8_convrot.safetensors"] == "qwen3vl_32b_h3_ultra_uncensored_heretic_bf16.safetensors"
    assert p_h3_bf16["model_aliases"]["qwen3.5_9b_w4a8_gptq.safetensors"] == "qwen3.8_27b_uncensored_heretic_w4a8_convrot_v2.safetensors"

    # Verify moss-image-w4a8 rewrites all three upstream TE filenames without looping
    p_moss_w4 = build_plan(ok["moss-image-w4a8"], s, actual_accelerator="L4")
    assert p_moss_w4["model_aliases"]["qwen3.5_9b_int8_convrot.safetensors"] == "qwen3.5_9b_w4a8_gptq.safetensors"
    assert p_moss_w4["model_aliases"]["qwen3.5_9b_bf16.safetensors"] == "qwen3.5_9b_w4a8_gptq.safetensors"

    # Verify minimax-h3-video-w4a8 stays on W4A8 on L4 (does not revert to w6a8) and retains both INT8 decoders even with custom GPU aliases
    import dataclasses
    p_vid_w4 = build_plan(ok["minimax-h3-video-w4a8"], s, actual_accelerator="L4")
    assert "dit-triprism-w4a8" in {m["id"] for m in p_vid_w4["models"]}
    assert "dit-triprism-w6a8" not in {m["id"] for m in p_vid_w4["models"]}
    assert "minimax_h3_video_vae_int8_convrot.safetensors" not in p_vid_w4["model_aliases"]
    w4_custom = dataclasses.replace(ok["minimax-h3-video-w4a8"], model_aliases_by_gpu={
        "L4": {"qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors": "te-heretic-int8"},
    })
    assert {"sol-vae-int8", "video-vae-int8", "te-heretic-int8"} <= {
        m["id"] for m in build_plan(w4_custom, s, actual_accelerator="L4")["models"]
    }

    # Verify invalid variant definitions are rejected by parse_profile
    d_dup = copy.deepcopy(raw("tiny"))
    d_dup["variants"] = [{"id": "tiny", "title": "Dup"}]
    with pytest.raises(ProfileError, match="duplicate profile id"):
        parse_profile(d_dup, FIXTURES / "tiny")

    d_bad_map = copy.deepcopy(raw("tiny"))
    d_bad_map["variants"] = [{"id": "tiny-alt", "title": "Alt", "models_map": {"nope": "sd"}}]
    with pytest.raises(ProfileError, match="unknown base model"):
        parse_profile(d_bad_map, FIXTURES / "tiny")


def test_profile_tags_and_workflow_short_title():
    # Built-in realistic video profile exposes tags and variants inherit them
    vid = load_profile(EXAMPLES_DIR / "minimax-h3-video")
    assert vid.tags == ("偏写实",)
    assert vid.summary()["tags"] == ["偏写实"]
    assert all(v.tags == ("偏写实",) for v in vid.variants)

    # Custom profile tags inheritance, explicit override, empty override, and workflow short_title
    d = copy.deepcopy(raw("tiny"))
    d["tags"] = [" 偏写实 ", "偏写实", "卡通/二次元"]
    d["workflows"][0]["short_title"] = "示例改图"
    d["variants"] = [
        {"id": "tiny-inherit", "title": "Tiny Inherit"},
        {"id": "tiny-override", "title": "Tiny Override", "tags": ["卡通/二次元"]},
        {"id": "tiny-clear", "title": "Tiny Clear", "tags": []},
    ]
    jsonschema.validate(d, SCHEMA)
    p = parse_profile(d, FIXTURES / "tiny")
    assert p.tags == ("偏写实", "卡通/二次元")
    assert p.summary()["tags"] == ["偏写实", "卡通/二次元"]
    assert p.summary()["workflows"][0]["short_title"] == "示例改图"
    vmap = {v.id: v for v in p.variants}
    assert vmap["tiny-inherit"].tags == ("偏写实", "卡通/二次元")
    assert vmap["tiny-override"].tags == ("卡通/二次元",)
    assert vmap["tiny-clear"].tags == ()

    # Invalid tags and short_title types are rejected
    d_bad_tags = copy.deepcopy(raw("tiny"))
    d_bad_tags["tags"] = "偏写实"
    with pytest.raises(ProfileError, match=r"\.tags must be a list of strings"):
        parse_profile(d_bad_tags, FIXTURES / "tiny")

    d_bad_vtags = copy.deepcopy(raw("tiny"))
    d_bad_vtags["variants"] = [{"id": "tiny-bad", "title": "Bad", "tags": [123]}]
    with pytest.raises(ProfileError, match=r"\.tags must be a list of strings"):
        parse_profile(d_bad_vtags, FIXTURES / "tiny")

    d_bad_wshort = copy.deepcopy(raw("tiny"))
    d_bad_wshort["workflows"][0]["short_title"] = 42
    with pytest.raises(ProfileError, match=r"\.short_title must be a string"):
        parse_profile(d_bad_wshort, FIXTURES / "tiny")


def test_longcat_avatar_profile_and_prepare_workflow(monkeypatch):
    from colab import setup as colab_setup

    p = load_profile(EXAMPLES_DIR / "longcat-avatar")
    assert p.accelerator == "A100"
    assert p.high_mem is True
    assert p.fallback_accelerators == ("G4", "L4")
    assert p.app_default == "longcat-avatar-16"
    assert p.models["whisper-large-v3"].dest == "audio_encoders/whisper-large-v3.safetensors"
    assert p.models["kim-vocal-2"].dest == "longcat/Kim_Vocal_2.onnx"

    s = Settings.from_env({"AUTH_DISABLED": "true", "DEFAULT_VIEW": "app"})

    for gpu, exp_block, exp_offload in (("A100", 0, "cuda"), ("L4", 4, "cpu")):
        plan = build_plan(p, s, actual_accelerator=gpu)
        monkeypatch.setattr(colab_setup, "PLAN", plan)
        wf = plan["workflows"][0]
        g = colab_setup.prepare_workflow(wf, wf["inline"].encode("utf-8"), "app")
        nodes = {n["id"]: n for n in g["nodes"]}
        assert nodes[1]["widgets_values"] == [
            "comfyorg_v16_int8_convrot_single_file",
            "comfy_kitchen_int8",
            False,
            "wan_2.1_vae.safetensors",
            "none",
            "comfyorg",
            "auto",
        ]
        assert nodes[2]["widgets_values"][9] == exp_block
        assert nodes[2]["widgets_values"][11] == exp_offload
        assert nodes[5]["widgets_values"][1] is True
        assert nodes[5]["widgets_values"][2] == "cpu"
        assert nodes[42]["widgets_values"] == ["0:00", "0:30"]
        assert g["extra"]["linearMode"] is True
        assert g["extra"]["linearData"]["outputs"] == [4]

    # Non-contiguous trailing widget_index gap must still fail loudly
    bad_wf = copy.deepcopy(plan["workflows"][0])
    bad_wf["overrides"] = [{"node": 1, "widget_index": 7, "value": "oops"}]
    with pytest.raises(RuntimeError, match="override target"):
        colab_setup.prepare_workflow(bad_wf, bad_wf["inline"].encode("utf-8"), "app")


def test_profile_release_date_inheritance_unquoted_yaml_and_validation(tmp_path):
    # Empty initial state when release_date is omitted
    p_empty = parse_profile(copy.deepcopy(raw("tiny")), FIXTURES / "tiny")
    assert p_empty.release_date == ""
    assert p_empty.summary()["release_date"] == ""

    # Unquoted YAML 1.1 date objects normalize cleanly for both JSON Schema and parse_profile
    d_unquoted = copy.deepcopy(raw("tiny"))
    d_unquoted.update(yaml.safe_load("release_date: 2026-11-24\n"))
    assert isinstance(d_unquoted["release_date"], datetime.date)
    d_unquoted["variants"] = [
        {"id": "tiny-inherit", "title": "Inherit"},
        {"id": "tiny-override", "title": "Override", "release_date": datetime.date(2026, 12, 19)},
        {"id": "tiny-clear", "title": "Clear", "release_date": ""},
    ]
    jsonschema.validate(normalize_yaml_for_schema(d_unquoted), SCHEMA)
    p = parse_profile(d_unquoted, FIXTURES / "tiny")
    assert p.release_date == "2026-11-24"
    assert p.summary()["release_date"] == "2026-11-24"
    vmap = {v.id: v for v in p.variants}
    assert vmap["tiny-inherit"].release_date == "2026-11-24"
    assert vmap["tiny-override"].release_date == "2026-12-19"
    assert vmap["tiny-override"].summary()["release_date"] == "2026-12-19"
    assert vmap["tiny-clear"].release_date == ""
    assert vmap["tiny-clear"].summary()["release_date"] == ""

    # Leap-year Feb 29 passes both JSON Schema and parse_profile
    for leap_ok in ("2024-02-29", "2000-02-29"):
        d_leap = copy.deepcopy(raw("tiny"))
        d_leap["release_date"] = leap_ok
        jsonschema.validate(normalize_yaml_for_schema(d_leap), SCHEMA)
        assert parse_profile(d_leap, FIXTURES / "tiny").release_date == leap_ok

    # Non-release_date bare YAML dates must NOT be silently coerced to strings by normalize_yaml_for_schema
    d_non_rd_date = copy.deepcopy(raw("tiny"))
    d_non_rd_date["tags"] = [datetime.date(2026, 11, 24)]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(normalize_yaml_for_schema(d_non_rd_date), SCHEMA)
    with pytest.raises(ProfileError, match=r"\.tags must be a list of strings"):
        parse_profile(d_non_rd_date, FIXTURES / "tiny")

    # Both JSON Schema and parse_profile symmetrically reject invalid calendar dates, null, whitespace, and non-strings
    for bad_val in (
        "2026-02-29",
        "1900-02-29",
        "2026-02-30",
        "2026-04-31",
        "0000-01-01",
        "2026-11",
        "   ",
        " 2026-11-24 ",
        "not-a-date",
        None,
        20261124,
        datetime.datetime(2026, 11, 24, 12, 0),
    ):
        d_bad = copy.deepcopy(raw("tiny"))
        d_bad["release_date"] = bad_val
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(normalize_yaml_for_schema(d_bad), SCHEMA)
        with pytest.raises(ProfileError, match=r"\.release_date must be"):
            parse_profile(d_bad, FIXTURES / "tiny")
        d_vbad = copy.deepcopy(raw("tiny"))
        d_vbad["release_date"] = "2026-11-24"
        d_vbad["variants"] = [{"id": "tiny-vbad", "title": "Bad", "release_date": bad_val}]
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(normalize_yaml_for_schema(d_vbad), SCHEMA)
        with pytest.raises(ProfileError, match=r"\.release_date must be"):
            parse_profile(d_vbad, FIXTURES / "tiny")

    # validate-profile.py isolates malformed YAML files without aborting remaining targets
    import sys as _sys
    bad_dir = tmp_path / "broken-yaml"
    bad_dir.mkdir()
    (bad_dir / "profile.yaml").write_text("id: [unclosed\n", encoding="utf-8")
    bad_utf8_dir = tmp_path / "broken-utf8"
    bad_utf8_dir.mkdir()
    (bad_utf8_dir / "profile.yaml").write_bytes(b"\xff\xfeinvalid-utf8")
    good_dir = FIXTURES / "tiny"
    proc = subprocess.run(
        [_sys.executable, str(ROOT / "scripts/validate-profile.py"), str(bad_dir), str(bad_utf8_dir), str(good_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 1
    assert proc.stdout.count("ERR ") == 2 and "ok  tiny" in proc.stdout

    # load_all() isolates unreadable/non-UTF-8 profiles without aborting valid profiles
    ok_map, err_map = load_all([str(bad_dir), str(bad_utf8_dir), "tests/fixtures/profiles/tiny"], ROOT)
    assert "tiny" in ok_map and len(err_map) == 2

    # packages/cli/cli.py do_validate fallback (when jsonschema is absent) isolates malformed YAML & bad UTF-8
    fallback_dir = tmp_path / "cli-fallback-batch"
    fallback_dir.mkdir()
    for name, raw_bytes in (
        ("a-bad-yaml", b"id: [unclosed\n"),
        ("b-bad-utf8", b"\xff\xfeinvalid"),
        ("c-good", (FIXTURES / "tiny/profile.yaml").read_bytes()),
    ):
        sub = fallback_dir / name
        sub.mkdir()
        (sub / "profile.yaml").write_bytes(raw_bytes)
    cli_code = (
        "import builtins, sys, types\n"
        f"sys.path.insert(0, {str(ROOT / 'packages')!r})\n"
        f"sys.path.insert(0, {str(ROOT / 'apps')!r})\n"
        "orig_import = builtins.__import__\n"
        "def block_jsonschema(name, *a, **kw):\n"
        "    if name == 'jsonschema': raise ImportError('no jsonschema')\n"
        "    return orig_import(name, *a, **kw)\n"
        "builtins.__import__ = block_jsonschema\n"
        "from cli.cli import do_validate\n"
        f"do_validate(types.SimpleNamespace(extra_arg={str(fallback_dir)!r}))\n"
    )
    cli_proc = subprocess.run(
        [_sys.executable, "-c", cli_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert cli_proc.returncode == 1
    assert cli_proc.stdout.count("ERR ") == 2 and "ok  tiny" in cli_proc.stdout


async def test_profiles_api_and_wake_page_ssr_emit_release_date(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from gate.app import build_app
    from tests.fakes import FakeColab

    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "moss-image",
        "AGENT_TOKEN_FILE": "",
    })
    moss = load_profile(EXAMPLES_DIR / "moss-image")
    app = build_app(s, FakeColab(), {moss.id: moss}, run_background=False)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        r_api = await client.get("/_gate/profiles")
        assert r_api.status == 200
        api_payload = await r_api.json()
        assert api_payload["profiles"][0]["id"] == "moss-image"
        assert api_payload["profiles"][0]["release_date"] == "2026-10-16"

        r_ssr = await client.get("/")
        assert r_ssr.status == 200
        html = await r_ssr.text()
        assert '"release_date": "2026-10-16"' in html or '"release_date":"2026-10-16"' in html
    finally:
        await client.close()


def test_studio_cascade_release_date_display_and_sorting():
    node_bin = shutil.which("node")
    assert node_bin is not None
    studio_src = (ROOT / "apps/gate/web/studio.js").read_text(encoding="utf-8")
    index_src = (ROOT / "apps/gate/web/index.html").read_text(encoding="utf-8")

    def extract_js_func(src: str, sig: str) -> str:
        start = src.index(sig)
        pdepth = 0
        i = src.index("(", start)
        n = len(src)
        while i < n:
            ch = src[i]
            if ch in ("'", '"', "`"):
                q = ch
                i += 1
                while i < n and src[i] != q:
                    if src[i] == "\\":
                        i += 1
                    i += 1
            elif ch == "(":
                pdepth += 1
            elif ch == ")":
                pdepth -= 1
                if pdepth == 0:
                    i += 1
                    break
            i += 1
        body_open = src.index("{", i)
        bdepth = 0
        i = body_open
        while i < n:
            ch = src[i]
            if ch == "/" and i + 1 < n and src[i + 1] == "/":
                nl = src.find("\n", i + 2)
                i = n if nl < 0 else nl + 1
                continue
            if ch == "/" and i + 1 < n and src[i + 1] == "*":
                endc = src.find("*/", i + 2)
                i = n if endc < 0 else endc + 2
                continue
            if ch in ("'", '"', "`"):
                q = ch
                i += 1
                while i < n:
                    if src[i] == "\\":
                        i += 2
                        continue
                    if src[i] == q:
                        break
                    i += 1
            elif ch == "{":
                bdepth += 1
            elif ch == "}":
                bdepth -= 1
                if bdepth == 0:
                    return src[start:i + 1]
            i += 1
        raise AssertionError(f"Unclosed JS block for {sig}")

    mod_match = re.search(r"^\s*const MODALITY_ORDER\s*=\s*\[[^\]]+\];", studio_src, re.M)
    assert mod_match is not None
    extracted_studio_funcs = "\n".join([
        mod_match.group(0),
        extract_js_func(studio_src, "function parseIsoDateUtc("),
        extract_js_func(studio_src, "function isFreshReleaseDate("),
        extract_js_func(studio_src, "function formatReleaseYearMonth("),
        extract_js_func(studio_src, "function deriveFamilyEarliestReleaseDate("),
        extract_js_func(studio_src, "function renderFamilyReleaseMonthTagHtml("),
        extract_js_func(studio_src, "function renderTierReleaseDateTagHtml("),
        extract_js_func(studio_src, "function groupProfilesByFamily("),
        extract_js_func(studio_src, "function deriveWorkflowModalities("),
        extract_js_func(studio_src, "function deriveProfileModalities("),
        extract_js_func(studio_src, "function deriveFamilyModalities("),
        extract_js_func(studio_src, "function deriveFamilyStyleTags("),
        extract_js_func(studio_src, "function modalityLabel("),
        extract_js_func(studio_src, "function renderModalityTagsHtml("),
        extract_js_func(studio_src, "function deriveFamilyVendor("),
        extract_js_func(studio_src, "function renderVendorTagHtml("),
        extract_js_func(studio_src, "function renderStyleTagsHtml("),
        extract_js_func(studio_src, "function extractProfileWorkflowChips("),
        extract_js_func(studio_src, "function allTiersShareWorkflows("),
        extract_js_func(studio_src, "function allTiersShareTags("),
        extract_js_func(studio_src, "function renderWorkflowChipsHtml("),
        extract_js_func(studio_src, "function formatProfileBadgesHtml("),
        extract_js_func(studio_src, "function formatProfileSummaryLine("),
        extract_js_func(studio_src, "function buildCascadeTierButtonHtml("),
        extract_js_func(studio_src, "function buildCascadeSharedStripHtml("),
        extract_js_func(studio_src, "function renderCascadeL2("),
        extract_js_func(studio_src, "function renderCascadeMenu("),
    ])
    extracted_index_funcs = "\n".join([
        extract_js_func(index_src, "function validIsoReleaseDate("),
        extract_js_func(index_src, "function formatSummaryDescHtml("),
    ])

    harness = f"""
    const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const escapeHtml = esc;
    let zh = true;
    const isZh = () => zh;
    let useDrillFlag = false;
    const st = {{ cascadeSortMode: "default", cascadeCtx: null }};
    const fixedNowMs = Date.UTC(2027, 0, 2, 0, 0, 0);
    const _serverClockOffset = (fixedNowMs - Date.now()) / 1000;
    let mockProfiles = [
      {{ id: "flux-4b", family: "FLUX.2 Klein", vendor: "BFL", title: "FLUX 4B", short_title: "4B", quant: "FP8", release_date: "2026-01-14", size_gb_default: 15.4, tags: [], workflows: [{{ id: "t2i", title: "文生图" }}] }},
      {{ id: "flux-9b-bf16", family: "FLUX.2 Klein", vendor: "BFL", title: "FLUX 9B BF16", short_title: "9B 满血", quant: "BF16", release_date: "2026-08-05", size_gb_default: 32.48, tags: [], workflows: [{{ id: "t2i", title: "文生图" }}] }},
      {{ id: "flux-custom-nodate", family: "FLUX.2 Klein", vendor: "BFL", title: "FLUX Custom", short_title: "自定义无日期", quant: "FP8", release_date: "", size_gb_default: 12.0, tags: [], workflows: [{{ id: "t2i", title: "文生图" }}] }},
      {{ id: "h3-base", family: "MiniMax-H3-Video", vendor: "MiniMax", title: "H3 写实", short_title: "写实版", quant: "INT8", release_date: "2026-11-24", size_gb_default: 42.98, tags: ["偏写实"], workflows: [{{ id: "r1", title: "主体参考有声视频" }}, {{ id: "r2", title: "首帧有声视频" }}, {{ id: "r3", title: "末帧续拍" }}, {{ id: "r4", title: "视频续接" }}, {{ id: "r5", title: "动作控制" }}] }},
      {{ id: "h3-w4a8", family: "MiniMax-H3-Video", vendor: "MiniMax", title: "H3 省显存", short_title: "省显存版", quant: "W4A8", release_date: "2026-11-24", size_gb_default: 31.4, tags: ["偏写实"], workflows: [{{ id: "r1", title: "有声视频" }}] }},
      {{ id: "h3-v3", family: "MiniMax-H3-Video", vendor: "MiniMax", title: "H3 电影动作", short_title: "电影动作版", quant: "INT8", release_date: "2026-12-19", size_gb_default: 42.9, tags: ["偏写实"], workflows: [{{ id: "r1", title: "有声视频" }}] }},
      {{ id: "sense-a", family: "SenseNova-U1", vendor: "SenseTime", title: "SenseNova", short_title: "加速版", quant: "INT8", release_date: "2026-11-18", size_gb_default: 26.27, tags: [], workflows: [{{ id: "t2i", title: "文生图" }}] }},
      {{ id: "longcat-a", family: "LongCat-Avatar", vendor: "Meituan", title: "LongCat", short_title: "加速版", quant: "INT8", release_date: "2026-11-18", size_gb_default: 21.9, tags: [], workflows: [{{ id: "a2v", title: "有声视频" }}] }},
      {{ id: "magi2", family: "MAGI-2", vendor: "Sand AI", title: "MAGI-2", short_title: "省显存版", quant: "QTIP-1.5", release_date: "2026-12-28", size_gb_default: 123.51, tags: [], workflows: [{{ id: "t2v", title: "有声视频" }}] }},
      {{ id: "custom-undated", family: "Custom NoDate", vendor: "", title: "Custom", short_title: "", quant: "", release_date: "", size_gb_default: 10.0, tags: [], workflows: [{{ id: "t2i", title: "文生图" }}] }},
    ];
    const currentProfiles = () => mockProfiles;

    let focusedSort = null;
    let scrolledRow = null;
    let lastL2PositionedEl = null;
    function makePanel() {{
      let html = "";
      const listeners = [];
      return {{
        hidden: true,
        scrollTop: 99,
        get innerHTML() {{ return html; }},
        set innerHTML(v) {{
          html = String(v);
          listeners.length = 0;
          const btnRe = /<button\\b([^>]*)>([\\s\\S]*?)<\\/button>/g;
          let m;
          while ((m = btnRe.exec(html)) !== null) {{
            const attrs = m[1];
            const body = m[2];
            const getAttr = (name) => {{
              const am = new RegExp(name + '="([^"]*)"').exec(attrs);
              return am ? am[1] : null;
            }};
            const cls = getAttr("class") || "";
            const obj = {{
              attrs,
              body,
              id: getAttr("id"),
              className: cls,
              dataset: {{
                casSort: getAttr("data-cas-sort"),
                casFamIdx: getAttr("data-cas-fam-idx"),
                casPid: getAttr("data-cas-pid"),
                casReset: getAttr("data-cas-reset"),
              }},
              ariaPressed: getAttr("aria-pressed"),
              onclick: null,
              onmouseenter: null,
              focus() {{ focusedSort = obj.dataset.casSort; }},
              scrollIntoView() {{ scrolledRow = obj; }},
              classList: {{ toggle() {{}} }},
            }};
            listeners.push(obj);
          }}
        }},
        querySelectorAll(sel) {{
          if (sel === "[data-cas-sort]") return listeners.filter((x) => x.dataset.casSort != null);
          if (sel === "[data-cas-fam-idx]") return listeners.filter((x) => x.dataset.casFamIdx != null);
          if (sel === "[data-cas-pid]") return listeners.filter((x) => x.dataset.casPid != null);
          return [];
        }},
        querySelector(sel) {{
          if (sel === "[data-cas-reset]") return listeners.find((x) => x.dataset.casReset != null) || null;
          if (sel === "#kit-cas-back-btn") return listeners.find((x) => x.id === "kit-cas-back-btn") || null;
          if (sel === ".kit-cas-fam-row.hovered") return listeners.find((x) => /\\bhovered\\b/.test(x.className)) || null;
          if (sel === ".kit-cas-fam-row.active") return listeners.find((x) => /\\bkit-cas-fam-row\\b/.test(x.className) && /\\bactive\\b/.test(x.className)) || null;
          const sortM = /^\\[data-cas-sort="([^"]+)"\\]$/.exec(sel);
          if (sortM) return listeners.find((x) => x.dataset.casSort === sortM[1]) || null;
          const idxM = /^\\[data-cas-fam-idx="(\\d+)"\\]$/.exec(sel);
          if (idxM) return listeners.find((x) => x.dataset.casFamIdx === idxM[1]) || null;
          return null;
        }},
      }};
    }}
    const dom = {{ "kit-cascade-l1": makePanel(), "kit-cascade-l2": makePanel() }};
    const $ = (id) => dom[id] || null;
    const shouldCascadeUseDrill = () => useDrillFlag;
    const positionCascadeL1 = () => {{}};
    const positionCascadeL2 = (el) => {{ lastL2PositionedEl = el; }};
    const closeCascadeMenu = () => {{}};
    const applyCascadeSelection = () => {{}};

    {extracted_studio_funcs}
    {extracted_index_funcs}

    // 1. Years 0001-0099, leap years, partial YYYY-MM, and fresh 0..30d boundaries
    if (parseIsoDateUtc("0050-05-10") === null || parseIsoDateUtc("0004-02-29") === null || validIsoReleaseDate("0050-05-10") !== "0050-05-10") {{
      throw new Error("2-digit padded years 0001-0099 must not be mapped to 1900+y");
    }}
    if (parseIsoDateUtc("2024-02-29") === null || parseIsoDateUtc("2026-02-29") !== null) {{
      throw new Error("leap year boundary wrong");
    }}
    if (parseIsoDateUtc("2026-11") !== null || parseIsoDateUtc("0000-01-01") !== null) {{
      throw new Error("partial YYYY-MM and year 0000 must be rejected");
    }}
    if (isFreshReleaseDate("2027-01-03") !== false || isFreshReleaseDate("2027-01-02") !== true
        || isFreshReleaseDate("2026-12-03") !== true || isFreshReleaseDate("2026-12-02") !== false) {{
      throw new Error("fresh 0..30d window boundary wrong");
    }}

    // 2. Wake card summary line preserves 4-workflow preview and splits non-truncating date/size tail (.sel-desc-tail)
    const h3Summary = formatProfileSummaryLine(mockProfiles[3]);
    if (h3Summary !== "主体参考有声视频 / 首帧有声视频 / 末帧续拍 / 视频续接 等 5 项 · ~42.98 GB · 2026-11-24") {{
      throw new Error("h3Summary unexpected: " + h3Summary);
    }}
    const splitHtml = formatSummaryDescHtml(h3Summary);
    if (!splitHtml.includes('<span class="sel-desc-tail"> · ~42.98 GB · 2026-11-24</span>')) {{
      throw new Error("formatSummaryDescHtml failed to isolate non-truncating size+date tail: " + splitHtml);
    }}

    // 3. Desktop DOM rendering, sort toggle click, DOM order in L1 & L2, tie-break stability, focus & scrollIntoView
    st.cascadeCtx = {{ kind: "main", gpu: "", anchorEl: {{}}, currentPid: "h3-base", hasOverride: true, activeFamily: "MiniMax-H3-Video", mobileDrill: false, useDrill: false }};
    renderCascadeMenu();
    let l1Fams = dom["kit-cascade-l1"].querySelectorAll("[data-cas-fam-idx]");
    if (l1Fams.length !== 6 || !l1Fams[0].body.includes("FLUX.2 Klein") || !l1Fams[0].body.includes(">2026-01<")) {{
      throw new Error("initial L1 DOM order/date wrong");
    }}
    let l2Tiers = dom["kit-cascade-l2"].querySelectorAll("[data-cas-pid]");
    if (l2Tiers.map((b) => b.dataset.casPid).join(",") !== "h3-base,h3-w4a8,h3-v3") {{
      throw new Error("initial L2 DOM tier order wrong");
    }}

    // Switch to Latest -> verifies DOM order in L1 (tie-break: SenseNova-U1 before LongCat-Avatar on 2026-11-18, undated last), focus restored
    let sortBtns = dom["kit-cascade-l1"].querySelectorAll("[data-cas-sort]");
    sortBtns[1].onclick({{ stopPropagation() {{}} }});
    if (focusedSort !== "latest" || st.cascadeCtx.activeFamily !== "MAGI-2" || dom["kit-cascade-l1"].scrollTop !== 0) {{
      throw new Error("latest click focus/activeFamily/scrollTop wrong");
    }}
    l1Fams = dom["kit-cascade-l1"].querySelectorAll("[data-cas-fam-idx]");
    const expLatNames = ["MAGI-2", "MiniMax-H3-Video", "SenseNova-U1", "LongCat-Avatar", "FLUX.2 Klein", "Custom NoDate"];
    expLatNames.forEach((nm, idx) => {{
      if (!l1Fams[idx].body.includes(nm)) throw new Error("L1 latest DOM row " + idx + " missing " + nm);
    }});

    // Hover MiniMax-H3-Video in Latest -> L2 renders h3-v3 first, then same-date h3-base before h3-w4a8
    l1Fams[1].onmouseenter();
    l2Tiers = dom["kit-cascade-l2"].querySelectorAll("[data-cas-pid]");
    if (l2Tiers.map((b) => b.dataset.casPid).join(",") !== "h3-v3,h3-base,h3-w4a8") {{
      throw new Error("L2 latest DOM tier order/tie-break wrong: " + l2Tiers.map((b) => b.dataset.casPid).join(","));
    }}
    // Hover FLUX.2 Klein in Latest -> undated variant within dated family sorts last
    l1Fams[4].onmouseenter();
    l2Tiers = dom["kit-cascade-l2"].querySelectorAll("[data-cas-pid]");
    if (l2Tiers.map((b) => b.dataset.casPid).join(",") !== "flux-9b-bf16,flux-4b,flux-custom-nodate") {{
      throw new Error("L2 mixed dated/undated tier order wrong: " + l2Tiers.map((b) => b.dataset.casPid).join(","));
    }}

    // Switch back to Default while activeFamily is MAGI-2 -> preserves activeFamily, calls scrollIntoView on hovered row, re-aligns L2, restores focus
    l1Fams[0].onmouseenter(); // MAGI-2
    scrolledRow = null;
    lastL2PositionedEl = null;
    sortBtns = dom["kit-cascade-l1"].querySelectorAll("[data-cas-sort]");
    sortBtns[0].onclick({{ stopPropagation() {{}} }});
    if (st.cascadeSortMode !== "default" || st.cascadeCtx.activeFamily !== "MAGI-2" || focusedSort !== "default") {{
      throw new Error("default click did not preserve MAGI-2 or restore focus");
    }}
    if (!scrolledRow || !scrolledRow.body.includes("MAGI-2") || lastL2PositionedEl !== scrolledRow) {{
      throw new Error("default click did not scrollIntoView and reposition L2 to preserved activeFamily row");
    }}

    // 4. English branch (zh = false) & Mobile single-column drill-down branch (useDrillFlag = true)
    zh = false;
    st.cascadeCtx.kind = "hot-switch";
    renderCascadeMenu();
    if (!dom["kit-cascade-l1"].innerHTML.includes("Switch Model") || !dom["kit-cascade-l1"].innerHTML.includes(">Default<")
        || !dom["kit-cascade-l1"].innerHTML.includes(">Latest<")
        || !dom["kit-cascade-l1"].innerHTML.includes("Earliest family release on Hugging Face:")) {{
      throw new Error("English L1 labels missing");
    }}
    if (!dom["kit-cascade-l2"].innerHTML.includes("Published on Hugging Face:")) {{
      throw new Error("English L2 tooltip missing");
    }}

    useDrillFlag = true;
    zh = true;
    st.cascadeSortMode = "latest";
    st.cascadeCtx.kind = "main";
    renderCascadeMenu();
    if (!dom["kit-cascade-l2"].hidden) throw new Error("L2 must be hidden in mobile narrow mode");
    // Drill into MiniMax-H3-Video (index 1 in Latest)
    dom["kit-cascade-l1"].querySelectorAll("[data-cas-fam-idx]")[1].onclick({{ stopPropagation() {{}} }});
    if (!st.cascadeCtx.mobileDrill) throw new Error("mobileDrill should be true");
    const drillTiers = dom["kit-cascade-l1"].querySelectorAll("[data-cas-pid]");
    if (drillTiers.map((b) => b.dataset.casPid).join(",") !== "h3-v3,h3-base,h3-w4a8"
        || !dom["kit-cascade-l1"].innerHTML.includes(">2026-12-19<")
        || !dom["kit-cascade-l1"].innerHTML.includes(">2026-11-24<")) {{
      throw new Error("mobile drill-down tier order or full YYYY-MM-DD dates wrong");
    }}
    dom["kit-cascade-l1"].querySelector("#kit-cas-back-btn").onclick({{ stopPropagation() {{}} }});
    if (st.cascadeCtx.mobileDrill !== false) throw new Error("mobile back button failed");

    console.log("CASCADE_RELEASE_DATE_OK");
    """
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr
    assert "CASCADE_RELEASE_DATE_OK" in res.stdout
