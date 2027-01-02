"""Profile loading and validation.

A profile (examples/profiles/<id>/profile.yaml) declares which ComfyUI commit,
custom nodes, models and community workflows a session needs. Profiles are
public and must never contain secrets: any key that looks like a credential is
rejected, and URLs may not carry query strings (where tokens tend to hide).
"""
from __future__ import annotations

import dataclasses
import datetime
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import h3, hunyuan

FORBIDDEN_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|cookie|credential)", re.I)
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
RELEASE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
URL_RE = re.compile(r"^(https://[^\s?#]+|hf://[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(@[A-Za-z0-9_.-]+)?/[^\s?#]+)$")
MODEL_DIRS = {"checkpoints", "diffusion_models", "text_encoders", "clip", "vae", "loras", "upscale_models",
              "latent_upscale_models", "controlnet", "embeddings", "clip_vision", "unet", "rapid_moss",
              "model_patches", "audio_encoders", "longcat"}


#: flags the kit sets itself (the tunnel and gate depend on them)
RESERVED_ARGS = {"--listen", "--port", "--output-directory", "--disable-auto-launch", "--extra-model-paths-config"}
RESERVED_ENV = {"CF_TUNNEL_TOKEN", "HF_TOKEN", "KIT_GATE_URL", "KIT_PROFILE_JSON"}
VALID_ACCELERATORS = ("L4", "A100", "T4", "H100", "G4")
GPU_TIER_RE = re.compile(r"^[A-Z][A-Z0-9_-]*[0-9][A-Z0-9_-]*$")


def is_valid_gpu_tier(name: str) -> bool:
    cand = (name or "").strip().upper()
    return cand in VALID_ACCELERATORS or (len(cand) <= 24 and bool(GPU_TIER_RE.fullmatch(cand)))


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Model:
    id: str
    dest: str
    url: str
    size_gb: float | None = None
    sha256: str | None = None
    license: str = ""
    core: bool = False
    gated: bool = False


@dataclass(frozen=True)
class CustomNode:
    id: str
    url: str
    ref: str | None = None
    subdir: str | None = None
    license: str = ""


@dataclass(frozen=True)
class Workflow:
    id: str
    title: str
    url: str
    license: str
    format: str  # json | png
    models: tuple[str, ...]
    custom_nodes: tuple[str, ...] = ()
    app_inputs: tuple[tuple[Any, ...], ...] = ()
    app_outputs: tuple[Any, ...] = ()
    overrides: tuple[dict, ...] = ()
    optional: bool = False
    file: str | None = None
    source: str = ""
    loras: tuple[str, ...] = ()  # extra LoRA URLs (hf://…) downloaded into models/loras/
    prefetch: bool = False  # download this workflow's models in the background on every wake (else on demand)
    overrides_by_gpu: dict[str, tuple[dict, ...]] = field(default_factory=dict)
    short_title: str = ""
    fixed_models: bool = False

    def effective_overrides(self, accelerator: str | None = None) -> list[dict]:
        """Return widget overrides merged with GPU-specific overrides (matched by (node, widget_index))."""
        merged = [dict(o) for o in self.overrides]
        if not accelerator or accelerator not in self.overrides_by_gpu:
            return merged
        idx_by_key = {(o["node"], o["widget_index"]): i for i, o in enumerate(merged)}
        for o in self.overrides_by_gpu[accelerator]:
            key = (o["node"], o["widget_index"])
            if key in idx_by_key:
                merged[idx_by_key[key]] = dict(o)
            else:
                idx_by_key[key] = len(merged)
                merged.append(dict(o))
        return merged

    def app_fields(self, hy15: dict | None, *, include_mode: bool = True, enhancer: dict | None = None) -> dict:
        inputs = [list(x) for x in self.app_inputs]
        outputs = list(self.app_outputs)
        if h3.uses_prompt_node(self.id, inputs):
            # The schema also allows "9101". The installed H3 prompt node has a numeric ID.
            for item in inputs:
                if item[0] == "9101":
                    item[0] = 9101
        if h3.uses_multi_ref_edit(self.id, inputs):
            for item in inputs:
                if isinstance(item[0], str) and item[0].isdecimal():
                    item[0] = int(item[0])
            outputs = [int(x) if isinstance(x, str) and x.isdecimal() else x for x in outputs]
        if hy15 and hy15["cfg"] == 1:
            # Negative guidance is inactive. Keep node 93 wired in the original graph.
            inputs = [x for x in inputs if x[0] != 93]
        fields = {"app_inputs": inputs, "app_outputs": outputs}
        if hy15 and include_mode:
            fields["hy15"] = hy15
        if enhancer:
            fields["h3_enhancer"] = enhancer
        return fields


