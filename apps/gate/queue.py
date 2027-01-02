"""Durable job queue, ComfyUI proxy interception, input rehydration, and eager output archival."""
from __future__ import annotations

import asyncio
import copy
from collections import Counter
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import mimetypes
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterator
from urllib.parse import quote
from uuid import UUID, uuid4

import aiohttp
from aiohttp import web

from .config import Settings
from .db import GateDB, is_upload_image
from .proxy import Proxy, service_headers
from .session import Session
from .state import Event, State
from .storage import (
    ArchiveStore, LocalArchiveStore, _safe_segment, atomic_write_bytes, is_video, save_thumbnail, valid_video_cover, write_thumbnail,
)
from .video import archived_video_thumbnail
from .vault import (
    DEFAULT_PROJECT_ID,
    ProjectVaultManager,
    VaultCorruptError,
    VaultLockedError,
    ciphertext_size_for_plaintext_size,
    decrypt_bytes,
    decrypt_text_field,
    encrypt_async_stream,
    encrypt_bytes,
    encrypt_text_field,
    is_encrypted_text,
    open_decrypted_output_stream,
)

log = logging.getLogger("gate.queue")

_PROMPT_TEXT_NODES = {
    "cliptextencode",
    "cliptextencodeflux",
    "cliptextencodesd3",
    "primitivestringmultiline",
    "primitivestring",
    "stringmultiline",
    "textencodeqwenimage21",
    "minimaxh3imageconditioning",
}
_SAMPLER_NODES = {
    "ksampler",
    "ksampleradvanced",
    "samplercustom",
    "samplercustomadvanced",
    "minimaxh3sampler",
}
_NEGATIVE_HINTS = (
    "worst quality",
    "bad anatomy",
    "low quality",
    "jpeg artifact",
    "watermark",
    "blurry, ugly",
    "overexposed",
    "extra fingers",
    "deformed",
    "低质量",
    "最差质量",
    "色调艳丽，过曝",
    "静态，细节模糊不清",
    "畸形",
)
_SYSTEM_BOILERPLATE_HINTS = (
    "reason in the thinking section first",
    "must be exactly one json object",
    "expanded_caption and aspect_ratio",
    "every ascii double quotation mark",
    "do not output text outside that object",
    "you are a helpful prompt enhancer",
    "rewrite the user's image prompt",
    "<<prompt>>",
    "{prompt}",
)
_POISONED_TITLE_HINTS = (
    "system_prompt",
    "system prompt",
    "task_prompt",
    "task prompt",
    "negative",
    "负向",
    "反向提示词",
)
_ENHANCED_OUTPUT_NODES = (
    "previewany",
    "showtext",
    "displayany",
    "jsonextractstring",
    "textgenerate",
)
_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_MAX_THUMB_CAPTURE_BYTES = 20 * 1024 * 1024


def is_poisoned_prompt_text(text: str, prompt_dict: dict[str, Any] | None = None) -> bool:
    """Return True if `text` is blank, negative boilerplate, or an LLM enhancer system/template prompt."""
    s = (text or "").strip()
    if not s:
        return True
    if prompt_dict and _h3_prompt_node(prompt_dict):
        # Startup repair must not replace a resolved H3 caption with a static
        # guess just because the user mentioned a negative direction.
        return False
    low = s.lower()
    if any(h in low for h in _NEGATIVE_HINTS):
        return True
    if any(h in low for h in _SYSTEM_BOILERPLATE_HINTS):
        return True
    if isinstance(prompt_dict, dict) and prompt_dict:
        bad_ids = _collect_poisoned_node_ids(prompt_dict)
        for bid in bad_ids:
            bnode = prompt_dict.get(bid)
            if not isinstance(bnode, dict):
                continue
            binp = bnode.get("inputs") or {}
            if isinstance(binp, dict):
                for v in binp.values():
                    if isinstance(v, str) and v.strip() == s:
                        return True
    return False


def _canonical_uuid(raw: str | None = None) -> str:
    """Return a canonical lowercase hyphenated UUID string."""
    s = (raw or "").strip()
    if s:
        try:
            return str(UUID(s))
        except ValueError:
            pass
    return str(uuid4())


def _ext_from_mime(mime: str) -> str:
    guessed = mimetypes.guess_extension(mime.split(";")[0].strip()) if mime else None
    if guessed == ".jpe":
        return ".jpg"
    return guessed or ".bin"


def _guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    m, _ = mimetypes.guess_type(filename)
    return m or fallback


def _collect_poisoned_node_ids(prompt_dict: dict[str, Any]) -> set[str]:
    poisoned: set[str] = set()
    for nid, node in prompt_dict.items():
        if not isinstance(node, dict):
            continue
        nid_s = str(nid)
        ct = str(node.get("class_type") or "").lower()
        meta = node.get("_meta")
        title = str(meta.get("title") or "").strip().lower() if isinstance(meta, dict) else ""
        if title and any(h in title for h in _POISONED_TITLE_HINTS):
            poisoned.add(nid_s)
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        for bad_key in ("negative", "system_prompt", "neg_prompt", "negative_prompt"):
            ref = inputs.get(bad_key)
            if isinstance(ref, list) and ref:
                poisoned.add(str(ref[0]))
        if "replace" in ct or ct == "stringreplace":
            # In StringReplace, `string` is the LLM template ("User prompt: <<PROMPT>>") and `find` is the token;
            # `replace` is the actual user prompt!
            for tmpl_key in ("string", "find"):
                ref = inputs.get(tmpl_key)
                if isinstance(ref, list) and ref:
                    poisoned.add(str(ref[0]))
    return poisoned


def _resolve_linked_text(
    prompt_dict: dict[str, Any],
    val: Any,
    *,
    poisoned_ids: set[str] | None = None,
    visited: set[str] | None = None,
    depth: int = 0,
    preserve_user_text: bool = False,
) -> str:
    if depth > 12:
        return ""
    if isinstance(val, str):
        if preserve_user_text:
            return val
        s = val.strip()
        return "" if is_poisoned_prompt_text(s) else s
    if not (isinstance(val, list) and len(val) >= 1):
        return ""
    ref_id = str(val[0])
    if poisoned_ids and ref_id in poisoned_ids:
        return ""
    seen = set(visited or ())
    if ref_id in seen:
        return ""
    seen.add(ref_id)
    node = prompt_dict.get(ref_id)
    if not isinstance(node, dict):
        return ""
    ct = str(node.get("class_type") or "").lower()
    inputs = node.get("inputs") or {}
    if not isinstance(inputs, dict):
        return ""

    # Node-type-aware upstream routing for prompt enhancers, switches, templates, and multi-hop conditioning
    if "switch" in ct:
        # Trace raw user branch (`on_false`) first so even when Prompt Enhancer (`switch=True`) is enabled
        # we always recover the user's original typed prompt; fall back to `on_true` which also traces
        # upstream through JsonExtractString -> TextGenerate -> StringReplace.replace to the same user prompt.
        ordered_keys = ("on_false", "on_true", "false", "true", "input_a", "input_b")
    elif ct == "previewany" or "preview" in ct or "showtext" in ct:
        ordered_keys = ("source", "text", "value", "input")
    elif "jsonextract" in ct:
        ordered_keys = ("json_string", "json", "text", "source")
    elif "replace" in ct:
        ordered_keys = ("replace", "replacement")
    elif "textgenerate" in ct or "llm" in ct or "vlm" in ct or "qwen" in ct and "encode" not in ct:
        ordered_keys = ("prompt", "user_prompt", "text")
    else:
        ordered_keys = ("positive", "conditioning", "text", "value", "prompt", "caption", "t5xxl", "clip_l", "string", "source")

    for k in ordered_keys:
        if k in inputs:
            res = _resolve_linked_text(
                prompt_dict,
                inputs[k],
                poisoned_ids=poisoned_ids,
                visited=seen,
                depth=depth + 1,
                preserve_user_text=preserve_user_text,
            )
            if res:
                return res
    return ""


def _resolve_linked_int(prompt_dict: dict[str, Any], val: Any, depth: int = 0) -> int | None:
    if depth > 6:
        return None
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, list) and len(val) >= 1:
        ref_id = str(val[0])
        node = prompt_dict.get(ref_id)
        if isinstance(node, dict):
            inputs = node.get("inputs") or {}
            for k in ("value", "seed", "noise_seed"):
                if k in inputs:
                    res = _resolve_linked_int(prompt_dict, inputs[k], depth + 1)
                    if res is not None:
                        return res
    return None


def _h3_prompt_node(prompt_dict: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if isinstance(prompt_dict, dict):
        for nid, node in prompt_dict.items():
            if isinstance(node, dict) and node.get("class_type") == "KitH3Prompt" and isinstance(node.get("inputs"), dict):
                return str(nid), node["inputs"]
    return None


def extract_prompt_text(prompt_dict: dict[str, Any], extra_data: dict[str, Any] | None = None) -> str:
    """Extract the user's positive prompt from a ComfyUI prompt graph (ignoring LLM system/negative nodes)."""
    if not isinstance(prompt_dict, dict) or not prompt_dict:
        return ""
    h3 = _h3_prompt_node(prompt_dict)
    if h3:
        # The video adapter owns the original, including dialogue and negative
        # directions. Other text fields and switches can belong to the sampler.
        return _resolve_linked_text(prompt_dict, h3[1].get("text"), preserve_user_text=True)
    poisoned_ids = _collect_poisoned_node_ids(prompt_dict)

    # 1. Follow sampler & conditioning 'positive' links across multi-hop & enhancer graphs
    for nid, node in prompt_dict.items():
        if not isinstance(node, dict) or str(nid) in poisoned_ids:
            continue
        ct = str(node.get("class_type") or "").lower()
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        if ct in _SAMPLER_NODES or "positive" in inputs:
            pos = inputs.get("positive")
            if pos is not None:
                txt = _resolve_linked_text(prompt_dict, pos, poisoned_ids=poisoned_ids)
                if txt:
                    return txt[:1000]

    # 2. Check StringReplace.replace / ComfySwitchNode.on_false directly if sampler uses custom port names
    for nid, node in prompt_dict.items():
        if not isinstance(node, dict) or str(nid) in poisoned_ids:
            continue
        ct = str(node.get("class_type") or "").lower()
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        if "switch" in ct and "on_false" in inputs:
            txt = _resolve_linked_text(prompt_dict, inputs["on_false"], poisoned_ids=poisoned_ids)
            if txt:
                return txt[:1000]
        if "replace" in ct and "replace" in inputs:
            txt = _resolve_linked_text(prompt_dict, inputs["replace"], poisoned_ids=poisoned_ids)
            if txt:
                return txt[:1000]

    # 3. Fallback: scan text/conditioning nodes not in poisoned_ids, preferring nodes explicitly titled Prompt
    titled_candidates: list[str] = []
    other_candidates: list[str] = []
    for nid, node in prompt_dict.items():
        if not isinstance(node, dict) or str(nid) in poisoned_ids:
            continue
        ct = str(node.get("class_type") or "").lower()
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        meta = node.get("_meta")
        title = str(meta.get("title") or "").strip().lower() if isinstance(meta, dict) else ""
        is_prompt_title = title in ("prompt", "positive prompt", "positive", "user prompt", "提示词", "正向提示词")
        if ct in _PROMPT_TEXT_NODES or "clip" in ct or is_prompt_title or "text" in inputs or "prompt" in inputs:
            for k in ("text", "prompt", "value", "caption", "t5xxl", "clip_l"):
                val = inputs.get(k)
                if isinstance(val, str) and not is_poisoned_prompt_text(val):
                    s = val.strip()
                    if is_prompt_title:
                        titled_candidates.append(s)
                    else:
                        other_candidates.append(s)
    if titled_candidates:
        return titled_candidates[0][:1000]
    if other_candidates:
        return other_candidates[0][:1000]
    return ""


def _clean_enhanced_candidate(raw: str) -> str:
    s = _THINK_TAG_RE.sub("", raw or "").strip()
    if not s:
        return ""
    # Unwrap JSON `{"expanded_caption": "..."}` if present
    if "expanded_caption" in s:
        start = s.find("{")
        end = s.rfind("}")
        if 0 <= start < end:
            try:
                parsed = json.loads(s[start : end + 1])
                if isinstance(parsed, dict) and isinstance(parsed.get("expanded_caption"), str):
                    s = parsed["expanded_caption"].strip()
            except ValueError:
                pass
    return s


def _is_bool_literal(val: Any) -> bool:
    if isinstance(val, bool):
        return True
    if isinstance(val, str):
        return val.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off")
    return False


def _resolve_linked_bool(prompt_dict: dict[str, Any], val: Any, depth: int = 0) -> bool | None:
    # Tradeoff: fixed depth cap matches studio.js `resolvePromptBool` (depth > 8) to bound cyclic graphs without per-call visited sets.
    if depth > 8:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    if isinstance(val, list) and len(val) >= 1:
        node = prompt_dict.get(str(val[0]))
        if isinstance(node, dict):
            inputs = node.get("inputs") or {}
            if isinstance(inputs, dict):
                for k in ("value", "switch", "boolean", "bool"):
                    if k in inputs:
                        res = _resolve_linked_bool(prompt_dict, inputs[k], depth + 1)
                        if res is not None:
                            return res
                if str(node.get("class_type") or "").lower() == "reroute":
                    for child_v in inputs.values():
                        res = _resolve_linked_bool(prompt_dict, child_v, depth + 1)
                        if res is not None:
                            return res
    return None


# Tradeoff: substring boundary tokens intentionally catch custom encode/decode/sampler/latent node variants
# (e.g. SenseNovaInterleaveDecode, TextEncodeQwenImage21) without maintaining brittle exact-name whitelists.
_NON_PROMPT_ENHANCER_BOUNDARY_RE = re.compile(
    r"(sampler|textencode|conditioning|startloop|endloop|loadimage|loadvideo|"
    r"vaeencode|vaedecode|interleavedecode|latent|loader|lora|saveimage|savevideo|"
    r"createvideo|videocombine|numberconvert|mathexpression)",
    re.IGNORECASE,
)


def _is_static_bool_switch_source(prompt_dict: dict[str, Any], sw_val: Any, depth: int = 0) -> bool:
    if depth > 8:
        return False
    if _is_bool_literal(sw_val):
        return True
    if isinstance(sw_val, list) and len(sw_val) >= 1:
        src = prompt_dict.get(str(sw_val[0]))
        if isinstance(src, dict):
            sct = str(src.get("class_type") or "").lower()
            sinps = src.get("inputs") if isinstance(src.get("inputs"), dict) else {}
            if sct in ("primitiveboolean", "boolean", "bool") and "value" in sinps:
                if any(isinstance(v, list) for k, v in sinps.items() if k != "value"):
                    return False
                return _is_static_bool_switch_source(prompt_dict, sinps.get("value"), depth + 1)
            if sct == "reroute" and sinps:
                return any(_is_static_bool_switch_source(prompt_dict, v, depth + 1) for v in sinps.values())
    return False


def _traces_to_enhancer_llm(prompt_dict: dict[str, Any], val: Any) -> bool:
    """Trace a switch value branch upstream to an enhancer LLM without crossing non-prompt boundaries.

    Uses iterative `visited` memoization across the pure-text subgraph (bounded by
    `_NON_PROMPT_ENHANCER_BOUNDARY_RE`) so diamond text DAGs are visited once and deep
    `on_false` branches never suffer asymmetric depth truncation.
    """
    if not isinstance(prompt_dict, dict) or not (isinstance(val, list) and len(val) >= 1):
        return False
    stack = [str(val[0])]
    visited: set[str] = set()
    while stack:
        nid = stack.pop()
        if nid in visited:
            continue
        visited.add(nid)
        node = prompt_dict.get(nid)
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        ct_low = ct.lower()
        if "textgenerate" in ct_low or "jsonextract" in ct_low:
            return True
        if _NON_PROMPT_ENHANCER_BOUNDARY_RE.search(ct):
            continue
        inps = node.get("inputs")
        if not isinstance(inps, dict):
            continue
        iter_vals = (
            (inps.get("on_true"), inps.get("on_false"))
            if "switch" in ct_low
            else tuple(inps.values())
        )
        for child_v in iter_vals:
            if isinstance(child_v, list) and len(child_v) >= 1:
                stack.append(str(child_v[0]))
    return False


def _collect_enhancer_switch_ids(prompt_dict: dict[str, Any]) -> set[str]:
    """Identify true outer Prompt Enhancer master switches across all workflows.

    Four structural invariants:
    1. Both `on_true` and `on_false` value branches exist (excludes single-sided loop gates).
    2. `switch` comes from a static boolean or boolean primitive (excludes runtime predicates).
    3. `on_true` traces via pure text nodes to `TextGenerate*`/`JsonExtract*` while `on_false` does not
       (excludes downstream feature switches such as Krea-2 LoRA trigger-word concatenation).
    4. Outer master switches take precedence over sub-switches nested strictly inside `on_true`
       (preserves subordinate toggles such as SenseNova-U1's topic classifier switch).
    """
    if not isinstance(prompt_dict, dict) or not prompt_dict:
        return set()
    candidates: set[str] = set()
    for nid, node in prompt_dict.items():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "").lower()
        inps = node.get("inputs")
        if "switch" not in ct or not isinstance(inps, dict):
            continue
        if inps.get("on_true") is None or inps.get("on_false") is None:
            continue
        if not _is_static_bool_switch_source(prompt_dict, inps.get("switch")):
            continue
        if not _traces_to_enhancer_llm(prompt_dict, inps.get("on_true")):
            continue
        if _traces_to_enhancer_llm(prompt_dict, inps.get("on_false")):
            continue
        candidates.add(str(nid))

    if len(candidates) <= 1:
        return candidates

    # Tradeoff: valid ComfyUI pure-text subgraphs are acyclic DAGs (loops cross StartLoop/EndLoop boundaries)
    # and subordinate switches sit strictly inside their outer master switch's `on_true` subgraph.
    nested: set[str] = set()
    for outer_id in candidates:
        outer_inps = (prompt_dict.get(outer_id) or {}).get("inputs") or {}
        start = outer_inps.get("on_true")
        stack = [str(start[0])] if isinstance(start, list) and len(start) >= 1 else []
        visited: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in visited or cur == outer_id:
                continue
            visited.add(cur)
            if cur in candidates:
                nested.add(cur)
            cur_node = prompt_dict.get(cur)
            if not isinstance(cur_node, dict):
                continue
            cur_ct = str(cur_node.get("class_type") or "")
            if _NON_PROMPT_ENHANCER_BOUNDARY_RE.search(cur_ct):
                continue
            cur_inps = cur_node.get("inputs")
            if isinstance(cur_inps, dict):
                iter_vals = (
                    (cur_inps.get("on_true"), cur_inps.get("on_false"))
                    if "switch" in cur_ct.lower()
                    else tuple(cur_inps.values())
                )
                for cv in iter_vals:
                    if isinstance(cv, list) and len(cv) >= 1:
                        stack.append(str(cv[0]))
    return candidates - nested


ENHANCER_EMPTY_WARNING = (
    "提示词增强模型未返回有效描述（可能触发了扩写审查或思考超长截断），"
    "本次生图收到空提示词并直接输出了原图或默认画面。建议关闭「提示词增强」后重新运行。"
)


def _h3_enhancement(prompt_dict: dict[str, Any], outputs: dict[str, Any]) -> tuple[str, bool] | None:
    """Return (caption, explicit empty result) for H3, or None for other graphs."""
    h3 = _h3_prompt_node(prompt_dict)
    if not h3:
        return None
    nid, inputs = h3
    output = outputs.get(nid)
    # A linked switch may invert or combine values. Only the running node
    # knows its result, and only the enabled branch emits this history slot.
    switch = inputs.get("enhance")
    if not isinstance(switch, list) and _resolve_linked_bool(prompt_dict, switch) is not True:
        return "", False
    if not isinstance(output, dict) or "kit_h3_enhanced" not in output:
        return "", False
    values = output["kit_h3_enhanced"]
    if not isinstance(values, list):
        values = [values]
    caption = next((v.strip() for v in values if isinstance(v, str) and v.strip()), "")
    return caption, not caption


