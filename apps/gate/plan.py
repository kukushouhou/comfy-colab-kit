"""Turn a validated Profile + Settings into the JSON plan executed by colab/setup.py."""
from __future__ import annotations

from . import hunyuan
from .config import Settings
from .profiles import Profile, hf_to_https


def build_plan(profile: Profile, settings: Settings, workflow_ids: list[str] | None = None,
               actual_accelerator: str | None = None, *, defer_tunnel: bool = False,
               in_place_switch: bool = False) -> dict:
    wf_ids = workflow_ids or [w.id for w in profile.workflows.values() if not w.optional]
    if profile.app_default and profile.app_default not in wf_ids:
        wf_ids = [profile.app_default, *wf_ids]
    unknown = [w for w in wf_ids if w not in profile.workflows]
    if unknown:
        raise ValueError(f"unknown workflows {unknown}")
    # Plain wakes download the default and smoke models. Additional models are
    # fetched on demand unless the workflow is requested or marked for prefetch.
    requested = set(workflow_ids or [])
    eager = [w for w in wf_ids if w in requested or profile.workflows[w].prefetch]
    default_models = profile.models_for([profile.app_default], accelerator=actual_accelerator) if profile.app_default else []
    models = {m.id: m for m in default_models}
    for m in profile.models_for(eager, accelerator=actual_accelerator) if eager else []:
        models.setdefault(m.id, m)
    node_ids: list[str] = []
    for wid in wf_ids:
        for n in profile.workflows[wid].custom_nodes:
            if n not in node_ids:
                node_ids.append(n)
    if settings.enable_smoke_test and profile.smoke:
        for raw_mid in profile.smoke.models:
            mid = profile.resolve_model_id(raw_mid, actual_accelerator) if actual_accelerator else raw_mid
            models.setdefault(mid, profile.models[mid])
        for n in profile.smoke.custom_nodes:
            if n not in node_ids:
                node_ids.append(n)
    default_core = {m.id for m in default_models}
    hy15 = hunyuan.catalog(profile, actual_accelerator)
    for wid in requested & hy15.keys():
        # Fast start must await the selected mode's weights before reporting it ready.
        default_core.update(m.id for m in profile.models_for([wid], actual_accelerator))
    effective_aliases = profile.effective_model_aliases(actual_accelerator)
    return {
        "profile": profile.id,
        "comfyui": {
            "repo": (profile.raw.get("comfyui") or {}).get("repo", "https://github.com/comfyanonymous/ComfyUI"),
            "commit": profile.comfyui_commit,
            "frontend_package": profile.frontend_package,
            "args": list(profile.comfyui_args),
            "settings": profile.comfyui_settings,
            "env": profile.comfyui_env,
            "extra_model_paths": profile.extra_model_paths,
        },
        "models": [
            {"id": m.id, "dest": m.dest, "url": hf_to_https(m.url), "sha256": m.sha256,
             "size_gb": m.size_gb, "core": m.core or m.id in default_core}
            for m in models.values()
        ],
        "custom_nodes": [
            {"id": n, "url": profile.custom_nodes[n].url, "ref": profile.custom_nodes[n].ref,
             "subdir": profile.custom_nodes[n].subdir}
            for n in node_ids
        ],
        "workflows": [
            {"id": w.id, "title": w.title, "url": hf_to_https(w.url) if w.url else None,
             "inline": (profile.path / w.file).read_text() if w.file else None, "format": w.format,
             "loras": [hf_to_https(u) for u in w.loras],
             **w.app_fields(hy15.get(w.id)),
             **({"model_aliases": {}} if w.fixed_models else {}),
             "overrides": w.effective_overrides(actual_accelerator), "default": w.id == profile.app_default}
            for w in (profile.workflows[i] for i in wf_ids)
        ],
        "on_demand": {w: [m.id for m in profile.models_for([w], accelerator=actual_accelerator) if m.id not in models]
                      for w in wf_ids
                      if any(m.id not in models for m in profile.models_for([w], accelerator=actual_accelerator))},
        "smoke": ({"api_url": hf_to_https(profile.smoke.api_url), "timeout_s": profile.smoke.timeout_s}
                  if (settings.enable_smoke_test and profile.smoke and not defer_tunnel) else None),
        "defer_tunnel": bool(defer_tunnel),
        "in_place_switch": bool(in_place_switch),
        "model_aliases": {
            f: dest
            for f, mid in effective_aliases.items()
            if (dest := profile.models[mid].dest.rsplit("/", 1)[-1]) != f
        },
        "default_view": settings.default_view,
        "fast_start": settings.fast_start,
        "download_concurrency": settings.download_concurrency,
        "download_connections": settings.download_connections,
        "model_store": settings.model_store,
        "xet_high_performance": settings.xet_high_performance,
        "pip_installer": settings.pip_installer,
        "watchdog_gate_lost_min": settings.auto_stop.watchdog_gate_lost_min,
        "max_session_hours": settings.auto_stop.max_session_hours
        + settings.auto_stop.extend_max_times * settings.auto_stop.extend_hours,
    }