@dataclass(frozen=True)
class Smoke:
    """An API-format workflow published by its author, queued once after boot."""
    api_url: str
    license: str
    models: tuple[str, ...] = ()
    custom_nodes: tuple[str, ...] = ()
    timeout_s: int = 600


@dataclass(frozen=True)
class Profile:
    id: str
    title: str
    path: Path
    accelerator: str
    comfyui_commit: str
    comfyui_args: tuple[str, ...]
    comfyui_settings: dict
    comfyui_env: dict
    extra_model_paths: dict | None
    frontend_package: str | None
    models: dict[str, Model]
    custom_nodes: dict[str, CustomNode]
    workflows: dict[str, Workflow]
    app_default: str | None
    smoke: "Smoke | None"
    raw: dict = field(repr=False, default_factory=dict)
    #: loader filename (as written in an upstream workflow) -> model id it is remapped to at install time
    model_aliases: dict = field(default_factory=dict)
    fallback_accelerators: tuple[str, ...] = ()
    high_mem: bool = False
    model_aliases_by_gpu: dict[str, dict[str, str]] = field(default_factory=dict)
    family: str = ""
    vendor: str = ""
    short_title: str = ""
    quant: str = ""
    release_date: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()
    variants: tuple["Profile", ...] = ()

    def effective_model_aliases(self, accelerator: str | None = None) -> dict[str, str]:
        aliases = dict(self.model_aliases)
        if accelerator and accelerator in self.model_aliases_by_gpu:
            aliases.update(self.model_aliases_by_gpu[accelerator])
        return aliases

    def resolve_model_id(self, model_id: str, accelerator: str | None = None) -> str:
        """Resolve a model id after applying GPU-specific alias substitutions."""
        if not accelerator or accelerator not in self.model_aliases_by_gpu:
            return model_id
        aliases = self.effective_model_aliases(accelerator)
        gpu_aliases = self.model_aliases_by_gpu[accelerator]
        override_by_id: dict[str, str] = {}
        for fname, base_mid in self.model_aliases.items():
            if fname in gpu_aliases and gpu_aliases[fname] != base_mid:
                override_by_id.setdefault(base_mid, gpu_aliases[fname])
        seen: set[str] = set()
        cur = model_id
        while cur not in seen:
            seen.add(cur)
            m = self.models.get(cur)
            if not m:
                break
            fname = m.dest.rsplit("/", 1)[-1]
            nxt = aliases.get(fname) or override_by_id.get(cur)
            if not nxt or nxt == cur or nxt not in self.models:
                break
            cur = nxt
        return cur

    def models_for(self, workflow_ids: list[str] | None = None, accelerator: str | None = None) -> list[Model]:
        wf_ids = workflow_ids or [w.id for w in self.workflows.values() if not w.optional]
        need: list[str] = []
        for wid in wf_ids:
            workflow = self.workflows[wid]
            for mid in workflow.models:
                rmid = mid if workflow.fixed_models else self.resolve_model_id(mid, accelerator)
                if rmid not in need:
                    need.append(rmid)
        return [self.models[m] for m in need]

    def total_size_gb(self, workflow_ids: list[str] | None = None, accelerator: str | None = None) -> float:
        return round(sum(m.size_gb or 0 for m in self.models_for(workflow_ids, accelerator=accelerator)), 2)

    def wake_size_gb(self, accelerator: str | None = None) -> float:
        """What a plain wake downloads: the default workflow's models + the smoke test's (others are on demand)."""
        ids = {m.id for m in (self.models_for([self.app_default], accelerator=accelerator) if self.app_default else [])}
        if self.smoke:
            ids |= {self.resolve_model_id(i, accelerator) if accelerator else i for i in self.smoke.models}
        return round(sum(self.models[i].size_gb or 0 for i in ids), 2)

    def _workflow_summaries(self, hy15: dict[str, dict], accelerator: str | None = None) -> list[dict]:
        # Extra workflows must remain selectable in the generic picker. Keep each
        # graph's actual App inputs even when omitting the dedicated mode selector.
        show_modes = hy15.keys() == self.workflows.keys()
        enhancers = h3.catalog(self, accelerator)
        return [
            {"id": w.id, "title": w.title, "short_title": w.short_title, "optional": w.optional,
             "license": w.license, "prefetch": w.prefetch, "size_gb": self.total_size_gb([w.id], accelerator),
             **w.app_fields(hy15.get(w.id), include_mode=show_modes and hy15[w.id]["mode"] != "legacy",
                            enhancer=enhancers.get(w.id))}
            for w in self.workflows.values()
        ]

    def effective_quant(self, accelerator: str | None = None) -> str:
        """Infer active backbone quantization when a fallback GPU swaps primary diffusion weights."""
        if not accelerator or accelerator not in self.model_aliases_by_gpu:
            return self.quant
        default_wids = (
            [self.app_default]
            if self.app_default and self.app_default in self.workflows
            else ([next(iter(self.workflows))] if self.workflows else [])
        )
        candidates: list[Model] = []
        for wid in default_wids:
            wf = self.workflows[wid]
            if wf.fixed_models:
                continue
            for mid in wf.models:
                base_mid = self.resolve_model_id(mid, None)
                gpu_mid = self.resolve_model_id(mid, accelerator)
                if gpu_mid != base_mid and gpu_mid in self.models:
                    m = self.models[gpu_mid]
                    if m.dest.startswith(("diffusion_models/", "unet/", "checkpoints/")) and m not in candidates:
                        candidates.append(m)
        patterns = (
            (r"qtip[-_]?2(?:\.0)?", "QTIP-2"),
            (r"qtip[-_]?1(?:[._]5)?", "QTIP-1.5"),
            (r"w6a8", "W6A8"),
            (r"w4a8", "W4A8"),
            (r"nvfp4", "NVFP4"),
            (r"int8", "INT8"),
            (r"int4", "INT4"),
            (r"fp8", "FP8"),
            (r"bf16", "BF16"),
            (r"fp16", "FP16"),
            (r"fp32", "FP32"),
        )
        for model in candidates:
            basename = model.dest.rsplit("/", 1)[-1].lower()
            for probe in (basename, model.id.lower()):
                for pat, tag in patterns:
                    if re.search(rf"(?<![a-z0-9]){pat}(?![a-z0-9])", probe):
                        return tag
        return self.quant

    def summary(self) -> dict:
        eff_family = self.family or re.split(r"[（(·]", self.title, maxsplit=1)[0].strip() or self.id
        hy15 = hunyuan.catalog(self)
        workflows = self._workflow_summaries(hy15)
        by_gpu = {}
        if hy15 or self.family in (h3.IMAGE_FAMILY, h3.VIDEO_FAMILY):
            gpus = self.model_aliases_by_gpu.keys() | {gpu for w in self.workflows.values() for gpu in w.overrides_by_gpu}
            if self.family == h3.VIDEO_FAMILY:
                # The L4 prompt model changes even without widget or checkpoint overrides.
                gpus.add("L4")
            for gpu in sorted(gpus):
                actual = self._workflow_summaries(hunyuan.catalog(self, gpu), gpu)
                if actual != workflows:
                    by_gpu[gpu] = actual
        quant_by_gpu = {
            gpu: q
            for gpu in sorted(self.model_aliases_by_gpu)
            if (q := self.effective_quant(gpu)) and q != self.quant
        }
        return {
            "id": self.id,
            "family": eff_family,
            "vendor": self.vendor,
            "title": self.title,
            "short_title": self.short_title,
            "quant": self.quant,
            **({"quant_by_gpu": quant_by_gpu} if quant_by_gpu else {}),
            "release_date": self.release_date,
            "description": self.description,
            "tags": list(self.tags),
            "accelerator": self.accelerator,
            "fallback_accelerators": list(self.fallback_accelerators),
            "high_mem": self.high_mem,
            "comfyui_commit": self.comfyui_commit,
            "app_default": self.app_default,
            "size_gb_default": self.wake_size_gb(),
            "size_gb_all_installed": self.total_size_gb(),
            "workflows": workflows,
            **({"workflows_by_gpu": by_gpu} if by_gpu else {}),
        }


