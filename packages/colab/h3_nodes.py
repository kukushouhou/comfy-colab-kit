"""ComfyUI adapters installed with the H3 video templates on the Colab VM."""

import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path


class KitH3Resolution:
    """Keep the pinned ResolutionSelector's fixed choices and add source aspect ratios."""

    MAX_IMAGES = 5
    RATIOS = (
        "1:1 (Square)", "2:3 (Portrait Photo)", "3:2 (Photo)", "3:4 (Portrait Standard)",
        "4:3 (Standard)", "9:16 (Portrait Widescreen)", "16:9 (Widescreen)", "21:9 (Ultrawide)",
    )
    RETURN_TYPES = ("INT", "INT")
    RETURN_NAMES = ("width", "height")
    FUNCTION = "resolve"
    CATEGORY = "MiniMax H3"

    @classmethod
    def INPUT_TYPES(cls):
        originals = ["original", *(f"original_{i}" for i in range(1, cls.MAX_IMAGES + 1))]
        optional = {f"image_{i}": ("IMAGE",) for i in range(1, cls.MAX_IMAGES + 1)}
        return {
            "required": {
                "aspect_ratio": ([*originals, *cls.RATIOS],),
                "megapixels": ("FLOAT", {"default": 0.8, "min": 0.1, "max": 16.0, "step": 0.01}),
            },
            "optional": optional,
        }

    def resolve(self, aspect_ratio, megapixels, image_1=None, image_2=None,
                image_3=None, image_4=None, image_5=None):
        images = (image_1, image_2, image_3, image_4, image_5)
        if aspect_ratio in self.RATIOS:
            w, h = map(int, aspect_ratio.split()[0].split(":"))
        else:
            if aspect_ratio == "original":
                present = [img for img in images if img is not None]
                if len(present) > 1:
                    h1, w1 = present[0].shape[1:3]
                    for img in present[1:]:
                        hi, wi = img.shape[1:3]
                        if w1 * hi != wi * h1:
                            raise ValueError("参考图的比例不同，请指定跟随哪张图。")
                source = present[0] if present else None
            elif aspect_ratio in {f"original_{i}" for i in range(1, self.MAX_IMAGES + 1)}:
                idx = int(aspect_ratio[9:]) - 1
                source = images[idx] if 0 <= idx < len(images) else None
            else:
                # Tradeoff note: ComfyUI validates COMBO inputs against INPUT_TYPES before calling resolve();
                # non-enum strings only arrive from direct internal/API bypass calls and intentionally fail below.
                source = None
            if source is None:
                raise ValueError("请先选择对应的参考图，或改用固定比例。")
            h, w = source.shape[1:3]  # ComfyUI IMAGE is [batch, height, width, channels].
        scale = math.sqrt(megapixels * 1024 * 1024 / (w * h))
        return max(32, round(w * scale / 32) * 32), max(32, round(h * scale / 32) * 32)