def build_fetch_plan(profile: Profile, settings: Settings, workflow_ids: list[str],
                     actual_accelerator: str | None = None) -> dict:
    """Plan for an on-demand download on a running VM: the listed workflows' models (+ their JSON/nodes).
    setup.py skips files that already exist, so asking twice is cheap."""
    unknown = [w for w in workflow_ids if w not in profile.workflows]
    if unknown or not workflow_ids:
        raise ValueError(f"unknown workflows {unknown}")
    full = build_plan(profile, settings, list(workflow_ids), actual_accelerator=actual_accelerator)
    wanted = {m.id for m in profile.models_for(list(workflow_ids), accelerator=actual_accelerator)}
    full["models"] = [{**m, "core": False} for m in full["models"] if m["id"] in wanted]
    full["workflows"] = [w for w in full["workflows"] if w["id"] in workflow_ids]
    full["fetch_only"] = True
    full["smoke"] = None
    return full


def estimate_switch_delta(
    cur_profile: Profile | None,
    target_profile: Profile,
    accelerator: str | None = None,
) -> dict:
    """Estimate shared-weight reuse, incremental download size, and VRAM compatibility for an in-place switch."""
    accel = (accelerator or "").strip().upper() or None
    cur_models = (
        cur_profile.models_for([cur_profile.app_default], accelerator=accel)
        if (cur_profile and cur_profile.app_default)
        else []
    )
    tgt_models = (
        target_profile.models_for([target_profile.app_default], accelerator=accel)
        if target_profile.app_default
        else []
    )
    cur_dests = {m.dest for m in cur_models}
    shared_gb = 0.0
    download_gb = 0.0
    for m in tgt_models:
        sz = float(m.size_gb or 0.0)
        if m.dest in cur_dests:
            shared_gb += sz
        else:
            download_gb += sz
    total_gb = round(shared_gb + download_gb, 2)
    shared_gb = round(shared_gb, 2)
    download_gb = round(download_gb, 2)

    vram_warning = ""
    if accel:
        supported = {target_profile.accelerator.upper(), *(x.upper() for x in target_profile.fallback_accelerators)}
        if target_profile.accelerator.upper() == "G4" and not target_profile.fallback_accelerators and accel != "G4":
            vram_warning = f"当前显卡为 {accel}，该预设依赖 G4 (Blackwell 96 GB) 原生硬件加速，其他显卡无法运行。"
        elif accel in ("L4", "T4") and (
            target_profile.high_mem
            or (target_profile.accelerator.upper() in ("A100", "G4", "H100") and accel not in supported)
            or total_gb >= 65.0
        ):
            vram_label = "24 GB" if accel == "L4" else "16 GB"
            vram_warning = f"当前显卡为 {accel} ({vram_label})，该预设面向 80 GB 以上大显存实例（A100 / G4 / H100），强行切换可能导致显存不足无法出图。"

    return {
        "shared_gb": shared_gb,
        "download_gb": download_gb,
        "total_gb": total_gb,
        "vram_warning": vram_warning,
    }