def _scan_secrets(obj: Any, where: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if FORBIDDEN_KEY.search(str(k)):
                raise ProfileError(f"forbidden key '{where}{k}': profiles must not contain credentials")
            _scan_secrets(v, f"{where}{k}.")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _scan_secrets(v, f"{where}{i}.")
    elif isinstance(obj, str) and re.search(r"(hf_[A-Za-z0-9]{20,}|ya29\.|ghp_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{20,}\.)", obj):
        raise ProfileError(f"value at '{where.rstrip('.')}' looks like a credential")


def normalize_yaml_for_schema(obj: Any) -> Any:
    """Convert bare YAML 1.1 date objects on release_date fields into ISO YYYY-MM-DD strings.

    Tradeoff note: PyYAML's safe_load constructs unquoted YAML 1.1 dates (including single-digit
    month/day spellings like 2026-1-5) into datetime.date before Python sees the mapping; keeping
    standard safe_load and normalizing to canonical YYYY-MM-DD avoids a custom YAML loader for
    equivalent calendar dates while quoted strings remain strictly zero-padded.
    """
    if not isinstance(obj, dict):
        return obj
    out = dict(obj)
    rd = out.get("release_date")
    if isinstance(rd, datetime.date) and not isinstance(rd, datetime.datetime):
        out["release_date"] = rd.isoformat()
    raw_vars = out.get("variants")
    if isinstance(raw_vars, list):
        norm_vars: list[Any] = []
        for item in raw_vars:
            if isinstance(item, dict):
                vcopy = dict(item)
                vrd = vcopy.get("release_date")
                if isinstance(vrd, datetime.date) and not isinstance(vrd, datetime.datetime):
                    vcopy["release_date"] = vrd.isoformat()
                norm_vars.append(vcopy)
            else:
                norm_vars.append(item)
        out["variants"] = norm_vars
    return out


def _parse_release_date(val: Any, ctx: str) -> str:
    # Tradeoff note: profile.schema.json uses standard ECMA-262 ^...$ anchors (no Python-only \Z)
    # for cross-tool JSON Schema compatibility; fullmatch() here closes Python re's trailing-\n quirk
    # at runtime and in scripts/validate-profile.py.
    if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime):
        return val.isoformat()
    if not isinstance(val, str):
        raise ProfileError(f"{ctx} must be a YYYY-MM-DD date string")
    if val == "":
        return ""
    if not RELEASE_DATE_RE.fullmatch(val) or val.startswith("0000-"):
        raise ProfileError(f"{ctx} must be a valid YYYY-MM-DD date, got {val!r}")
    try:
        datetime.date.fromisoformat(val)
    except ValueError as exc:
        raise ProfileError(f"{ctx} must be a valid YYYY-MM-DD date, got {val!r}") from exc
    return val