def _quarter_turn(video, plugin):
    """Probe the same first video stream as Extender, without decoding a working copy."""
    try:
        source = video if isinstance(video, (str, os.PathLike)) else video.get_stream_source()
        if not isinstance(source, (str, os.PathLike)) or not Path(source).is_file():
            return False
        # FFmpeg exits nonzero with no output specified. Its input summary is on stderr.
        probe = subprocess.run([plugin._find_ffmpeg(), "-hide_banner", "-i", str(Path(source).resolve())],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
    except (AttributeError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        # Missing optional rotation metadata must not disable ordinary native VIDEO inputs.
        return False
    in_video = False
    for line in probe.stderr.decode("utf-8", errors="replace").splitlines():
        if line.lstrip().startswith("Stream #"):
            if in_video:
                break
            in_video = " Video: " in line
        elif in_video:
            rotation = re.match(r"\s*displaymatrix:\s*rotation of ([+-]?\d+(?:\.\d+)?) degrees", line, re.I)
            if rotation:
                return float(rotation[1]) % 180 == 90
    return False


def _probe_video(file):
    """Use Extender's input-only resolver and the same display geometry as generation."""
    import nodes

    plugin = sys.modules[nodes.NODE_CLASS_MAPPINGS["MiniMaxH3Extender"].__module__]
    source = plugin._resolve_continue_video_selected_file(file)
    meta = plugin._probe_media_file(source, "video")
    video = {key: meta[key] for key in ("width", "height", "duration", "fps", "frame_count", "has_audio")}
    if _quarter_turn(source, plugin):
        video["width"], video["height"] = video["height"], video["width"]
    return video


def register_video_probe():
    """Register on the running ComfyUI server, only in the installed H3 package."""
    import asyncio
    from aiohttp import web
    from server import PromptServer

    @PromptServer.instance.routes.post("/kit/h3/video-probe")
    async def video_probe(request):
        try:
            body = await request.json()
            video = await asyncio.to_thread(_probe_video, body["file"])
        except Exception:
            # Probe failures are recoverable. Never return a VM path or FFmpeg stderr.
            return web.json_response({"ok": False}, status=400)
        return web.json_response({"ok": True, "video": video})


class KitH3Continue:
    """Adapt one new segment to the native Extender's file-backed Clip 0 API."""

    RETURN_TYPES = ("H3_MOTION_DISK_CACHE",)
    RETURN_NAMES = ("cache",)
    FUNCTION = "extend"
    CATEGORY = "MiniMax H3"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "clip": ("CLIP",),
                "vae": ("VAE",),
                "audio_vae": ("VAE",),
                "continue_existing_video": ("VIDEO",),
                "prompt_text": ("STRING", {"forceInput": True}),
                "seconds": ("INT", {"default": 5, "min": 1, "max": 150}),
                "context_length": ("INT", {"default": 22, "min": 5, "max": 56, "step": 17}),
                "megapixels": ("FLOAT", {"default": 0.8, "min": 0.01, "max": 16.0, "step": 0.01}),
                "original_size": ("BOOLEAN", {"default": False}),
                "steps": ("INT", {"default": 8, "min": 1, "max": 10000}),
                "seed": ("INT", {"default": 0, "min": 0, "max": (1 << 53) - 1, "control_after_generate": True}),
            },
            "hidden": {"unique_id": "UNIQUE_ID", "prompt": "PROMPT"},
        }

    def extend(self, model, clip, vae, audio_vae, continue_existing_video, prompt_text,
               seconds, context_length, megapixels, original_size, steps, seed, unique_id, prompt):
        import nodes

        if context_length not in (5, 22, 39, 56):
            raise ValueError("片尾参考长度可选 5、22、39 或 56 帧。")
        # The plugin trims the context from the rendered clip and clamps duration to 150 s.
        # Include that context once, on H3's 17k+5 grid, so the requested time is *new* footage.
        frames = max(1, round(seconds * 24 / 17)) * 17 + context_length
        if frames > 150 * 24:
            raise ValueError("新增时长和片尾参考合计超过 150 秒，请缩短新增时长。")
        settings = {
            "version": 1,
            "clips": [{"prompt": prompt_text, "duration": frames / 24, "seed": seed, "seed_mode": "fixed"}],
            "continue_video_resize": {"mode": "original" if original_size else "auto", "megapixels": megapixels},
        }
        extender = nodes.NODE_CLASS_MAPPINGS["MiniMaxH3Extender"]()
        plugin = sys.modules[type(extender).__module__]
        if _quarter_turn(continue_existing_video, plugin):
            # FFmpeg auto-rotates when Extender builds Clip 0. Correct only its
            # private descriptor, leaving the native file and probe cache untouched.
            source = plugin._continue_video_from_native_input(continue_existing_video).copy()
            source["width"], source["height"] = source["height"], source["width"]
            settings["continue_existing_video"] = source
            continue_existing_video = None  # the native input would override the corrected descriptor
        # Both installed graphs use node 1. Isolate their on-disk timelines to protect
        # the motion-reference editor's validated clips when the source video changes.
        owner = f"kit_continue_{unique_id}"
        _, manifest_path, manifest = plugin._manifest_for_extender(owner, plugin.FPS)
        segments = manifest["segments"]
        if len(segments) == 1 and segments[0].get("computed") and not segments[0].get("validated"):
            # An interrupted Full Batch resumes even when the prompt or seed changed.
            # Clear only its checkpoint flags. Disk Join replaces the old candidate
            # once a fresh sample is available, without touching the original video.
            plugin._finish_batch_checkpoint(manifest_path, manifest)
        result = extender.extend(
            model=model, clip=clip, vae=vae, audio_vae=audio_vae,
            continue_existing_video=continue_existing_video,
            clips_json=json.dumps(settings, ensure_ascii=False),
            run_mode="full_batch", generation_mode="ref2va", motion_context=True, refine_enabled=False,
            context_length=str(context_length), audio_context_length=0,
            width=896, height=576, megapixels=megapixels, ref_image_size="match",
            steps=steps, sampler_name="euler", scheduler="simple", denoise=1.0,
            unique_id=owner, prompt=prompt,
        )
        return (result["result"][0],)


