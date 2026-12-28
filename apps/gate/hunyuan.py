"""HunyuanVideo 1.5 settings shared by the Studio catalog and the Colab plan."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .profiles import Profile, Workflow


# Mode, steps, CFG, shift. The 4-step HD candidates require an explicit selection.
_SCHEDULES = {
    "hy15-480p-t2v-fast": ("preview", 4, 1, 5),
    "hy15-480p-i2v-fast": ("preview", 8, 1, 7),
    "hy15-720p-t2v-fast": ("fast", 20, 6, 7),
    "hy15-720p-i2v-fast": ("fast", 20, 6, 7),
    "hy15-720p-t2v-fine": ("fine", 50, 6, 9),
    "hy15-720p-i2v-fine": ("fine", 50, 6, 7),
    "hy15-720p-t2v-lora": ("lora", 4, 1, 5),
    "hy15-720p-i2v-lora": ("lora", 4, 1, 5),
}
_LEGACY = {"hy15-720p-t2v", "hy15-720p-i2v"}
_WORKFLOWS = _SCHEDULES.keys() | _LEGACY
_CHECKPOINT_PRECISIONS = {
    "hy15-720p-t2v-fp16": "FP16",
    "hy15-720p-i2v-fp16": "FP16",
    "hy15-480p-t2v-fp8": "FP8",
    "hy15-480p-i2v-fp8": "FP8",
    "hy15-720p-i2v-fp8": "FP8",
}


def _apply_overrides(spec: dict, overrides: list[dict]) -> None:
    """Mirror overrides of the first sampling pass in the catalog and App inputs."""
    t2v = spec["task"] == "t2v"
    fields = {
        12: ("model",),
        101: ("fps",),
        105: ("cache_threshold", "cache_start", "cache_end"),
        124 if t2v else 78: ("width", "height", "frames"),
        128 if t2v else 126: ("scheduler", "steps"),
        130 if t2v else 128: ("sampler",),
        131 if t2v else 129: ("cfg",),
        132 if t2v else 130: ("shift",),
    }
    if spec["lora"]:
        fields[148 if t2v else 142] = ("lora", "lora_strength")
    for override in overrides:
        names = fields.get(override["node"], ())
        index = override["widget_index"]
        if index < len(names):
            spec[names[index]] = override["value"]


def catalog(profile: Profile, accelerator: str | None = None) -> dict[str, dict]:
    """Expose a complete mode selector or keep the generic workflow picker."""
    # A custom profile can reuse the IDs with its own templates, unet/ weights,
    # or no models. A partial mode selector would hide usable custom workflows.
    if profile.id not in ("hunyuan-video", "hunyuan-video-fp8") or not _WORKFLOWS <= profile.workflows.keys():
        return {}
    result = {}
    for wid in _WORKFLOWS:
        spec = _parameters(profile, profile.workflows[wid], accelerator)
        if not spec:
            return {}
        result[wid] = spec
    return result


def _parameters(profile: Profile, workflow: Workflow, accelerator: str | None) -> dict | None:
    wid = workflow.id
    if workflow.fixed_models != (wid not in _LEGACY):
        return None
    _, resolution, task, *_ = wid.split("-")
    lora_mode = wid.endswith("-lora") or wid == "hy15-480p-t2v-fast"
    if lora_mode:
        if workflow.file or not workflow.url.endswith(f"/Hunyuan-Video-1.5_720p_{task}-4-step-lora.json"):
            return None
    elif workflow.file != f"workflows/official_video_hunyuan_video_1.5_720p_{task}.json":
        return None
    # The boot plan omits on-demand weights. Resolve against the complete catalog
    # so a graph installed ahead of its download still names the correct file.
    models = profile.models_for([wid], accelerator)
    directories = [m.dest.partition("/")[0] for m in models]
    if (directories.count("text_encoders") < 2 or "vae" not in directories
            or (task == "i2v" and "clip_vision" not in directories)):
        return None
    checkpoint = next((m for m in models if m.dest.startswith("diffusion_models/")), None)
    lora = next((m.dest.rsplit("/", 1)[-1] for m in models if m.dest.startswith("loras/")), "")
    if not checkpoint or checkpoint.id not in _CHECKPOINT_PRECISIONS or bool(lora) != lora_mode:
        return None
    if wid in _LEGACY and checkpoint.id == "hy15-480p-t2v-fp8":
        resolution = "480p"
    preview_size = resolution == "480p"
    precision = _CHECKPOINT_PRECISIONS[checkpoint.id]
    fp8 = precision == "FP8"
    if wid not in _LEGACY and fp8 != preview_size:
        return None
    if checkpoint.id != f"hy15-{resolution}-{task}-{precision.lower()}":
        return None
    if wid in _LEGACY:
        # The Hunyuan team's table in both official templates (note 122) lists 50
        # steps for CFG-distilled 480p T2V and 720p I2V. These lack step distillation.
        mode = "legacy"
        steps, cfg, shift = (50, 1, 5 if task == "t2v" else 7) if fp8 else (20, 6, 7)
    else:
        mode, steps, cfg, shift = _SCHEDULES[wid]
    spec = {
        "task": task, "mode": mode, "resolution": resolution,
        "model": checkpoint.dest.rsplit("/", 1)[-1], "precision": precision,
        "steps": steps, "cfg": cfg, "shift": shift,
        "width": 848 if preview_size else 1280, "height": 480 if preview_size else 720,
        "frames": 121, "fps": 24, "sampler": "euler", "scheduler": "simple",
        "cache": mode == "fast", "cache_threshold": 0.2, "cache_start": 0.15, "cache_end": 0.95,
        "lora": lora, "lora_strength": 1.0,
    }
    _apply_overrides(spec, workflow.effective_overrides(accelerator))
    if not workflow.fixed_models and isinstance(spec["model"], str):
        target = profile.effective_model_aliases(accelerator).get(spec["model"])
        if target:
            spec["model"] = profile.models[target].dest.rsplit("/", 1)[-1]
    if spec["model"] != checkpoint.dest.rsplit("/", 1)[-1]:
        # A loader override can name an externally installed checkpoint. A filename
        # alone does not identify the precision of a custom weight.
        spec["precision"] = next((p for mid, p in _CHECKPOINT_PRECISIONS.items()
                                  if mid in profile.models and profile.models[mid].dest == f"diffusion_models/{spec['model']}"), "")
    return spec