def _req(d: dict, key: str, ctx: str) -> Any:
    if key not in d or d[key] in (None, ""):
        raise ProfileError(f"{ctx}: missing '{key}'")
    return d[key]


def _url(u: str, ctx: str) -> str:
    if not URL_RE.match(u or ""):
        raise ProfileError(f"{ctx}: url must be https://… or hf://owner/repo[@rev]/path without query string, got {u!r}")
    return u


def _parse_overrides(raw: Any, ctx: str) -> tuple[dict, ...]:
    if not raw:
        return ()
    if not isinstance(raw, list):
        raise ProfileError(f"{ctx} must be a list of {{node, widget_index, value}}")
    out: list[dict] = []
    for j, item in enumerate(raw):
        ictx = f"{ctx}[{j}]"
        if not isinstance(item, dict):
            raise ProfileError(f"{ictx} must be a mapping")
        node = item.get("node")
        if isinstance(node, bool) or not isinstance(node, (int, str)):
            raise ProfileError(f"{ictx}.node must be an integer or string")
        widx = item.get("widget_index")
        if isinstance(widx, bool) or not isinstance(widx, int) or widx < 0:
            raise ProfileError(f"{ictx}.widget_index must be a non-negative integer")
        if "value" not in item:
            raise ProfileError(f"{ictx} missing 'value'")
        out.append({"node": node, "widget_index": widx, "value": item["value"]})
    return tuple(out)


