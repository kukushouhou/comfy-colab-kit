"""Durable job queue, ComfyUI proxy interception, input rehydration, and eager output archival."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import mimetypes
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote
from uuid import UUID, uuid4

import aiohttp
from aiohttp import web

from .config import Settings
from .db import GateDB
from .proxy import Proxy, service_headers
from .session import Session
from .state import Event, State
from .storage import ArchiveStore, LocalArchiveStore, atomic_write_bytes, save_thumbnail
from .vault import (
    DEFAULT_PROJECT_ID,
    ProjectVaultManager,
    VaultLockedError,
    decrypt_bytes,
    decrypt_text_field,
    encrypt_async_stream,
    encrypt_bytes,
    encrypt_text_field,
    is_encrypted_text,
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
) -> str:
    if depth > 12:
        return ""
    if isinstance(val, str):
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


def extract_prompt_text(prompt_dict: dict[str, Any], extra_data: dict[str, Any] | None = None) -> str:
    """Extract the user's positive prompt from a ComfyUI prompt graph (ignoring LLM system/negative nodes)."""
    if not isinstance(prompt_dict, dict) or not prompt_dict:
        return ""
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


def _resolve_linked_bool(prompt_dict: dict[str, Any], val: Any, depth: int = 0) -> bool | None:
    if depth > 6:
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
    return None


def _traces_to_enhancer_llm(prompt_dict: dict[str, Any], val: Any, depth: int = 0) -> bool:
    if depth > 8 or not (isinstance(val, list) and len(val) >= 1):
        return False
    node = prompt_dict.get(str(val[0]))
    if not isinstance(node, dict):
        return False
    ct = str(node.get("class_type") or "").lower()
    if "textgenerate" in ct or "jsonextract" in ct:
        return True
    inps = node.get("inputs") or {}
    if isinstance(inps, dict):
        for child_v in inps.values():
            if _traces_to_enhancer_llm(prompt_dict, child_v, depth + 1):
                return True
    return False


ENHANCER_EMPTY_WARNING = (
    "提示词增强模型未返回有效描述（可能触发了扩写审查或思考超长截断），"
    "本次生图收到空提示词并直接输出了原图或默认画面。建议关闭「提示词增强」后重新运行。"
)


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
    # If the workflow contains enhancer switch nodes and ALL of them resolved to False, enhancer was disabled
    if isinstance(prompt_dict, dict) and prompt_dict:
        enh_switches: list[bool] = []
        all_switches: list[bool] = []
        for node in prompt_dict.values():
            if not isinstance(node, dict):
                continue
            ct = str(node.get("class_type") or "").lower()
            inputs = node.get("inputs") or {}
            if "switch" in ct and isinstance(inputs, dict) and "switch" in inputs:
                resolved = _resolve_linked_bool(prompt_dict, inputs.get("switch"))
                if resolved is not None:
                    all_switches.append(resolved)
                    if _traces_to_enhancer_llm(prompt_dict, inputs.get("on_true")):
                        enh_switches.append(resolved)
        target_switches = enh_switches if enh_switches else all_switches
        if target_switches and not any(target_switches):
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
    if not (raw_prompt or "").strip():
        return False
    if not isinstance(prompt_dict, dict) or not prompt_dict or not isinstance(history_item, dict):
        return False
    outputs = history_item.get("outputs")
    if not isinstance(outputs, dict) or not outputs:
        return False

    has_active_enhancer_switch = False
    for node in prompt_dict.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "").lower()
        inps = node.get("inputs") or {}
        if "switch" not in ct or not isinstance(inps, dict):
            continue
        if not _traces_to_enhancer_llm(prompt_dict, inps.get("on_true")):
            continue
        resolved = _resolve_linked_bool(prompt_dict, inps.get("switch"))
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