def extract_enhanced_prompt(
    prompt_dict: dict[str, Any],
    history_item: dict[str, Any],
    raw_prompt: str = "",
) -> str:
    """Extract LLM-expanded prompt from ComfyUI `/history/{pid}` outputs when Prompt Enhancer ran."""
    if not isinstance(history_item, dict):
        return ""
    outputs = history_item.get("outputs")
    if not isinstance(outputs, dict) or not outputs:
        return ""
    h3 = _h3_enhancement(prompt_dict, outputs)
    if h3 is not None:
        return h3[0]
    # If the workflow contains true enhancer master switches and ALL of them resolved to False, enhancer was disabled.
    # Never fall back to unrelated feature switches (LoRA/trim/self-correction), which would drop real LLM captions.
    if isinstance(prompt_dict, dict) and prompt_dict:
        enhancer_switch_ids = _collect_enhancer_switch_ids(prompt_dict)
        enh_switches: list[bool] = []
        saw_unresolved = False
        for nid in enhancer_switch_ids:
            node = prompt_dict.get(nid)
            inputs = node.get("inputs") if isinstance(node, dict) else None
            if isinstance(inputs, dict) and "switch" in inputs:
                resolved = _resolve_linked_bool(prompt_dict, inputs.get("switch"))
                if resolved is None:
                    saw_unresolved = True
                else:
                    enh_switches.append(resolved)
        if enh_switches and not saw_unresolved and not any(enh_switches):
            return ""

    raw_norm = (raw_prompt or "").strip()
    prioritized: list[str] = []
    fallback: list[str] = []

    for nid, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        node = prompt_dict.get(str(nid)) if isinstance(prompt_dict, dict) else None
        ct = str(node.get("class_type") or "").lower() if isinstance(node, dict) else ""
        is_enh_node = any(tag in ct for tag in _ENHANCED_OUTPUT_NODES)
        for field_key in ("text", "string", "strings", "result", "value"):
            vals = node_out.get(field_key)
            if isinstance(vals, str):
                vals_iter = [vals]
            elif isinstance(vals, list):
                vals_iter = [x for x in vals if isinstance(x, str)]
            else:
                continue
            for v in vals_iter:
                cleaned = _clean_enhanced_candidate(v)
                if not cleaned or len(cleaned) < 8 or is_poisoned_prompt_text(cleaned):
                    continue
                if raw_norm and cleaned == raw_norm:
                    continue
                if is_enh_node:
                    prioritized.append(cleaned)
                else:
                    fallback.append(cleaned)

    chosen = prioritized[0] if prioritized else (fallback[0] if fallback else "")
    return chosen[:4000] if chosen else ""


def detect_enhancer_empty_output(
    prompt_dict: dict[str, Any],
    history_item: dict[str, Any],
    raw_prompt: str = "",
) -> bool:
    """Return True when Prompt Enhancer was active (`switch=True`) for a non-empty user prompt,
    yet `JsonExtractString` / `PreviewAny` silently output an empty string `""` (LLM refusal or `<think>` truncation).
    """
    if not isinstance(prompt_dict, dict) or not prompt_dict or not isinstance(history_item, dict):
        return False
    outputs = history_item.get("outputs")
    if not isinstance(outputs, dict) or not outputs:
        return False
    h3 = _h3_enhancement(prompt_dict, outputs)
    if h3 is not None:
        return h3[1]
    if not (raw_prompt or "").strip():
        return False

    enhancer_switch_ids = _collect_enhancer_switch_ids(prompt_dict)
    has_active_enhancer_switch = False
    for nid in enhancer_switch_ids:
        node = prompt_dict.get(nid)
        if not isinstance(node, dict):
            continue
        inps = node.get("inputs") or {}
        if not isinstance(inps, dict):
            continue
        resolved = _resolve_linked_bool(prompt_dict, inps.get("switch"))
        # Tradeoff: when a recognized enhancer switch has an unresolvable `None` source, keep checking actual `/history`
        # enhancer output slots conservatively rather than suppressing empty-output warnings silently.
        if resolved is None or resolved is True:
            has_active_enhancer_switch = True
            break

    if not has_active_enhancer_switch:
        return False

    if extract_enhanced_prompt(prompt_dict, history_item, raw_prompt=raw_prompt):
        return False

    saw_enhancer_output_slot = False
    for nid, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        node = prompt_dict.get(str(nid))
        ct = str(node.get("class_type") or "").lower() if isinstance(node, dict) else ""
        if not any(tag in ct for tag in _ENHANCED_OUTPUT_NODES):
            continue
        for field_key in ("text", "string", "strings", "result", "value"):
            if field_key not in node_out:
                continue
            vals = node_out.get(field_key)
            vals_iter = [vals] if isinstance(vals, str) else ([x for x in vals if isinstance(x, str)] if isinstance(vals, list) else [])
            saw_enhancer_output_slot = True
            for v in vals_iter:
                if _clean_enhanced_candidate(v).strip():
                    return False
    return saw_enhancer_output_slot


def _archive_prompts(prompt_dict: dict[str, Any], item: dict[str, Any], raw_prompt: str) -> tuple[str, str, str]:
    """Use the same resolved prompt, caption and warning for live jobs and imported history."""
    h3 = _h3_prompt_node(prompt_dict)
    outputs = item.get("outputs")
    if h3 and isinstance(outputs, dict):
        # A static graph can't tell which switch branch ran or join arbitrary
        # strings. Older histories without this slot retain the graph fallback.
        output = outputs.get(h3[0])
        original = output.get("kit_h3_original") if isinstance(output, dict) else None
        if isinstance(original, list) and original and isinstance(original[0], str):
            raw_prompt = original[0]
    caption = extract_enhanced_prompt(prompt_dict, item, raw_prompt)
    if caption or not detect_enhancer_empty_output(prompt_dict, item, raw_prompt):
        return raw_prompt, caption, ""
    if h3:
        return raw_prompt, "", "提示词润色未返回有效内容，本次视频已使用你填写的原文。"
    return raw_prompt, "", ENHANCER_EMPTY_WARNING


def _is_h3_video_graph(prompt: dict[str, Any]) -> bool:
    return any(
        isinstance(node, dict) and node.get("class_type") in (
            "KitH3Prompt", "KitH3Continue", "KitH3MotionPrompt", "KitH3VideoOutput",
            "MiniMaxH3ReferenceToVideo", "MiniMaxH3ImageToVideo", "MiniMaxH3Extender",
            "MiniMaxH3FunControlNetApply", "MiniMaxH3MotionContextDiskFinalDecode",
        )
        for node in prompt.values()
    )


def _history_media(prompt: dict[str, Any], history: dict[str, Any]) -> list[tuple[str, str, str, str, str]]:
    """Collect ComfyUI media references, excluding H3 source and preview files."""
    outputs = history.get("outputs")
    if not isinstance(outputs, dict):
        return []
    h3_video = _is_h3_video_graph(prompt)
    collected = []
    seen = set()
    for nid, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        # Ignore plugin-specific preview fields such as h3_video. KitH3VideoOutput
        # publishes a standard videos entry only inside ComfyUI's output root.
        for key in ("images", "videos", "gifs", "audio"):
            entries = node_out.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                fn = str(entry.get("filename") or "").strip()
                sub = str(entry.get("subfolder") or "").strip()
                ftype = str(entry.get("type") or "output").strip()
                if h3_video and ftype in ("input", "temp"):
                    continue  # LoadVideo and intermediate previews aren't generated clips.
                if not fn or (fn, sub, ftype) in seen:
                    continue
                seen.add((fn, sub, ftype))
                collected.append((str(nid), key, fn, sub, ftype))
    return collected


def _strip_orphaned_null_class_nodes(prompt_dict: dict[str, Any]) -> int:
    """Drop isolated zero-input nodes with null/empty `class_type` (e.g. broken MarkdownNote placeholders).

    Real missing execution nodes either have inputs or are referenced by a downstream node's inputs,
    so they are intentionally preserved to fail loudly in ComfyUI validation.
    """
    if not isinstance(prompt_dict, dict):
        return 0
    referenced: set[str] = set()
    for node in prompt_dict.values():
        if not isinstance(node, dict):
            continue
        inps = node.get("inputs")
        if not isinstance(inps, dict):
            continue
        for val in inps.values():
            if isinstance(val, list) and len(val) >= 1 and val[0] is not None:
                referenced.add(str(val[0]))
    to_remove: list[str] = []
    for nid, node in prompt_dict.items():
        if not isinstance(node, dict):
            continue
        ct = node.get("class_type")
        has_class = isinstance(ct, str) and bool(ct.strip())
        inps = node.get("inputs")
        has_inputs = isinstance(inps, dict) and len(inps) > 0
        if not has_class and str(nid) not in referenced and not has_inputs:
            to_remove.append(nid)
    for nid in to_remove:
        prompt_dict.pop(nid, None)
    return len(to_remove)


def _randomize_zero_textgen_seeds(prompt_dict: dict[str, Any], *, force_new: bool = False) -> None:
    """Prevent `TextGenerateV2` / `TextGenerate` from locking onto hardcoded `seed=0` ComfyUI cache."""
    if not isinstance(prompt_dict, dict):
        return
    for node in prompt_dict.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "").lower()
        if "textgenerate" not in ct:
            continue
        inps = node.get("inputs")
        if not isinstance(inps, dict):
            continue
        if "sampling_mode.seed" in inps and not isinstance(inps["sampling_mode.seed"], list):
            if force_new or inps["sampling_mode.seed"] == 0:
                inps["sampling_mode.seed"] = secrets.randbelow((1 << 50) - 1) + 1
        sm = inps.get("sampling_mode")
        if isinstance(sm, dict) and "seed" in sm and not isinstance(sm["seed"], list):
            if force_new or sm["seed"] == 0:
                sm["seed"] = secrets.randbelow((1 << 50) - 1) + 1


def extract_seed(prompt_dict: dict[str, Any]) -> int | None:
    if not isinstance(prompt_dict, dict):
        return None
    for node in prompt_dict.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs") or {}
        for k in ("seed", "noise_seed"):
            if k in inputs:
                val = _resolve_linked_int(prompt_dict, inputs[k])
                if val is not None:
                    return val
    return None


def _media_slots(prompt_dict: dict[str, Any]) -> Iterator[tuple[str, str, Any, Any]]:
    """Keep custom slot names eligible for both archive lookup and substitution."""
    h3_video = _is_h3_video_graph(prompt_dict)
    h3_prompt = _h3_prompt_node(prompt_dict) if h3_video else None
    text = h3_prompt[1].get("text") if h3_prompt else None
    text_source = str(text[0]) if isinstance(text, list) and text else None

    def walk(nid: str, field: str, obj: Any) -> Iterator[tuple[str, str, Any, Any]]:
        for key, value in (obj.items() if isinstance(obj, dict) else enumerate(obj)):
            name = str(key) if isinstance(obj, dict) else field
            if name.lower() == "filename_prefix" or name.lower().rsplit("_", 1)[-1] in ("text", "prompt", "caption"):
                continue  # A literal filename in a prompt is not an uploaded image reference.
            if isinstance(value, str) and value.strip():
                yield nid, name, obj, key
            elif isinstance(value, (list, dict)):
                if isinstance(value, list) and len(value) == 2 and isinstance(value[1], int):
                    continue  # A ComfyUI [node_id, output_index] link isn't a file.
                yield from walk(nid, name, value)

    for nid, node in prompt_dict.items():
        if isinstance(node, dict) and isinstance(node.get("inputs"), dict):
            if (str(nid) == text_source or node.get("class_type") == "KitH3Prompt"
                    or str(node.get("class_type")).lower() in _PROMPT_TEXT_NODES):
                continue
            yield from walk(str(nid), "", node["inputs"])


def iter_input_string_values(prompt_dict: dict[str, Any]) -> Iterator[tuple[str, str, str]]:
    for nid, field, owner, key in _media_slots(prompt_dict):
        yield nid, field, owner[key].strip()


def _replace_filename_in_prompt(prompt_dict: dict[str, Any], old_name: str, new_name: str) -> None:
    if old_name == new_name:
        return

    # The job stores one association per asset. Update every matching slot.
    for _, _, owner, key in _media_slots(prompt_dict):
        if owner[key].strip() == old_name:
            owner[key] = new_name


async def startup_restore(settings: Settings, store: ArchiveStore, db_path: Path) -> GateDB:
    """Restore gate.db from remote archive if missing locally, then mark interrupted jobs and repair prompt texts."""
    await store.restore_db_if_missing(db_path)
    db = GateDB(db_path)
    db.mark_all_running_interrupted("gate restarted")
    repaired = db.repair_historical_job_prompts(extract_prompt_text, is_poisoned_prompt_text)
    if repaired:
        log.info("auto-repaired %d historical job prompt_text entries", repaired)
    return db


class _UploadedInputs(dict[str, tuple[str, str]]):
    """Names present on this VM, with their content and ComfyUI's actual name."""

    def add(self, name: str, sha256: str = "", actual: str = "") -> None:
        actual = actual or name
        self[name] = self[actual] = (sha256, actual)

    def resolve(self, name: str, sha256: str) -> str:
        entry = self.get(name)
        if entry and entry[0] == sha256 and self.get(entry[1]) == entry:
            return entry[1]
        return ""