def parse_profile(data: dict, path: Path) -> Profile:
    if not isinstance(data, dict):
        raise ProfileError("profile must be a mapping")
    _scan_secrets(data)
    pid = _req(data, "id", "profile")
    if not ID_RE.match(pid):
        raise ProfileError(f"invalid profile id {pid!r}")
    models: dict[str, Model] = {}
    for i, m in enumerate(data.get("models") or []):
        ctx = f"{pid}.models[{i}]"
        mid, dest = _req(m, "id", ctx), _req(m, "dest", ctx)
        if mid in models:
            raise ProfileError(f"{ctx}: duplicate model id {mid}")
        top = dest.split("/", 1)[0]
        if top not in MODEL_DIRS or ".." in dest or dest.startswith("/"):
            raise ProfileError(f"{ctx}: dest must be <models subdir>/<file>, got {dest!r}")
        sha = m.get("sha256")
        if sha is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha)):
            raise ProfileError(f"{ctx}: sha256 must be 64 hex chars")
        models[mid] = Model(mid, dest, _url(_req(m, "url", ctx), ctx), m.get("size_gb"), sha,
                            str(m.get("license", "")), bool(m.get("core", False)), bool(m.get("gated", False)))
    nodes: dict[str, CustomNode] = {}
    for i, n in enumerate(data.get("custom_nodes") or []):
        ctx = f"{pid}.custom_nodes[{i}]"
        nid = _req(n, "id", ctx)
        nodes[nid] = CustomNode(nid, _url(_req(n, "url", ctx), ctx), n.get("ref"), n.get("subdir"), str(n.get("license", "")))
    workflows: dict[str, Workflow] = {}
    path = Path(path)
    for i, w in enumerate(data.get("workflows") or []):
        ctx = f"{pid}.workflows[{i}]"
        wid = _req(w, "id", ctx)
        if not ID_RE.match(wid):
            raise ProfileError(f"{ctx}: invalid id {wid!r}")
        fmt = w.get("format", "json")
        if fmt not in ("json", "png", "builtin"):
            raise ProfileError(f"{ctx}: format must be json|png|builtin")
        url = w.get("url", "")
        file = w.get("file")
        if file:
            # a community workflow committed under <profile>/workflows/ (must still carry source + license)
            if ".." in file or file.startswith("/") or not file.startswith("workflows/"):
                raise ProfileError(f"{ctx}: file must be a relative path under workflows/")
            if not (path / file).is_file():
                raise ProfileError(f"{ctx}: file {file} not found")
        elif fmt != "builtin":
            _url(url, ctx)
        loras = tuple(_url(u, ctx) for u in (w.get("loras") or []))
        lic = _req(w, "license", ctx)
        _req(w, "source", ctx)
        wm = tuple(w.get("models") or [])
        for mid in wm:
            if mid not in models:
                raise ProfileError(f"{ctx}: unknown model '{mid}'")
        wn = tuple(w.get("custom_nodes") or [])
        for nid in wn:
            if nid not in nodes:
                raise ProfileError(f"{ctx}: unknown custom node '{nid}'")
        app = w.get("app") or {}
        inputs = tuple(tuple(x) for x in app.get("inputs") or [])
        outputs = tuple(app.get("outputs") or [])
        overrides = _parse_overrides(w.get("overrides"), f"{ctx}.overrides")
        raw_gpu_overrides = w.get("overrides_by_gpu") or {}
        if not isinstance(raw_gpu_overrides, dict):
            raise ProfileError(f"{ctx}.overrides_by_gpu must map GPU tier to override list")
        gpu_overrides: dict[str, tuple[dict, ...]] = {}
        for gpu, olist in raw_gpu_overrides.items():
            if gpu not in VALID_ACCELERATORS:
                raise ProfileError(f"{ctx}.overrides_by_gpu: unknown accelerator {gpu!r}; allowed: {list(VALID_ACCELERATORS)}")
            gpu_overrides[str(gpu)] = _parse_overrides(olist, f"{ctx}.overrides_by_gpu.{gpu}")
        raw_wshort = w.get("short_title", "")
        if not isinstance(raw_wshort, str):
            raise ProfileError(f"{ctx}.short_title must be a string")
        fixed_models = w.get("fixed_models", False)
        if not isinstance(fixed_models, bool):
            raise ProfileError(f"{ctx}.fixed_models must be a boolean")
        # outputs may be empty: some official templates keep SaveImage inside a subgraph,
        # in which case App mode shows the subgraph's own outputs.
        workflows[wid] = Workflow(wid, str(w.get("title", wid)), url, str(lic), fmt, wm, wn, inputs, outputs,
                                  overrides, bool(w.get("optional", False)),
                                  file, str(w.get("source", "")), loras, bool(w.get("prefetch", False)),
                                  overrides_by_gpu=gpu_overrides, short_title=raw_wshort.strip(),
                                  fixed_models=fixed_models)
    # a scaffold profile may have no workflows yet; then app_default is optional
    app_default = data.get("app_default") or (None if not workflows else _req(data, "app_default", pid))
    if workflows and app_default not in workflows:
        raise ProfileError(f"{pid}: app_default '{app_default}' is not a workflow id")
    smoke_raw = data.get("smoke") or None
    smoke = None
    if smoke_raw:
        ctx = f"{pid}.smoke"
        smoke = Smoke(_url(_req(smoke_raw, "api_url", ctx), ctx), str(_req(smoke_raw, "license", ctx)),
                      tuple(smoke_raw.get("models") or []), tuple(smoke_raw.get("custom_nodes") or []),
                      int(smoke_raw.get("timeout_s", 600)))
        for mid in smoke.models:
            if mid not in models:
                raise ProfileError(f"{ctx}: unknown model '{mid}'")
    comfy = data.get("comfyui") or {}
    args = comfy.get("args") or []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ProfileError(f"{pid}.comfyui.args must be a list of strings")
    for a in args:
        flag = a.split("=", 1)[0]
        if a.startswith("--") and flag in RESERVED_ARGS:
            raise ProfileError(f"{pid}.comfyui.args: {flag} is managed by the kit and cannot be overridden")
    if args and not args[0].startswith("--"):
        raise ProfileError(f"{pid}.comfyui.args must start with a --flag")
    settings = comfy.get("settings") or {}
    if not isinstance(settings, dict):
        raise ProfileError(f"{pid}.comfyui.settings must be a mapping")
    cenv = comfy.get("env") or {}
    if not isinstance(cenv, dict) or not all(re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(k)) for k in cenv):
        raise ProfileError(f"{pid}.comfyui.env must map UPPER_CASE names to values")
    if any(k in RESERVED_ENV for k in cenv):
        raise ProfileError(f"{pid}.comfyui.env may not set {sorted(RESERVED_ENV & set(cenv))}")
    emp = comfy.get("extra_model_paths")
    if emp is not None and not isinstance(emp, dict):
        raise ProfileError(f"{pid}.comfyui.extra_model_paths must be a mapping (extra_model_paths.yaml content)")
    aliases = data.get("model_aliases") or {}
    if not isinstance(aliases, dict):
        raise ProfileError(f"{pid}.model_aliases must map a filename to a model id")
    for fname, mid in aliases.items():
        if mid not in models:
            raise ProfileError(f"{pid}.model_aliases: unknown model '{mid}' for '{fname}'")
    accel = str(data.get("accelerator", "L4"))
    if accel not in VALID_ACCELERATORS:
        raise ProfileError(f"{pid}.accelerator must be one of {list(VALID_ACCELERATORS)}, got {accel!r}")
    raw_fallbacks = data.get("fallback_accelerators") or []
    if not isinstance(raw_fallbacks, list) or not all(isinstance(x, str) and x in VALID_ACCELERATORS for x in raw_fallbacks):
        raise ProfileError(f"{pid}.fallback_accelerators must be a list of {list(VALID_ACCELERATORS)}")
    raw_high_mem = data.get("high_mem", False)
    if not isinstance(raw_high_mem, bool):
        raise ProfileError(f"{pid}.high_mem must be a boolean")
    raw_gpu_aliases = data.get("model_aliases_by_gpu") or {}
    if not isinstance(raw_gpu_aliases, dict):
        raise ProfileError(f"{pid}.model_aliases_by_gpu must map GPU tier to filename->model id")
    gpu_aliases: dict[str, dict[str, str]] = {}
    for gpu, amap in raw_gpu_aliases.items():
        if gpu not in VALID_ACCELERATORS:
            raise ProfileError(f"{pid}.model_aliases_by_gpu: unknown accelerator {gpu!r}; allowed: {list(VALID_ACCELERATORS)}")
        if not isinstance(amap, dict):
            raise ProfileError(f"{pid}.model_aliases_by_gpu.{gpu} must map a filename to a model id")
        cleaned: dict[str, str] = {}
        for fname, mid in amap.items():
            if str(mid) not in models:
                raise ProfileError(f"{pid}.model_aliases_by_gpu.{gpu}: unknown model '{mid}' for '{fname}'")
            cleaned[str(fname)] = str(mid)
        gpu_aliases[str(gpu)] = cleaned
    raw_title = str(data.get("title", pid))
    raw_short_title = data.get("short_title", "")
    if not isinstance(raw_short_title, str):
        raise ProfileError(f"{pid}.short_title must be a string")
    raw_family = data.get("family", "")
    if not isinstance(raw_family, str):
        raise ProfileError(f"{pid}.family must be a string")
    raw_vendor = data.get("vendor", "")
    if not isinstance(raw_vendor, str):
        raise ProfileError(f"{pid}.vendor must be a string")
    raw_quant = data.get("quant", "")
    if not isinstance(raw_quant, str):
        raise ProfileError(f"{pid}.quant must be a string")
    raw_release_date = (
        _parse_release_date(data["release_date"], f"{pid}.release_date")
        if "release_date" in data else ""
    )
    raw_desc = data.get("description", "")
    if not isinstance(raw_desc, str):
        raise ProfileError(f"{pid}.description must be a string")
    raw_tags = data.get("tags") or []
    if not isinstance(raw_tags, list) or not all(isinstance(x, str) for x in raw_tags):
        raise ProfileError(f"{pid}.tags must be a list of strings")
    cleaned_tags = tuple(dict.fromkeys(x.strip() for x in raw_tags if x.strip()))
    base_profile = Profile(
        model_aliases={str(k): str(v) for k, v in aliases.items()},
        fallback_accelerators=tuple(raw_fallbacks),
        high_mem=raw_high_mem,
        model_aliases_by_gpu=gpu_aliases,
        family=raw_family.strip(),
        vendor=raw_vendor.strip(),
        short_title=raw_short_title.strip(),
        quant=raw_quant.strip(),
        release_date=raw_release_date,
        description=raw_desc.strip(),
        tags=cleaned_tags,
        id=pid, title=raw_title, path=path,
        accelerator=accel,
        comfyui_commit=str(_req(comfy, "commit", f"{pid}.comfyui")),
        comfyui_args=tuple(args), comfyui_settings=dict(settings),
        comfyui_env={str(k): str(v) for k, v in cenv.items()}, extra_model_paths=emp,
        frontend_package=(data.get("frontend") or {}).get("package"),
        models=models, custom_nodes=nodes, workflows=workflows,
        app_default=app_default, smoke=smoke, raw=data,
    )
    raw_variants = data.get("variants") or []
    if not isinstance(raw_variants, list):
        raise ProfileError(f"{pid}.variants must be a list")
    seen_ids = {pid}
    parsed_variants: list[Profile] = []
    for idx, vraw in enumerate(raw_variants):
        vctx = f"{pid}.variants[{idx}]"
        if not isinstance(vraw, dict):
            raise ProfileError(f"{vctx} must be a mapping")
        vid = _req(vraw, "id", vctx)
        if not ID_RE.match(vid):
            raise ProfileError(f"{vctx}: invalid variant id {vid!r}")
        if vid in seen_ids:
            raise ProfileError(f"{vctx}: duplicate profile id {vid!r}")
        seen_ids.add(vid)
        vtitle = str(_req(vraw, "title", vctx))
        vshort_raw = vraw.get("short_title", "")
        if not isinstance(vshort_raw, str):
            raise ProfileError(f"{vctx}.short_title must be a string")
        vfamily_raw = vraw.get("family", base_profile.family)
        if not isinstance(vfamily_raw, str):
            raise ProfileError(f"{vctx}.family must be a string")
        vvendor_raw = vraw.get("vendor", base_profile.vendor)
        if not isinstance(vvendor_raw, str):
            raise ProfileError(f"{vctx}.vendor must be a string")
        vquant_raw = vraw.get("quant", base_profile.quant)
        if not isinstance(vquant_raw, str):
            raise ProfileError(f"{vctx}.quant must be a string")
        # Tradeoff note: variants inherit base_profile.release_date by default even when models_map is present,
        # because many variants only swap same-repo quantizations, text encoders, or LoRAs rather than changing
        # the primary backbone repository; cross-repo backbone variants override release_date explicitly (or set
        # "" to clear inheritance) without blocking custom profiles.
        if "release_date" in vraw:
            vrelease_date = _parse_release_date(vraw["release_date"], f"{vctx}.release_date")
        else:
            vrelease_date = base_profile.release_date
        vdesc_raw = vraw.get("description", base_profile.description)
        if not isinstance(vdesc_raw, str):
            raise ProfileError(f"{vctx}.description must be a string")
        vfamily = vfamily_raw.strip()
        vvendor = vvendor_raw.strip()
        vquant = vquant_raw.strip()
        vdesc = vdesc_raw.strip()
        if "tags" in vraw:
            vtags_raw = vraw.get("tags") or []
            if not isinstance(vtags_raw, list) or not all(isinstance(x, str) for x in vtags_raw):
                raise ProfileError(f"{vctx}.tags must be a list of strings")
            vtags = tuple(dict.fromkeys(x.strip() for x in vtags_raw if x.strip()))
        else:
            vtags = base_profile.tags
        vaccel = str(vraw.get("accelerator", base_profile.accelerator))
        if vaccel not in VALID_ACCELERATORS:
            raise ProfileError(f"{vctx}.accelerator must be one of {list(VALID_ACCELERATORS)}, got {vaccel!r}")
        if "fallback_accelerators" in vraw:
            vfb_raw = vraw.get("fallback_accelerators") or []
            if not isinstance(vfb_raw, list) or not all(isinstance(x, str) and x in VALID_ACCELERATORS for x in vfb_raw):
                raise ProfileError(f"{vctx}.fallback_accelerators must be a list of {list(VALID_ACCELERATORS)}")
            vfb = tuple(vfb_raw)
        else:
            vfb = base_profile.fallback_accelerators
        if "high_mem" in vraw:
            vhigh = vraw.get("high_mem")
            if not isinstance(vhigh, bool):
                raise ProfileError(f"{vctx}.high_mem must be a boolean")
        else:
            vhigh = base_profile.high_mem
        mmap_raw = vraw.get("models_map") or {}
        if not isinstance(mmap_raw, dict):
            raise ProfileError(f"{vctx}.models_map must map base model id -> replacement model id")
        mmap: dict[str, str] = {}
        for old_mid, new_mid in mmap_raw.items():
            old_s, new_s = str(old_mid), str(new_mid)
            if old_s not in models:
                raise ProfileError(f"{vctx}.models_map: unknown base model '{old_s}'")
            if new_s not in models:
                raise ProfileError(f"{vctx}.models_map: unknown replacement model '{new_s}'")
            mmap[old_s] = new_s

        def _remap_tuple(mids: tuple[str, ...]) -> tuple[str, ...]:
            out_m: list[str] = []
            for m_id in mids:
                mapped = mmap.get(m_id, m_id)
                if mapped not in out_m:
                    out_m.append(mapped)
            return tuple(out_m)

        vworkflows = {
            wid: wf if wf.fixed_models else dataclasses.replace(wf, models=_remap_tuple(wf.models))
            for wid, wf in workflows.items()
        }
        vsmoke = (
            dataclasses.replace(smoke, models=_remap_tuple(smoke.models))
            if smoke is not None else None
        )
        # Build variant model_aliases: remap existing aliases + alias replaced base filenames -> new models
        mapped_target_fnames = {models[new_mid].dest.rsplit("/", 1)[-1]: new_mid for new_mid in mmap.values()}
        valiases: dict[str, str] = {}
        for fname, mid in base_profile.model_aliases.items():
            if fname in mapped_target_fnames:
                continue
            target_mid = mmap.get(mid, mid)
            if fname != models[target_mid].dest.rsplit("/", 1)[-1]:
                valiases[fname] = target_mid
        for old_mid, new_mid in mmap.items():
            old_fname = models[old_mid].dest.rsplit("/", 1)[-1]
            new_fname = models[new_mid].dest.rsplit("/", 1)[-1]
            if old_fname != new_fname and old_fname not in mapped_target_fnames:
                valiases[old_fname] = new_mid
        # Variant model_aliases_by_gpu: explicit override (including {}) replaces base; omitted remaps base
        if "model_aliases_by_gpu" in vraw:
            raw_vgpu = vraw.get("model_aliases_by_gpu") or {}
            if not isinstance(raw_vgpu, dict):
                raise ProfileError(f"{vctx}.model_aliases_by_gpu must map GPU tier to filename->model id")
            vgpu_aliases: dict[str, dict[str, str]] = {}
            for gpu, amap in raw_vgpu.items():
                if gpu not in VALID_ACCELERATORS:
                    raise ProfileError(f"{vctx}.model_aliases_by_gpu: unknown accelerator {gpu!r}")
                if not isinstance(amap, dict):
                    raise ProfileError(f"{vctx}.model_aliases_by_gpu.{gpu} must map a filename to a model id")
                cleaned_v: dict[str, str] = {}
                for fname, mid in amap.items():
                    if str(mid) not in models:
                        raise ProfileError(f"{vctx}.model_aliases_by_gpu.{gpu}: unknown model '{mid}' for '{fname}'")
                    cleaned_v[str(fname)] = str(mid)
                vgpu_aliases[str(gpu)] = cleaned_v
        else:
            vgpu_aliases = {}
            for gpu, amap in base_profile.model_aliases_by_gpu.items():
                remapped_g: dict[str, str] = {}
                for fname, mid in amap.items():
                    target_mid = mmap.get(mid, mid)
                    if fname in valiases or fname != models[target_mid].dest.rsplit("/", 1)[-1]:
                        remapped_g[fname] = target_mid
                if remapped_g:
                    vgpu_aliases[gpu] = remapped_g

        parsed_variants.append(dataclasses.replace(
            base_profile,
            id=vid,
            family=vfamily,
            vendor=vvendor,
            title=vtitle,
            short_title=vshort_raw.strip(),
            quant=vquant,
            release_date=vrelease_date,
            description=vdesc,
            tags=vtags,
            accelerator=vaccel,
            fallback_accelerators=vfb,
            high_mem=vhigh,
            workflows=vworkflows,
            smoke=vsmoke,
            model_aliases=valiases,
            model_aliases_by_gpu=vgpu_aliases,
            variants=(),
        ))
    if parsed_variants:
        return dataclasses.replace(base_profile, variants=tuple(parsed_variants))
    return base_profile