def iter_input_string_values(prompt_dict: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Yield (node_id, field_name, string_val) for every string scalar inside node inputs."""
    out: list[tuple[str, str, str]] = []

    def walk(node_id: str, field_name: str, obj: Any) -> None:
        if isinstance(obj, str):
            s = obj.strip()
            if s:
                out.append((node_id, field_name, s))
        elif isinstance(obj, dict):
            for k, v in obj.items():
                walk(node_id, str(k), v)
        elif isinstance(obj, list):
            for item in obj:
                walk(node_id, field_name, item)

    for nid, node in prompt_dict.items():
        if isinstance(node, dict) and isinstance(node.get("inputs"), dict):
            walk(str(nid), "", node["inputs"])
    return out


def _replace_filename_in_prompt(prompt_dict: dict[str, Any], old_name: str, new_name: str) -> None:
    if old_name == new_name:
        return

    def walk(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: walk(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [walk(x) for x in obj]
        if isinstance(obj, str) and obj.strip() == old_name:
            return new_name
        return obj

    for nid, node in list(prompt_dict.items()):
        if isinstance(node, dict) and isinstance(node.get("inputs"), dict):
            node["inputs"] = walk(node["inputs"])


async def startup_restore(settings: Settings, store: ArchiveStore, db_path: Path) -> GateDB:
    """Restore gate.db from remote archive if missing locally, then mark interrupted jobs and repair prompt texts."""
    await store.restore_db_if_missing(db_path)
    db = GateDB(db_path)
    db.mark_all_running_interrupted("gate restarted")
    repaired = db.repair_historical_job_prompts(extract_prompt_text, is_poisoned_prompt_text)
    if repaired:
        log.info("auto-repaired %d historical job prompt_text entries", repaired)
    return db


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

        self._vm_uploaded_files: set[str] = set()
        self._filename_aliases: dict[str, str] = {}
        self._staging_tasks: dict[str, asyncio.Task] = {}
        self._vm_epoch: int = 0
        self._active_job_id: str | None = None
        self._canceled_jobs: set[str] = set()
        self._wake_event = asyncio.Event()
        self._terminal_waiters: dict[str, list[asyncio.Event]] = {}
        self._backup_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._backup_task: asyncio.Task | None = None
        self._db_dirty: bool = False
        self._stopped: bool = False
        self._last_state: State = session.machine.state
        # Only run eager prompt repair if SQLite is already initialized on disk; when defer_init=True
        # (cold DB restore from remote archive), `on_startup` restores gate.db first and then repairs.
        if getattr(self.db, "_initialized", False):
            try:
                self.db.repair_historical_job_prompts(extract_prompt_text, is_poisoned_prompt_text)
            except Exception as exc:  # noqa: BLE001
                log.warning("historical prompt repair skipped: %s", exc)
        session.machine.listeners.append(self._on_session_event)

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
            if ev.state == State.READY:
                self._wake_event.set()
        elif ev.state == State.READY:
            self._vm_epoch += 1
            self._vm_uploaded_files.clear()
            self._cancel_and_clear_staging_tasks()
            self._wake_event.set()

        if ev.state in (State.SLEEPING, State.STOPPING, State.FAILED):
            keep = {self._active_job_id} if self._active_job_id else set()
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

    # ── DB hot backup ─────────────────────────────────────────────────────────
    def mark_db_dirty(self) -> None:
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
            if delay > 0:
                await asyncio.sleep(delay)
            await self.backup_now()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("debounced DB backup failed: %s", e)

    async def backup_now(self) -> dict[str, Any]:
        async with self._backup_lock:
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
                if ok:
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
        pid = (project_id or "").strip() or DEFAULT_PROJECT_ID
        proj = self.db.get_project(pid, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        clean_name = Path(filename or "upload.bin").name or "upload.bin"
        resolved_mime = mime or _guess_mime(clean_name)
        sha256 = hashlib.sha256(data).hexdigest()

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
            asset = self.db.upsert_input_asset(
                sha256=sha256,
                filename=clean_name,
                mime=resolved_mime,
                size_bytes=len(data),
                storage_backend=blob.storage_backend,
                storage_key=blob.storage_key,
                remote_id=blob.remote_id,
                thumb_relpath=thumb_rel,
                project_id=pid,
                encrypted=True,
            )
        else:
            ext = Path(clean_name).suffix.lower() or _ext_from_mime(resolved_mime)
            blob = await self.store.put_input(sha256, ext, data, resolved_mime)
            thumb_bucket = "_inputs" if pid == DEFAULT_PROJECT_ID else f"_inputs_{pid}"
            thumb_rel = await asyncio.to_thread(
                save_thumbnail, self.thumbs_dir, thumb_bucket, sha256[:16], 0, data, resolved_mime
            )
            asset = self.db.upsert_input_asset(
                sha256=sha256,
                filename=clean_name,
                mime=resolved_mime,
                size_bytes=len(data),
                storage_backend=blob.storage_backend,
                storage_key=blob.storage_key,
                remote_id=blob.remote_id,
                thumb_relpath=thumb_rel,
                project_id=pid,
                encrypted=False,
            )
        key = f"{subfolder}/{clean_name}" if subfolder else clean_name
        self._filename_aliases[f"{pid}:{clean_name}"] = asset["id"]
        self._filename_aliases[f"{pid}:{key}"] = asset["id"]
        if pid == DEFAULT_PROJECT_ID:
            self._filename_aliases[clean_name] = asset["id"]
            self._filename_aliases[key] = asset["id"]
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
            "name": asset["filename"],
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
        asset = await self.store_input_bytes(
            parsed["filename"],
            parsed["data"],
            mime=parsed["mime"],
            subfolder=parsed["subfolder"],
            project_id=pid,
            dek=dek,
        )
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

        client = await self.proxy.client()
        url = f"{self.proxy.backend}{request.path}"
        async with client.post(
            url,
            data=form,
            headers=self._backend_headers(),
            timeout=aiohttp.ClientTimeout(total=180),
        ) as resp:
            raw = await resp.read()
            if resp.status >= 400:
                return web.Response(
                    status=resp.status,
                    body=raw,
                    content_type=resp.headers.get("Content-Type", "application/json"),
                )
            try:
                out = json.loads(raw)
            except ValueError:
                out = {"name": parsed["filename"], "subfolder": parsed["subfolder"], "type": parsed["type"]}
            if isinstance(out, dict):
                b_name = str(out.get("name") or parsed["filename"])
                b_sub = str(out.get("subfolder") or parsed["subfolder"] or "").strip("/")
                vm_key = f"{b_sub}/{b_name}" if b_sub else b_name
                self._vm_uploaded_files.add(b_name)
                self._vm_uploaded_files.add(vm_key)
                self._filename_aliases[f"{pid}:{b_name}"] = asset["id"]
                self._filename_aliases[f"{pid}:{vm_key}"] = asset["id"]
                if pid == DEFAULT_PROJECT_ID:
                    self._filename_aliases[b_name] = asset["id"]
                    self._filename_aliases[vm_key] = asset["id"]
                if b_name != parsed["filename"]:
                    aliased = self.db.upsert_input_asset(
                        sha256=asset["sha256"],
                        filename=b_name,
                        mime=asset["mime"],
                        size_bytes=asset["size_bytes"],
                        storage_backend=asset["storage_backend"],
                        storage_key=asset["storage_key"],
                        remote_id=asset["remote_id"],
                        thumb_relpath=asset["thumb_relpath"],
                        project_id=pid,
                        encrypted=bool(asset.get("encrypted")),
                    )
                    self._filename_aliases[f"{pid}:{b_name}"] = aliased["id"]
                    self._filename_aliases[f"{pid}:{vm_key}"] = aliased["id"]
                    if pid == DEFAULT_PROJECT_ID:
                        self._filename_aliases[b_name] = aliased["id"]
                        self._filename_aliases[vm_key] = aliased["id"]
                return web.json_response(out, status=resp.status)
            return web.Response(status=resp.status, body=raw, content_type="application/json")

    # ── Enqueue & Proxy Interception ──────────────────────────────────────────
    async def ensure_asset_thumbnail(
        self, asset: dict[str, Any], *, dek: bytes | None = None
    ) -> Path | None:
        """Lazily generate and persist a <=384px WebP thumbnail for historical image assets lacking one."""
        if not asset or not asset.get("id"):
            return None
        mime = str(asset.get("mime") or "")
        if not mime.lower().startswith("image/"):
            return None
        is_enc = bool(asset.get("encrypted"))
        eff_dek = dek or (self.vault.get_archive_write_dek(str(asset.get("project_id") or "")) if is_enc else None)
        if is_enc and not eff_dek:
            return None
        data = await self.read_asset_bytes(asset, dek=eff_dek)
        if not data:
            return None
        enc_fn = (lambda b: encrypt_bytes(eff_dek, b)) if (is_enc and eff_dek) else None
        rel = await asyncio.to_thread(
            save_thumbnail,
            self.thumbs_dir,
            "_backfill",
            asset["id"],
            0,
            data,
            mime,
            encrypt_fn=enc_fn,
        )
        if not rel:
            return None
        self.db.update_asset_thumb(asset["id"], rel)
        self.mark_db_dirty()
        return (self.thumbs_dir / rel).resolve()

    async def read_asset_bytes(
        self, asset: dict[str, Any], *, dek: bytes | None = None
    ) -> bytes | None:
        """Read (and decrypt in RAM if vault-encrypted) raw bytes for an archived asset."""
        is_enc = bool(asset.get("encrypted"))
        eff_dek = dek or (self.vault.get_archive_write_dek(str(asset.get("project_id") or "")) if is_enc else None)
        if is_enc and not eff_dek:
            return None

        if asset.get("kind") == "input":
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
        if asset.get("kind") == "input":
            return clean_base
        sha10 = str(asset.get("sha256") or "")[:10]
        return f"ref_{sha10}_{clean_base}" if sha10 else f"ref_{clean_base}"

    async def _upload_bytes_to_vm_input(self, fname: str, data: bytes, mime: str) -> str:
        client = await self.proxy.client()
        form = aiohttp.FormData(quote_fields=False)
        form.add_field("image", data, filename=fname, content_type=mime or "application/octet-stream")
        form.add_field("overwrite", "true")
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
            uploaded_name = str((out or {}).get("name") or fname)
            self._vm_uploaded_files.add(fname)
            self._vm_uploaded_files.add(uploaded_name)
            return uploaded_name

    async def _stage_asset_bg(
        self, asset: dict[str, Any], staged_name: str, *, dek: bytes | None = None
    ) -> str:
        try:
            if staged_name in self._vm_uploaded_files:
                return staged_name
            data = await self.read_asset_bytes(asset, dek=dek)
            if data is None:
                raise FileNotFoundError(f"asset {asset['id']} missing bytes")
            uploaded = await self._upload_bytes_to_vm_input(staged_name, data, asset.get("mime", ""))
            pid = str(asset.get("project_id") or DEFAULT_PROJECT_ID)
            self._filename_aliases[f"{pid}:{uploaded}"] = asset["id"]
            if pid == DEFAULT_PROJECT_ID:
                self._filename_aliases[uploaded] = asset["id"]
            return uploaded
        finally:
            self._staging_tasks.pop(staged_name, None)

    async def stage_archive_asset_as_input(
        self,
        asset_id: str,
        *,
        target_project_id: str = "",
        dek: bytes | None = None,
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
        cached = staged_name in self._vm_uploaded_files
        if not cached and self.session.machine.state == State.READY:
            existing = self._staging_tasks.get(staged_name)
            if existing is None or existing.done():
                task = asyncio.create_task(self._stage_asset_bg(asset, staged_name, dek=dek))
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                self._staging_tasks[staged_name] = task
        return {
            "ok": True,
            "asset_id": asset["id"],
            "name": staged_name,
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

        try:
            client = await self.proxy.client()
            async with client.get(
                f"{self.proxy.backend}{request.raw_path}",
                headers=self._backend_headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    if isinstance(data, dict) and data:
                        return web.json_response(data)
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

    # ── Job Controls ──────────────────────────────────────────────────────────
    async def cancel_job(self, job_id: str) -> tuple[dict[str, Any] | None, str]:
        job = self.db.get_job(job_id, include_prompt=False)
        if not job:
            return None, "not_found"
        if job["status"] in ("completed", "failed", "canceled"):
            return job, "already_finished"
        self._canceled_jobs.add(job_id)
        if job["status"] in ("running", "archiving") and self.session.machine.state == State.READY:
            try:
                client = await self.proxy.client()
                async with client.post(
                    f"{self.proxy.backend}/interrupt",
                    headers=self._backend_headers(),
                    json={},
                    timeout=aiohttp.ClientTimeout(total=5),
                ):
                    pass
            except Exception:  # noqa: BLE001
                pass
        updated = self.db.update_job_status(
            job_id,
            "canceled",
            finished_at=self.session.clock(),
            error_message="canceled by user",
        )
        self.mark_db_dirty()
        self._publish_job_event(updated, "canceled")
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

        for node in patched.values():
            if not isinstance(node, dict):
                continue
            ct = str(node.get("class_type") or "").lower()
            inps = node.get("inputs")
            if "switch" not in ct or not isinstance(inps, dict):
                continue
            if not _traces_to_enhancer_llm(patched, inps.get("on_true")):
                continue
            sw_val = inps.get("switch")
            if isinstance(sw_val, list) and len(sw_val) >= 1:
                src_node = patched.get(str(sw_val[0]))
                if isinstance(src_node, dict) and isinstance(src_node.get("inputs"), dict) and "value" in src_node["inputs"]:
                    src_node["inputs"]["value"] = False
                else:
                    inps["switch"] = False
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

    async def retry_job(
        self,
        job_id: str,
        *,
        disable_enhancer: bool = False,
        dek: bytes | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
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

        dec_job = self.decrypt_job_for_view(job, eff_dek) if is_vault else job
        prompt_payload = copy.deepcopy(dec_job.get("prompt") or {})
        if not prompt_payload:
            return None, "missing_prompt"
        if disable_enhancer:
            prompt_payload = self._patch_prompt_disable_enhancer(
                prompt_payload,
                profile_id=str(job.get("profile_id") or ""),
                has_ref_inputs=bool(job.get("inputs")),
            )
        else:
            _randomize_zero_textgen_seeds(prompt_payload, force_new=True)
        if job["status"] in ("failed", "interrupted", "canceled"):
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
            self._wake_event.set()
            self.mark_db_dirty()
            if updated and is_vault and eff_dek:
                updated = self.decrypt_job_for_view(updated, eff_dek)
            self._publish_job_event(updated, "queued")
            return updated, ""
        # Completed job -> clone into a fresh queued job in the same project
        new_job = await self.enqueue_prompt(
            prompt_payload,
            profile_id=job["profile_id"],
            project_id=pid,
            submitted_by=job.get("submitted_by", ""),
            workflow_id=job.get("workflow_id", ""),
            extra_data=job.get("extra_data") or {},
            input_asset_ids=[inp["id"] for inp in job.get("inputs") or []],
            disable_enhancer=disable_enhancer,
            allowed_project_ids={pid, *(str(inp.get("project_id") or DEFAULT_PROJECT_ID) for inp in job.get("inputs") or [])},
            dek=eff_dek,
        )
        return new_job, ""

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

    async def delete_job(self, job_id: str, delete_files: bool = False) -> bool:
        existing = self.db.get_job(job_id, include_prompt=False)
        res = self.db.delete_job(job_id, delete_unshared_outputs=delete_files)
        if not res:
            return False
        if existing:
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
        self.session.bus.publish("job", {"event": "deleted", "id": job_id, "queue": self.active_queue_summary()})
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
        unshared_assets: list[dict[str, Any]],
        deleted_manifests: list[dict[str, Any]] | None = None,
    ) -> None:
        self.vault.force_purge_project(project_id)
        for asset in unshared_assets or []:
            await self._purge_asset_files(asset)
        for m in deleted_manifests or []:
            mkey = self._job_manifest_key(project_id, m["profile_id"], m["ts"], m["job_id"])
            try:
                await self.store.delete_blob(mkey)
            except Exception:
                pass
        self.mark_db_dirty()

    async def move_jobs_to_project(
        self,
        job_ids: list[str],
        target_project_id: str,
        *,
        session_key: str,
    ) -> dict[str, Any]:
        """Move completed/terminal jobs to another unlocked project, re-encrypting/decrypting files atomically."""
        dest_proj = self.db.get_project(target_project_id, include_secrets=False)
        if not dest_proj:
            raise KeyError(target_project_id)
        if not self.vault.is_unlocked(session_key, dest_proj, touch=True):
            raise VaultLockedError("目标项目已锁定")
        dest_pid = str(dest_proj["id"])
        dest_is_vault = dest_proj.get("mode") == "vault"
        dest_dek = self.vault.get_read_dek(session_key, dest_proj, touch=True) if dest_is_vault else None
        if dest_is_vault and not dest_dek:
            raise VaultLockedError("目标项目已锁定")

        clean_ids = list(dict.fromkeys(str(jid).strip() for jid in (job_ids or []) if str(jid).strip()))
        if not clean_ids:
            raise ValueError("请选择要移动的作品")

        # Phase 1: Full pre-flight validation before mutating any state or file
        jobs_to_move: list[tuple[dict[str, Any], dict[str, Any], bytes | None]] = []
        for jid in clean_ids:
            job = self.db.get_job(jid, include_prompt=True)
            if not job:
                raise KeyError(jid)
            src_pid = str(job.get("project_id") or DEFAULT_PROJECT_ID)
            if src_pid == dest_pid:
                continue
            src_proj = self.db.get_project(src_pid, include_secrets=False)
            if src_proj and not self.vault.is_unlocked(session_key, src_proj, touch=True):
                raise VaultLockedError("源项目已锁定")
            if job["status"] in ("queued", "running", "archiving"):
                raise RuntimeError("正在排队或生成的任务暂不可移动")
            src_dek = (
                self.vault.get_read_dek(session_key, src_proj, touch=False)
                if (src_proj and src_proj.get("mode") == "vault")
                else None
            )
            if src_proj and src_proj.get("mode") == "vault" and not src_dek:
                raise VaultLockedError("源项目已锁定")
            jobs_to_move.append((job, src_proj or {"id": src_pid, "mode": "open"}, src_dek))

        if not jobs_to_move:
            return {"moved": 0, "target_project_id": dest_pid}

        # Phase 2: Pre-write converted input & output blobs/thumbnails + manifests; rollback new blobs on any error
        created_blobs: list[tuple[str, str, str]] = []  # (storage_key, remote_id, thumb_rel)
        old_files_to_delete: list[dict[str, Any]] = []
        old_manifests_to_delete: list[str] = []
        moving_job_id_set = {j["id"] for j, _, _ in jobs_to_move}
        converted_unshared_cache: dict[str, dict[str, Any]] = {}

        try:
            job_migrations: list[dict[str, Any]] = []
            for job, src_proj, src_dek in jobs_to_move:
                jid = job["id"]
                src_pid = str(src_proj.get("id") or DEFAULT_PROJECT_ID)
                cpid = str(job.get("client_prompt_id") or "")
                dec_view = self.decrypt_job_for_view(job, src_dek)
                plain_prompt_dict = dec_view.get("prompt") or {}
                plain_extra_dict = dec_view.get("extra_data") or {}
                plain_pt = str(dec_view.get("prompt_text") or "")
                plain_enh = str(dec_view.get("enhanced_prompt") or "")

                if dest_is_vault and dest_dek:
                    new_pjson: str | dict = encrypt_text_field(
                        dest_dek, json.dumps(plain_prompt_dict, ensure_ascii=False), aad=cpid
                    )
                    new_extra: str | dict = encrypt_text_field(
                        dest_dek, json.dumps(plain_extra_dict, ensure_ascii=False), aad=cpid
                    )
                    new_pt = encrypt_text_field(dest_dek, plain_pt, aad=cpid) if plain_pt else ""
                    new_enh = encrypt_text_field(dest_dek, plain_enh, aad=cpid) if plain_enh else ""
                else:
                    new_pjson = plain_prompt_dict
                    new_extra = plain_extra_dict
                    new_pt = plain_pt
                    new_enh = plain_enh

                job_ts = float(job.get("started_at") or job.get("created_at") or self.session.clock())
                yyyy_mm = datetime.fromtimestamp(job_ts, tz=timezone.utc).strftime("%Y-%m")
                bucket = self._storage_bucket(dest_pid, job["profile_id"])

                asset_updates: list[dict[str, Any]] = []
                new_manifest_outputs: list[dict[str, Any]] = []

                # Migrate input assets symmetrically with output assets
                for inp_asset in job.get("inputs") or []:
                    inp_pid = str(inp_asset.get("project_id") or DEFAULT_PROJECT_ID)
                    if inp_pid == dest_pid and bool(inp_asset.get("encrypted")) == dest_is_vault:
                        continue
                    outside_refs = self.db.count_asset_references(
                        inp_asset["id"], exclude_job_ids=moving_job_id_set
                    )
                    shared_outside = outside_refs > 0 or inp_pid != src_pid
                    if not shared_outside and inp_asset["id"] in converted_unshared_cache:
                        asset_updates.append(converted_unshared_cache[inp_asset["id"]])
                        continue

                    inp_dek: bytes | None = None
                    if inp_asset.get("encrypted"):
                        inp_proj = self.db.get_project(inp_pid, include_secrets=False)
                        inp_dek = self.vault.get_read_dek(session_key, inp_proj, touch=False)
                        if not inp_dek:
                            raise VaultLockedError("参考图所属加密项目已锁定")
                    raw_inp = await self.read_asset_bytes(inp_asset, dek=inp_dek)
                    if raw_inp is None:
                        raise FileNotFoundError(f"参考图原文件缺失: {inp_asset.get('filename')}")

                    clean_inp_fn = Path(str(inp_asset.get("filename") or "input.png")).name or "input.png"
                    inp_mime = str(inp_asset.get("mime") or _guess_mime(clean_inp_fn))
                    inp_sha = hashlib.sha256(raw_inp).hexdigest()

                    if dest_is_vault and dest_dek:
                        cipher_inp = await asyncio.to_thread(encrypt_bytes, dest_dek, raw_inp)
                        cipher_sha = hashlib.sha256(cipher_inp).hexdigest()
                        new_inp_blob = await self.store.put_input(
                            cipher_sha, ".enc", cipher_inp, "application/octet-stream"
                        )
                        new_inp_thumb = await asyncio.to_thread(
                            save_thumbnail,
                            self.thumbs_dir,
                            f"_inputs_{dest_pid}",
                            inp_sha[:16],
                            0,
                            raw_inp,
                            inp_mime,
                            encrypt_fn=lambda b: encrypt_bytes(dest_dek, b),
                        )
                    else:
                        ext = Path(clean_inp_fn).suffix.lower() or _ext_from_mime(inp_mime)
                        new_inp_blob = await self.store.put_input(inp_sha, ext, raw_inp, inp_mime)
                        t_bucket = "_inputs" if dest_pid == DEFAULT_PROJECT_ID else f"_inputs_{dest_pid}"
                        new_inp_thumb = await asyncio.to_thread(
                            save_thumbnail, self.thumbs_dir, t_bucket, inp_sha[:16], 0, raw_inp, inp_mime
                        )

                    rb_inp_skey = "" if self.db.has_asset_storage_key(new_inp_blob.storage_key) else new_inp_blob.storage_key
                    rb_inp_trel = "" if self.db.has_asset_thumb_relpath(new_inp_thumb) else new_inp_thumb
                    if rb_inp_skey or rb_inp_trel:
                        created_blobs.append((rb_inp_skey, new_inp_blob.remote_id, rb_inp_trel))
                    inp_upd = {
                        "kind": "input",
                        "old_asset": inp_asset,
                        "shared_outside": shared_outside,
                        "new_blob": new_inp_blob,
                        "new_thumb": new_inp_thumb,
                        "orig_fn": clean_inp_fn,
                        "orig_mime": inp_mime,
                        "plain_size": len(raw_inp),
                        "plain_sha": inp_sha,
                    }
                    if not shared_outside:
                        converted_unshared_cache[inp_asset["id"]] = inp_upd
                    asset_updates.append(inp_upd)

                # Migrate output assets
                for out_idx, out_asset in enumerate(job.get("outputs") or []):
                    outside_refs = self.db.count_asset_references(
                        out_asset["id"], exclude_job_ids=moving_job_id_set
                    )
                    shared_outside = outside_refs > 0
                    if not shared_outside and out_asset["id"] in converted_unshared_cache:
                        cached_upd = converted_unshared_cache[out_asset["id"]]
                        asset_updates.append(cached_upd)
                        nb_c = cached_upd["new_blob"]
                        new_manifest_outputs.append({
                            "id": out_asset["id"],
                            "filename": cached_upd["orig_fn"],
                            "mime": cached_upd["orig_mime"],
                            "size_bytes": cached_upd["plain_size"],
                            "sha256": cached_upd["plain_sha"],
                            "storage_key": nb_c.storage_key,
                            "remote_id": nb_c.remote_id,
                        })
                        continue

                    raw_plain = await self.read_asset_bytes(out_asset, dek=src_dek)
                    if raw_plain is None:
                        raise FileNotFoundError(f"作品原文件缺失: {out_asset.get('filename')}")

                    orig_fn = str(out_asset.get("filename") or f"out_{out_idx}.bin")
                    clean_fn = orig_fn[:-8] if orig_fn.endswith(".ckitenc") else orig_fn
                    orig_mime = str(out_asset.get("mime") or _guess_mime(clean_fn))
                    plain_sha = hashlib.sha256(raw_plain).hexdigest()

                    if dest_is_vault and dest_dek:
                        stored_fn = f"{clean_fn}.ckitenc"
                        cipher_blob = await asyncio.to_thread(encrypt_bytes, dest_dek, raw_plain)

                        async def _c_iter(b: bytes = cipher_blob) -> AsyncIterator[bytes]:
                            yield b

                        new_blob = await self.store.put_output_stream(
                            bucket, yyyy_mm, jid, stored_fn, _c_iter(), len(cipher_blob), "application/octet-stream"
                        )
                        new_thumb = await asyncio.to_thread(
                            save_thumbnail,
                            self.thumbs_dir,
                            bucket,
                            jid,
                            out_idx,
                            raw_plain,
                            orig_mime,
                            encrypt_fn=lambda b: encrypt_bytes(dest_dek, b),
                        )
                    else:
                        async def _p_iter(b: bytes = raw_plain) -> AsyncIterator[bytes]:
                            yield b

                        new_blob = await self.store.put_output_stream(
                            bucket, yyyy_mm, jid, clean_fn, _p_iter(), len(raw_plain), orig_mime
                        )
                        new_thumb = await asyncio.to_thread(
                            save_thumbnail, self.thumbs_dir, bucket, jid, out_idx, raw_plain, orig_mime
                        )

                    rb_out_skey = "" if self.db.has_asset_storage_key(new_blob.storage_key) else new_blob.storage_key
                    rb_out_trel = "" if self.db.has_asset_thumb_relpath(new_thumb) else new_thumb
                    if rb_out_skey or rb_out_trel:
                        created_blobs.append((rb_out_skey, new_blob.remote_id, rb_out_trel))
                    out_upd = {
                        "kind": "output",
                        "old_asset": out_asset,
                        "shared_outside": shared_outside,
                        "new_blob": new_blob,
                        "new_thumb": new_thumb,
                        "orig_fn": clean_fn,
                        "orig_mime": orig_mime,
                        "plain_size": len(raw_plain),
                        "plain_sha": plain_sha,
                    }
                    if not shared_outside:
                        converted_unshared_cache[out_asset["id"]] = out_upd
                    asset_updates.append(out_upd)
                    new_manifest_outputs.append({
                        "id": out_asset["id"],
                        "filename": clean_fn,
                        "mime": orig_mime,
                        "size_bytes": len(raw_plain),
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
                    old_mkey = self._job_manifest_key(src_pid, job["profile_id"], job_ts, jid)
                    if new_mkey != old_mkey:
                        created_blobs.append((new_mkey, "", ""))
                        old_manifests_to_delete.append(old_mkey)

                job_migrations.append({
                    "job": job,
                    "new_pjson": new_pjson,
                    "new_extra": new_extra,
                    "new_pt": new_pt,
                    "new_enh": new_enh,
                    "asset_updates": asset_updates,
                })

            # Phase 3: Commit all asset + job metadata updates in a single atomic SQLite transaction
            old_files_to_delete = self.db.commit_jobs_move_transaction(
                dest_pid=dest_pid,
                dest_is_vault=dest_is_vault,
                job_migrations=job_migrations,
            )

        except Exception:
            # Rollback newly created blobs/thumbnails so no orphaned ciphertext/plaintext remains
            for skey, rid, trel in created_blobs:
                if skey:
                    try:
                        await self.store.delete_blob(skey, rid)
                    except Exception:
                        pass
                if trel:
                    try:
                        (self.thumbs_dir / trel).unlink(missing_ok=True)
                    except Exception:
                        pass
            raise

        # Phase 4: Purge superseded old plaintext/ciphertext files & manifests
        for old_f in old_files_to_delete:
            if old_f.get("storage_key"):
                try:
                    await self.store.delete_blob(old_f["storage_key"], old_f.get("remote_id", ""))
                except Exception as e:  # noqa: BLE001
                    log.warning("cleanup old moved blob %s failed: %s", old_f["storage_key"], e)
            if old_f.get("thumb_relpath"):
                try:
                    (self.thumbs_dir / old_f["thumb_relpath"]).unlink(missing_ok=True)
                except Exception:
                    pass
        for old_mkey in old_manifests_to_delete:
            try:
                await self.store.delete_blob(old_mkey)
            except Exception:
                pass

        self.mark_db_dirty()
        self.session.bus.publish("job", {"event": "moved", "project_id": dest_pid, "queue": self.active_queue_summary()})
        return {"moved": len(jobs_to_move), "target_project_id": dest_pid}

    # ── Serial 1-in-flight Dispatcher Loop ────────────────────────────────────
    def stop(self) -> None:
        self._stopped = True
        self._wake_event.set()
        if self._backup_task and not self._backup_task.done():
            self._backup_task.cancel()

    async def wait_stopped(self) -> None:
        self.stop()
        if self._backup_task is not None:
            try:
                await self._backup_task
            except (asyncio.CancelledError, Exception):
                pass

    async def run(self) -> None:
        try:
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
                            if job:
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

    async def _rehydrate_inputs(
        self, job: dict[str, Any], prompt_to_send: dict[str, Any]
    ) -> tuple[bool, bool, str]:
        """Ensure all input assets for `job` exist on the current ComfyUI VM.
        Returns (ok, retryable_error, error_message).
        """
        client = await self.proxy.client()
        for inp in job.get("inputs") or []:
            prompt_fname = ""
            nid = str(inp.get("node_id") or "")
            fld = str(inp.get("field_name") or "")
            if nid and fld and isinstance(prompt_to_send.get(nid), dict):
                raw_v = (prompt_to_send[nid].get("inputs") or {}).get(fld)
                if isinstance(raw_v, str) and raw_v.strip():
                    prompt_fname = raw_v.strip()
            fname = prompt_fname or self.staged_input_name_for_asset(inp)

            inflight = self._staging_tasks.get(fname)
            if inflight is not None and not inflight.done():
                try:
                    uploaded_bg = await inflight
                    if uploaded_bg != fname:
                        _replace_filename_in_prompt(prompt_to_send, fname, uploaded_bg)
                except Exception:  # noqa: BLE001
                    pass

            if fname in self._vm_uploaded_files:
                continue
            data = await self.read_asset_bytes(inp)
            if data is None:
                return False, False, f"input asset '{fname}' missing from archive store"

            form = aiohttp.FormData(quote_fields=False)
            form.add_field("image", data, filename=fname, content_type=inp["mime"])
            form.add_field("overwrite", "true")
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
                    uploaded_name = str((out or {}).get("name") or fname)
                    self._vm_uploaded_files.add(fname)
                    self._vm_uploaded_files.add(uploaded_name)
                    if uploaded_name != fname:
                        _replace_filename_in_prompt(prompt_to_send, fname, uploaded_name)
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
    ) -> None:
        job_id = job["id"]
        profile_id = job["profile_id"]
        project_id = str(job.get("project_id") or DEFAULT_PROJECT_ID)
        proj = self.db.get_project(project_id, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        eff_dek = dek or (self.vault.get_archive_write_dek(project_id) if is_vault else None)
        if is_vault and not eff_dek:
            raise VaultLockedError("离线加密项目密钥未载入，无法归档")

        bucket = self._storage_bucket(project_id, profile_id)
        yyyy_mm = datetime.fromtimestamp(start_time, tz=timezone.utc).strftime("%Y-%m")
        outputs = history_item.get("outputs") or {}

        collected: list[tuple[str, str, str, str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for nid, node_out in outputs.items():
            if not isinstance(node_out, dict):
                continue
            for key in ("images", "videos", "gifs", "audio"):
                for entry in node_out.get(key) or []:
                    if not isinstance(entry, dict):
                        continue
                    fn = str(entry.get("filename") or "").strip()
                    sub = str(entry.get("subfolder") or "").strip()
                    ftype = str(entry.get("type") or "output").strip()
                    if not fn or (fn, sub, ftype) in seen:
                        continue
                    seen.add((fn, sub, ftype))
                    collected.append((str(nid), key, fn, sub, ftype))

        client = await self.proxy.client()
        for idx, (nid, field_key, fn, sub, ftype) in enumerate(collected):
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

                thumb_buf = bytearray()
                thumb_overflow = False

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
                    thumb_rel = ""
                    if not thumb_overflow and thumb_buf:
                        thumb_rel = await asyncio.to_thread(
                            save_thumbnail,
                            self.thumbs_dir,
                            bucket,
                            job_id,
                            idx,
                            bytes(thumb_buf),
                            mime,
                            encrypt_fn=lambda b: encrypt_bytes(eff_dek, b),
                        )
                    thumb_buf.clear()
                    asset = self.db.add_output_asset(
                        sha256=enc_stats["plain_sha256"] or blob.sha256,
                        filename=fn,
                        mime=mime,
                        size_bytes=int(enc_stats["plain_size"]),
                        storage_backend=blob.storage_backend,
                        storage_key=blob.storage_key,
                        remote_id=blob.remote_id,
                        thumb_relpath=thumb_rel,
                        project_id=project_id,
                        encrypted=True,
                    )
                else:
                    blob = await self.store.put_output_stream(
                        bucket, yyyy_mm, job_id, fn, _chunks(), total_size, mime
                    )
                    thumb_rel = ""
                    if not thumb_overflow and thumb_buf:
                        thumb_rel = await asyncio.to_thread(
                            save_thumbnail, self.thumbs_dir, bucket, job_id, idx, bytes(thumb_buf), mime
                        )
                    asset = self.db.add_output_asset(
                        sha256=blob.sha256,
                        filename=fn,
                        mime=blob.mime or mime,
                        size_bytes=blob.size_bytes,
                        storage_backend=blob.storage_backend,
                        storage_key=blob.storage_key,
                        remote_id=blob.remote_id,
                        thumb_relpath=thumb_rel,
                        project_id=project_id,
                        encrypted=False,
                    )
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
            self._publish_job_event(updated, "canceled")
            return

        proj = self.db.get_project(project_id, include_secrets=False)
        is_vault = bool(proj and proj.get("mode") == "vault")
        eff_dek = self.vault.get_archive_write_dek(project_id) if is_vault else None
        if is_vault and not eff_dek:
            updated = self.db.update_job_status(
                job_id,
                "interrupted",
                error_message="离线加密项目已锁定，请解锁后重试",
            )
            self.mark_db_dirty()
            self._publish_job_event(updated, "interrupted")
            return

        if is_vault:
            self.vault.register_inflight_job(project_id, job_id)
        dec_job = self.decrypt_job_for_view(job, eff_dek) if is_vault else job
        self._active_job_id = job_id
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
                self._publish_job_event(updated, "canceled")
                return

            dispatch_pid = _canonical_uuid(job.get("client_prompt_id"))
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
            try:
                async with client.post(
                    f"{self.proxy.backend}/prompt",
                    json=payload,
                    headers=self._backend_headers(),
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if 400 <= resp.status < 500:
                        err_text = await resp.text()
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
                updated = self.db.update_job_status(
                    job_id,
                    "interrupted",
                    error_message=f"prompt dispatch error: {exc}",
                )
                self.mark_db_dirty()
                self._publish_job_event(updated, "interrupted")
                await asyncio.sleep(min(2.0, self.poll_interval_s))
                return

            comfy_pid = str((p_out or {}).get("prompt_id") or dispatch_pid)
            self.db.update_job_status(job_id, "running", comfy_prompt_id=comfy_pid)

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
                    try:
                        cur_client = await self.proxy.client()
                        async with cur_client.post(
                            f"{self.proxy.backend}/interrupt",
                            headers=self._backend_headers(),
                            json={},
                            timeout=aiohttp.ClientTimeout(total=5),
                        ):
                            pass
                    except Exception:  # noqa: BLE001
                        pass
                    updated = self.db.update_job_status(
                        job_id,
                        "canceled",
                        finished_at=self.session.clock(),
                        error_message="canceled by user",
                    )
                    self.mark_db_dirty()
                    self._publish_job_event(updated, "canceled")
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
                            if isinstance(h_out, dict) and comfy_pid in h_out:
                                item = h_out[comfy_pid]
                                st = item.get("status") or {}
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

                                if st.get("completed") or status_str == "success" or item.get("outputs"):
                                    raw_pt_cur = str(dec_job.get("prompt_text") or "")
                                    enh_txt = extract_enhanced_prompt(
                                        prompt_to_send,
                                        item,
                                        raw_prompt=raw_pt_cur,
                                    )
                                    enh_empty = detect_enhancer_empty_output(
                                        prompt_to_send,
                                        item,
                                        raw_prompt=raw_pt_cur,
                                    )
                                    stored_enh = (
                                        encrypt_text_field(eff_dek, enh_txt, aad=str(job.get("client_prompt_id") or ""))
                                        if (is_vault and eff_dek and enh_txt)
                                        else (enh_txt or "")
                                    )
                                    arch_kwargs: dict[str, Any] = {
                                        "enhanced_prompt": stored_enh,
                                        "warning_message": ENHANCER_EMPTY_WARNING if enh_empty else "",
                                    }
                                    updated = self.db.update_job_status(job_id, "archiving", **arch_kwargs)
                                    self._publish_job_event(updated, "archiving")
                                    try:
                                        await self._archive_outputs(updated or job, item, start_time, dek=eff_dek)
                                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                                        updated = self.db.update_job_status(
                                            job_id,
                                            "interrupted",
                                            error_message=f"archive interrupted: {exc}",
                                        )
                                        self.mark_db_dirty()
                                        self._publish_job_event(updated, "interrupted")
                                        return
                                    except Exception as exc:  # noqa: BLE001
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
                                    self.session.touch()
                                    self.mark_db_dirty()
                                    self._publish_job_event(updated, "completed")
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
                    if self.session.machine.state != State.READY or self._vm_epoch != start_epoch:
                        return
                    if hasattr(self.session, "pull_runtime_logs"):
                        try:
                            await self.session.pull_runtime_logs(self.proxy, force_kernel_on_fail=True)
                        except Exception:  # noqa: BLE001
                            pass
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
                                else:
                                    missing_from_queue_streak = 0
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
                        pass
        finally:
            self._active_job_id = None
            if is_vault:
                if self.session.machine.state in (State.SLEEPING, State.STOPPING, State.FAILED):
                    self.vault.release_non_executing_jobs(keep_job_ids=set())
                else:
                    cur_j = self.db.get_job(job_id, include_prompt=False)
                    if not cur_j or self._is_terminal_job_state(cur_j):
                        self.vault.release_inflight_job(project_id, job_id)

    async def sync_backend_history(self) -> int:
        """Ingest untracked completed jobs directly from ComfyUI /history into the archive."""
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
                        return 0
                    data = await resp.json()
            except Exception as exc:  # noqa: BLE001
                log.warning("backend /history fetch failed during sync: %s", exc)
                return 0
            if not isinstance(data, dict):
                return 0

            ingested = 0
            for raw_pid, item in data.items():
                pid = str(raw_pid or "").strip()
                if not pid or not isinstance(item, dict):
                    continue
                if self.db.get_job(pid, include_prompt=False) is not None:
                    continue
                status = item.get("status")
                if not isinstance(status, dict) or status.get("completed") is not True:
                    continue
                if status.get("status_str") not in ("success", None):
                    continue
                outputs = item.get("outputs")
                if not isinstance(outputs, dict) or not any(
                    isinstance(no, dict) and any(no.get(k) for k in ("images", "videos", "gifs", "audio"))
                    for no in outputs.values()
                ):
                    continue

                prompt_tuple = item.get("prompt")
                prompt_dict: dict[str, Any] = {}
                extra_data: dict[str, Any] = {}
                if isinstance(prompt_tuple, list):
                    if len(prompt_tuple) > 2 and isinstance(prompt_tuple[2], dict):
                        prompt_dict = prompt_tuple[2]
                    if len(prompt_tuple) > 3 and isinstance(prompt_tuple[3], dict):
                        extra_data = prompt_tuple[3]

                now = self.session.clock()
                profile_id = self.session.machine.profile or self.settings.default_profile
                accel = self.session.active_accelerator
                raw_pt = extract_prompt_text(prompt_dict)
                enh_pt = extract_enhanced_prompt(prompt_dict, item, raw_prompt=raw_pt)
                warn_msg = (
                    ENHANCER_EMPTY_WARNING
                    if detect_enhancer_empty_output(prompt_dict, item, raw_prompt=raw_pt)
                    else ""
                )
                job = self.db.create_job(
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
                job = self.db.update_job_status(
                    job["id"],
                    "archiving",
                    comfy_prompt_id=pid,
                    accelerator=accel,
                    started_at=now,
                ) or job
                try:
                    await self._archive_outputs(job, item, now)
                except Exception as exc:  # noqa: BLE001
                    log.warning("failed archiving untracked history item %s: %s", pid, exc)
                    self.db.delete_job(job["id"], delete_unshared_outputs=True)
                    continue

                updated = self.db.update_job_status(
                    job["id"],
                    "completed",
                    comfy_prompt_id=pid,
                    accelerator=accel,
                    finished_at=self.session.clock(),
                )
                self.mark_db_dirty()
                self._publish_job_event(updated, "completed")
                ingested += 1
            return ingested