class JobManager:
    """Durable serial job queue, input rehydration, eager output archival, and DB backup coordinator."""

    def __init__(
        self,
        settings: Settings,
        session: Session,
        proxy: Proxy,
        db: GateDB,
        store: ArchiveStore,
        thumbs_dir: Path | None = None,
        poll_interval_s: float = 1.0,
        vault: ProjectVaultManager | None = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.proxy = proxy
        self.db = db
        self.store = store
        self.vault = vault if vault is not None else ProjectVaultManager()
        self.thumbs_dir = thumbs_dir or Path(settings.thumbs_dir or (Path(settings.state_dir).parent / "thumbs"))
        self.poll_interval_s = poll_interval_s

        self._vm_uploaded_files = _UploadedInputs()
        self._filename_aliases: dict[str, str] = {}
        self._poster_slots = asyncio.Semaphore(2)
        self._uploading: Counter[str] = Counter()
        self._deferred_cleanup = False
        self._deleting: dict[str, asyncio.Event] = {}
        self._cleanup_again = False
        self._cleanup_task: asyncio.Task | None = None
        self._thumbnail_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._staging_tasks: dict[str, asyncio.Task] = {}
        self._vm_epoch: int = 0
        self._active_job_id: str | None = None
        self._prompt_in_flight_job_id: str | None = None
        self._canceled_jobs: set[str] = set()
        self._interrupt_sent_jobs: set[str] = set()
        self._inflight_interrupts: dict[str, asyncio.Event] = {}
        self._wake_event = asyncio.Event()
        self._terminal_waiters: dict[str, list[asyncio.Event]] = {}
        self._backup_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._saving_history = False
        self._direct_prompts: set[str] = set()
        # Keep file references, not private prompts, across truncated/cleared VM history.
        self._unsaved: dict[str, list[tuple[str, str, str, str, str]]] = {}
        self._history_unavailable = False
        self._backup_task: asyncio.Task | None = None
        self._db_dirty: bool = False
        self._db_revision = 0
        self._stopped: bool = False
        self._last_state: State = session.machine.state
        self._move_state: dict[str, Any] | None = None
        self._move_runner_task: asyncio.Task[None] | None = None
        self._sync_move_busy: bool = False
        self._move_active_job_ids: set[str] = set()
        self._move_active_project_ids: set[str] = set()
        self._active_move_inflight_tokens: set[str] = set()
        # Only run eager prompt repair if SQLite is already initialized on disk; when defer_init=True
        # (cold DB restore from remote archive), `on_startup` restores gate.db first and then repairs.
        if getattr(self.db, "_initialized", False):
            try:
                self.db.repair_historical_job_prompts(extract_prompt_text, is_poisoned_prompt_text)
            except Exception as exc:  # noqa: BLE001
                log.warning("historical prompt repair skipped: %s", exc)
        session.machine.listeners.append(self._on_session_event)
        session.work_status = self._shutdown_work
        session.confirm_idle = self._confirm_idle

    @property
    def db_dirty(self) -> bool:
        return self._db_dirty

    def _cancel_and_clear_staging_tasks(self) -> None:
        for t in self._staging_tasks.values():
            if not t.done():
                t.cancel()
        self._staging_tasks.clear()

    def _on_session_event(self, ev: Event) -> None:
        prev = self._last_state
        self._last_state = ev.state
        is_vm_switch = bool(ev.note and ev.note.startswith("vm_switched:"))
        if (prev == State.READY and ev.state != State.READY) or is_vm_switch:
            self._unsaved.clear()
            self._direct_prompts.clear()
            self._history_unavailable = False
            self._vm_epoch += 1
            self._vm_uploaded_files.clear()
            self._cancel_and_clear_staging_tasks()
            note_msg = (
                f"Active GPU switched ({ev.note})"
                if is_vm_switch
                else f"VM transitioned from ready to {ev.state.value}: {ev.note}"
            )
            cnt = self.db.mark_all_running_interrupted(note_msg)
            if cnt > 0:
                self.mark_db_dirty()
                self.session.bus.publish("job", {"event": "interrupted", "count": cnt})
                self._schedule_cleanup()
            if ev.state == State.READY:
                self._wake_event.set()
        elif ev.state == State.READY:
            self._vm_epoch += 1
            self._vm_uploaded_files.clear()
            self._cancel_and_clear_staging_tasks()
            self._wake_event.set()

        if ev.state in (State.SLEEPING, State.STOPPING, State.FAILED):
            keep = set(self._active_move_inflight_tokens)
            if self._active_job_id:
                keep.add(self._active_job_id)
            self.vault.release_non_executing_jobs(keep_job_ids=keep)

    def _backend_headers(self) -> dict[str, str]:
        h = service_headers(self.proxy.token_file)
        backend_host = self.proxy.backend.split("://", 1)[-1]
        h["Host"] = backend_host
        h["Origin"] = self.proxy.backend
        return h

    def _notify_terminal(self, job_id: str) -> None:
        waiters = self._terminal_waiters.pop(job_id, [])
        for ev in waiters:
            ev.set()

    @staticmethod
    def _storage_bucket(project_id: str, profile_id: str) -> str:
        pid = (project_id or "").strip() or DEFAULT_PROJECT_ID
        prof = (profile_id or "").strip() or "default"
        if pid == DEFAULT_PROJECT_ID:
            return prof
        return f"{pid}__{prof}"

    def _locked_vault_project_ids(self) -> set[str]:
        """Return vault project IDs that currently have no DEK mounted in server RAM."""
        locked: set[str] = set()
        for p in self.db.list_projects(include_secrets=False):
            if p.get("mode") == "vault" and not self.vault.has_dek_in_memory(p["id"]):
                locked.add(str(p["id"]))
        return locked

    def decrypt_job_for_view(self, job: dict[str, Any], dek: bytes | None) -> dict[str, Any]:
        out = dict(job)
        raw_pjson = out.pop("_raw_prompt_json", None)
        raw_extra = out.pop("_raw_extra_data_json", None)
        cpid = str(out.get("client_prompt_id") or "")
        if is_encrypted_text(out.get("prompt_text")):
            out["prompt_text"] = decrypt_text_field(dek, str(out["prompt_text"]), aad=cpid)
        if is_encrypted_text(out.get("enhanced_prompt")):
            out["enhanced_prompt"] = decrypt_text_field(dek, str(out["enhanced_prompt"]), aad=cpid)
        if raw_pjson and is_encrypted_text(raw_pjson):
            dec_json = decrypt_text_field(dek, str(raw_pjson), aad=cpid)
            if dec_json:
                try:
                    out["prompt"] = json.loads(dec_json)
                except ValueError:
                    out["prompt"] = {}
            else:
                out["prompt"] = {}
        if raw_extra and is_encrypted_text(raw_extra):
            dec_extra = decrypt_text_field(dek, str(raw_extra), aad=cpid)
            if dec_extra:
                try:
                    parsed_ed = json.loads(dec_extra)
                    out["extra_data"] = parsed_ed if isinstance(parsed_ed, dict) else {}
                except ValueError:
                    out["extra_data"] = {}
            else:
                out["extra_data"] = {}
        return out

    def _is_terminal_job_state(self, job: dict[str, Any]) -> bool:
        st = str(job.get("status") or "")
        if st in ("completed", "failed", "canceled"):
            return True
        if st == "interrupted":
            if not self.settings.queue_auto_retry:
                return True
            if int(job.get("retries") or 0) >= int(job.get("max_retries") or 0):
                return True
            if self.session.machine.state in (State.SLEEPING, State.STOPPING, State.FAILED):
                return True
        return False

    def _publish_job_event(self, job: dict[str, Any] | None, event: str = "update") -> None:
        if not job:
            return
        pid = str(job.get("project_id") or DEFAULT_PROJECT_ID)
        payload = {
            "event": event,
            "id": job["id"],
            "project_id": pid,
            "status": job["status"],
            "profile_id": job["profile_id"],
            "queue": self.active_queue_summary(),
        }
        self.session.bus.publish("job", payload)
        if event in ("queued", "running", "archiving", "canceled") and self.session.machine.state == State.READY:
            self.session.bus.publish("state", self.session.status())
        if event == "completed" and job["status"] == "completed":
            proj = self.db.get_project(pid, include_secrets=False)
            is_protected = bool(proj and proj.get("mode") in ("passcode", "vault"))
            safe_prompt = "" if (is_protected or is_encrypted_text(job.get("prompt_text"))) else (job.get("prompt_text") or "")
            self.session._emit_event("job_completed", {
                "id": job["id"],
                "project_id": pid,
                "profile_id": job["profile_id"],
                "accelerator": job.get("accelerator") or self.session.active_accelerator,
                "prompt_text": safe_prompt,
                "elapsed_s": job.get("elapsed_s"),
            })
        if self._is_terminal_job_state(job):
            self.vault.release_inflight_job(pid, job["id"])
            if job["status"] in ("completed", "failed", "canceled"):
                self._notify_terminal(job["id"])
            elif job["status"] == "interrupted" and any(a["kind"] == "job_input" for a in job.get("inputs", [])):
                self._schedule_cleanup()
        gate_cb = getattr(self, "on_private_gate_change", None)
        if callable(gate_cb) and pid != DEFAULT_PROJECT_ID:
            try:
                gate_cb()
            except Exception:  # noqa: BLE001
                pass

    def queue_summary(
        self, profile_id: str | None = None, *, allowed_project_ids: set[str] | None = None
    ) -> dict[str, int]:
        return self.db.count_jobs_by_status(profile_id, allowed_project_ids=allowed_project_ids)

    def active_queue_summary(self, *, allowed_project_ids: set[str] | None = None) -> dict[str, int]:
        pid = self.session.machine.profile if self.session.machine.state == State.READY else None
        return self.queue_summary(pid, allowed_project_ids=allowed_project_ids)

    def has_active_work_for(self, profile_id: str | None) -> bool:
        if self._active_job_id is not None:
            return True
        if not profile_id:
            return False
        return self.db.next_dispatchable_job(
            profile_id,
            include_interrupted_retry=self.settings.queue_auto_retry,
            exclude_project_ids=self._locked_vault_project_ids(),
        ) is not None

    def _shutdown_work(self) -> str:
        if self._active_job_id:
            job = self.db.get_job(self._active_job_id, include_prompt=False)
            return "saving" if job and job["status"] == "archiving" else "running"
        # A read-only history scan is not a save and must not reset a folded warning.
        if self._saving_history:
            return "saving"
        if self._unsaved or (self._history_unavailable and self._direct_prompts and not self.session.queue_unknown):
            return "save_failed"
        profile = self.session.machine.profile
        if self.db._initialized and profile:
            job = self.db.next_dispatchable_job(profile, include_interrupted_retry=self.settings.queue_auto_retry,
                                                 exclude_project_ids=self._locked_vault_project_ids())
            if job and not self._awaiting_recovery(job):
                return "queued"
        return ""

    def _awaiting_recovery(self, job: dict[str, Any]) -> bool:
        # An interrupted row awaiting its first live check is not a runnable job.
        return (job["status"] == "interrupted" and job["error_message"] == "gate restarted"
                and (self.session.queue_unknown or self.session.queue_busy))

    def restore_pending_copies(self) -> None:
        if not self.settings.queue_intercept_enabled:
            self.track_direct("")
        offset = 0
        while True:
            rows = self.db.list_jobs(status="interrupted,failed", q="archive", limit=200, offset=offset)
            for job in rows:
                if (job["comfy_prompt_id"] and job["started_at"] is not None
                        and job["started_at"] >= (self.session.machine.session_started or 0)
                        and job["error_message"].startswith(("archive interrupted:", "archive error:"))):
                    self._unsaved[job["comfy_prompt_id"]] = []
            if len(rows) < 200:
                break
            offset += len(rows)

    def track_direct(self, prompt_id: str) -> None:
        self._direct_prompts.add(prompt_id)

    async def probe_queue(self) -> bool | None:
        busy = await self.proxy.queue_busy()
        if busy is None:
            # Use the Colab kernel, not the same failed tunnel, for the second opinion.
            probe = getattr(self.session.colab, "queue_busy", None)
            if probe:
                busy = await probe(self.session.active_session_name)
        return busy

    async def _confirm_idle(self) -> bool | None:
        busy = await self.probe_queue()
        if busy is not False:
            return busy
        if self.settings.queue_intercept_enabled and not self._direct_prompts:
            return False
        # A direct prompt may have finished since the periodic history scan.
        try:
            await self.sync_backend_history(require_response=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("cannot confirm direct outputs before shutdown: %s", exc)
            # A failed history read is not a failed queue probe. Keep the
            # current batch protected separately until copying can resume.
            self._history_unavailable = True
            return False
        return await self.probe_queue()

    def active_executing_project_id(self) -> str:
        active_jid = self._active_job_id
        if not active_jid:
            return ""
        j = self.db.get_job(active_jid, include_prompt=False)
        if not j or j.get("status") not in ("running", "archiving"):
            return ""
        return str(j.get("project_id") or DEFAULT_PROJECT_ID)

    # ── DB hot backup ─────────────────────────────────────────────────────────
    def mark_db_dirty(self) -> None:
        self._db_revision += 1
        self._db_dirty = True
        if self._stopped:
            return
        if self._backup_task is None or self._backup_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._backup_task = loop.create_task(self._debounced_backup())

    async def _debounced_backup(self) -> None:
        try:
            delay = self.settings.db_backup_debounce_s
            while self._db_dirty and not self._stopped:
                if delay > 0:
                    await asyncio.sleep(delay)
                if not (await self.backup_now())["ok"]:
                    break  # Leave failed saves dirty for the next change or shutdown.
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("debounced DB backup failed: %s", e)

    async def backup_now(self) -> dict[str, Any]:
        async with self._backup_lock:
            revision = self._db_revision
            snap_path = Path(self.settings.state_dir) / f"gate.db.snap.{uuid4().hex[:8]}.tmp"
            snap_fut: asyncio.Future[Any] | None = None
            try:
                loop = asyncio.get_running_loop()
                snap_fut = loop.run_in_executor(None, self.db.create_backup_snapshot, snap_path)
                await asyncio.shield(snap_fut)
                meta = {
                    "backed_up_at": self.session.clock(),
                    "counts": self.db.count_jobs_by_status(),
                }
                ok = await self.store.backup_db(snap_path, meta)
                # A dispatch snapshot can finish uploading after the job has
                # already been archived. Only acknowledge the captured revision.
                if ok and revision == self._db_revision:
                    self._db_dirty = False
                return {"ok": ok, "backend": self.store.backend_name, "meta": meta}
            finally:
                if snap_fut is not None and not snap_fut.done():
                    try:
                        await snap_fut
                    except Exception:
                        pass
                snap_path.unlink(missing_ok=True)

    # ── Input storage & upload handling ───────────────────────────────────────
    async def store_input_bytes(
        self,
        filename: str,
        data: bytes,
        mime: str = "",
        subfolder: str = "",
        *,
        project_id: str = DEFAULT_PROJECT_ID,
        dek: bytes | None = None,
    ) -> dict[str, Any]:
        """Offline uploads have no VM receipt, so their requested name is final."""
        async with self._pending_input(filename, data, mime, project_id, dek) as pending:
            name = f"{subfolder}/{pending['filename']}" if subfolder else pending["filename"]
            return self._register_input(pending, name)

    @asynccontextmanager
    async def _pending_input(self, filename, data, mime, project_id, dek):
        # The VM may rename a file. Protect shared bytes between put_input and the actual receipt.
        digest = hashlib.sha256(data).hexdigest()
        await self._reserve_input(digest)
        try:
            yield await self._prepare_input(filename, data, mime, project_id, dek, digest)
        finally:
            self._release_input(digest)

    async def _reserve_input(self, digest: str) -> None:
        # A Drive deletion already in flight must finish before dedup can reuse its remote ID.
        while digest in self._deleting:
            await self._deleting[digest].wait()
        self._uploading[digest] += 1

    def _release_input(self, digest: str) -> None:
        self._uploading[digest] -= 1
        if not self._uploading[digest]:
            del self._uploading[digest]
        if self._deferred_cleanup:
            self._schedule_cleanup()

    async def _prepare_input(
        self, filename: str, data: bytes, mime: str, project_id: str, dek: bytes | None, sha256: str
    ) -> dict[str, Any]:
        """Archive the bytes first, without assigning an unconfirmed VM name."""
        pid = (project_id or "").strip() or DEFAULT_PROJECT_ID
        proj = self.db.get_project(pid, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        clean_name = Path(filename or "upload.bin").name or "upload.bin"
        resolved_mime = mime or _guess_mime(clean_name)
        if is_video(resolved_mime, clean_name) and not resolved_mime.startswith("video/"):
            resolved_mime = _guess_mime(clean_name, "video/mp4")
        if is_vault:
            eff_dek = dek or self.vault.get_archive_write_dek(pid)
            if not eff_dek:
                raise VaultLockedError("该项目已锁定")
            cipher_data = await asyncio.to_thread(encrypt_bytes, eff_dek, data)
            cipher_sha = hashlib.sha256(cipher_data).hexdigest()
            blob = await self.store.put_input(cipher_sha, ".enc", cipher_data, "application/octet-stream")
            thumb_rel = await asyncio.to_thread(
                save_thumbnail,
                self.thumbs_dir,
                f"_inputs_{pid}",
                sha256[:16],
                0,
                data,
                resolved_mime,
                encrypt_fn=lambda b: encrypt_bytes(eff_dek, b),
            )
        else:
            ext = Path(clean_name).suffix.lower() or _ext_from_mime(resolved_mime)
            blob = await self.store.put_input(sha256, ext, data, resolved_mime)
            thumb_bucket = "_inputs" if pid == DEFAULT_PROJECT_ID else f"_inputs_{pid}"
            thumb_rel = await asyncio.to_thread(
                save_thumbnail, self.thumbs_dir, thumb_bucket, sha256[:16], 0, data, resolved_mime
            )
        return dict(
            sha256=sha256, filename=clean_name, mime=resolved_mime, size_bytes=len(data),
            storage_backend=blob.storage_backend, storage_key=blob.storage_key, remote_id=blob.remote_id,
            thumb_relpath=thumb_rel, project_id=pid, encrypted=is_vault,
        )

    def _register_input(self, pending: dict[str, Any], name: str) -> dict[str, Any]:
        asset = self.db.upsert_input_asset(**{**pending, "filename": name})
        pid = asset["project_id"]
        self._filename_aliases[f"{pid}:{name}"] = asset["id"]
        if pid == DEFAULT_PROJECT_ID:
            self._filename_aliases[name] = asset["id"]
        self.mark_db_dirty()
        return asset

    @staticmethod
    async def _parse_upload_multipart(request: web.Request) -> dict[str, Any]:
        reader = await request.multipart()
        file_bytes: bytes | None = None
        filename = ""
        mime = ""
        field_name = "image"
        subfolder = ""
        upload_type = "input"
        overwrite = "false"

        while True:
            part = await reader.next()
            if part is None:
                break
            name = part.name or ""
            if part.filename is not None or name in ("image", "file"):
                raw = await part.read(decode=False)
                if file_bytes is None or name in ("image", "file"):
                    file_bytes = raw
                    filename = Path(part.filename or "upload.bin").name or "upload.bin"
                    mime = part.headers.get("Content-Type") or _guess_mime(filename)
                    field_name = name or "image"
            elif name == "subfolder":
                subfolder = (await part.text()).strip().strip("/")
            elif name == "type":
                upload_type = (await part.text()).strip() or "input"
            elif name == "overwrite":
                overwrite = (await part.text()).strip() or "false"

        if file_bytes is None:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "bad_request", "message": "missing multipart file field ('image' or 'file')"}),
                content_type="application/json",
            )
        return {
            "data": file_bytes,
            "filename": filename,
            "mime": mime,
            "field_name": field_name,
            "subfolder": subfolder,
            "type": upload_type,
            "overwrite": overwrite,
        }

    async def handle_offline_upload(
        self,
        request: web.Request,
        *,
        project_id: str = DEFAULT_PROJECT_ID,
        dek: bytes | None = None,
    ) -> web.Response:
        parsed = await self._parse_upload_multipart(request)
        asset = await self.store_input_bytes(
            parsed["filename"],
            parsed["data"],
            mime=parsed["mime"],
            subfolder=parsed["subfolder"],
            project_id=project_id,
            dek=dek,
        )
        return web.json_response({
            **asset,
            "name": parsed["filename"],
            "subfolder": parsed["subfolder"],
            "type": parsed["type"],
        }, status=201)

    async def handle_upload_proxy(
        self,
        request: web.Request,
        *,
        project_id: str = DEFAULT_PROJECT_ID,
        dek: bytes | None = None,
    ) -> web.Response:
        self.session.touch()
        pid = (project_id or "").strip() or DEFAULT_PROJECT_ID
        parsed = await self._parse_upload_multipart(request)
        async with self._pending_input(parsed["filename"], parsed["data"], parsed["mime"], pid, dek) as pending:
            form = aiohttp.FormData(quote_fields=False)
            form.add_field(
                parsed["field_name"] if parsed["field_name"] in ("image", "file") else "image",
                parsed["data"],
                filename=parsed["filename"],
                content_type=parsed["mime"],
            )
            if parsed["subfolder"]:
                form.add_field("subfolder", parsed["subfolder"])
            if parsed["type"]:
                form.add_field("type", parsed["type"])
            if parsed["overwrite"]:
                form.add_field("overwrite", parsed["overwrite"])

            vm_key = ""
            try:
                client = await self.proxy.client()
                async with client.post(
                    f"{self.proxy.backend}{request.path}", data=form, headers=self._backend_headers(),
                    timeout=aiohttp.ClientTimeout(total=180),
                ) as resp:
                    raw = await resp.read()
                    if resp.status >= 400:
                        return web.Response(status=resp.status, body=raw,
                                            content_type=resp.headers.get("Content-Type", "application/json"))
                    try:
                        out = json.loads(raw)
                    except ValueError:
                        out = None
                    if isinstance(out, dict) and out.get("name"):
                        vm_key = self._upload_name(out, parsed["filename"], parsed["subfolder"])
                    return web.Response(status=resp.status, body=raw, content_type="application/json")
            finally:
                # Preserve a failed upload for reselection without displacing the
                # successful file under its original name, including after restart.
                self._register_input(pending, vm_key or self.staged_input_name_for_asset(pending))
                if vm_key:
                    self._vm_uploaded_files.add(vm_key, pending["sha256"])

    @staticmethod
    def _upload_name(receipt: dict[str, Any], filename: str, subfolder: str = "") -> str:
        folder = str(receipt.get("subfolder", subfolder) or "").strip("/")
        name = str(receipt.get("name") or filename)
        return f"{folder}/{name}" if folder else name

    # ── Enqueue & Proxy Interception ──────────────────────────────────────────
    async def _video_poster(self, asset, dek, bucket: str, stem: str, idx: int, encrypt_fn, *, repair=False) -> str:
        # Even a damaged or unsupported video must remain available for download.
        try:
            async with self._poster_slots:
                webp = await archived_video_thumbnail(self.store, asset, dek)
                if webp:
                    return await asyncio.to_thread(
                        write_thumbnail, self.thumbs_dir, bucket, stem, idx, webp, ".webp", encrypt_fn=encrypt_fn,
                    )
        except Exception as exc:
            if repair and isinstance(exc, VaultCorruptError):
                raise
            log.warning("Cannot create video cover for %s: %s", asset.get("id", stem), exc)
        return ""

    async def ensure_asset_thumbnail(
        self, asset: dict[str, Any], *, dek: bytes | None = None
    ) -> Path | None:
        """Coalesce gallery, picker and filmstrip requests for the same copy of an asset."""
        key = (asset["id"], asset["storage_key"])
        task = self._thumbnail_tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._build_missing_thumbnail(asset, dek))
            self._thumbnail_tasks[key] = task
            # A browser closing its tab must not cancel another viewer's cover generation.
            task.add_done_callback(lambda _: self._thumbnail_tasks.pop(key, None))
        return await asyncio.shield(task)

    async def _build_missing_thumbnail(self, asset, dek) -> Path | None:
        aid, mime = asset["id"], asset["mime"]
        if asset["encrypted"] and not dek:
            return None
        enc = (lambda b: encrypt_bytes(dek, b)) if asset["encrypted"] else None
        if is_video(mime, asset["filename"]):
            rel = await self._video_poster(asset, dek, "_backfill", aid, 0, enc, repair=True)
        elif mime.startswith("image/"):
            raw = await self.read_asset_bytes(asset, dek=dek)
            if not raw:
                return None
            rel = await asyncio.to_thread(
                save_thumbnail, self.thumbs_dir, "_backfill", aid, 0, raw, mime, encrypt_fn=enc
            )
        else:
            return None
        if not rel:
            return None
        path = (self.thumbs_dir / rel).resolve()
        # A move or deletion during decoding must not reattach the source project's cover.
        fresh = self.db.get_asset(aid)
        if not fresh or any(fresh[k] != asset[k] for k in ("project_id", "storage_key", "encrypted")):
            if not self.db.has_asset_thumb_relpath(rel):
                path.unlink(missing_ok=True)
            return None
        self.db.update_asset_thumb(aid, rel)
        old_rel = fresh.get("thumb_relpath")
        if old_rel and old_rel != rel and not self.db.has_asset_thumb_relpath(old_rel):
            obsolete = (self.thumbs_dir / old_rel).resolve()
            if obsolete.is_relative_to(self.thumbs_dir.resolve()):
                try:
                    obsolete.unlink(missing_ok=True)
                except OSError:
                    log.warning("Could not remove an obsolete thumbnail for %s", aid)
        self.mark_db_dirty()
        return path

    async def read_asset_bytes(
        self, asset: dict[str, Any], *, dek: bytes | None = None
    ) -> bytes | None:
        """Read (and decrypt in RAM if vault-encrypted) raw bytes for an archived asset."""
        is_enc = bool(asset.get("encrypted"))
        eff_dek = dek or (self.vault.get_archive_write_dek(str(asset.get("project_id") or "")) if is_enc else None)
        if is_enc and not eff_dek:
            return None

        # A retained generated image lives under archive/, not in the upload dedup store.
        if asset.get("kind") == "input" or (asset.get("kind") == "job_input" and asset["storage_key"].startswith("inputs/")):
            if is_enc:
                skey_path = Path(str(asset.get("storage_key") or ""))
                cipher_sha = skey_path.stem
                cipher_ext = skey_path.suffix or ".enc"
                raw_cipher = await self.store.get_input(cipher_sha, cipher_ext, asset.get("remote_id", ""))
                if raw_cipher is None:
                    return None
                return await asyncio.to_thread(decrypt_bytes, eff_dek, raw_cipher)  # type: ignore[arg-type]
            ext = Path(asset["filename"]).suffix.lower() or _ext_from_mime(asset["mime"])
            return await self.store.get_input(asset["sha256"], ext, asset.get("remote_id", ""))
        try:
            _, _, byte_iter = await self.store.open_output_stream(
                asset["storage_key"], asset.get("remote_id", "")
            )
            chunks: list[bytes] = []
            async for ch in byte_iter:
                chunks.append(ch)
            raw_blob = b"".join(chunks)
            if is_enc:
                return await asyncio.to_thread(decrypt_bytes, eff_dek, raw_blob)  # type: ignore[arg-type]
            return raw_blob
        except FileNotFoundError:
            return None

    @staticmethod
    def staged_input_name_for_asset(asset: dict[str, Any]) -> str:
        clean_base = Path(asset.get("filename") or "reference.png").name or "reference.png"
        # Archived inputs can share a filename even within a single project.
        # Both asset kinds use the ref_ format recoverable from the database.
        sha10 = str(asset.get("sha256") or "")[:10]
        prefix = f"ref_{sha10}_" if sha10 else "ref_"
        if sha10 and clean_base.startswith(prefix):
            return clean_base  # A failed direct upload already has a recovery name.
        # Keep the extension and whole UTF-8 characters inside Colab's 255-byte
        # filename limit. The original archive record keeps its full name.
        suffix = Path(clean_base).suffix
        limit = 255 - len((prefix + suffix).encode("utf-8"))
        stem = Path(clean_base).stem.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
        return prefix + stem + suffix

    async def _upload_bytes_to_vm_input(self, fname: str, data: bytes, mime: str) -> str:
        client = await self.proxy.client()
        form = aiohttp.FormData(quote_fields=False)
        form.add_field("image", data, filename=fname, content_type=mime or "application/octet-stream")
        form.add_field("overwrite", "false")
        async with client.post(
            f"{self.proxy.backend}/upload/image",
            data=form,
            headers=self._backend_headers(),
            timeout=aiohttp.ClientTimeout(total=180),
        ) as resp:
            if resp.status >= 400:
                txt = await resp.text()
                raise RuntimeError(f"VM input upload failed ({resp.status}): {txt[:240]}")
            try:
                out = await resp.json()
            except ValueError:
                out = {}
            return self._upload_name(out or {}, fname)

    async def _stage_asset_bg(
        self, asset: dict[str, Any], staged_name: str, *, dek: bytes | None = None
    ) -> str:
        try:
            cached_name = self._vm_uploaded_files.resolve(staged_name, asset["sha256"])
            if cached_name:
                return cached_name
            data = await self.read_asset_bytes(asset, dek=dek)
            if data is None:
                raise FileNotFoundError(f"asset {asset['id']} missing bytes")
            uploaded = await self._upload_bytes_to_vm_input(staged_name, data, asset.get("mime", ""))
            self._vm_uploaded_files.add(staged_name, asset["sha256"], uploaded)
            pid = str(asset.get("project_id") or DEFAULT_PROJECT_ID)
            self._filename_aliases[f"{pid}:{uploaded}"] = asset["id"]
            if pid == DEFAULT_PROJECT_ID:
                self._filename_aliases[uploaded] = asset["id"]
            return uploaded
        finally:
            if self._staging_tasks.get(staged_name) is asyncio.current_task():
                self._staging_tasks.pop(staged_name)

    async def stage_archive_asset_as_input(
        self,
        asset_id: str,
        *,
        target_project_id: str = "",
        dek: bytes | None = None,
        wait_ready: bool = False,
    ) -> dict[str, Any]:
        """Stage an archived input/output asset onto the ComfyUI VM without client image round-trip."""
        self.session.touch()
        asset = self.db.get_asset(asset_id)
        if not asset:
            raise KeyError(asset_id)
        staged_name = self.staged_input_name_for_asset(asset)
        src_pid = str(asset.get("project_id") or DEFAULT_PROJECT_ID)
        self._filename_aliases[f"{src_pid}:{staged_name}"] = asset["id"]
        if target_project_id:
            self._filename_aliases[f"{target_project_id}:{staged_name}"] = asset["id"]
        if src_pid == DEFAULT_PROJECT_ID:
            self._filename_aliases[staged_name] = asset["id"]
        ready_name = self._vm_uploaded_files.resolve(staged_name, asset["sha256"])
        cached = bool(ready_name)
        if wait_ready and self.session.machine.state != State.READY:
            raise RuntimeError("VM not ready for input staging")
        if not cached and self.session.machine.state == State.READY:
            existing = self._staging_tasks.get(staged_name)
            if existing is None or existing.done():
                existing = asyncio.create_task(self._stage_asset_bg(asset, staged_name, dek=dek))
                existing.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                self._staging_tasks[staged_name] = existing
            if wait_ready:
                # A browser abandoning a probe must not cancel a shared upload.
                try:
                    ready_name = await asyncio.shield(existing)
                except asyncio.CancelledError:
                    if not existing.cancelled():
                        raise
                    raise RuntimeError("VM changed during input staging") from None
        if ready_name and target_project_id:
            self._filename_aliases[f"{target_project_id}:{ready_name}"] = asset["id"]
        return {
            "ok": True,
            "asset_id": asset["id"],
            "name": ready_name or staged_name,
            "cached": cached,
            "url": asset["url"],
            "thumb_url": asset.get("thumb_url") or asset["url"],
            "mime": asset.get("mime", ""),
        }

    def _match_input_asset(
        self,
        filename: str,
        *,
        project_id: str = DEFAULT_PROJECT_ID,
        allowed_project_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        def _is_allowed(a: dict[str, Any] | None) -> bool:
            if not a:
                return False
            if allowed_project_ids is None:
                return True
            return str(a.get("project_id") or DEFAULT_PROJECT_ID) in allowed_project_ids

        for alias_key in (f"{project_id}:{filename}", filename):
            aid = self._filename_aliases.get(alias_key)
            if aid:
                a = self.db.get_asset(aid)
                if _is_allowed(a):
                    return a
        base = Path(filename).name if filename else ""
        if base.startswith("ref_"):
            parts = base.split("_", 2)
            if len(parts) >= 3 and len(parts[1]) >= 6:
                by_sha = self.db.find_asset_by_sha_prefix(
                    parts[1], allowed_project_ids=allowed_project_ids
                )
                if _is_allowed(by_sha):
                    assert by_sha is not None
                    self._filename_aliases[f"{project_id}:{filename}"] = by_sha["id"]
                    return by_sha
        return self.db.find_input_asset_by_filename_or_sha(
            filename=filename,
            allowed_project_ids=allowed_project_ids,
            prefer_project_id=project_id,
        )

    async def enqueue_prompt(
        self,
        prompt_dict: dict[str, Any],
        profile_id: str,
        *,
        project_id: str = DEFAULT_PROJECT_ID,
        submitted_by: str = "",
        workflow_id: str = "",
        extra_data: dict[str, Any] | None = None,
        extra_input_filenames: list[str] | None = None,
        input_asset_ids: list[str] | None = None,
        client_prompt_id: str | None = None,
        disable_enhancer: bool = False,
        allowed_project_ids: set[str] | None = None,
        dek: bytes | None = None,
    ) -> dict[str, Any]:
        if not isinstance(prompt_dict, dict) or not prompt_dict:
            raise ValueError("prompt must be a non-empty JSON object")

        pid = (project_id or "").strip() or DEFAULT_PROJECT_ID
        proj = self.db.get_project(pid, include_secrets=False)
        if not proj:
            raise KeyError(pid)
        is_vault = proj.get("mode") == "vault"
        eff_dek = dek or (self.vault.get_archive_write_dek(pid) if is_vault else None)
        if is_vault and not eff_dek:
            raise VaultLockedError("该项目已锁定")

        prompt_payload = copy.deepcopy(prompt_dict)
        stripped = _strip_orphaned_null_class_nodes(prompt_payload)
        if stripped:
            log.info("Stripped %d orphaned null-class note node(s) from submitted prompt", stripped)
        has_ref = bool(
            extra_input_filenames
            or input_asset_ids
            or any(
                self._match_input_asset(v, project_id=pid, allowed_project_ids=allowed_project_ids)
                for _, _, v in iter_input_string_values(prompt_payload)
            )
        )
        if disable_enhancer:
            prompt_payload = self._patch_prompt_disable_enhancer(
                prompt_payload,
                profile_id=profile_id,
                has_ref_inputs=has_ref,
            )
        else:
            # Tradeoff: skip TextGenerate zero-seed randomization when disable_enhancer=True is explicitly requested.
            _randomize_zero_textgen_seeds(prompt_payload, force_new=False)

        raw_cpid = (client_prompt_id or "").strip()
        if raw_cpid:
            try:
                cpid = str(UUID(raw_cpid))
            except ValueError:
                cpid = raw_cpid
        else:
            cpid = str(uuid4())
        prompt_text = extract_prompt_text(prompt_payload)
        seed = extract_seed(prompt_payload)

        if is_vault and eff_dek:
            stored_prompt: dict[str, Any] | str = encrypt_text_field(
                eff_dek, json.dumps(prompt_payload, ensure_ascii=False), aad=cpid
            )
            stored_pt = encrypt_text_field(eff_dek, prompt_text, aad=cpid) if prompt_text else ""
            stored_extra: dict[str, Any] | str = encrypt_text_field(
                eff_dek, json.dumps(extra_data or {}, ensure_ascii=False), aad=cpid
            )
        else:
            stored_prompt = prompt_payload
            stored_pt = prompt_text
            stored_extra = extra_data or {}

        job = self.db.create_job(
            client_prompt_id=cpid,
            profile_id=profile_id,
            prompt_json=stored_prompt,
            project_id=pid,
            workflow_id=workflow_id,
            status="queued",
            submitted_by=submitted_by,
            extra_data_json=stored_extra,
            prompt_text=stored_pt,
            seed=seed,
            max_retries=self.settings.queue_max_retries,
            created_at=self.session.clock(),
        )
        if is_vault and self.session.machine.state not in (State.SLEEPING, State.STOPPING, State.FAILED):
            self.vault.register_inflight_job(pid, job["id"])

        linked_ids: set[str] = set()
        link_idx = 0
        for nid, field_name, val in iter_input_string_values(prompt_payload):
            asset = self._match_input_asset(
                val, project_id=pid, allowed_project_ids=allowed_project_ids
            )
            if asset and asset["id"] not in linked_ids:
                self.db.link_job_asset(job["id"], asset["id"], "input", node_id=nid, field_name=field_name, idx=link_idx)
                linked_ids.add(asset["id"])
                link_idx += 1

        for fname in extra_input_filenames or []:
            asset = self._match_input_asset(
                str(fname).strip(), project_id=pid, allowed_project_ids=allowed_project_ids
            )
            if asset and asset["id"] not in linked_ids:
                self.db.link_job_asset(job["id"], asset["id"], "input", idx=link_idx)
                linked_ids.add(asset["id"])
                link_idx += 1

        for aid in input_asset_ids or []:
            asset = self.db.get_asset(str(aid).strip())
            if asset and asset["id"] not in linked_ids:
                if allowed_project_ids is None or str(asset.get("project_id") or DEFAULT_PROJECT_ID) in allowed_project_ids:
                    self.db.link_job_asset(job["id"], asset["id"], "input", idx=link_idx)
                    linked_ids.add(asset["id"])
                    link_idx += 1

        full_job = self.db.get_job(job["id"], include_prompt=True) or job
        if is_vault and eff_dek:
            full_job = self.decrypt_job_for_view(full_job, eff_dek)
        self._wake_event.set()
        self.mark_db_dirty()
        self._publish_job_event(full_job, "queued")
        return full_job

    async def handle_prompt_proxy(
        self,
        request: web.Request,
        *,
        project_id: str = DEFAULT_PROJECT_ID,
        allowed_project_ids: set[str] | None = None,
        dek: bytes | None = None,
    ) -> web.Response:
        self.session.touch()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "bad_request", "message": "invalid JSON"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("prompt"), dict) or not body["prompt"]:
            return web.json_response(
                {"error": {"type": "invalid_prompt", "message": "prompt must be a non-empty object"}, "node_errors": {}},
                status=400,
            )
        extra_data = dict(body.get("extra_data") or {}) if isinstance(body.get("extra_data") or {}, dict) else {}
        if body.get("client_id") and "client_id" not in extra_data:
            extra_data["client_id"] = body["client_id"]

        profile_id = self.session.machine.profile or self.settings.default_profile
        ident = request.get("identity")
        submitted_by = getattr(ident, "email", "") if ident else ""
        wf_id = str(body.get("workflow_id") or "").strip() if isinstance(body.get("workflow_id"), str) else ""
        job = await self.enqueue_prompt(
            body["prompt"],
            profile_id=profile_id,
            project_id=project_id,
            submitted_by=submitted_by,
            workflow_id=wf_id,
            extra_data=extra_data,
            client_prompt_id=body.get("prompt_id") if isinstance(body.get("prompt_id"), str) else None,
            disable_enhancer=bool(body.get("disable_enhancer")),
            allowed_project_ids=allowed_project_ids,
            dek=dek,
        )
        return web.json_response({
            "prompt_id": job["client_prompt_id"],
            "number": 1,
            "node_errors": {},
            "job_id": job["id"],
            "project_id": job["project_id"],
        })

    async def handle_history_proxy(
        self,
        request: web.Request,
        *,
        allowed_project_ids: set[str] | None = None,
        session_key: str = "",
    ) -> web.StreamResponse:
        self.session.touch()
        path = request.path
        norm = path[4:] if path.startswith("/api/") else path
        if norm in ("/history", "/history/"):
            try:
                client = await self.proxy.client()
                async with client.get(
                    f"{self.proxy.backend}{request.raw_path}",
                    headers=self._backend_headers(),
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        if isinstance(data, dict):
                            if allowed_project_ids is None:
                                return web.json_response(data)
                            filtered: dict[str, Any] = {}
                            for k, v in data.items():
                                j = self.db.get_job(str(k), include_prompt=False)
                                if j is not None and str(j.get("project_id") or DEFAULT_PROJECT_ID) not in allowed_project_ids:
                                    continue
                                filtered[k] = v
                            return web.json_response(filtered)
            except Exception:  # noqa: BLE001
                pass
            return web.json_response({})
        pid = norm[len("/history/"):].strip("/")

        job = self.db.get_job(pid, include_prompt=True)
        if job is not None and allowed_project_ids is not None:
            job_proj_id = str(job.get("project_id") or DEFAULT_PROJECT_ID)
            if job_proj_id not in allowed_project_ids:
                return web.json_response({})

        # Keep the original client handle while polling the latest actual dispatch.
        attempt = job.get("comfy_prompt_id") if job and pid == job["client_prompt_id"] else None
        lookup = attempt or pid
        raw_path = request.raw_path if lookup == pid else request.path.rsplit("/", 1)[0] + "/" + quote(lookup, safe="")
        try:
            client = await self.proxy.client()
            async with client.get(
                f"{self.proxy.backend}{raw_path}",
                headers=self._backend_headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    if isinstance(data, dict) and lookup in data:
                        return web.json_response({pid: data[lookup]})
        except Exception:  # noqa: BLE001
            pass

        if not job:
            return web.json_response({})
        job_proj_id = str(job.get("project_id") or DEFAULT_PROJECT_ID)
        proj = self.db.get_project(job_proj_id, include_secrets=False)
        if proj and proj.get("mode") == "vault":
            dek = self.vault.get_read_dek(session_key, proj, touch=False)
            job = self.decrypt_job_for_view(job, dek)
        outputs: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for out in job.get("outputs") or []:
            nid = out.get("node_id") or "0"
            field = out.get("field_name") or "images"
            outputs.setdefault(nid, {}).setdefault(field, []).append({
                "filename": out["filename"],
                "subfolder": "",
                "type": "output",
                "asset_id": out["id"],
                "url": out["url"],
            })
        status_str = "success" if job["status"] == "completed" else ("error" if job["status"] == "failed" else job["status"])
        return web.json_response({
            pid: {
                "prompt": [0, pid, job.get("prompt") or {}, job.get("extra_data") or {}, []],
                "outputs": outputs,
                "status": {
                    "status_str": status_str,
                    "completed": job["status"] == "completed",
                    "messages": [],
                },
            }
        })

    async def handle_queue_proxy(
        self,
        request: web.Request,
        *,
        allowed_project_ids: set[str] | None = None,
    ) -> web.StreamResponse:
        self.session.touch()
        try:
            client = await self.proxy.client()
            async with client.get(
                f"{self.proxy.backend}{request.raw_path}",
                headers=self._backend_headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    if isinstance(data, dict) and allowed_project_ids is not None:
                        for q_key in ("queue_running", "queue_pending"):
                            raw_list = data.get(q_key)
                            if not isinstance(raw_list, list):
                                continue
                            sanitized = []
                            for entry in raw_list:
                                if isinstance(entry, list) and len(entry) >= 2:
                                    j = self.db.get_job(str(entry[1]), include_prompt=False)
                                    if j is not None and str(j.get("project_id") or DEFAULT_PROJECT_ID) not in allowed_project_ids:
                                        tail = entry[4:] if len(entry) > 4 else [[]]
                                        sanitized.append([entry[0], entry[1], {}, {}, *tail])
                                        continue
                                sanitized.append(entry)
                            data[q_key] = sanitized
                    return web.json_response(data)
        except Exception:  # noqa: BLE001
            pass
        return await self.proxy.handle(request)

    async def wait_for_job(self, job_id: str, timeout_s: float = 180.0) -> dict[str, Any] | None:
        job = self.db.get_job(job_id, include_prompt=True)
        if not job:
            return None
        if job["status"] in ("completed", "failed", "canceled"):
            return job
        ev = asyncio.Event()
        self._terminal_waiters.setdefault(job_id, []).append(ev)
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            pass
        finally:
            lst = self._terminal_waiters.get(job_id)
            if lst and ev in lst:
                lst.remove(ev)
        return self.db.get_job(job_id, include_prompt=True)

    async def _interrupt_backend_best_effort(self, job_id: str, comfy_pid: str = "") -> None:
        # Tradeoff: degrade gracefully so user cancellation always completes locally even if backend /interrupt fails.
        if not self.proxy.backend:
            return
        ev = asyncio.Event()
        self._inflight_interrupts[job_id] = ev
        try:
            client = await self.proxy.client()
            async with client.post(
                f"{self.proxy.backend}/interrupt",
                headers=self._backend_headers(),
                json={},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as ir:
                if ir.status >= 400:
                    log.warning(
                        "backend /interrupt returned HTTP %s while canceling job %s (prompt %s)",
                        ir.status,
                        job_id,
                        comfy_pid,
                    )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "backend /interrupt request failed while canceling job %s (prompt %s): %s",
                job_id,
                comfy_pid,
                exc,
            )
        finally:
            ev.set()
            if self._inflight_interrupts.get(job_id) is ev:
                self._inflight_interrupts.pop(job_id, None)

    async def _wait_inflight_interrupt(self, job_id: str) -> None:
        ev = self._inflight_interrupts.get(job_id)
        if ev is not None:
            await ev.wait()

    # ── Job Controls ──────────────────────────────────────────────────────────
    async def cancel_job(self, job_id: str) -> tuple[dict[str, Any] | None, str]:
        job = self.db.get_job(job_id, include_prompt=False)
        if not job:
            return None, "not_found"
        if job["status"] in ("completed", "failed", "canceled"):
            return job, "already_finished"
        self._canceled_jobs.add(job_id)
        was_active_on_backend = (
            job["status"] == "running"
            and self.session.machine.state == State.READY
            and self._prompt_in_flight_job_id != job_id
        )
        if was_active_on_backend:
            self._interrupt_sent_jobs.add(job_id)
        updated = self.db.update_job_status(
            job_id,
            "canceled",
            finished_at=self.session.clock(),
            error_message="canceled by user",
        )
        self.mark_db_dirty()
        if was_active_on_backend:
            await self._interrupt_backend_best_effort(job_id, str(job.get("comfy_prompt_id") or ""))
        await self._finish_job(updated, "canceled")
        return updated, ""

    @staticmethod
    def _patch_prompt_disable_enhancer(
        prompt_dict: dict[str, Any],
        profile_id: str,
        has_ref_inputs: bool,
    ) -> dict[str, Any]:
        patched = copy.deepcopy(prompt_dict or {})
        if not isinstance(patched, dict) or not patched:
            return patched

        def _auto_bind_raw_branch(val: Any, depth: int = 0) -> None:
            # Tradeoff: Qwen-Image workflows wire `on_false` to the user's raw prompt input (whose only other
            # consumer is the bypassed enhancer branch), so in-place `<image1> ` binding avoids cloning nodes.
            if not has_ref_inputs or depth > 6:
                return
            pid_low = (profile_id or "").lower()
            is_qwen_img = "qwen" in pid_low and "image" in pid_low
            if not is_qwen_img:
                return
            if not (isinstance(val, list) and len(val) >= 1):
                return
            node = patched.get(str(val[0]))
            if not isinstance(node, dict):
                return
            inps = node.get("inputs")
            if not isinstance(inps, dict):
                return
            for key in ("value", "text", "prompt", "string"):
                cur_s = inps.get(key)
                if isinstance(cur_s, str) and cur_s.strip():
                    if not re.search(r"<image\s*\d+>", cur_s, re.IGNORECASE):
                        inps[key] = f"<image1> {cur_s.strip()}"
                    return
                if isinstance(cur_s, list):
                    _auto_bind_raw_branch(cur_s, depth + 1)

        has_loader_image = has_ref_inputs or any(
            isinstance(n, dict) and str(n.get("class_type") or "").lower() == "loadimage"
            for n in patched.values()
        )
        has_ref_inputs = has_loader_image
        enhancer_switch_ids = _collect_enhancer_switch_ids(patched)

        def _value_links_to(val_obj: Any, target_id: str) -> bool:
            # Tradeoff: conservatively treat any 2-element [id, int_slot] list as a potential link;
            # false positives safely fall back to overriding inps["switch"] = False directly.
            if isinstance(val_obj, list):
                if len(val_obj) == 2 and isinstance(val_obj[1], int) and not isinstance(val_obj[1], bool):
                    return str(val_obj[0]) == target_id
                return any(_value_links_to(item, target_id) for item in val_obj)
            if isinstance(val_obj, dict):
                return any(_value_links_to(v, target_id) for v in val_obj.values())
            return False

        def _can_safely_mutate_bool_source(src_id: str) -> bool:
            src_node = patched.get(src_id)
            if not isinstance(src_node, dict):
                return False
            sct = str(src_node.get("class_type") or "").lower()
            sinps = src_node.get("inputs")
            if not isinstance(sinps, dict) or "value" not in sinps:
                return False
            if sct not in ("primitiveboolean", "boolean", "bool"):
                return False
            if any(isinstance(v, list) for k, v in sinps.items() if k != "value"):
                return False
            if not _is_bool_literal(sinps.get("value")):
                return False
            for other_nid, other_node in patched.items():
                if not isinstance(other_node, dict):
                    continue
                other_inps = other_node.get("inputs")
                if not isinstance(other_inps, dict):
                    continue
                for slot_key, slot_val in other_inps.items():
                    if _value_links_to(slot_val, src_id):
                        if str(other_nid) not in enhancer_switch_ids or slot_key != "switch":
                            return False
            return True

        for nid, node in patched.items():
            if not isinstance(node, dict):
                continue
            ct = str(node.get("class_type") or "").lower()
            inps = node.get("inputs")
            if ct == "kith3prompt" and isinstance(inps, dict):
                # Override only this input. A linked boolean can control turbo too.
                inps["enhance"] = False
                continue
            if "switch" not in ct or not isinstance(inps, dict):
                continue
            if str(nid) not in enhancer_switch_ids:
                continue
            sw_val = inps.get("switch")
            if isinstance(sw_val, list) and len(sw_val) >= 1 and _can_safely_mutate_bool_source(str(sw_val[0])):
                patched[str(sw_val[0])]["inputs"]["value"] = False
            else:
                inps["switch"] = False
            if "on_false" in inps:
                if isinstance(inps["on_false"], str) and inps["on_false"].strip() and has_ref_inputs:
                    pid_low = (profile_id or "").lower()
                    raw_s = inps["on_false"].strip()
                    if "qwen" in pid_low and "image" in pid_low and not re.search(r"<image\s*\d+>", raw_s, re.IGNORECASE):
                        inps["on_false"] = f"<image1> {raw_s}"
                else:
                    _auto_bind_raw_branch(inps["on_false"])
        return patched

    def retry_available(self, job: dict[str, Any]) -> bool:
        # Saving an already rendered result is independent of rerunning a generation.
        return job["status"] == "failed" or job["comfy_prompt_id"] in self._unsaved

    async def retry_job(
        self,
        job_id: str,
        *,
        disable_enhancer: bool = False,
        dek: bytes | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if job_id in self._move_active_job_ids:
            raise RuntimeError("该作品正在执行批量移动，请等待完成或停止后再重试")
        job = self.db.get_job(job_id, include_prompt=True)
        if not job:
            return None, "not_found"
        if job["status"] in ("queued", "running", "archiving"):
            return job, "already_active"

        pid = str(job.get("project_id") or DEFAULT_PROJECT_ID)
        proj = self.db.get_project(pid, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        eff_dek = dek or (self.vault.get_archive_write_dek(pid) if is_vault else None)
        if is_vault and not eff_dek:
            raise VaultLockedError("该项目已锁定")

        if job["comfy_prompt_id"] in self._unsaved:
            await self.sync_backend_history()
            copied = self.db.get_job(job_id)
            if not copied or copied["status"] != "completed":
                raise RuntimeError("作品还没有保存完成，正在重试保存，未重新生成。")
            return (self.decrypt_job_for_view(copied, eff_dek) if is_vault else copied), ""
        if job["status"] != "failed":
            raise RuntimeError("只有生成失败的任务可以重试")

        dec_job = self.decrypt_job_for_view(job, eff_dek) if is_vault else job
        prompt_payload = copy.deepcopy(dec_job.get("prompt") or {})
        if not prompt_payload:
            return None, "missing_prompt"
        if disable_enhancer:
            # Tradeoff: scope string-scan asset lookup strictly to {pid} so retry_job never cross-matches
            # another project's assets without requiring a caller session key.
            has_ref = bool(
                dec_job.get("inputs")
                or any(
                    self._match_input_asset(v, project_id=pid, allowed_project_ids={pid})
                    for _, _, v in iter_input_string_values(prompt_payload)
                )
            )
            prompt_payload = self._patch_prompt_disable_enhancer(
                prompt_payload,
                profile_id=str(job.get("profile_id") or ""),
                has_ref_inputs=has_ref,
            )
        else:
            # Tradeoff: skip TextGenerate zero-seed randomization when disable_enhancer=True is explicitly requested.
            _randomize_zero_textgen_seeds(prompt_payload, force_new=True)
        cpid = str(job.get("client_prompt_id") or "")
        stored_pjson: dict[str, Any] | str = (
            encrypt_text_field(eff_dek, json.dumps(prompt_payload, ensure_ascii=False), aad=cpid)
            if (is_vault and eff_dek)
            else prompt_payload
        )
        extra_upd: dict[str, Any] = {
            "enhanced_prompt": "",
            "warning_message": "",
            "prompt_json": stored_pjson,
        }
        if disable_enhancer and prompt_payload:
            new_pt = extract_prompt_text(prompt_payload)
            if new_pt:
                extra_upd["prompt_text"] = (
                    encrypt_text_field(eff_dek, new_pt, aad=cpid) if (is_vault and eff_dek) else new_pt
                )
        updated = self.db.update_job_status(
            job_id,
            "queued",
            retries=0,
            error_message="",
            error_node="",
            started_at=None,
            finished_at=None,
            elapsed_s=None,
            est_cu=None,
            **extra_upd,
        )
        if is_vault and self.session.machine.state not in (State.SLEEPING, State.STOPPING, State.FAILED):
            self.vault.register_inflight_job(pid, job_id)
        self._canceled_jobs.discard(job_id)
        self._interrupt_sent_jobs.discard(job_id)
        self._wake_event.set()
        self.mark_db_dirty()
        if updated and is_vault and eff_dek:
            updated = self.decrypt_job_for_view(updated, eff_dek)
        self._publish_job_event(updated, "queued")
        return updated, ""

    def _job_manifest_key(self, project_id: str, profile_id: str, ts: float, job_id: str) -> str:
        ym = datetime.fromtimestamp(float(ts or self.session.clock()), tz=timezone.utc).strftime("%Y-%m")
        bucket = self._storage_bucket(project_id, profile_id)
        return LocalArchiveStore._output_key(bucket, ym, job_id, "job.json")

    @staticmethod
    def _build_manifest_dict(
        job_view: dict[str, Any],
        *,
        project_id: str,
        is_vault: bool,
        dek: bytes | None,
        outputs_meta: list[dict[str, Any]],
    ) -> dict[str, Any]:
        base_info = {
            "id": job_view["id"],
            "project_id": project_id,
            "client_prompt_id": job_view.get("client_prompt_id", ""),
            "comfy_prompt_id": job_view.get("comfy_prompt_id", ""),
            "profile_id": job_view.get("profile_id", ""),
            "workflow_id": job_view.get("workflow_id", ""),
            "submitted_by": job_view.get("submitted_by", ""),
            "accelerator": job_view.get("accelerator", ""),
            "prompt_text": job_view.get("prompt_text", ""),
            "enhanced_prompt": job_view.get("enhanced_prompt", ""),
            "seed": job_view.get("seed"),
            "created_at": job_view.get("created_at"),
            "started_at": job_view.get("started_at"),
            "outputs": outputs_meta,
        }
        if is_vault and dek:
            return {
                "id": job_view["id"],
                "project_id": project_id,
                "encrypted": True,
                "ciphertext": encrypt_text_field(
                    dek, json.dumps(base_info, ensure_ascii=False), aad=str(job_view.get("client_prompt_id") or "")
                ),
            }
        return base_info

    def _schedule_cleanup(self) -> None:
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_again = True
            return

        async def sweep() -> None:
            self._cleanup_again = True
            while self._cleanup_again:
                self._cleanup_again = False
                await self.collect_retired_inputs()

        self._cleanup_task = asyncio.create_task(sweep())

    async def collect_retired_inputs(self, only: set[str] | None = None) -> None:
        # File deletion is idempotent. Failing storage must not terminate dispatch, suppress
        # completion notifications or undo a committed move. Retry with the next sweep/start.
        try:
            pending = self.db.disposable_inputs(self.settings.queue_auto_retry)
        except Exception:
            log.exception("Unable to list retired media")
            return
        if only is None:
            self._deferred_cleanup = False
        for asset in pending:
            if only is not None and asset["id"] not in only:
                continue
            key, remote = asset["storage_key"], asset["remote_id"]
            digest = asset["sha256"] or key or asset["id"]
            if self._uploading[digest]:
                self._deferred_cleanup = True
                continue
            if digest in self._deleting:
                await self._deleting[digest].wait()
                self._schedule_cleanup()
                continue
            self._deleting[digest] = asyncio.Event()
            try:
                if key and not self.db.has_asset_storage_key(key, exclude=asset["id"]):
                    await self.store.delete_blob(key, remote)
                elif remote and not self.db.has_remote_object(remote, asset["id"]):
                    # A later Drive upload may own the same path but a different object and cache.
                    await self.store.delete_blob("", remote)
                thumb = asset["thumb_relpath"]
                if thumb and not self.db.has_asset_thumb_relpath(thumb, exclude=asset["id"]):
                    (self.thumbs_dir / thumb).unlink(missing_ok=True)
                self.db.forget_job_input(asset["id"])
                self.mark_db_dirty()
            except Exception as exc:
                log.warning("Cleanup pending for %s: %s", asset["id"], exc)
            finally:
                self._deleting.pop(digest).set()

    async def delete_upload(self, asset: dict[str, Any]) -> bool:
        aid = asset["id"]
        if "upload:" + aid in self._move_active_job_ids:
            raise RuntimeError("图片正在移动，请稍后再试")
        if not is_upload_image(asset) or not self.db.retire_upload(aid, asset["project_id"]):
            return False
        self.mark_db_dirty()
        self.session.bus.publish("job", {"event": "deleted", "id": aid, "project_id": asset["project_id"], "upload": True})
        await self.collect_retired_inputs({aid})
        return True

    async def _finish_job(self, updated: dict[str, Any] | None, status: str) -> None:
        self._publish_job_event(updated, status)
        retired = {a["id"] for a in (updated or {}).get("inputs", []) if a["kind"] == "job_input"}
        if retired:
            await self.collect_retired_inputs(retired)

    async def delete_job(self, job_id: str, delete_files: bool = False) -> bool:
        if job_id in self._move_active_job_ids:
            raise RuntimeError("该作品正在执行批量移动，请等待完成或停止后再删除")
        existing = self.db.get_job(job_id, include_prompt=False)
        res = self.db.delete_job(job_id, delete_unshared_outputs=delete_files)
        if not res:
            return False
        if existing:
            if any(a["kind"] == "job_input" for a in existing.get("inputs", [])):
                await self.collect_retired_inputs()
            self.vault.release_inflight_job(str(existing.get("project_id") or DEFAULT_PROJECT_ID), job_id)
        if delete_files:
            for asset in res.get("unshared_assets") or []:
                await self._purge_asset_files(asset)
            jmeta = res.get("job_meta")
            if jmeta:
                mkey = self._job_manifest_key(
                    jmeta["project_id"], jmeta["profile_id"], jmeta["ts"], jmeta["job_id"]
                )
                try:
                    await self.store.delete_blob(mkey)
                except Exception:
                    pass
        self.mark_db_dirty()
        self.session.bus.publish("job", {"event": "deleted", "id": job_id,
                                         "project_id": res["job_meta"]["project_id"], "queue": self.active_queue_summary()})
        return True

    async def _purge_asset_files(self, asset: dict[str, Any]) -> None:
        skey = asset.get("storage_key") or ""
        if skey:
            try:
                await self.store.delete_blob(skey, asset.get("remote_id", ""))
            except Exception as e:  # noqa: BLE001
                log.warning("failed to delete blob %s: %s", skey, e)
        thumb_rel = asset.get("thumb_relpath") or ""
        if thumb_rel:
            try:
                (self.thumbs_dir / thumb_rel).unlink(missing_ok=True)
            except Exception:
                pass

    async def purge_deleted_project_assets(
        self,
        project_id: str,
        deleted_manifests: list[dict[str, Any]] | None = None,
    ) -> None:
        self.vault.force_purge_project(project_id)
        await self.collect_retired_inputs()
        for m in deleted_manifests or []:
            mkey = self._job_manifest_key(project_id, m["profile_id"], m["ts"], m["job_id"])
            try:
                await self.store.delete_blob(mkey)
            except Exception:
                pass
        self.mark_db_dirty()

    def is_project_busy_moving(self, project_id: str) -> bool:
        is_running = self._sync_move_busy or bool(
            self._move_state and self._move_state.get("status") == "running"
        )
        return bool(is_running and project_id in self._move_active_project_ids)

    def get_move_task_for_session(
        self, session_key: str, allowed_project_ids: set[str] | None = None
    ) -> dict[str, Any] | None:
        st = self._move_state
        if not st:
            return None
        owner_skey = str(st.get("_owner_session_key") or "")
        involved = set(st.get("_involved_project_ids") or set())
        is_authorized = bool(session_key and session_key == owner_skey) or (
            allowed_project_ids is not None and bool(involved) and involved.issubset(allowed_project_ids)
        )
        if not is_authorized:
            return None
        return {k: v for k, v in st.items() if not k.startswith("_")}

    def cancel_batch_move(
        self, session_key: str, allowed_project_ids: set[str] | None = None
    ) -> dict[str, Any] | None:
        view = self.get_move_task_for_session(session_key, allowed_project_ids=allowed_project_ids)
        if view is None or self._move_state is None:
            return None
        if self._move_state.get("status") == "running":
            self._move_state["cancel_requested"] = True
            self._publish_move_progress(force=True)
        return self.get_move_task_for_session(session_key, allowed_project_ids=allowed_project_ids)

    def _publish_move_progress(self, *, force: bool = False) -> None:
        st = self._move_state
        if not st:
            return
        now = time.monotonic()
        last_pub = float(st.get("_last_pub_mono") or 0.0)
        if not force and (now - last_pub) < 0.08:
            return
        st["_last_pub_mono"] = now
        self.session.bus.publish("move", copy.deepcopy(st))

    async def _migrate_or_build_thumbnail(
        self,
        *,
        old_asset: dict[str, Any],
        src_dek: bytes | bytearray | None,
        dest_bucket: str,
        dest_stem: str,
        out_idx: int,
        dest_is_vault: bool,
        dest_dek: bytes | bytearray | None,
        fallback_plain_bytes: bytes | None = None,
        orig_mime: str = "",
    ) -> str:
        """Directly decrypt/encrypt existing thumbnail bytes on disk without re-decoding full images/videos."""
        if dest_is_vault and not dest_dek:
            raise VaultLockedError("目标项目已锁定")
        thumbs_root = self.thumbs_dir.resolve()
        old_trel = str(old_asset.get("thumb_relpath") or "").strip()
        if old_trel:
            old_tp = (thumbs_root / old_trel).resolve()
            if old_tp.is_relative_to(thumbs_root) and old_tp.is_file():
                raw_t = await asyncio.to_thread(old_tp.read_bytes)
                if old_trel.endswith(".enc"):
                    if not src_dek:
                        raise VaultLockedError("源项目已锁定")
                    try:
                        plain_t = await asyncio.to_thread(decrypt_bytes, src_dek, raw_t)
                    except VaultCorruptError:
                        if not is_video(orig_mime, old_asset.get("filename", "")):
                            raise
                        plain_t = b""
                    orig_ext = Path(old_trel[:-4]).suffix.lower() or ".webp"
                else:
                    plain_t = raw_t
                    orig_ext = Path(old_trel).suffix.lower() or ".webp"

                if not is_video(orig_mime, old_asset.get("filename", "")) or await asyncio.to_thread(valid_video_cover, plain_t):
                    safe_bucket = _safe_segment(dest_bucket, "default")
                    safe_stem = _safe_segment(dest_stem, "item")
                    out_ext = f"{orig_ext}.enc" if dest_is_vault else orig_ext
                    rel = f"{safe_bucket}/{safe_stem}_{out_idx}{out_ext}"
                    dest_tp = self.thumbs_dir / rel
                    if dest_is_vault:
                        assert dest_dek is not None
                        out_t = await asyncio.to_thread(encrypt_bytes, dest_dek, plain_t)
                    else:
                        out_t = plain_t
                    await asyncio.to_thread(atomic_write_bytes, dest_tp, out_t)
                    return rel

        # Fallback only if historical record genuinely lacks a thumbnail file on disk
        if fallback_plain_bytes is None and is_video(orig_mime, old_asset.get("filename", "")):
            enc = (lambda b: encrypt_bytes(dest_dek, b)) if dest_is_vault else None
            return await self._video_poster(old_asset, src_dek, dest_bucket, dest_stem, out_idx, enc)
        raw_for_thumb = fallback_plain_bytes
        if raw_for_thumb is None and orig_mime.lower().startswith("image/"):
            if int(old_asset.get("size_bytes") or 0) <= 32 * 1024 * 1024:
                raw_for_thumb = await self.read_asset_bytes(old_asset, dek=src_dek)  # type: ignore[arg-type]
        if not raw_for_thumb:
            return ""
        enc_fn = (lambda b: encrypt_bytes(dest_dek, b)) if dest_is_vault else None  # type: ignore[arg-type]
        return await asyncio.to_thread(
            save_thumbnail,
            self.thumbs_dir,
            dest_bucket,
            dest_stem,
            out_idx,
            raw_for_thumb,
            orig_mime,
            encrypt_fn=enc_fn,
        )

    async def _stream_migrate_output_blob(
        self,
        *,
        out_asset: dict[str, Any],
        src_dek: bytes | bytearray | None,
        dest_bucket: str,
        yyyy_mm: str,
        job_id: str,
        clean_fn: str,
        orig_mime: str,
        dest_is_vault: bool,
        dest_dek: bytes | bytearray | None,
    ) -> tuple[Any, int, str]:
        """Stream an output blob across any of the 4 project encryption transitions with <=2 MiB RAM."""
        if dest_is_vault and not dest_dek:
            raise VaultLockedError("目标项目已锁定")
        src_is_enc = bool(out_asset.get("encrypted"))
        known_plain_size = int(out_asset.get("size_bytes") or 0)
        skey = str(out_asset.get("storage_key") or "")
        rid = str(out_asset.get("remote_id") or "")

        if src_is_enc:
            if not src_dek:
                raise VaultLockedError("源项目已锁定")
            _, _, plain_stream = await open_decrypted_output_stream(
                src_dek,  # type: ignore[arg-type]
                self.store,
                skey,
                rid,
                plain_total_size=known_plain_size,
                mime=orig_mime,
            )
        else:
            _, _, plain_stream = await self.store.open_output_stream(skey, rid)

        async def _safe_close(stream_obj: Any) -> None:
            aclose = getattr(stream_obj, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

        if dest_is_vault:
            assert dest_dek is not None
            stored_fn = f"{clean_fn}.ckitenc"
            enc_stream, stats = encrypt_async_stream(dest_dek, plain_stream)
            exp_csize = ciphertext_size_for_plaintext_size(known_plain_size) if known_plain_size > 0 else None
            try:
                new_blob = await self.store.put_output_stream(
                    dest_bucket, yyyy_mm, job_id, stored_fn, enc_stream, exp_csize, "application/octet-stream"
                )
            finally:
                await _safe_close(enc_stream)
                await _safe_close(plain_stream)
            return new_blob, int(stats["plain_size"]), str(stats["plain_sha256"])

        stream_stats: dict[str, Any] = {"size": 0, "sha256": ""}

        async def _plain_passthrough() -> AsyncIterator[bytes]:
            hasher = hashlib.sha256()
            try:
                async for ch in plain_stream:
                    if not ch:
                        continue
                    hasher.update(ch)
                    stream_stats["size"] += len(ch)
                    yield ch
                    await asyncio.sleep(0)
                stream_stats["sha256"] = hasher.hexdigest()
            finally:
                await _safe_close(plain_stream)

        pt_iter = _plain_passthrough()
        try:
            new_blob = await self.store.put_output_stream(
                dest_bucket,
                yyyy_mm,
                job_id,
                clean_fn,
                pt_iter,
                known_plain_size if known_plain_size > 0 else None,
                orig_mime,
            )
        finally:
            await _safe_close(pt_iter)
            await _safe_close(plain_stream)
        return new_blob, int(stream_stats["size"]), str(stream_stats["sha256"])

    @staticmethod
    def _move_inputs(item: dict[str, Any], dest_is_vault: bool) -> list[dict[str, Any]]:
        inputs = item.get("inputs") or []
        if item.get("media_kind") == "reference" or item.get("status") in ("failed", "interrupted"):
            return inputs
        # Only the owning project can move a saved upload with a completed work.
        # In particular, never publish a generated reference or a private original when moving out.
        if item.get("status") != "completed":
            return []
        return [a for a in inputs if dest_is_vault and is_upload_image(a) and a["project_id"] == item["project_id"]]

    def _move_item(self, item_id: str) -> dict[str, Any] | None:
        if not item_id.startswith("upload:"):
            return self.db.get_job(item_id, include_prompt=True)
        asset = self.db.get_asset(item_id.removeprefix("upload:"))
        if not asset or not is_upload_image(asset):
            return None
        # A standalone upload needs only the input transfer, never a job or manifest.
        return dict(id=item_id, project_id=asset["project_id"], media_kind="reference", inputs=[asset])

    async def _move_single_job_atomic(
        self,
        job: dict[str, Any],
        *,
        src_pid: str,
        src_dek: bytes | bytearray | None,
        dest_pid: str,
        dest_is_vault: bool,
        dest_dek: bytes | bytearray | None,
        dek_lookup: dict[str, bytearray],
    ) -> bool:
        """Atomically migrate a single terminal job (inputs, outputs, thumbs, manifest, DB) and clean its old files."""
        jid = job["id"]
        if src_pid == dest_pid:
            return False
        if job.get("status") in ("queued", "running", "archiving"):
            raise RuntimeError("正在排队或生成的任务暂不可移动")
        if dest_is_vault and not dest_dek:
            raise VaultLockedError("目标项目已锁定")

        single_mig = {"job": job}
        if job.get("media_kind") != "reference":
            cpid = str(job.get("client_prompt_id") or "")
            dec_view = self.decrypt_job_for_view(job, src_dek)  # type: ignore[arg-type]
            plain_prompt_dict = dec_view.get("prompt") or {}
            plain_extra_dict = dec_view.get("extra_data") or {}
            plain_pt = str(dec_view.get("prompt_text") or "")
            plain_enh = str(dec_view.get("enhanced_prompt") or "")

            if dest_is_vault:
                assert dest_dek is not None
                new_pjson: str | dict = encrypt_text_field(
                    dest_dek, json.dumps(plain_prompt_dict, ensure_ascii=False), aad=cpid  # type: ignore[arg-type]
                )
                new_extra: str | dict = encrypt_text_field(
                    dest_dek, json.dumps(plain_extra_dict, ensure_ascii=False), aad=cpid  # type: ignore[arg-type]
                )
                new_pt = encrypt_text_field(dest_dek, plain_pt, aad=cpid) if plain_pt else ""  # type: ignore[arg-type]
                new_enh = encrypt_text_field(dest_dek, plain_enh, aad=cpid) if plain_enh else ""  # type: ignore[arg-type]
            else:
                new_pjson = plain_prompt_dict
                new_extra = plain_extra_dict
                new_pt = plain_pt
                new_enh = plain_enh

            job_ts = float(job.get("started_at") or job.get("created_at") or self.session.clock())
            yyyy_mm = datetime.fromtimestamp(job_ts, tz=timezone.utc).strftime("%Y-%m")
            bucket = self._storage_bucket(dest_pid, job["profile_id"])
            single_mig.update(new_pjson=new_pjson, new_extra=new_extra, new_pt=new_pt, new_enh=new_enh)

        created_blobs: list[tuple[str, str, str]] = []
        old_manifests_to_delete: list[str] = []
        asset_updates: list[dict[str, Any]] = []
        new_manifest_outputs: list[dict[str, Any]] = []
        reserved: set[str] = set()

        try:
            # 1. Migrate input assets symmetrically (deduplicating multi-slot references to the same asset_id)
            seen_input_ids: set[str] = set()
            for inp_asset in self._move_inputs(job, dest_is_vault):
                if job.get("status") == "completed" and inp_asset.get("node_id") and plain_prompt_dict:
                    # Older records can include a prompt that happened to equal an image name.
                    if not self._linked_input_name(plain_prompt_dict, inp_asset):
                        # A legacy link may point to an earlier text field of the same name.
                        names = {inp_asset["filename"], self.staged_input_name_for_asset(inp_asset)}
                        if not any(val in names for _, _, val in iter_input_string_values(plain_prompt_dict)):
                            continue
                inp_aid = str(inp_asset.get("id") or "")
                if not inp_aid or inp_aid in seen_input_ids:
                    continue
                seen_input_ids.add(inp_aid)
                inp_pid = str(inp_asset.get("project_id") or DEFAULT_PROJECT_ID)
                if inp_pid == dest_pid and bool(inp_asset.get("encrypted")) == dest_is_vault:
                    continue
                own_upload = (job.get("media_kind") == "reference" or
                              (dest_is_vault and is_upload_image(inp_asset) and inp_pid == src_pid))

                inp_dek: bytes | bytearray | None = None
                if inp_asset.get("encrypted"):
                    inp_dek = dek_lookup.get(inp_pid) or (src_dek if inp_pid == src_pid else None)
                    if not inp_dek:
                        raise VaultLockedError("参考图所属加密项目已锁定")
                raw_inp = await self.read_asset_bytes(inp_asset, dek=inp_dek)  # type: ignore[arg-type]
                if raw_inp is None:
                    raise FileNotFoundError(f"参考图原文件缺失: {inp_asset.get('filename')}")

                clean_inp_fn = Path(str(inp_asset.get("filename") or "input.png")).name or "input.png"
                inp_mime = str(inp_asset.get("mime") or _guess_mime(clean_inp_fn))
                inp_sha = hashlib.sha256(raw_inp).hexdigest()
                if inp_sha not in reserved:
                    await self._reserve_input(inp_sha)
                    reserved.add(inp_sha)

                if dest_is_vault:
                    assert dest_dek is not None
                    cipher_inp = await asyncio.to_thread(encrypt_bytes, dest_dek, raw_inp)  # type: ignore[arg-type]
                    cipher_sha = hashlib.sha256(cipher_inp).hexdigest()
                    new_inp_blob = await self.store.put_input(
                        cipher_sha, ".enc", cipher_inp, "application/octet-stream"
                    )
                    t_bucket = f"_inputs_{dest_pid}"
                else:
                    ext = Path(clean_inp_fn).suffix.lower() or _ext_from_mime(inp_mime)
                    new_inp_blob = await self.store.put_input(inp_sha, ext, raw_inp, inp_mime)
                    t_bucket = "_inputs" if dest_pid == DEFAULT_PROJECT_ID else f"_inputs_{dest_pid}"

                rb_inp_skey = "" if self.db.has_asset_storage_key(new_inp_blob.storage_key) else new_inp_blob.storage_key
                if rb_inp_skey:
                    created_blobs.append((rb_inp_skey, new_inp_blob.remote_id, ""))
                new_inp_thumb = await self._migrate_or_build_thumbnail(
                    old_asset=inp_asset,
                    src_dek=inp_dek,
                    dest_bucket=t_bucket,
                    dest_stem=inp_sha[:16],
                    out_idx=0,
                    dest_is_vault=dest_is_vault,
                    dest_dek=dest_dek,
                    fallback_plain_bytes=raw_inp,
                    orig_mime=inp_mime,
                )

                if new_inp_thumb and not self.db.has_asset_thumb_relpath(new_inp_thumb):
                    created_blobs.append(("", "", new_inp_thumb))
                asset_updates.append({
                    "kind": "input" if own_upload else "job_input",
                    "old_asset": inp_asset,
                    "new_blob": new_inp_blob,
                    "new_thumb": new_inp_thumb,
                    "orig_fn": clean_inp_fn,
                    "orig_mime": inp_mime,
                    "plain_size": len(raw_inp),
                    "plain_sha": inp_sha,
                })

            # 2. Stream-migrate output assets + reuse existing thumbnails directly
            for out_idx, out_asset in enumerate(job.get("outputs") or []):
                orig_fn = str(out_asset.get("filename") or f"out_{out_idx}.bin")
                clean_fn = orig_fn[:-8] if orig_fn.endswith(".ckitenc") else orig_fn
                orig_mime = str(out_asset.get("mime") or _guess_mime(clean_fn))

                new_blob, plain_size, plain_sha = await self._stream_migrate_output_blob(
                    out_asset=out_asset,
                    src_dek=src_dek,
                    dest_bucket=bucket,
                    yyyy_mm=yyyy_mm,
                    job_id=jid,
                    clean_fn=clean_fn,
                    orig_mime=orig_mime,
                    dest_is_vault=dest_is_vault,
                    dest_dek=dest_dek,
                )
                if not self.db.has_asset_storage_key(new_blob.storage_key):
                    created_blobs.append((new_blob.storage_key, new_blob.remote_id, ""))
                new_thumb = await self._migrate_or_build_thumbnail(
                    old_asset=out_asset,
                    src_dek=src_dek,
                    dest_bucket=bucket,
                    dest_stem=jid,
                    out_idx=out_idx,
                    dest_is_vault=dest_is_vault,
                    dest_dek=dest_dek,
                    fallback_plain_bytes=None,
                    orig_mime=orig_mime,
                )

                if new_thumb and not self.db.has_asset_thumb_relpath(new_thumb):
                    created_blobs.append(("", "", new_thumb))
                asset_updates.append({
                    "kind": "output",
                    "old_asset": out_asset,
                    "new_blob": new_blob,
                    "new_thumb": new_thumb,
                    "orig_fn": clean_fn,
                    "orig_mime": orig_mime,
                    "plain_size": plain_size,
                    "plain_sha": plain_sha,
                })
                new_manifest_outputs.append({
                    "id": out_asset["id"],
                    "filename": clean_fn,
                    "mime": orig_mime,
                    "size_bytes": plain_size,
                    "sha256": plain_sha,
                    "storage_key": new_blob.storage_key,
                    "remote_id": new_blob.remote_id,
                })

            if job.get("outputs") or job.get("status") == "completed":
                new_manifest = self._build_manifest_dict(
                    dec_view,
                    project_id=dest_pid,
                    is_vault=dest_is_vault,
                    dek=dest_dek,
                    outputs_meta=new_manifest_outputs,
                )
                new_mkey = await self.store.put_job_manifest(bucket, yyyy_mm, jid, new_manifest)
                single_mig["manifest"] = new_mkey
                old_mkey = self._job_manifest_key(src_pid, job["profile_id"], job_ts, jid)
                if new_mkey != old_mkey:
                    created_blobs.append((new_mkey, "", ""))
                    old_manifests_to_delete.append(old_mkey)

            single_mig["asset_updates"] = asset_updates
            single_mig["old_manifests"] = old_manifests_to_delete
            self.db.commit_jobs_move_transaction(
                dest_pid=dest_pid,
                dest_is_vault=dest_is_vault,
                job_migrations=[single_mig],
            )
        except Exception:
            for skey, rid, trel in created_blobs:
                # Another upload can have reused an input while the output was being copied.
                sha = Path(skey).stem
                if skey and not self.db.has_asset_storage_key(skey) and self._uploading[sha] <= int(sha in reserved):
                    try:
                        await self.store.delete_blob(skey, rid)
                    except Exception:
                        pass
                if trel and not self.db.has_asset_thumb_relpath(trel) and not any(
                    Path(trel).name.startswith(sha[:16]) and count > int(sha in reserved)
                    for sha, count in self._uploading.items()
                ):
                    try:
                        (self.thumbs_dir / trel).unlink(missing_ok=True)
                    except Exception:
                        pass
            raise
        finally:
            for digest in reserved:
                self._release_input(digest)

        # Migrate any non-terminal in-flight job custody (e.g. interrupted jobs eligible for auto-retry)
        # off src_pid so moving a job out of a vault never leaves a stale _inflight_jobs lock behind.
        # Standalone reference uploads (`media_kind == "reference"`) have no job lifecycle and must
        # never be registered as in-flight jobs.
        self.vault.release_inflight_job(src_pid, jid)
        if dest_is_vault and job.get("media_kind") != "reference" and not self._is_terminal_job_state(job):
            self.vault.register_inflight_job(dest_pid, jid)

        await self.collect_retired_inputs()
        return True

    def _preflight_move_plan(
        self,
        job_ids: list[str],
        target_project_id: str,
        *,
        session_key: str,
    ) -> tuple[dict[str, Any], list[tuple[dict[str, Any], str]], dict[str, bytearray], set[str]]:
        if self._sync_move_busy or (self._move_state and self._move_state.get("status") == "running"):
            raise RuntimeError("当前已有正在执行的批量移动任务，请等待完成或先停止")
        dest_proj = self.db.get_project(target_project_id, include_secrets=False)
        if not dest_proj:
            raise KeyError(target_project_id)
        if not self.vault.is_unlocked(session_key, dest_proj, touch=True):
            raise VaultLockedError("目标项目已锁定")
        dest_pid = str(dest_proj["id"])
        dest_is_vault = dest_proj.get("mode") == "vault"

        custody_deks: dict[str, bytearray] = {}
        involved_pids: set[str] = {dest_pid}
        try:
            if dest_is_vault:
                d_dek = self.vault.get_read_dek(session_key, dest_proj, touch=True)
                if not d_dek:
                    raise VaultLockedError("目标项目已锁定")
                custody_deks[dest_pid] = bytearray(d_dek)

            clean_ids = list(dict.fromkeys(str(jid).strip() for jid in (job_ids or []) if str(jid).strip()))
            if not clean_ids:
                raise ValueError("请选择要移动的作品")

            proj_cache: dict[str, dict[str, Any] | None] = {dest_pid: dest_proj}
            plan: list[tuple[dict[str, Any], str]] = []

            def _ensure_proj_unlocked(pid_to_check: str, err_msg: str) -> None:
                involved_pids.add(pid_to_check)
                if pid_to_check not in proj_cache:
                    proj_cache[pid_to_check] = self.db.get_project(pid_to_check, include_secrets=False)
                p_obj = proj_cache[pid_to_check]
                if p_obj and not self.vault.is_unlocked(session_key, p_obj, touch=True):
                    raise VaultLockedError(err_msg)
                if p_obj and p_obj.get("mode") == "vault" and pid_to_check not in custody_deks:
                    raw_k = self.vault.get_read_dek(session_key, p_obj, touch=False)
                    if not raw_k:
                        raise VaultLockedError(err_msg)
                    custody_deks[pid_to_check] = bytearray(raw_k)

            # Handle explicit uploads first. They keep their own progress unit and, on
            # success, no longer need a second copy through a selected job's input list.
            for jid in sorted(clean_ids, key=lambda key: not key.startswith("upload:")):
                job = self._move_item(jid)
                if not job:
                    raise KeyError(jid)
                src_pid = str(job.get("project_id") or DEFAULT_PROJECT_ID)
                if src_pid == dest_pid:
                    continue
                if job.get("status") in ("queued", "running", "archiving"):
                    raise RuntimeError("正在排队或生成的任务暂不可移动")
                _ensure_proj_unlocked(src_pid, "源项目已锁定")
                for inp_a in self._move_inputs(job, dest_is_vault):
                    inp_pid = str(inp_a.get("project_id") or DEFAULT_PROJECT_ID)
                    if inp_a.get("encrypted") or inp_pid != src_pid:
                        _ensure_proj_unlocked(inp_pid, "参考图所属加密项目已锁定")
                plan.append((job, src_pid))

            return dest_proj, plan, custody_deks, involved_pids
        except BaseException:
            self._wipe_dek_map(custody_deks)
            raise

    @staticmethod
    def _wipe_dek_map(custody_deks: dict[str, bytearray]) -> None:
        for buf in custody_deks.values():
            for i in range(len(buf)):
                buf[i] = 0
        custody_deks.clear()

    @staticmethod
    def _job_primary_filename(job: dict[str, Any]) -> str:
        outs = job.get("outputs") or []
        if outs:
            fn = str(outs[0].get("filename") or "").strip()
            if fn.endswith(".ckitenc"):
                fn = fn[:-8]
            if fn:
                return fn
        inps = job.get("inputs") or []
        if inps:
            fn = str(inps[0].get("filename") or "").strip()
            if fn:
                return fn
        return str(job.get("id") or "")

    @staticmethod
    def _friendly_move_error(exc: Exception) -> str:
        if isinstance(exc, FileNotFoundError):
            return "原文件缺失"
        if isinstance(exc, VaultCorruptError):
            return "加密文件校验失败"
        if isinstance(exc, VaultLockedError):
            return str(exc) or "关联加密项目已锁定"
        msg = str(exc).strip()
        return msg[:120] if msg else exc.__class__.__name__

    async def move_jobs_to_project(
        self,
        job_ids: list[str],
        target_project_id: str,
        *,
        session_key: str,
    ) -> dict[str, Any]:
        """Synchronously move terminal jobs per-item using streaming I/O and direct thumbnail migration."""
        dest_proj, plan, custody_deks, involved_pids = self._preflight_move_plan(
            job_ids, target_project_id, session_key=session_key
        )
        dest_pid = str(dest_proj["id"])
        dest_is_vault = dest_proj.get("mode") == "vault"
        if not plan:
            self._wipe_dek_map(custody_deks)
            return {"moved": 0, "target_project_id": dest_pid}

        dest_dek = custody_deks.get(dest_pid) if dest_is_vault else None
        inflight_token = f"syncmove:{secrets.token_hex(6)}"
        vault_pids = list(custody_deks.keys())
        self._sync_move_busy = True
        self._move_active_job_ids = {j["id"] for j, _ in plan}
        self._move_active_project_ids = set(involved_pids)
        for v_pid in vault_pids:
            self.vault.register_inflight_job(v_pid, inflight_token)
        if vault_pids:
            self._active_move_inflight_tokens.add(inflight_token)

        moved_cnt = 0
        failures = []
        try:
            for job, _src_pid in plan:
                try:
                    fresh = self._move_item(job["id"])
                    if not fresh:
                        raise KeyError(job["id"])
                    cur_src_pid = fresh["project_id"]
                    if await self._move_single_job_atomic(
                        fresh, src_pid=cur_src_pid, src_dek=custody_deks.get(cur_src_pid),
                        dest_pid=dest_pid, dest_is_vault=dest_is_vault, dest_dek=dest_dek, dek_lookup=custody_deks,
                    ):
                        moved_cnt += 1
                except Exception as exc:
                    if len(plan) == 1:
                        raise
                    failures.append({"id": job["id"], "reason": self._friendly_move_error(exc)})
                self._move_active_job_ids.discard(job["id"])
                await asyncio.sleep(0)
        finally:
            self._sync_move_busy = False
            self._move_active_job_ids.clear()
            self._move_active_project_ids.clear()
            self._wipe_dek_map(custody_deks)
            self._active_move_inflight_tokens.discard(inflight_token)
            for v_pid in vault_pids:
                self.vault.release_inflight_job(v_pid, inflight_token)
            if moved_cnt > 0:
                self.mark_db_dirty()
                self.session.bus.publish(
                    "job", {"event": "moved", "project_id": dest_pid, "queue": self.active_queue_summary()}
                )
        return {"moved": moved_cnt, "target_project_id": dest_pid, "failures": failures}

    async def start_batch_move(
        self,
        job_ids: list[str],
        target_project_id: str,
        *,
        session_key: str,
    ) -> dict[str, Any]:
        """Validate unlocks upfront and launch a non-blocking background batch move with SSE progress."""
        dest_proj, plan, custody_deks, involved_pids = self._preflight_move_plan(
            job_ids, target_project_id, session_key=session_key
        )
        dest_pid = str(dest_proj["id"])
        dest_name = str(dest_proj.get("name") or dest_pid)
        dest_mode = str(dest_proj.get("mode") or "open")
        task_id = f"mv_{secrets.token_hex(6)}"
        now_ts = self.session.clock()

        if not plan:
            self._wipe_dek_map(custody_deks)
            empty_done = {
                "id": task_id,
                "status": "completed",
                "cancel_requested": False,
                "target_project_id": dest_pid,
                "target_project_name": dest_name,
                "target_project_mode": dest_mode,
                "total": 0,
                "processed": 0,
                "moved": 0,
                "failed": 0,
                "remaining": 0,
                "percent": 100,
                "current_job_id": "",
                "current_filename": "",
                "failures": [],
                "started_at": now_ts,
                "finished_at": now_ts,
            }
            return empty_done

        first_fn = self._job_primary_filename(plan[0][0])
        self._move_state = {
            "id": task_id,
            "status": "running",
            "cancel_requested": False,
            "target_project_id": dest_pid,
            "target_project_name": dest_name,
            "target_project_mode": dest_mode,
            "total": len(plan),
            "processed": 0,
            "moved": 0,
            "failed": 0,
            "remaining": len(plan),
            "percent": 0,
            "current_job_id": str(plan[0][0]["id"]),
            "current_filename": first_fn,
            "failures": [],
            "started_at": now_ts,
            "finished_at": None,
            "_owner_session_key": session_key,
            "_involved_project_ids": set(involved_pids),
            "_last_pub_mono": 0.0,
        }
        self._move_active_job_ids = {j["id"] for j, _ in plan}
        self._move_active_project_ids = set(involved_pids)

        inflight_token = f"move:{task_id}"
        vault_pids = list(custody_deks.keys())
        for v_pid in vault_pids:
            self.vault.register_inflight_job(v_pid, inflight_token)
        if vault_pids:
            self._active_move_inflight_tokens.add(inflight_token)

        self._publish_move_progress(force=True)
        self._move_runner_task = asyncio.create_task(
            self._run_batch_move_loop(
                task_id=task_id,
                dest_pid=dest_pid,
                dest_is_vault=(dest_mode == "vault"),
                plan=[j["id"] for j, _ in plan],
                custody_deks=custody_deks,
                vault_pids=vault_pids,
                inflight_token=inflight_token,
            )
        )
        view = self.get_move_task_for_session(session_key, allowed_project_ids=involved_pids)
        assert view is not None
        return view

    async def _run_batch_move_loop(
        self,
        *,
        task_id: str,
        dest_pid: str,
        dest_is_vault: bool,
        plan: list[str],
        custody_deks: dict[str, bytearray],
        vault_pids: list[str],
        inflight_token: str,
    ) -> None:
        st = self._move_state
        dest_dek = custody_deks.get(dest_pid) if dest_is_vault else None
        last_job_bus_mono = 0.0
        try:
            for jid in plan:
                if self._stopped or (st and st.get("cancel_requested")):
                    break
                job = self._move_item(jid)
                if not job:
                    if st and st.get("id") == task_id:
                        st["failed"] += 1
                        st["processed"] = st["moved"] + st["failed"]
                        st["remaining"] = max(0, st["total"] - st["processed"])
                        st["percent"] = min(100, round((st["processed"] / max(1, st["total"])) * 100))
                        if len(st["failures"]) < 200:
                            st["failures"].append({"job_id": jid, "filename": jid, "reason": "作品记录不存在"})
                        self._publish_move_progress()
                    self._move_active_job_ids.discard(jid)
                    continue

                cur_fn = self._job_primary_filename(job)
                if st and st.get("id") == task_id:
                    st["current_job_id"] = jid
                    st["current_filename"] = cur_fn
                    self._publish_move_progress()

                cur_src_pid = str(job.get("project_id") or DEFAULT_PROJECT_ID)
                try:
                    if cur_src_pid == dest_pid:
                        raise RuntimeError("媒体已在目标项目中")
                    else:
                        await self._move_single_job_atomic(
                            job,
                            src_pid=cur_src_pid,
                            src_dek=custody_deks.get(cur_src_pid),
                            dest_pid=dest_pid,
                            dest_is_vault=dest_is_vault,
                            dest_dek=dest_dek,
                            dek_lookup=custody_deks,
                        )
                    if st and st.get("id") == task_id:
                        st["moved"] += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("batch move item %s failed: %s", jid, exc)
                    if st and st.get("id") == task_id:
                        st["failed"] += 1
                        if len(st["failures"]) < 200:
                            st["failures"].append({
                                "job_id": jid,
                                "filename": cur_fn,
                                "reason": self._friendly_move_error(exc),
                            })

                self._move_active_job_ids.discard(jid)
                if st and st.get("id") == task_id:
                    st["processed"] = st["moved"] + st["failed"]
                    st["remaining"] = max(0, st["total"] - st["processed"])
                    st["percent"] = min(100, round((st["processed"] / max(1, st["total"])) * 100))
                    self._publish_move_progress()

                now_m = time.monotonic()
                if now_m - last_job_bus_mono >= 1.0:
                    last_job_bus_mono = now_m
                    self.mark_db_dirty()
                    self.session.bus.publish(
                        "job", {"event": "moved", "project_id": dest_pid, "queue": self.active_queue_summary()}
                    )
                await asyncio.sleep(0)

            if st and st.get("id") == task_id:
                st["current_job_id"] = ""
                st["current_filename"] = ""
                st["finished_at"] = self.session.clock()
                was_canceled = bool(st.get("cancel_requested") or self._stopped) and st["processed"] < st["total"]
                if was_canceled:
                    st["status"] = "stopped"
                elif st["failed"] > 0:
                    st["status"] = "partial"
                else:
                    st["status"] = "completed"
                    st["percent"] = 100
        except Exception as exc:  # noqa: BLE001
            log.exception("unexpected error in batch move runner: %s", exc)
            if st and st.get("id") == task_id:
                st["status"] = "failed"
                st["finished_at"] = self.session.clock()
        finally:
            self._move_active_job_ids.clear()
            self._move_active_project_ids.clear()
            self._wipe_dek_map(custody_deks)
            self._active_move_inflight_tokens.discard(inflight_token)
            for v_pid in vault_pids:
                self.vault.release_inflight_job(v_pid, inflight_token)
            if st and st.get("id") == task_id:
                if st.get("moved", 0) > 0:
                    self.mark_db_dirty()
                    self.session.bus.publish(
                        "job", {"event": "moved", "project_id": dest_pid, "queue": self.active_queue_summary()}
                    )
                self._publish_move_progress(force=True)

    # ── Serial 1-in-flight Dispatcher Loop ────────────────────────────────────
    def stop(self) -> None:
        self._stopped = True
        if self._move_state and self._move_state.get("status") == "running":
            self._move_state["cancel_requested"] = True
        self._wake_event.set()
        if self._backup_task and not self._backup_task.done():
            self._backup_task.cancel()

    async def wait_stopped(self) -> None:
        self.stop()
        if self._move_runner_task is not None and not self._move_runner_task.done():
            try:
                await self._move_runner_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._cleanup_task:
            self._cleanup_task.cancel()
            await asyncio.gather(self._cleanup_task, return_exceptions=True)
        if self._backup_task is not None:
            try:
                await self._backup_task
            except (asyncio.CancelledError, Exception):
                pass

    async def run(self) -> None:
        try:
            self._schedule_cleanup()
            while not self._stopped:
                try:
                    if self.session.machine.state == State.READY and self._active_job_id is None:
                        pid = self.session.machine.profile
                        if pid:
                            job = self.db.next_dispatchable_job(
                                pid,
                                include_interrupted_retry=self.settings.queue_auto_retry,
                                exclude_project_ids=self._locked_vault_project_ids(),
                            )
                            # A limited session keeps durable work for next wake. Do
                            # not rerun an already generated prompt to retry a copy.
                            if (job and job["id"] not in self._move_active_job_ids
                                    and not self._awaiting_recovery(job) and job["comfy_prompt_id"] not in self._unsaved
                                    and not self._saving_history and not self.session.dispatch_restricted()):
                                await self._execute_job(job)
                                continue
                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.exception("unexpected error in JobManager.run loop: %s", exc)
                    await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _linked_input_name(prompt: dict[str, Any], asset: dict[str, Any]) -> str:
        for nid, field, name in iter_input_string_values(prompt):
            if nid == asset.get("node_id") and field == asset.get("field_name"):
                return name
        return ""

    async def _rehydrate_inputs(
        self, job: dict[str, Any], prompt_to_send: dict[str, Any]
    ) -> tuple[bool, bool, str]:
        """Ensure all input assets for `job` exist on the current ComfyUI VM.
        Returns (ok, retryable_error, error_message).
        """
        client = await self.proxy.client()
        for inp in job.get("inputs") or []:
            staged = self.staged_input_name_for_asset(inp)
            original = self._linked_input_name(prompt_to_send, inp)
            if not original:
                original = inp["filename"] if inp["kind"] in ("input", "job_input") else staged
            fname = original
            if fname in self._vm_uploaded_files and not self._vm_uploaded_files.resolve(fname, inp["sha256"]):
                # Older jobs have bare filenames. Don't replace another job's
                # live input when rehydrating different bytes under the same name.
                fname = staged

            inflight = self._staging_tasks.get(fname)
            if inflight is not None and not inflight.done():
                try:
                    await asyncio.shield(inflight)
                except asyncio.CancelledError:
                    if not inflight.cancelled():
                        raise
                    return False, True, "VM changed during input staging"
                except Exception:  # noqa: BLE001
                    pass  # A failed background upload can still be restored from the archive below.

            ready_name = self._vm_uploaded_files.resolve(fname, inp["sha256"])
            if ready_name:
                _replace_filename_in_prompt(prompt_to_send, original, ready_name)
                continue
            data = await self.read_asset_bytes(inp)
            if data is None:
                return False, False, f"input asset '{fname}' missing from archive store"

            folder, _, basename = fname.rpartition("/")
            form = aiohttp.FormData(quote_fields=False)
            form.add_field("image", data, filename=basename, content_type=inp["mime"])
            if folder:
                form.add_field("subfolder", folder)
            form.add_field("overwrite", "false")
            try:
                async with client.post(
                    f"{self.proxy.backend}/upload/image",
                    data=form,
                    headers=self._backend_headers(),
                    timeout=aiohttp.ClientTimeout(total=180),
                ) as resp:
                    if resp.status >= 500:
                        return False, True, f"input rehydrate failed ({resp.status})"
                    if resp.status >= 400:
                        txt = await resp.text()
                        return False, False, f"input upload rejected ({resp.status}): {txt[:300]}"
                    try:
                        out = await resp.json()
                    except ValueError:
                        out = {}
                    uploaded_name = self._upload_name(out or {}, basename, folder)
                    self._vm_uploaded_files.add(fname, inp["sha256"], uploaded_name)
                    _replace_filename_in_prompt(prompt_to_send, original, uploaded_name)
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                return False, True, f"input rehydrate connection error: {exc}"
        return True, False, ""

    async def _archive_outputs(
        self,
        job: dict[str, Any],
        history_item: dict[str, Any],
        start_time: float,
        *,
        dek: bytes | None = None,
        media: list[tuple[str, str, str, str, str]] | None = None,
        resume: bool = False,
    ) -> None:
        job_id = job["id"]
        profile_id = job["profile_id"]
        project_id = str(job.get("project_id") or DEFAULT_PROJECT_ID)
        proj = self.db.get_project(project_id, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        eff_dek = dek or (self.vault.get_archive_write_dek(project_id) if is_vault else None)
        if is_vault and not eff_dek:
            raise VaultLockedError("高安全加密项目密钥未载入，无法归档")

        bucket = self._storage_bucket(project_id, profile_id)
        yyyy_mm = datetime.fromtimestamp(start_time, tz=timezone.utc).strftime("%Y-%m")
        if media is None:
            media = _history_media(job.get("prompt") or {}, history_item)

        client = await self.proxy.client()
        saved_slots = {
            (o["idx"], o["node_id"], o["field_name"], o["filename"]) for o in job.get("outputs", [])
        } if resume else set()
        for idx, (nid, field_key, fn, sub, ftype) in enumerate(media):
            if (idx, str(nid), field_key, fn) in saved_slots:
                continue  # Resume a partial copy without duplicating earlier output links.
            view_url = (
                f"{self.proxy.backend}/view?filename={quote(fn)}"
                f"&subfolder={quote(sub)}&type={quote(ftype)}"
            )
            async with client.get(
                view_url,
                headers=self._backend_headers(),
                timeout=aiohttp.ClientTimeout(total=300),
            ) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"failed to fetch output '{fn}' from ComfyUI ({resp.status})")
                mime = (resp.headers.get("Content-Type") or _guess_mime(fn)).split(";")[0].strip()
                cl = resp.headers.get("Content-Length")
                total_size = int(cl) if (cl and cl.isdigit()) else None

                video = is_video(mime, fn)
                if video and not mime.startswith("video/"):
                    mime = _guess_mime(fn, "video/mp4")
                # Keep the small image fast path. Video covers use seekable archive reads of any size.
                thumb_buf = bytearray()
                thumb_overflow = video

                async def _chunks() -> AsyncIterator[bytes]:
                    nonlocal thumb_overflow
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        if not thumb_overflow:
                            if len(thumb_buf) + len(chunk) <= _MAX_THUMB_CAPTURE_BYTES:
                                thumb_buf.extend(chunk)
                            else:
                                thumb_overflow = True
                                thumb_buf.clear()
                        yield chunk

                if is_vault and eff_dek:
                    enc_stream, enc_stats = encrypt_async_stream(eff_dek, _chunks())
                    blob = await self.store.put_output_stream(
                        bucket, yyyy_mm, job_id, f"{fn}.ckitenc", enc_stream, None, "application/octet-stream"
                    )
                    sha, size = enc_stats["plain_sha256"] or blob.sha256, int(enc_stats["plain_size"])
                else:
                    blob = await self.store.put_output_stream(bucket, yyyy_mm, job_id, fn, _chunks(), total_size, mime)
                    sha, size = blob.sha256, blob.size_bytes

                enc = (lambda b: encrypt_bytes(eff_dek, b)) if is_vault else None
                meta = dict(
                    sha256=sha, filename=fn, mime=mime, size_bytes=size, storage_backend=blob.storage_backend,
                    storage_key=blob.storage_key, remote_id=blob.remote_id, project_id=project_id, encrypted=is_vault,
                )
                thumb_rel = ""
                if video:
                    thumb_rel = await self._video_poster(meta, eff_dek, bucket, job_id, idx, enc)
                elif thumb_buf:
                    thumb_rel = await asyncio.to_thread(
                        save_thumbnail, self.thumbs_dir, bucket, job_id, idx, bytes(thumb_buf), mime, encrypt_fn=enc,
                    )
                asset = self.db.add_output_asset(**meta, thumb_relpath=thumb_rel)
                self.db.link_job_asset(job_id, asset["id"], "output", node_id=nid, field_name=field_key, idx=idx)

        refreshed = self.db.get_job(job_id, include_prompt=True) or job
        if is_vault and eff_dek:
            dec_ref = self.decrypt_job_for_view(refreshed, eff_dek)
            plain_manifest = {
                "id": dec_ref["id"],
                "project_id": project_id,
                "client_prompt_id": dec_ref["client_prompt_id"],
                "comfy_prompt_id": dec_ref["comfy_prompt_id"],
                "profile_id": profile_id,
                "workflow_id": dec_ref.get("workflow_id", ""),
                "submitted_by": dec_ref.get("submitted_by", ""),
                "accelerator": dec_ref.get("accelerator", ""),
                "prompt_text": dec_ref.get("prompt_text", ""),
                "enhanced_prompt": dec_ref.get("enhanced_prompt", ""),
                "seed": dec_ref.get("seed"),
                "created_at": dec_ref.get("created_at"),
                "started_at": dec_ref.get("started_at"),
                "outputs": [
                    {
                        "id": o["id"],
                        "filename": o["filename"],
                        "mime": o["mime"],
                        "size_bytes": o["size_bytes"],
                        "sha256": o["sha256"],
                        "storage_key": o["storage_key"],
                        "remote_id": o["remote_id"],
                    }
                    for o in refreshed.get("outputs") or []
                ],
            }
            manifest: dict[str, Any] = {
                "id": refreshed["id"],
                "project_id": project_id,
                "encrypted": True,
                "ciphertext": encrypt_text_field(
                    eff_dek, json.dumps(plain_manifest, ensure_ascii=False), aad=str(refreshed["client_prompt_id"])
                ),
            }
        else:
            manifest = {
                "id": refreshed["id"],
                "project_id": project_id,
                "client_prompt_id": refreshed["client_prompt_id"],
                "comfy_prompt_id": refreshed["comfy_prompt_id"],
                "profile_id": profile_id,
                "workflow_id": refreshed.get("workflow_id", ""),
                "submitted_by": refreshed.get("submitted_by", ""),
                "accelerator": refreshed.get("accelerator", ""),
                "prompt_text": refreshed.get("prompt_text", ""),
                "enhanced_prompt": refreshed.get("enhanced_prompt", ""),
                "seed": refreshed.get("seed"),
                "created_at": refreshed.get("created_at"),
                "started_at": refreshed.get("started_at"),
                "outputs": [
                    {
                        "id": o["id"],
                        "filename": o["filename"],
                        "mime": o["mime"],
                        "size_bytes": o["size_bytes"],
                        "sha256": o["sha256"],
                        "storage_key": o["storage_key"],
                        "remote_id": o["remote_id"],
                    }
                    for o in refreshed.get("outputs") or []
                ],
            }
        await self.store.put_job_manifest(bucket, yyyy_mm, job_id, manifest)

    async def _execute_job(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        project_id = str(job.get("project_id") or DEFAULT_PROJECT_ID)
        if job_id in self._canceled_jobs:
            updated = self.db.update_job_status(job_id, "canceled", finished_at=self.session.clock())
            await self._finish_job(updated, "canceled")
            return

        proj = self.db.get_project(project_id, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        eff_dek = self.vault.get_archive_write_dek(project_id) if is_vault else None
        if is_vault and not eff_dek:
            updated = self.db.update_job_status(
                job_id,
                "interrupted",
                error_message="高安全加密项目已锁定，请解锁后重试",
            )
            self.mark_db_dirty()
            self._publish_job_event(updated, "interrupted")
            return

        if is_vault:
            self.vault.register_inflight_job(project_id, job_id)
        dec_job = self.decrypt_job_for_view(job, eff_dek) if is_vault else job
        self._active_job_id = job_id
        saved = False
        start_epoch = self._vm_epoch
        start_time = self.session.clock()
        was_interrupted = job["status"] == "interrupted"
        new_retries = int(job.get("retries") or 0) + (1 if was_interrupted else 0)
        accel = self.session.active_accelerator
        try:
            updated = self.db.update_job_status(
                job_id,
                "running",
                retries=new_retries,
                started_at=start_time,
                accelerator=accel,
                enhanced_prompt="",
                warning_message="",
                error_message="",
                error_node="",
            )
            self._publish_job_event(updated, "running")

            prompt_to_send = copy.deepcopy(dec_job.get("prompt") or {})
            stripped = _strip_orphaned_null_class_nodes(prompt_to_send)
            if stripped:
                log.info("Stripped %d orphaned null-class note node(s) before dispatching job %s", stripped, job_id)
            ok, retryable, err_msg = await self._rehydrate_inputs(job, prompt_to_send)
            if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                return
            if not ok:
                new_status = "interrupted" if retryable else "failed"
                updated = self.db.update_job_status(
                    job_id,
                    new_status,
                    error_message=err_msg,
                    finished_at=None if retryable else self.session.clock(),
                )
                self.mark_db_dirty()
                self._publish_job_event(updated, new_status)
                if retryable:
                    await asyncio.sleep(min(2.0, self.poll_interval_s))
                return

            if job_id in self._canceled_jobs:
                updated = self.db.update_job_status(job_id, "canceled", finished_at=self.session.clock())
                await self._finish_job(updated, "canceled")
                return

            # Reusing a prior dispatch id can immediately return the old failure from /history.
            dispatch_pid = _canonical_uuid(None if job.get("comfy_prompt_id") else job.get("client_prompt_id"))
            # Persist the association before sending. A lost receipt must not cause a
            # private result to be imported into the default project as an unknown job.
            assigned = self.db.update_job_status(job_id, "running", comfy_prompt_id=dispatch_pid)
            self.mark_db_dirty()
            if dispatch_pid != (job.get("comfy_prompt_id") or job.get("client_prompt_id")):
                # A slow input restore can let the UI read the old attempt id
                # from the first running event. Resync before progress arrives.
                self._publish_job_event(assigned)
            payload: dict[str, Any] = {
                "prompt": prompt_to_send,
                "prompt_id": dispatch_pid,
            }
            ed = dec_job.get("extra_data") or {}
            if ed:
                payload["extra_data"] = ed
                if ed.get("client_id"):
                    payload["client_id"] = ed["client_id"]

            client = await self.proxy.client()
            self._prompt_in_flight_job_id = job_id
            try:
                async with client.post(
                    f"{self.proxy.backend}/prompt",
                    json=payload,
                    headers=self._backend_headers(),
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if 400 <= resp.status < 500:
                        err_text = await resp.text()
                        if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                            return
                        updated = self.db.update_job_status(
                            job_id,
                            "failed",
                            error_message=f"ComfyUI rejected prompt ({resp.status}): {err_text[:500]}",
                            finished_at=self.session.clock(),
                        )
                        self.mark_db_dirty()
                        self._publish_job_event(updated, "failed")
                        return
                    if resp.status >= 500:
                        err_text = await resp.text()
                        if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                            return
                        updated = self.db.update_job_status(
                            job_id,
                            "interrupted",
                            error_message=f"ComfyUI server error ({resp.status}): {err_text[:300]}",
                        )
                        self.mark_db_dirty()
                        self._publish_job_event(updated, "interrupted")
                        await asyncio.sleep(min(2.0, self.poll_interval_s))
                        return
                    p_out = await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                if self._vm_epoch != start_epoch:
                    return
                if job_id in self._canceled_jobs:
                    if self.session.machine.state == State.READY and job_id not in self._interrupt_sent_jobs:
                        self._interrupt_sent_jobs.add(job_id)
                        await self._interrupt_backend_best_effort(job_id, dispatch_pid)
                    else:
                        await self._wait_inflight_interrupt(job_id)
                    cur_j = self.db.get_job(job_id, include_prompt=False)
                    if not cur_j or cur_j["status"] != "canceled":
                        updated = self.db.update_job_status(
                            job_id,
                            "canceled",
                            finished_at=self.session.clock(),
                            error_message="canceled by user",
                        )
                        self.mark_db_dirty()
                        await self._finish_job(updated, "canceled")
                    return
                updated = self.db.update_job_status(
                    job_id,
                    "interrupted",
                    error_message=f"prompt dispatch error: {exc}",
                )
                self.mark_db_dirty()
                self._publish_job_event(updated, "interrupted")
                await asyncio.sleep(min(2.0, self.poll_interval_s))
                return
            finally:
                if self._prompt_in_flight_job_id == job_id:
                    self._prompt_in_flight_job_id = None

            # The stop listener may already have marked this row interrupted
            # while the old VM was returning its submission receipt.
            comfy_pid = str((p_out or {}).get("prompt_id") or dispatch_pid)
            if self._vm_epoch != start_epoch:
                return
            if job_id in self._canceled_jobs:
                # Cancellation arrived while `POST /prompt` was in flight: send `/interrupt` once now that ComfyUI admitted it.
                if self.session.machine.state == State.READY and job_id not in self._interrupt_sent_jobs:
                    self._interrupt_sent_jobs.add(job_id)
                    await self._interrupt_backend_best_effort(job_id, comfy_pid)
                else:
                    await self._wait_inflight_interrupt(job_id)
                cur_j = self.db.get_job(job_id, include_prompt=False)
                if not cur_j or cur_j["status"] != "canceled":
                    updated = self.db.update_job_status(
                        job_id,
                        "canceled",
                        finished_at=self.session.clock(),
                        error_message="canceled by user",
                    )
                    self.mark_db_dirty()
                    await self._finish_job(updated, "canceled")
                return
            if comfy_pid != dispatch_pid:
                assigned = self.db.update_job_status(job_id, "running", comfy_prompt_id=comfy_pid)
                self.mark_db_dirty()
                self._publish_job_event(assigned)

            # Step C: Poll /history/{comfy_pid}
            missing_from_queue_streak = 0
            backend_down_streak = 0
            max_down_polls = getattr(self, "max_backend_down_polls", None) or max(
                3, int(round(12.0 / max(0.2, float(self.poll_interval_s or 2.0))))
            )
            poll_count = 0
            while not self._stopped:
                await asyncio.sleep(self.poll_interval_s)
                if self.session.machine.state != State.READY or self._vm_epoch != start_epoch:
                    # Listener already marked running jobs interrupted
                    return
                if job_id in self._canceled_jobs:
                    if job_id not in self._interrupt_sent_jobs:
                        self._interrupt_sent_jobs.add(job_id)
                        await self._interrupt_backend_best_effort(job_id, comfy_pid)
                    else:
                        await self._wait_inflight_interrupt(job_id)
                    cur_j = self.db.get_job(job_id, include_prompt=False)
                    if not cur_j or cur_j["status"] != "canceled":
                        updated = self.db.update_job_status(
                            job_id,
                            "canceled",
                            finished_at=self.session.clock(),
                            error_message="canceled by user",
                        )
                        self.mark_db_dirty()
                        await self._finish_job(updated, "canceled")
                    return

                poll_count += 1
                self.session.touch()
                try:
                    cur_client = await self.proxy.client()
                    async with cur_client.get(
                        f"{self.proxy.backend}/history/{quote(comfy_pid)}",
                        headers=self._backend_headers(),
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as hr:
                        if hr.status == 200:
                            backend_down_streak = 0
                            h_out = await hr.json()
                            if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                                return
                            if isinstance(h_out, dict) and comfy_pid in h_out:
                                item = h_out[comfy_pid]
                                # Tradeoff: normalize non-dict `status` safely; malformed payloads fall back without crashing the poll loop.
                                raw_st = item.get("status") if isinstance(item, dict) else None
                                st = raw_st if isinstance(raw_st, dict) else {}
                                status_str = str(st.get("status_str") or "").lower()
                                if status_str == "error":
                                    err_node = ""
                                    err_detail = ""
                                    for msg in st.get("messages") or []:
                                        if isinstance(msg, (list, tuple)) and len(msg) >= 2 and msg[0] == "execution_error":
                                            data = msg[1] if isinstance(msg[1], dict) else {}
                                            raw_nid = str(data.get("node_id") or "").strip()
                                            raw_ntype = str(data.get("node_type") or "").strip()
                                            if raw_nid and raw_ntype:
                                                err_node = f"{raw_nid} ({raw_ntype})"
                                            else:
                                                err_node = raw_nid or raw_ntype
                                            exc_type = str(data.get("exception_type") or "").strip()
                                            exc_msg = str(data.get("exception_message") or data.get("message") or "").strip()
                                            if exc_type and exc_msg and not exc_msg.startswith(exc_type):
                                                err_detail = f"{exc_type}: {exc_msg}"
                                            else:
                                                err_detail = exc_msg or exc_type
                                            break
                                    if not err_detail:
                                        err_detail = json.dumps(st)[:500]
                                    fin = self.session.clock()
                                    el = round(max(0.0, fin - start_time), 3)
                                    cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                                    updated = self.db.update_job_status(
                                        job_id,
                                        "failed",
                                        error_node=err_node,
                                        error_message=err_detail[:1000],
                                        finished_at=fin,
                                        elapsed_s=el,
                                        est_cu=cu,
                                    )
                                    self.mark_db_dirty()
                                    self._publish_job_event(updated, "failed")
                                    return

                                if status_str in ("interrupted", "cancelled", "canceled", "failed"):
                                    fin = self.session.clock()
                                    el = round(max(0.0, fin - start_time), 3)
                                    cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                                    if status_str in ("cancelled", "canceled"):
                                        updated = self.db.update_job_status(
                                            job_id,
                                            "canceled",
                                            error_message=f"ComfyUI execution {status_str}",
                                            finished_at=fin,
                                            elapsed_s=el,
                                            est_cu=cu,
                                        )
                                        self.mark_db_dirty()
                                        await self._finish_job(updated, "canceled")
                                    else:
                                        err_txt = (
                                            json.dumps(st)[:500]
                                            if status_str == "failed"
                                            else f"ComfyUI execution {status_str}"
                                        )
                                        updated = self.db.update_job_status(
                                            job_id,
                                            "failed",
                                            error_message=err_txt,
                                            finished_at=fin,
                                            elapsed_s=el,
                                            est_cu=cu,
                                        )
                                        self.mark_db_dirty()
                                        self._publish_job_event(updated, "failed")
                                    return

                                # Tradeoff: when ComfyUI provides a non-empty `status` dict, require `completed is True`
                                # (with a non-failure `status_str`) or `completed is None` + `status_str == "success"` so
                                # explicit `completed=False` streaming partial `outputs` never truncate archiving; empty
                                # `"status": {}`, normalized non-dict `status`, and legacy responses without `status`
                                # intentionally share the `outputs`-only fallback (matching `packages/colab/setup.py`).
                                completed_flag = st.get("completed")
                                is_archive_ready = (
                                    (
                                        (
                                            completed_flag is True
                                            and status_str not in ("error", "interrupted", "cancelled", "canceled", "failed")
                                        )
                                        or (completed_flag is None and status_str == "success")
                                    )
                                    if st
                                    else bool(item.get("outputs"))
                                )
                                if is_archive_ready:
                                    old_text = str(dec_job.get("prompt_text") or "")
                                    raw_pt, enh_txt, warn_msg = _archive_prompts(prompt_to_send, item, old_text)
                                    arch_kwargs: dict[str, Any] = {
                                        "enhanced_prompt": enh_txt,
                                        "warning_message": warn_msg,
                                    }
                                    if raw_pt != old_text:
                                        arch_kwargs["prompt_text"] = raw_pt
                                    if is_vault and eff_dek:
                                        for key in ("prompt_text", "enhanced_prompt"):
                                            if arch_kwargs.get(key):
                                                arch_kwargs[key] = encrypt_text_field(
                                                    eff_dek, arch_kwargs[key], aad=job["client_prompt_id"]
                                                )
                                    updated = self.db.update_job_status(job_id, "archiving", **arch_kwargs)
                                    self._publish_job_event(updated, "archiving")
                                    media = _history_media(prompt_to_send, item)
                                    try:
                                        await self._archive_outputs(
                                            updated or job, item, start_time, dek=eff_dek,
                                            media=media,
                                        )
                                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                                        if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                                            return
                                        self._unsaved[comfy_pid] = media
                                        updated = self.db.update_job_status(
                                            job_id,
                                            "interrupted",
                                            error_message=f"archive interrupted: {exc}",
                                        )
                                        self.mark_db_dirty()
                                        self._publish_job_event(updated, "interrupted")
                                        return
                                    except Exception as exc:  # noqa: BLE001
                                        if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                                            return
                                        self._unsaved[comfy_pid] = media
                                        fin = self.session.clock()
                                        el = round(max(0.0, fin - start_time), 3)
                                        cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                                        updated = self.db.update_job_status(
                                            job_id,
                                            "failed",
                                            error_message=f"archive error: {exc}",
                                            finished_at=fin,
                                            elapsed_s=el,
                                            est_cu=cu,
                                        )
                                        self.mark_db_dirty()
                                        self._publish_job_event(updated, "failed")
                                        return

                                    if self._vm_epoch != start_epoch or job_id in self._canceled_jobs:
                                        return
                                    fin = self.session.clock()
                                    el = round(max(0.0, fin - start_time), 3)
                                    cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                                    updated = self.db.update_job_status(
                                        job_id,
                                        "completed",
                                        finished_at=fin,
                                        elapsed_s=el,
                                        est_cu=cu,
                                    )
                                    saved = bool(updated and updated.get("outputs"))
                                    self.session.touch()
                                    self.mark_db_dirty()
                                    await self._finish_job(updated, "completed")
                                    return
                        elif hr.status >= 500:
                            backend_down_streak += 1
                except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
                    if self.session.machine.state != State.READY or self._vm_epoch != start_epoch:
                        return
                    backend_down_streak += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("history poll error for %s: %s", job_id, exc)

                if backend_down_streak >= max_down_polls:
                    # Losing the tunnel is not proof of a failed render. A later
                    # matching success can still be saved into this original job.
                    self.track_direct(comfy_pid)
                    if self.session.machine.state != State.READY or self._vm_epoch != start_epoch:
                        return
                    if hasattr(self.session, "pull_runtime_logs"):
                        try:
                            await self.session.pull_runtime_logs(self.proxy, force_kernel_on_fail=True)
                        except Exception:  # noqa: BLE001
                            pass
                    if job_id in self._canceled_jobs or self._vm_epoch != start_epoch:
                        return
                    crash_info = getattr(self.session, "last_backend_crash", None) or {}
                    crash_reason = str(crash_info.get("reason") or "").strip()
                    reason_detail = f"（{crash_reason}）" if crash_reason else "（HTTP 502 后端不可达，常见于高分辨率长视频解码内存耗尽）"
                    err_msg = (
                        f"ComfyUI 后端进程在执行期间异常退出{reason_detail}，守护进程正在自动重启服务；"
                        "可点击顶栏算力胶囊在「运行日志」中查看末尾报错。"
                    )
                    self._vm_uploaded_files.clear()
                    fin = self.session.clock()
                    el = round(max(0.0, fin - start_time), 3)
                    cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                    if hasattr(self.session, "publish_runtime_log"):
                        self.session.publish_runtime_log("system", f"ERROR 任务 {job_id[:8]} 已终止：{err_msg}")
                    updated = self.db.update_job_status(
                        job_id,
                        "failed",
                        error_message=err_msg,
                        finished_at=fin,
                        elapsed_s=el,
                        est_cu=cu,
                    )
                    self.mark_db_dirty()
                    self._publish_job_event(updated, "failed")
                    return

                # Periodically check /queue to detect silent VM crash/restart
                if poll_count % 5 == 0 and backend_down_streak == 0:
                    try:
                        cur_client = await self.proxy.client()
                        async with cur_client.get(
                            f"{self.proxy.backend}/queue",
                            headers=self._backend_headers(),
                            timeout=aiohttp.ClientTimeout(total=8),
                        ) as qr:
                            if qr.status == 200:
                                qd = await qr.json()
                                running_ids = {str(x[1]) for x in (qd.get("queue_running") or []) if isinstance(x, list) and len(x) > 1}
                                pending_ids = {str(x[1]) for x in (qd.get("queue_pending") or []) if isinstance(x, list) and len(x) > 1}
                                if comfy_pid not in running_ids and comfy_pid not in pending_ids:
                                    missing_from_queue_streak += 1
                                    if missing_from_queue_streak >= 2:
                                        # Re-check history once before declaring crash
                                        async with cur_client.get(
                                            f"{self.proxy.backend}/history/{quote(comfy_pid)}",
                                            headers=self._backend_headers(),
                                            timeout=aiohttp.ClientTimeout(total=8),
                                        ) as hr2:
                                            if hr2.status >= 500:
                                                backend_down_streak += 1
                                                continue
                                            if hr2.status != 200:
                                                continue
                                            h2 = await hr2.json()
                                            if not isinstance(h2, dict) or comfy_pid not in h2:
                                                if hasattr(self.session, "pull_runtime_logs"):
                                                    try:
                                                        await self.session.pull_runtime_logs(self.proxy, force_kernel_on_fail=True)
                                                    except Exception:  # noqa: BLE001
                                                        pass
                                                if job_id in self._canceled_jobs or self._vm_epoch != start_epoch:
                                                    return
                                                self._vm_uploaded_files.clear()
                                                crash_info = getattr(self.session, "last_backend_crash", None) or {}
                                                crash_ts = float(crash_info.get("ts") or 0.0)
                                                if crash_ts >= start_time - 5.0:
                                                    c_reason = str(crash_info.get("reason") or "后端进程重启").strip()
                                                    fin = self.session.clock()
                                                    el = round(max(0.0, fin - start_time), 3)
                                                    cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                                                    updated = self.db.update_job_status(
                                                        job_id,
                                                        "failed",
                                                        error_message=(
                                                            f"ComfyUI 进程在执行期间崩溃并已自动重启（{c_reason}），原运行任务已终止；"
                                                            "可在顶栏算力胶囊「运行日志」中查看报错详情。"
                                                        ),
                                                        finished_at=fin,
                                                        elapsed_s=el,
                                                        est_cu=cu,
                                                    )
                                                    self.mark_db_dirty()
                                                    self._publish_job_event(updated, "failed")
                                                else:
                                                    updated = self.db.update_job_status(
                                                        job_id,
                                                        "interrupted",
                                                        error_message="prompt vanished from ComfyUI queue/history (possible VM restart)",
                                                    )
                                                    self.mark_db_dirty()
                                                    self._publish_job_event(updated, "interrupted")
                                                return
                                            h2_item = h2.get(comfy_pid)
                                            h2_st = h2_item.get("status") if isinstance(h2_item, dict) else None
                                            h2_st_dict = h2_st if isinstance(h2_st, dict) else {}
                                            h2_str = str(h2_st_dict.get("status_str") or "").lower()
                                            h2_comp = h2_st_dict.get("completed")
                                            h2_terminal_or_ready = isinstance(h2_item, dict) and (
                                                h2_str in ("error", "interrupted", "cancelled", "canceled", "failed")
                                                or (
                                                    (
                                                        (
                                                            h2_comp is True
                                                            and h2_str not in ("error", "interrupted", "cancelled", "canceled", "failed")
                                                        )
                                                        or (h2_comp is None and h2_str == "success")
                                                    )
                                                    if h2_st_dict
                                                    else bool(h2_item.get("outputs"))
                                                )
                                            )
                                            if not h2_terminal_or_ready:
                                                if job_id in self._canceled_jobs or self._vm_epoch != start_epoch:
                                                    return
                                                fin = self.session.clock()
                                                el = round(max(0.0, fin - start_time), 3)
                                                cu = round((el / 3600.0) * self.session._cu_per_hour(), 6)
                                                updated = self.db.update_job_status(
                                                    job_id,
                                                    "failed",
                                                    error_message=f"ComfyUI prompt exited queue without completion status ({h2_str or 'incomplete'})",
                                                    finished_at=fin,
                                                    elapsed_s=el,
                                                    est_cu=cu,
                                                )
                                                self.mark_db_dirty()
                                                self._publish_job_event(updated, "failed")
                                                return
                                else:
                                    missing_from_queue_streak = 0
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
                        pass
        finally:
            self._active_job_id = None
            self._interrupt_sent_jobs.discard(job_id)
            if self._vm_epoch == start_epoch:
                self.session.work_finished(saved=saved)
            if is_vault:
                if self.session.machine.state in (State.SLEEPING, State.STOPPING, State.FAILED):
                    self.vault.release_non_executing_jobs(keep_job_ids=set(self._active_move_inflight_tokens))
                else:
                    cur_j = self.db.get_job(job_id, include_prompt=False)
                    if not cur_j or self._is_terminal_job_state(cur_j):
                        self.vault.release_inflight_job(project_id, job_id)
            if (
                proj
                and proj.get("mode") in ("passcode", "vault")
                and self.session.machine.state == State.READY
                and not self._unsaved
                and not self.vault.has_unlocked_active_session_for(proj)
            ):
                try:
                    asyncio.get_running_loop().create_task(self.proxy.clear_comfy_history())
                except RuntimeError:
                    pass
            gate_cb = getattr(self, "on_private_gate_change", None)
            if callable(gate_cb) and project_id != DEFAULT_PROJECT_ID:
                try:
                    gate_cb()
                except Exception:  # noqa: BLE001
                    pass

    async def sync_backend_history(self, *, require_response: bool = False) -> int:
        """Ingest untracked results and finish interrupted copies on the same VM."""
        if self.session.machine.state != State.READY or not self.proxy.backend:
            return 0
        async with self._sync_lock:
            if self.session.machine.state != State.READY:
                return 0
            client = await self.proxy.client()
            try:
                async with client.get(
                    f"{self.proxy.backend}/history",
                    headers=self._backend_headers(),
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"history returned {resp.status}")
                    data = await resp.json()
            except Exception as exc:  # noqa: BLE001
                if require_response:
                    self._history_unavailable = True
                    raise
                log.warning("backend /history fetch failed during sync: %s", exc)
                return 0
            if not isinstance(data, dict):
                if require_response:
                    self._history_unavailable = True
                    raise RuntimeError("invalid history response")
                return 0

            self._history_unavailable = False
            # Previously identified output files can be copied even if the
            # upstream history was cleared when a private project was locked.
            pending_items = {pid: {"status": {"completed": True}} for pid, files in self._unsaved.items() if files}
            ingested = 0
            for raw_pid, item in (pending_items | data).items():
                pid = str(raw_pid or "").strip()
                if not pid or not isinstance(item, dict):
                    continue
                existing = self.db.get_job(pid, include_prompt=False)
                if existing and existing["id"] in self._move_active_job_ids:
                    continue
                # Only resume the matching interrupted attempt. Do not re-import
                # another project's history under the default project.
                if pid in self._unsaved and (not existing or existing["status"] in ("completed", "canceled")):
                    self._unsaved.pop(pid, None)
                    continue
                if existing and not (existing["comfy_prompt_id"] == pid and existing["id"] != self._active_job_id
                                     and existing["status"] in ("interrupted", "failed")
                                     and (pid in self._unsaved or pid in self._direct_prompts
                                          or existing["error_message"] == "gate restarted")):
                    continue
                # Tradeoff: unscoped background `/history` recovery intentionally enforces strict `completed is True`
                # and `status_str in ("success", None)` so external incomplete entries are never auto-ingested.
                status = item.get("status")
                if not isinstance(status, dict) or status.get("completed") is not True:
                    if isinstance(status, dict) and status.get("status_str") == "error":
                        self._direct_prompts.discard(pid)
                    continue
                if status.get("status_str") not in ("success", None):
                    continue
                prompt_tuple = item.get("prompt")
                prompt_dict: dict[str, Any] = {}
                extra_data: dict[str, Any] = {}
                if isinstance(prompt_tuple, list):
                    if len(prompt_tuple) > 2 and isinstance(prompt_tuple[2], dict):
                        prompt_dict = prompt_tuple[2]
                    if len(prompt_tuple) > 3 and isinstance(prompt_tuple[3], dict):
                        extra_data = prompt_tuple[3]

                media = self._unsaved.get(pid) or _history_media(prompt_dict, item)
                if not media:
                    self._direct_prompts.discard(pid)
                    continue
                now = (existing or {}).get("started_at") or self.session.clock()
                profile_id = self.session.machine.profile or self.settings.default_profile
                accel = self.session.active_accelerator
                raw_pt, enh_pt, warn_msg = _archive_prompts(prompt_dict, item, extract_prompt_text(prompt_dict))
                job = existing or self.db.create_job(
                    client_prompt_id=pid,
                    profile_id=profile_id,
                    prompt_json=prompt_dict,
                    status="archiving",
                    submitted_by="comfyui",
                    accelerator=accel,
                    extra_data_json=extra_data,
                    prompt_text=raw_pt,
                    enhanced_prompt=enh_pt,
                    warning_message=warn_msg,
                    seed=extract_seed(prompt_dict),
                    max_retries=0,
                    created_at=now,
                )
                fields = {}
                if existing and prompt_dict:
                    fields = {"prompt_text": raw_pt, "enhanced_prompt": enh_pt, "warning_message": warn_msg}
                    project = self.db.get_project(job["project_id"], include_secrets=False)
                    if existing["prompt_encrypted"] or (project and project.get("mode") == "vault"):
                        dek = self.vault.get_archive_write_dek(job["project_id"])
                        if not dek:
                            self._unsaved[pid] = media
                            continue
                        for key in ("prompt_text", "enhanced_prompt"):
                            if fields[key]:
                                fields[key] = encrypt_text_field(dek, fields[key], aad=job["client_prompt_id"])
                job = self.db.update_job_status(
                    job["id"],
                    "archiving",
                    comfy_prompt_id=pid,
                    accelerator=accel,
                    started_at=now,
                    **fields,
                ) or job
                self._saving_history = True
                try:
                    self.session.bus.publish("state", self.session.status())
                    await self._archive_outputs(job, item, now, media=media, resume=bool(existing))
                except Exception as exc:  # noqa: BLE001
                    # Keep successful parts and retry the original job. A missing
                    # stale item elsewhere in history must not block this batch.
                    log.warning("failed archiving history item %s: %s", pid, exc)
                    if (pid in self._direct_prompts or "" in self._direct_prompts
                            or (existing and existing["submitted_by"] != "comfyui")):
                        self._unsaved[pid] = media
                    self.db.update_job_status(job["id"], "interrupted", error_message=f"archive interrupted: {exc}")
                    self.mark_db_dirty()
                    continue
                finally:
                    self._saving_history = False

                self._unsaved.pop(pid, None)
                self._direct_prompts.discard(pid)
                updated = self.db.update_job_status(
                    job["id"],
                    "completed",
                    comfy_prompt_id=pid,
                    accelerator=accel,
                    error_message="",
                    finished_at=self.session.clock(),
                )
                self.mark_db_dirty()
                await self._finish_job(updated, "completed")
                ingested += 1
            if require_response:
                # Retire the unknown receipt only after a complete, final scan.
                self._direct_prompts.discard("")
            if ingested:
                self.session.work_finished(saved=True)
            elif self._unsaved:
                self.session.bus.publish("state", self.session.status())
            return ingested
