import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gate.profiles import load_profile
from packages.colab.h3_prompt import KitH3Prompt


EXAMPLES = Path(__file__).resolve().parents[1] / "profiles/examples"
VIDEO = load_profile(EXAMPLES / "minimax-h3-video")
ORIGINAL = '<Picture 2> 的女孩转身向 <Picture 1> 的男孩用粤语说：“你好吗？”\n只能听见海浪和对白。'
POLISHED = '镜头平移，' + ORIGINAL + '海浪声随潮水渐强。'


@pytest.fixture
def qwen(monkeypatch):
    clip = object()
    loader = Mock(return_value=(clip,))
    generate = Mock(return_value=(POLISHED, "private reasoning"))
    monkeypatch.setitem(sys.modules, "nodes", SimpleNamespace(CLIPLoader=lambda: SimpleNamespace(load_clip=loader)))
    monkeypatch.setitem(sys.modules, "comfy_extras.nodes_textgen", SimpleNamespace(
        TextGenerateV2=SimpleNamespace(execute=generate),
    ))
    return clip, loader, generate


def test_h3_prompt_is_optional_and_needs_no_comfyui_or_enhancer_when_disabled(monkeypatch):
    monkeypatch.setitem(sys.modules, "nodes", None)
    monkeypatch.setitem(sys.modules, "comfy_extras.nodes_textgen", None)
    node = KitH3Prompt()
    inputs = node.INPUT_TYPES()
    assert list(inputs["required"]) == ["text", "enhance", "enhancer"]
    assert inputs["required"]["text"][1]["multiline"] is True
    assert inputs["required"]["enhance"] == ("BOOLEAN", {"default": False})
    assert inputs["required"]["enhancer"][0] == "STRING"
    assert inputs["optional"] == {"image_1": ("IMAGE",), "image_2": ("IMAGE",)}
    assert node.RETURN_TYPES == ("STRING",)
    text = "  " + ORIGINAL + "\n"
    assert getattr(node, node.FUNCTION)(text, False, "", object()) == {
        "ui": {"kit_h3_original": [text]}, "result": (text,),
    }
    assert node.IS_CHANGED(enhance=False) is False
    assert math.isnan(node.IS_CHANGED(enhance=True))
    assert math.isnan(node.IS_CHANGED(enhance=None))
    with pytest.raises(ValueError, match="填写提示词"):
        node.generate("  ", True, "model.safetensors")


@pytest.mark.parametrize("mid", ["pe-gptq", "pe-27b", "pe-heretic-9b", "pe-heretic-27b"])
def test_paired_qwen_uses_video_instructions_and_physical_image_order(qwen, mid):
    clip, loader, generate = qwen
    name = Path(VIDEO.models[mid].dest).name
    first, second = object(), object()
    out = KitH3Prompt().generate(ORIGINAL, True, name, first, second)
    assert out == {"ui": {"kit_h3_original": [ORIGINAL], "kit_h3_enhanced": [POLISHED]}, "result": (POLISHED,)}
    loader.assert_called_once_with(clip_name=name, type="minimax", device="default")
    call = generate.call_args.kwargs
    assert call["clip"] is clip and call["prompt"] == ORIGINAL
    assert list(call["images"].items()) == [("image1", first), ("image2", second)]
    assert call["thinking"] is False and call["use_default_template"] is True
    instructions = call["system_prompt"].lower()
    assert all(word in instructions for word in ("video", "camera", "sound", "language", "never invent dialogue"))
    assert "aspect_ratio" not in instructions
    template = EXAMPLES / "minimax-h3-image/workflows/official_minimax_h3_image_edit.json"
    nodes = json.loads(template.read_text(encoding="utf-8"))["nodes"]
    defaults = next(n for n in nodes if n["type"] == "TextGenerateV2")["widgets_values_named"]
    sampling = call["sampling_mode"]
    assert sampling["sampling_mode"] == defaults["sampling_mode"] == "on"
    for key in ("temperature", "top_k", "top_p", "min_p", "repetition_penalty", "presence_penalty"):
        assert sampling[key] == defaults["sampling_mode." + key]
    assert 0 <= sampling["seed"] < 2**64


def test_qwen_without_or_with_one_image_and_json_result(qwen):
    _, _, generate = qwen
    node = KitH3Prompt()
    image = object()
    raw = '小船慢慢靠岸。'
    caption = '小船慢慢靠岸，水面泛起涟漪。'
    envelope = json.dumps({"expanded_caption": caption, "aspect_ratio": "1:1"})
    for ref, value in ((None, envelope), (image, "```json\n" + envelope + "\n```")):
        generate.return_value = (value, "do not archive")
        out = node.generate(raw, True, "paired.safetensors", ref)
        assert generate.call_args.kwargs["images"] == ({"image1": image} if ref is not None else {})
        assert out == {"ui": {"kit_h3_original": [raw], "kit_h3_enhanced": [caption]}, "result": (caption,)}


@pytest.mark.parametrize("value", [
    None, "", "   ", "<think>unfinished", "<think>draft</think>", '{"expanded_caption":',
    '{"expanded_caption":""}', '{"error":"not available"}', "I'm sorry, I cannot assist.",
    "抱歉，我不能完成这个请求。", "ERROR: generation failed",
])
def test_no_usable_answer_runs_with_original_and_reports_empty_slot(qwen, value):
    _, _, generate = qwen
    generate.return_value = (value, "a thought that must not become the prompt")
    text = "  山谷里飘着雨。\n"
    assert KitH3Prompt().generate(text, True, "paired.safetensors") == {
        "ui": {"kit_h3_original": [text], "kit_h3_enhanced": [""]}, "result": (text,),
    }


@pytest.mark.parametrize("changed", [
    POLISHED.replace("<Picture 2>", "<Picture 1>"),
    POLISHED.replace("<Picture 2>", "<Picture 3>"),
    POLISHED.replace("你好吗？", "How are you?"),
    POLISHED + '男孩说：“我很好！”',
])
def test_dropped_or_reassigned_markers_and_altered_dialogue_do_not_reach_video(qwen, changed):
    _, _, generate = qwen
    generate.return_value = (changed, "")
    out = KitH3Prompt().generate(ORIGINAL, True, "paired.safetensors", object(), object())
    assert out == {"ui": {"kit_h3_original": [ORIGINAL], "kit_h3_enhanced": [""]}, "result": (ORIGINAL,)}


def test_runtime_failure_reaches_comfyui_for_retry(qwen):
    _, _, generate = qwen
    generate.side_effect = RuntimeError("inference failed")
    with pytest.raises(RuntimeError, match="inference failed"):
        KitH3Prompt().generate(ORIGINAL, True, "paired.safetensors")
