"""Local video prompt enhancement for the MiniMax H3 ComfyUI templates."""

import json
import re
import secrets


_VIDEO_SYSTEM_PROMPT = """Polish the user's MiniMax H3 video prompt in the user's language.
Return only the finished video description in plain text. Preserve the scene, subjects,
timeline, shot order, style and constraints. Describe continuous action and camera movement,
and synchronize natural sounds with movement. Respect stillness, a fixed camera and silence
when requested. Preserve every speaker, voice, language, sound cue and line of dialogue
verbatim. Never invent dialogue, narration or lyrics. Do not invent cuts or timestamps.
Use the supplied images in order: <Picture 1> is the first and <Picture 2> is the second.
Keep identities, appearance and roles consistent with their references. Copy all reference
markers and quoted text exactly in their original order. Do not introduce new markers.
Do not include instructions, reasoning, headings, Markdown or explanations."""

_LITERALS = re.compile(
    r'<(?:Picture|Subject|Video|Audio)\s*\d+>|"[^"]+"|“[^”]+”|「[^」]+」|『[^』]+』'
    r"|(?<!\w)'[^']+'(?!\w)|‘[^’]+’", re.IGNORECASE,
)


def _video_caption(value, original):
    if not isinstance(value, str):
        return ""
    text = value.strip()
    # Some of the paired image checkpoints still emit their native JSON envelope.
    if text.startswith("```"):
        if not text.endswith("```"):
            return ""
        text = text.partition("\n")[2][:-3].strip()
    if text.startswith("{"):
        try:
            text = json.loads(text).get("expanded_caption")
        except ValueError:
            return ""
        if not isinstance(text, str):
            return ""
        text = text.strip()
    if re.search(r"</?think>", text, re.IGNORECASE) or re.match(
        r"(?:error:|(?:i(?: am|['’]m) )?sorry[,.]|i (?:cannot|can['’]t) (?:assist|help|fulfill|comply)"
        r"|(?:很?抱歉|对不起)[，,。]|我(?:无法|不能)(?:协助|帮助|提供|完成|生成))", text, re.IGNORECASE,
    ):
        return ""
    # Keep reference assignments and quoted speech intact, including their order.
    if _LITERALS.findall(text) != _LITERALS.findall(original):
        return ""
    return text


class KitH3Prompt:
    RETURN_TYPES = ("STRING",)
    FUNCTION = "generate"
    CATEGORY = "MiniMax H3"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "text": ("STRING", {"multiline": True, "default": ""}),
                "enhance": ("BOOLEAN", {"default": False}),
                "enhancer": ("STRING", {"default": ""}),
            },
            "optional": {"image_1": ("IMAGE",), "image_2": ("IMAGE",)},
        }

    @classmethod
    def IS_CHANGED(cls, enhance=None, **kwargs):
        # Linked inputs are unresolved during ComfyUI's cache check. Only a
        # literal off switch can safely reuse the result on a retry.
        return False if enhance is False else float("nan")

    def generate(self, text, enhance, enhancer, image_1=None, image_2=None):
        # This is the actual result of any upstream switch or string assembly.
        ui = {"kit_h3_original": [text]}
        if not enhance:
            return {"ui": ui, "result": (text,)}
        if not text.strip():
            raise ValueError("请先填写提示词，视频尚未生成。")

        import nodes
        from comfy_extras.nodes_textgen import TextGenerateV2

        # Share the downloaded file with image workflows. Leave residency to
        # ComfyUI so low-VRAM runs can unload Qwen before video sampling.
        clip, = nodes.CLIPLoader().load_clip(clip_name=enhancer, type="minimax", device="default")
        images = {f"image{i}": image for i, image in enumerate((image_1, image_2), 1) if image is not None}
        # Use the official H3 template's Qwen sampling parameters with a fresh seed.
        generated = TextGenerateV2.execute(
            clip=clip, prompt=text, images=images, system_prompt=_VIDEO_SYSTEM_PROMPT,
            thinking=False, use_default_template=True, max_length=8192,
            sampling_mode={
                "sampling_mode": "on", "temperature": 1, "top_k": 20, "top_p": 0.95,
                "min_p": 0, "repetition_penalty": 1, "presence_penalty": 0,
                "seed": secrets.randbits(50),
            },
        )
        # Only output 0 is the final answer. Keep an explicit empty history slot
        # for the queue warning while the video generator receives the original.
        caption = _video_caption(generated[0], text)
        ui["kit_h3_enhanced"] = [caption]
        return {"ui": ui, "result": (caption or text,)}
