"""MiniMax H3 prompt enhancer shared by Studio, the installer and on-demand fetches."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .profiles import Model, Profile


IMAGE_FAMILY = "MiniMax-H3-Image"
VIDEO_FAMILY = "MiniMax-H3-Video"
FETCH_ID = "@h3-enhancer"  # The @ prefix is outside the workflow ID grammar.
VIDEO_WORKFLOWS = {"h3-r2v", "h3-i2v", "h3-extend", "h3-controlnet", "h3-t2v",
                   "h3-continue", "h3-extender-latent", "h3-character-swap"}


def uses_prompt_node(wid: str, inputs: list | tuple) -> bool:
    """Old custom copies can have the same family and IDs but still use the original prompt controls."""
    return wid in VIDEO_WORKFLOWS and any(
        len(item) >= 2 and str(item[0]) == "9101" and item[1] == "enhance" for item in inputs
    )


def uses_multi_ref_edit(wid: str, inputs: list | tuple) -> bool:
    """Detect H3 image-edit graphs adapted to 5 reference slots and KitH3Resolution(115)."""
    # Tradeoff note: restrict 5-slot graph rewriting to the canonical "h3-edit" template ID (matching
    # VIDEO_WORKFLOWS and catalog) so unrelated custom graphs with a node 115 are left untouched.
    return wid == "h3-edit" and any(
        len(item) >= 2 and str(item[0]) == "115" and item[1] == "aspect_ratio" for item in inputs
    )


def _describe(model: Model) -> dict:
    filename = model.dest.rsplit("/", 1)[-1]
    label = {
        "pe-gptq": "Qwen3.5 9B", "pe-heretic-9b": "Qwen3.5 9B",
        "pe-27b": "Qwen3.8 27B", "pe-heretic-27b": "Qwen3.8 27B",
    }.get(model.id, filename)
    return {"id": model.id, "filename": filename, "dest": model.dest, "size_gb": model.size_gb,
            "label": label, "heretic": model.id.startswith("pe-heretic-")}


def catalog(profile: Profile, accelerator: str | None = None) -> dict[str, dict | None]:
    """Map only adapted workflows to their matching enhancer, if available."""
    if profile.family == IMAGE_FAMILY:
        return {
            wid: _describe(model)
            for wid in profile.workflows if wid in ("h3-t2i", "h3-edit")
            for model in profile.models_for([wid], accelerator) if model.id.startswith("pe-")
        }
    if profile.family != VIDEO_FAMILY:
        return {}
    adapted = [w.id for w in profile.workflows.values() if uses_prompt_node(w.id, w.app_inputs)]
    if not adapted:
        return {}
    # Video modes share a single prompt weight. Resolve the actual variant and GPU
    # from an adapted graph even when a custom profile still defaults to a legacy one.
    anchor = profile.app_default if profile.app_default in adapted else adapted[0]
    ids = {m.id for m in profile.models_for([anchor], accelerator)}
    small = accelerator == "L4" or bool(ids & {"dit-triprism-w4a8", "dit-triprism-w6a8"})
    if ids & {"te-heretic-int8", "te-heretic-bf16"}:
        mid = "pe-heretic-9b" if small else "pe-heretic-27b"
    else:
        mid = "pe-gptq" if small else "pe-27b"
    model = profile.models.get(mid)
    # A custom copy can omit the optional weight. Its graphs still need installation.
    return dict.fromkeys(adapted, _describe(model) if model else None)
