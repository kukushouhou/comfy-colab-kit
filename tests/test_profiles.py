import copy
import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from gate.config import Settings
from gate.plan import build_plan
from gate.profiles import ProfileError, hf_to_https, load_all, load_profile, parse_profile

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
    jsonschema.validate(yaml.safe_load(path.read_text(encoding="utf-8")), SCHEMA)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.parent.name)
def test_examples_parse(path):
    p = load_profile(path.parent)
    assert p.app_default in p.workflows if p.workflows else p.app_default is None
    assert p.vendor and p.summary()["vendor"] == p.vendor, p.id
    for v in p.variants:
        assert v.vendor == p.vendor and v.summary()["vendor"] == v.vendor, v.id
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
    assert "chinoll-edit-patch" not in {m["id"] for m in plan["models"]}  # optional workflow not selected
    assert plan["on_demand"] == {}
    assert plan["custom_nodes"] == []
    assert plan["model_aliases"]["qwen3.5_9b_w4a8_gptq.safetensors"] == "qwen3.5_9b_int8_convrot.safetensors"
    assert plan["model_aliases"]["darask0_moss_sft_4step_dmad_lora.safetensors"] == "moss_image_sft_4step_v2.0.safetensors"
    plan2 = build_plan(p, s, ["kijai-4step"])
    assert {w["id"] for w in plan2["workflows"]} == {"kijai-4step", "matlowai-presets"}
    assert "kijai-4step-v2" in {m["id"] for m in plan2["models"]}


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