class KitH3MotionPrompt:
    """Apply the first prompt without replacing the editor's remaining timeline."""

    MAX_PROMPTS = 128  # Pinned Extender prompt_bridge.py. The editor itself allows 512 clips.
    RETURN_TYPES = ("H3_PROMPT_PACK",)
    FUNCTION = "pack"
    CATEGORY = "MiniMax H3"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING", {"forceInput": True})},
                "optional": {"studio_submit": ("BOOLEAN", {"forceInput": True, "default": False})},
                "hidden": {"dynprompt": "DYNPROMPT", "unique_id": "UNIQUE_ID"}}

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # The editor's timeline is downstream. Invalidate this node and its
        # consumers so execution reads the current cards before Extender runs.
        return float("nan")

    def pack(self, text, dynprompt, unique_id, studio_submit=False):
        if not text.strip():
            return (None,)
        targets = {}
        for nid in dynprompt.all_node_ids():
            node = dynprompt.get_node(nid)
            if (node["class_type"] == "MiniMaxH3Extender"
                    and node["inputs"].get("prompt_pack") == [str(unique_id), 0]):
                targets[nid] = node
        for nid, node in targets.items():
            inputs = node["inputs"]
            state = inputs.get("clips_json", "")
            if not isinstance(state, str):
                continue  # A connected custom clip source owns this timeline.
            cards = json.loads(state or "{}")
            clips = cards if isinstance(cards, list) else cards.setdefault("clips", [])
            if clips and clips[0].get("validated"):
                continue  # The editor has locked the first clip, including its prompt.
            if not studio_submit and len(targets) == 1 and len(clips) <= self.MAX_PROMPTS:
                tail = [card.get("prompt", "") for card in clips[1:]]
                if all(s.strip() for s in tail):
                    return ({"prompts": [text, *tail]},)
            # Native import drops empty or excess cards, and deliberately reuses
            # advanced edits for a repeated pack signature. A Studio submission
            # instead needs this run's text, even if the user submitted it before.
            if not clips:
                clips.append({})
            clips[0]["prompt"] = text
            updated = {**inputs, "clips_json": json.dumps(cards, ensure_ascii=False)}
            dynprompt.override_node(nid, {**node, "inputs": updated})
        return (None,)


class KitH3VideoOutput:
    """Expose the final file already written by the native decoder in ComfyUI history."""

    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "publish"
    CATEGORY = "MiniMax H3"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"video": ("VIDEO",)}}

    def publish(self, video):
        import folder_paths

        path = Path(video.get_stream_source()).resolve()
        root = Path(folder_paths.get_output_directory()).resolve()
        if not path.is_relative_to(root):
            # A custom export is outside /view's scope. Leave it where the user
            # saved it, without exposing that location or making another copy.
            return {"ui": {"videos": []}}
        parent = path.parent.relative_to(root)
        return {"ui": {"videos": [{"filename": path.name, "subfolder": parent.as_posix() if parent.parts else "",
                                   "type": "output"}]}}


NODE_CLASS_MAPPINGS = {
    cls.__name__: cls for cls in (KitH3Resolution, KitH3Continue, KitH3MotionPrompt, KitH3VideoOutput)
}