def expand_profile_variants(profile: Profile) -> list[Profile]:
    """Return [profile, *profile.variants] as flat selectable Profile instances."""
    return [profile, *profile.variants]


def load_profile(ref: str | Path, root: Path | None = None) -> Profile:
    p = Path(ref)
    if root and not p.is_absolute():
        p = root / p
    f = p / "profile.yaml" if p.is_dir() else p
    if not f.is_file() and root and "examples/profiles" in str(ref):
        alt = root / str(ref).replace("examples/profiles", "profiles/examples")
        alt_f = alt / "profile.yaml" if alt.is_dir() else alt
        if alt_f.is_file():
            f = alt_f
    if not f.is_file():
        raise ProfileError(f"profile not found: {f}")
    return parse_profile(yaml.safe_load(f.read_text(encoding="utf-8")), f.parent)


def load_all(refs: list[str] | tuple[str, ...], root: Path) -> tuple[dict[str, Profile], dict[str, str]]:
    ok: dict[str, Profile] = {}
    errors: dict[str, str] = {}
    for r in refs:
        try:
            prof = load_profile(r, root)
            for item in expand_profile_variants(prof):
                ok[item.id] = item
        except (ProfileError, yaml.YAMLError, UnicodeDecodeError, OSError) as e:
            errors[r] = str(e)
    return ok, errors


def hf_to_https(url: str) -> str:
    """hf://owner/repo[@rev]/path -> https://huggingface.co/owner/repo/resolve/<rev>/path"""
    if not url.startswith("hf://"):
        return url
    owner, repo_rev, path = url[5:].split("/", 2)
    repo, _, rev = repo_rev.partition("@")
    return f"https://huggingface.co/{owner}/{repo}/resolve/{rev or 'main'}/{path}"
