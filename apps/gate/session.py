"""One global, shared session.

* Exactly one Colab VM per gate. `wake()` is idempotent: whoever calls it while a
  session is booting or ready simply joins it (no second `colab new`).
* All state changes and setup log lines are broadcast to every connected page (SSE).
* State is persisted to STATE_DIR/session.json so a gate restart re-attaches
  instead of launching a duplicate VM.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import re
import shutil
import tarfile
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import h3, hunyuan, stopper
from .budget import Ledger
from .colab import (
    ColabError,
    ColabRunner,
    clip_redacted,
    is_ambiguous_timeout_error,
    is_fatal_alloc_error,
    is_rate_limit_alloc_error,
    is_retryable_alloc_error,
    is_retryable_upload_error,
    is_session_limit_alloc_error,
    is_transient_network_error,
    parse_nvidia_smi_vram,
    redact_secrets,
)
from .config import DEFAULT_GPU_VRAM, Settings, read_secret_file
from .plan import build_fetch_plan, build_plan
from .profiles import VALID_ACCELERATORS, Profile, is_valid_gpu_tier
from .state import BOOT_STATES, Event, Machine, State

log = logging.getLogger("gate.session")


def _find_repo_root() -> Path:
    # 1. Check current working directory
    cwd = Path.cwd().resolve()
    for p in [cwd] + list(cwd.parents):
        if (p / "pyproject.toml").is_file():
            return p
    # 2. Check /app (standard Docker container location)
    if Path("/app/pyproject.toml").is_file():
        return Path("/app")
    # 3. Check source file ancestry (editable installs or local checkout)
    cur = Path(__file__).resolve()
    for p in [cur] + list(cur.parents):
        if (p / "pyproject.toml").is_file():
            return p
    return cur.parent.parent


REPO_ROOT = _find_repo_root()
COLAB_DIR = REPO_ROOT / "packages/colab" if (REPO_ROOT / "packages/colab").is_dir() else REPO_ROOT / "colab"


def _ready_details(ready_line: str) -> dict:
    try:
        details = json.loads(ready_line.partition(" ")[2])
    except ValueError:
        return {}  # Older runners may omit the optional KIT_READY metadata.
    return details if isinstance(details, dict) else {}


@dataclass
class WakeResult:
    joined: bool
    state: str
    profile: str | None
    refused: str = ""
    mode: str = ""


class Broadcaster:
    def __init__(self, backlog: int = 1000, on_log: Callable[[str], None] | None = None):
        self.subscribers: set[asyncio.Queue] = set()
        self.logs: deque[str] = deque(maxlen=backlog)
        self.total_logs: int = 0
        self.on_log = on_log

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def clear_logs(self) -> None:
        self.logs.clear()
        self.total_logs = 0

    def logs_since(self, since: int) -> list[str]:
        if since <= 0:
            return list(self.logs)
        oldest_index = max(0, self.total_logs - len(self.logs))
        if since <= oldest_index:
            return list(self.logs)
        offset = since - oldest_index
        logs_list = list(self.logs)
        return logs_list[offset:] if offset < len(logs_list) else []

    def publish(self, kind: str, data: Any) -> None:
        if kind == "log":
            s = redact_secrets(str(data))
            data = s
            self.logs.append(s)
            self.total_logs += 1
            if self.on_log:
                try:
                    self.on_log(s)
                except Exception:
                    pass
        for q in list(self.subscribers):
            try:
                q.put_nowait((kind, data))
            except asyncio.QueueFull:
                pass  # slow client; it will resync from /_gate/status


class Session:
    def __init__(self, settings: Settings, profiles: dict[str, Profile], colab: ColabRunner,
                 clock: Callable[[], float] = time.time):
        self.settings, self.profiles, self.colab, self.clock = settings, profiles, colab, clock
        self.machine = Machine(clock=clock)
        self.lock = asyncio.Lock()
        self.state_file = Path(settings.state_dir) / "session.json"
        self.log_file = Path(settings.state_dir) / "session.log"
        self.gpu_specs_file = Path(settings.state_dir) / "gpu_specs.json"
        self.bus = Broadcaster(backlog=1000, on_log=self._append_log)
        self.ledger = Ledger.load(Path(settings.state_dir) / "cu_ledger.json")
        self.woken_by: str = ""
        self.woken_by_ip: str = ""
        self.last_activity = clock()
        self.client_conns: dict[str, int] = {}
        self.open_clients = 0
        self.clients_zero_since: float | None = None
        self.queue_busy = False
        self.queue_unknown = False
        self._unknown_since: float | None = None
        self._unknown_warning = False
        self._saved = False
        self.work_status: Callable[[], str] = lambda: ""
        self.confirm_idle: Callable[[], Awaitable[bool | None]] | None = None
        self.direct_submissions = 0
        self._restricted = ""
        self._stop_not_before = 0.0
        self.progress: dict[str, Any] = {}
        #: steps that run concurrently with the main one (e.g. ComfyUI booting during the download)
        self.parallel: dict[str, dict[str, Any]] = {}
        self.stage_durations: dict[str, dict[str, Any]] = {}
        self.workflows: list[str] | None = None
        self.active_session_name: str = settings.colab_session_name
        self.active_accelerator: str = ""
        self.active_high_mem: bool = False
        self.boot_started: float | None = None
        self.session_cu: float = 0.0
        self.standby_cu: float = 0.0
        self.live_consumption_rate: float | None = None
        self.eligible_gpus: list[str] = []
        self.gpu_specs: dict[str, str] = self._load_gpu_specs()
        self._hunt_seq: int = 0
        self._hunt_candidates: list[str] = []
        self._hunt_gpu_profiles: dict[str, str] = {}
        self._hunt_loop: bool = settings.colab_loop_until_allocated
        self._alloc_subtask: asyncio.Task | None = None
        self._subtask_aborted_by_user: bool = False
        self._had_ambiguous_alloc: bool = False
        self._adopt_lock = asyncio.Lock()
        self._adopted_vm_result: tuple[str, bool, str] | None = None
        self._web_probe_task: asyncio.Task | None = None
        self.hunt: dict[str, Any] = self._empty_hunt()
        self.hunt_history: deque[dict[str, Any]] = deque(maxlen=80)
        self._upgrade_seq: int = 0
        self._upgrade_candidates: list[str] = []
        self._upgrade_gpu_profiles: dict[str, str] = {}
        self._upgrade_task: asyncio.Task | None = None
        self._upgrade_subtask: asyncio.Task | None = None
        self._upgrade_subtask_aborted: bool = False
        self._upgrade_ambiguous_alloc: bool = False
        self._upgrade_hold_task: asyncio.Task | None = None
        self._upgrade_stop_task: asyncio.Task | None = None
        self._upgrade_on_demand: list[str] = []
        self._upgrade_pending_models: dict[str, list[str]] = {}
        self.upgrade: dict[str, Any] = self._empty_upgrade()
        self.upgrade_history: deque[dict[str, Any]] = deque(maxlen=80)
        self.event_hooks: list[Callable[[str, dict[str, Any]], Any]] = []
        self._task: asyncio.Task | None = None
        self._fetch_task: asyncio.Task | None = None
        self.on_demand: list[str] = []      # missing either the workflow itself or some weights
        self._pending_models: dict[str, list[str]] = {}  # installed HY graphs on this VM only
        self.fetching: list[str] = []
        self.fetch_error = ""
        self._runtime_pull_lock = asyncio.Lock()
        self._comfy_log_offset: int = 0
        self._watchdog_log_offset: int = 0
        self._last_kernel_diag_at: float = 0.0
        self._last_reported_crash_ts: float = 0.0
        self.runtime_telemetry: dict[str, Any] = {}
        self.last_backend_crash: dict[str, Any] | None = None
        self._last_accrual = clock()
        self.machine.listeners.append(self._on_state_event)

    def _reset_runtime_log_state(self) -> None:
        self._comfy_log_offset = 0
        self._watchdog_log_offset = 0
        self._last_kernel_diag_at = 0.0
        self._last_reported_crash_ts = 0.0
        self.runtime_telemetry = {}
        self.last_backend_crash = None

    def _sanitize_crash_record(self, crash: dict[str, Any], *, recovered: bool) -> dict[str, Any]:
        cleaned: dict[str, Any] = {
            "ts": crash.get("ts"),
            "reason": redact_secrets(str(crash.get("reason") or "")),
            "recovered": bool(recovered),
        }
        if "mem_avail_gb" in crash:
            cleaned["mem_avail_gb"] = crash["mem_avail_gb"]
        if "revive_attempt" in crash:
            cleaned["revive_attempt"] = crash["revive_attempt"]
        if isinstance(crash.get("tail"), list):
            cleaned["tail"] = [redact_secrets(str(ln)) for ln in crash["tail"][-12:]]
        return cleaned

    def publish_runtime_log(self, source: str, raw_line: str) -> None:
        clean = redact_secrets(str(raw_line or "").rstrip())
        if not clean:
            return
        src = source if source in ("comfyui", "watchdog", "system") else "system"
        # Strip redundant leading [watchdog] tag when source is already watchdog
        if src == "watchdog" and clean.startswith("[watchdog]"):
            clean = clean[len("[watchdog]"):].strip()
        ts_str = time.strftime("%H:%M:%S", time.localtime(self.clock()))
        self.bus.publish("log", f"[{ts_str}] [{src}] {clean}")

    async def pull_runtime_logs(self, proxy: Any, *, force_kernel_on_fail: bool = False) -> dict[str, Any]:
        """Pull incremental ComfyUI + watchdog logs over /kit/logs, falling back to Colab kernel on 502/down."""
        if self.machine.state != State.READY:
            return {"ok": False, "reason": "not_ready"}
        async with self._runtime_pull_lock:
            if self.machine.state != State.READY:
                return {"ok": False, "reason": "not_ready"}
            res = await proxy.pull_runtime_logs(self._comfy_log_offset, self._watchdog_log_offset)
            state_dirty = False
            if res.get("ok"):
                if isinstance(res.get("comfy_off"), int):
                    self._comfy_log_offset = res["comfy_off"]
                if isinstance(res.get("wd_off"), int):
                    self._watchdog_log_offset = res["wd_off"]
                for ln in res.get("comfy_lines") or []:
                    self.publish_runtime_log("comfyui", ln)
                for ln in res.get("watchdog_lines") or []:
                    self.publish_runtime_log("watchdog", ln)
                tel = res.get("telemetry")
                if isinstance(tel, dict) and tel:
                    new_tel = {**tel, "updated_at": round(self.clock(), 1)}
                    if any(self.runtime_telemetry.get(k) != tel.get(k) for k in tel):
                        state_dirty = True
                    self.runtime_telemetry = new_tel
                crash = res.get("last_crash")
                if isinstance(crash, dict) and crash.get("ts"):
                    new_crash = self._sanitize_crash_record(crash, recovered=True)
                    if self.last_backend_crash != new_crash:
                        self.last_backend_crash = new_crash
                        state_dirty = True
                elif self.last_backend_crash and not self.last_backend_crash.get("recovered"):
                    self.last_backend_crash = {**self.last_backend_crash, "recovered": True}
                    state_dirty = True
                if state_dirty:
                    self.bus.publish("state", self.status())
                return {"ok": True, "source": "http"}

            # Backend HTTP failed (e.g. 502 Bad Gateway while ComfyUI crashed) -> fall back to kernel inspection
            now = self.clock()
            can_kernel = hasattr(self.colab, "inspect_runtime_logs") and (
                force_kernel_on_fail or (now - self._last_kernel_diag_at >= 15.0)
            )
            if not can_kernel:
                return {"ok": False, "source": "http_failed", "status": res.get("status", 0)}

            self._last_kernel_diag_at = now
            active_name = self.active_session_name or self.settings.colab_session_name
            diag = await self.colab.inspect_runtime_logs(
                active_name, self._comfy_log_offset, self._watchdog_log_offset
            )
            if not isinstance(diag, dict) or not diag.get("ok"):
                return {"ok": False, "source": "kernel_failed"}

            if isinstance(diag.get("comfy_off"), int):
                self._comfy_log_offset = diag["comfy_off"]
            if isinstance(diag.get("wd_off"), int):
                self._watchdog_log_offset = diag["wd_off"]
            for ln in diag.get("comfy_lines") or []:
                self.publish_runtime_log("comfyui", ln)
            for ln in diag.get("watchdog_lines") or []:
                self.publish_runtime_log("watchdog", ln)
            tel = diag.get("telemetry")
            if isinstance(tel, dict) and tel:
                self.runtime_telemetry = {**tel, "updated_at": round(now, 1)}
                state_dirty = True

            comfy_alive = bool(diag.get("comfy_alive", True))
            crash = diag.get("last_crash")
            if isinstance(crash, dict) and crash.get("ts"):
                c_ts = float(crash.get("ts") or 0.0)
                self.last_backend_crash = self._sanitize_crash_record(crash, recovered=comfy_alive)
                state_dirty = True
                if c_ts > self._last_reported_crash_ts:
                    self._last_reported_crash_ts = c_ts
            elif not comfy_alive:
                synth_ts = round(now, 3)
                avail_txt = (
                    f"，当前可用系统内存 {self.runtime_telemetry['ram_avail_gb']} GB"
                    if "ram_avail_gb" in self.runtime_telemetry
                    else ""
                )
                reason = f"ComfyUI 进程已退出 (HTTP 502{avail_txt})"
                if not self.last_backend_crash or self.last_backend_crash.get("recovered"):
                    self.last_backend_crash = {
                        "ts": synth_ts,
                        "reason": reason,
                        "recovered": False,
                    }
                    self.publish_runtime_log(
                        "system",
                        f"ERROR 检测到 ComfyUI 后端进程异常退出 ({reason})，正在等待守护进程自动重启…",
                    )
                    state_dirty = True

            if state_dirty:
                self.bus.publish("state", self.status())
            return {"ok": True, "source": "kernel", "comfy_alive": comfy_alive}

    @staticmethod
    def _empty_hunt() -> dict[str, Any]:
        return {
            "active": False,
            "loop": True,
            "round": 0,
            "candidates": [],
            "gpu_profiles": {},
            "current_gpu": "",
            "attempt": 0,
            "retries": 0,
            "phase": "idle",
            "started_at": None,
            "attempt_started_at": None,
            "cooldown_until": None,
            "attempts_total": 0,
        }

    @staticmethod
    def _empty_upgrade() -> dict[str, Any]:
        return {
            "state": "idle",
            "session_name": "",
            "candidates": [],
            "gpu_profiles": {},
            "target_profile": "",
            "current_gpu": "",
            "allocated_gpu": "",
            "allocated_high_mem": False,
            "round": 0,
            "attempt": 0,
            "attempts_total": 0,
            "retries": 1,
            "phase": "idle",
            "started_at": None,
            "allocated_at": None,
            "ready_at": None,
            "hold_minutes": 10,
            "hold_expires_at": None,
            "extends_used": 0,
            "cooldown_until": None,
            "progress": {},
            "on_demand": [],
            "error": "",
        }

    def standby_session_name(self) -> str:
        base = self.settings.colab_session_name
        return f"{base}-alt" if self.active_session_name == base else base

    def all_managed_session_names(self) -> tuple[str, str]:
        base = self.settings.colab_session_name
        return (base, f"{base}-alt")

    def _load_gpu_specs(self) -> dict[str, str]:
        specs = dict(DEFAULT_GPU_VRAM)
        if self.gpu_specs_file.is_file():
            try:
                raw = json.loads(self.gpu_specs_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        ku = str(k or "").strip().upper()
                        if is_valid_gpu_tier(ku):
                            specs[ku] = str(v or "").strip()
            except Exception as e:
                log.warning("failed to read gpu_specs.json: %s", e)
        return specs

    def _save_gpu_specs(self) -> None:
        try:
            self.gpu_specs_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.gpu_specs_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.gpu_specs, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.gpu_specs_file)
        except Exception as e:
            log.warning("failed to save gpu_specs.json: %s", e)

    def allowed_accelerators(self) -> set[str]:
        return set(VALID_ACCELERATORS) | set(self.eligible_gpus) | set(self.gpu_specs.keys())

    def gpu_catalog(self) -> list[dict[str, Any]]:
        base_order = ["L4", "G4", "A100", "H100"]
        extras = [g for g in (*self.eligible_gpus, *self.gpu_specs.keys())
                  if g not in base_order and g != "T4"]
        ordered: list[str] = []
        for g in [*base_order, *extras, "T4"]:
            if g not in ordered:
                ordered.append(g)
        has_elig = bool(self.eligible_gpus)
        return [
            {
                "id": g,
                "name": g,
                "vram": self.gpu_specs.get(g, ""),
                "eligible": (g in self.eligible_gpus) if has_elig else True,
            }
            for g in ordered
        ]

    async def refresh_usage(self) -> dict[str, Any]:
        info: dict[str, Any] = {"balance": None, "consumption_rate": None, "eligible_gpus": []}
        try:
            if hasattr(self.colab, "usage_info"):
                res = await getattr(self.colab, "usage_info")()
                if isinstance(res, dict):
                    info.update(res)
            else:
                info["balance"] = await self.colab.ccu_info()
        except Exception as e:  # noqa: BLE001
            log.debug("refresh_usage failed: %s", e)
            return info

        changed = False
        bal = info.get("balance")
        if bal is not None and bal != self.ledger.balance:
            self.ledger.balance = float(bal)
            self.ledger.save()
            changed = True

        rate = info.get("consumption_rate")
        if rate is not None:
            rate_f = float(rate)
            if rate_f != self.live_consumption_rate:
                self.live_consumption_rate = rate_f
                changed = True

        elig = [str(g).strip().upper() for g in (info.get("eligible_gpus") or []) if is_valid_gpu_tier(str(g))]
        if elig and elig != self.eligible_gpus:
            self.eligible_gpus = elig
            specs_dirty = False
            for g in elig:
                if g not in self.gpu_specs:
                    self.gpu_specs[g] = DEFAULT_GPU_VRAM.get(g, "")
                    specs_dirty = True
            if specs_dirty:
                self._save_gpu_specs()
            changed = True

        if changed:
            self.bus.publish("state", self.status())
        return info

    def _emit_event(self, event_name: str, payload: dict[str, Any]) -> None:
        for hook in list(self.event_hooks):
            try:
                res = hook(event_name, payload)
                if inspect.isawaitable(res):
                    asyncio.create_task(res)
            except Exception:  # noqa: BLE001
                log.exception("event hook %s failed", event_name)

    def _on_state_event(self, ev: Event) -> None:
        now = self.clock()
        if ev.state != State.READY:
            self._reset_stop_timer()
        st = ev.state.value
        for k, v in self.stage_durations.items():
            if v.get("duration") is None:
                v["duration"] = round(max(0.1, now - v.get("start", now)), 1)
        if st in ("allocating", "installing", "downloading", "booting", "smoke_testing"):
            self.stage_durations[st] = {"start": now, "duration": None}
        elif ev.state == State.READY:
            self.clients_zero_since = now if self.open_clients == 0 else None
            self.touch()
            self._stop_not_before = now + stopper.COUNTDOWN_S
        self.persist()
        self.bus.publish("state", self.status())

    def _append_log(self, line: str) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(redact_secrets(line) + "\n")
        except Exception:
            pass

    def _archive_logs(self) -> None:
        history_dir = Path(self.settings.state_dir) / "history"
        try:
            history_dir.mkdir(parents=True, exist_ok=True)
            if self.log_file.is_file() and self.log_file.stat().st_size > 0:
                ts = int(self.clock())
                dest = history_dir / f"session-{ts}.log"
                shutil.copy2(self.log_file, dest)
            cutoff = self.clock() - 3 * 86400
            for p in history_dir.glob("session-*.log"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception as e:
            log.warning("log archive/cleanup failed: %s", e)

    # ── persistence ───────────────────────────────────────────────────────
    def persist(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self.machine.snapshot(), "workflows": self.workflows,
                                   "active_session_name": self.active_session_name,
                                   "active_accelerator": self.active_accelerator,
                                   "active_high_mem": self.active_high_mem,
                                   "session_cu": self.session_cu,
                                   "standby_cu": self.standby_cu,
                                   "woken_by": self.woken_by,
                                   "woken_by_ip": self.woken_by_ip,
                                   "last_activity": self.last_activity,
                                   "progress": self.progress,
                                   "stage_durations": self.stage_durations,
                                   "upgrade": self.upgrade}))
        tmp.replace(self.state_file)

    @staticmethod
    def _redact_nested(value: Any) -> Any:
        if isinstance(value, str):
            return redact_secrets(value)
        if isinstance(value, dict):
            return {k: Session._redact_nested(v) for k, v in value.items()}
        if isinstance(value, list):
            return [Session._redact_nested(v) for v in value]
        return value

    def restore(self) -> None:
        if self.state_file.is_file():
            try:
                d = json.loads(self.state_file.read_text())
            except Exception as e:
                log.warning("failed to parse state file %s: %s", self.state_file, e)
                d = {}
            try:
                st = State(d.get("state", "sleeping"))
            except ValueError:
                st = State.SLEEPING
            m = self.machine
            m.state, m.profile, m.reason = st, d.get("profile"), redact_secrets(str(d.get("reason", "") or ""))
            m.since, m.session_started = d.get("since", self.clock()), d.get("session_started")
            m.extends_used = int(d.get("extends_used", 0))
            m.extra_session_s = max(0.0, float(d.get("extra_session_s", 0.0) or 0.0))
            self.workflows = d.get("workflows")
            self._pending_models = {}
            saved_sess_name = str(d.get("active_session_name") or "").strip()
            self.active_session_name = saved_sess_name or self.settings.colab_session_name
            self.active_accelerator = str(d.get("active_accelerator") or "")
            if m.is_billing:
                self.on_demand = self._unverified_workflows(m.profile, [], self.active_accelerator)
            self.active_high_mem = bool(d.get("active_high_mem", False))
            self.session_cu = max(0.0, float(d.get("session_cu", 0.0) or 0.0))
            self.standby_cu = max(0.0, float(d.get("standby_cu", 0.0) or 0.0))
            self.woken_by = str(d.get("woken_by") or "")
            self.woken_by_ip = str(d.get("woken_by_ip") or "")
            self.last_activity = d.get("last_activity", self.clock())
            self._vm_booted_in_process = False
            self._vm_installed_profile = str(m.profile or "") if st == State.READY else ""
            if st == State.READY:
                # Reattach first. An expired pre-restart deadline must not skip the warning.
                self.queue_unknown = True
                if m.reason.startswith("auto:"):
                    self._restricted = m.reason.removeprefix("auto:")
            self.progress = self._redact_nested(d.get("progress") or {})
            self.stage_durations = d.get("stage_durations") or {}
            saved_upg = self._redact_nested(d.get("upgrade"))
            self._upgrade_pending_models = {}
            if isinstance(saved_upg, dict) and saved_upg.get("state") == "ready" and saved_upg.get("allocated_gpu"):
                self.upgrade = {**self._empty_upgrade(), **saved_upg}
                self._upgrade_on_demand = self._unverified_workflows(
                    self.upgrade.get("target_profile") or m.profile, list(self.upgrade.get("on_demand") or []),
                    self.upgrade["allocated_gpu"])
                self.upgrade["on_demand"] = list(self._upgrade_on_demand)
            else:
                self.upgrade = self._empty_upgrade()
                self._upgrade_on_demand = []
                self.standby_cu = 0.0
            if st == State.STOPPING:
                m.state = State.FAILED  # stop was interrupted; tick() will retry it
                m.reason = "stop interrupted by gate restart"
        if self.log_file.is_file():
            try:
                lines = self.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                self.bus.clear_logs()
                self.bus.total_logs = len(lines)
                maxlen = self.bus.logs.maxlen or 1000
                tail_lines = lines[-maxlen:]
                for line in redact_secrets("\n".join(tail_lines)).splitlines():
                    self.bus.logs.append(line)
            except Exception as e:
                log.warning("failed to restore logs from %s: %s", self.log_file, e)

    async def reconcile(self) -> None:
        """After restart or probe failure: verify Colab still has our active/standby VMs without racing switches."""
        if not self.machine.is_billing:
            return
        snap_active = self.active_session_name or self.settings.colab_session_name
        try:
            names = await self.colab.sessions()
        except ColabError as e:
            log.warning("reconcile failed: %s", e)
            return
        cur_active = self.active_session_name or self.settings.colab_session_name
        if cur_active != snap_active or self.upgrade.get("state") == "switching":
            # An upgrade cutover occurred while `sessions()` was in flight; skip acting on a stale snapshot
            return
        if snap_active not in names:
            if self.boot_task_running():
                # a VM that is still being allocated is not listed yet -- do not kill the boot
                return
            async with self.lock:
                live_active = self.active_session_name or self.settings.colab_session_name
                if (
                    self.machine.is_billing
                    and not self.boot_task_running()
                    and live_active == snap_active
                    and self.upgrade.get("state") != "switching"
                ):
                    self._force(State.SLEEPING, "VM gone (released outside the gate)")
        else:
            if not self.active_accelerator:
                detected, detected_hm = await self._detect_session_specs(snap_active)
                if detected and (self.active_session_name or self.settings.colab_session_name) == snap_active:
                    self.active_accelerator = detected
                    self.active_high_mem = detected_hm
                    self.on_demand = self._unverified_workflows(self.machine.profile, self.on_demand, detected)
                    self.persist()
            try:
                await self.colab.touch_heartbeat(snap_active)
            except Exception as e:
                log.warning("colab touch_heartbeat failed: %s", e)
            if self.machine.is_booting:
                # setup output stream is lost on restart; the VM keeps booting, readiness is probed via the tunnel
                self.bus.publish("log", "gate restarted during boot; re-attaching and probing backend")

        if self.upgrade.get("state") == "ready":
            upg_name = str(self.upgrade.get("session_name") or "")
            exp = self.upgrade.get("hold_expires_at")
            if not upg_name or upg_name not in names or (isinstance(exp, (int, float)) and self.clock() >= exp):
                await self.cancel_upgrade("upgrade standby VM expired or gone after restart")
            else:
                self._schedule_upgrade_hold_timer()
        else:
            orphans_to_stop: list[str] = []
            orphan_stop_task: asyncio.Task | None = None
            async with self.lock:
                live_active = self.active_session_name or self.settings.colab_session_name
                if (
                    live_active == snap_active
                    and self.upgrade.get("state") == "idle"
                    and not (self._upgrade_task and not self._upgrade_task.done())
                    and not (self._upgrade_stop_task and not self._upgrade_stop_task.done())
                ):
                    for cand_name in self.all_managed_session_names():
                        if cand_name != live_active and cand_name in names:
                            orphans_to_stop.append(cand_name)
                    if orphans_to_stop:
                        async def _stop_orphans(targets: list[str]) -> None:
                            for cname in targets:
                                log.info("reconcile: stopping orphaned standby session %s", cname)
                                try:
                                    await self._stop_session_reliably(cname)
                                except Exception as exc:  # noqa: BLE001
                                    log.warning("reconcile: failed stopping orphan standby %s: %s", cname, exc)

                        orphan_stop_task = asyncio.create_task(_stop_orphans(orphans_to_stop))
                        self._upgrade_stop_task = orphan_stop_task
            if orphan_stop_task is not None:
                await asyncio.shield(orphan_stop_task)

    def _force(self, st: State, reason: str) -> None:
        m = self.machine
        prev = m.state
        clean_reason = redact_secrets(reason)
        if st != State.READY or st == State.SLEEPING:
            if self._accrue():
                self.ledger.save()
        m.state, m.reason, m.since = st, clean_reason, self.clock()
        if st != State.READY:
            self._reset_stop_timer()
        if st != State.READY and (
            self.upgrade.get("state") != "idle"
            or (self._upgrade_task and not self._upgrade_task.done())
        ):
            if self._upgrade_hold_task and not self._upgrade_hold_task.done():
                self._upgrade_hold_task.cancel()
            self._upgrade_hold_task = None
            if self._upgrade_task and not self._upgrade_task.done() and self._upgrade_task is not asyncio.current_task():
                self._upgrade_task.cancel()
            self._upgrade_task = None
            upg_name = str(self.upgrade.get("session_name") or "")
            need_stop = bool(upg_name and (self.upgrade.get("allocated_gpu") or self._upgrade_ambiguous_alloc))
            self.upgrade = self._empty_upgrade()
            self._upgrade_gpu_profiles = {}
            self._upgrade_ambiguous_alloc = False
            self._upgrade_on_demand = []
            self._upgrade_pending_models = {}
            self.standby_cu = 0.0
            if need_stop:
                self.live_consumption_rate = None
                self._upgrade_stop_task = asyncio.create_task(self._stop_session_quietly(upg_name))
        if st == State.SLEEPING:
            m.session_started = None
            m.extra_session_s = 0.0
            self.on_demand, self._pending_models = [], {}
            self.boot_started = None
            self.active_accelerator = ""
            self.active_high_mem = False
            self._vm_installed_profile = ""
            self._vm_booted_in_process = False
            self.session_cu = 0.0
            self.standby_cu = 0.0
            self.woken_by = ""
            self.woken_by_ip = ""
            self._reset_runtime_log_state()
        self.persist()
        self.bus.publish("state", self.status())
        if prev != st:
            ev = Event(m.since, st, clean_reason)
            for fn in list(m.listeners):
                if fn != self._on_state_event:
                    fn(ev)

    def _cu_per_hour(self) -> float:
        dual_vm = bool(
            self.upgrade.get("state") in ("warming", "ready", "switching")
            and self.upgrade.get("allocated_gpu")
        )
        if not dual_vm and self.active_accelerator and self.live_consumption_rate is not None and self.live_consumption_rate > 0:
            return float(self.live_consumption_rate)
        return self.settings.cu_rate_for(self.active_accelerator, high_mem=self.active_high_mem)

    # ── public API ────────────────────────────────────────────────────────
    def status(self) -> dict:
        m = self.machine
        snap = self._snapshot()
        d = stopper.evaluate(self.settings.auto_stop, snap)
        now = self.clock()
        durs = {}
        for k, v in self.stage_durations.items():
            dur = v.get("duration")
            start = v.get("start", now)
            durs[k] = {
                "start": start,
                "duration": dur,
                "elapsed": dur if dur is not None else round(max(0.1, now - start), 1),
            }
        standby_rate = (
            self.settings.cu_rate_for(
                str(self.upgrade["allocated_gpu"]),
                high_mem=bool(self.upgrade.get("allocated_high_mem")),
            )
            if self.upgrade.get("state") in ("warming", "ready", "switching") and self.upgrade.get("allocated_gpu")
            else 0.0
        )
        acfg = self.settings.auto_stop
        return {
            **m.snapshot(),
            "accelerator": self.active_accelerator,
            "high_mem": self.active_high_mem,
            "vram": self.gpu_specs.get(self.active_accelerator, "") if self.active_accelerator else "",
            "woken_by": self.woken_by,
            "server_time": now,
            "busy": m.state not in (State.SLEEPING, State.READY, State.FAILED),
            "queue_busy": bool(snap.queue_busy or snap.work),
            "shutdown": {
                "phase": d.phase, "reason": d.trigger, "at": d.deadline,
                "saved": self._saved and d.deadline == self._stop_not_before,
                "restricted": bool(snap.restricted),
            } if d.phase else None,
            "progress": self.progress,
            "parallel": dict(self.parallel),
            "stage_durations": durs,
            "enable_smoke_test": self.settings.enable_smoke_test,
            "remaining_s": d.remaining_s,
            "session_limit_s": (
                stopper.session_limit_s(acfg, m.extends_used, m.extra_session_s)
                if m.session_started is not None and not snap.hunting
                else None
            ),
            "warn": d.warn,
            "failed_auto_stop_in_s": (
                round(max(0.0, d.remaining_s), 1)
                if m.state == State.FAILED and d.warn == "failed_countdown" and d.remaining_s is not None
                else None
            ),
            "can_extend": not snap.restricted and stopper.can_extend(acfg, m.extends_used),
            "auto_stop": {
                "idle_timeout_min": acfg.idle_timeout_min,
                "stop_on_page_close_min": acfg.stop_on_page_close_min,
                "max_session_hours": acfg.max_session_hours,
                "warn_before_min": acfg.warn_before_min,
                "daily_cu_budget": acfg.daily_cu_budget,
                "monthly_cu_budget": acfg.monthly_cu_budget,
            },
            "cu": {
                "session": round(self.session_cu, 4),
                "today": snap.cu_today,
                "month": snap.cu_month,
                "balance": self.ledger.balance,
                "per_hour": self._cu_per_hour(),
                "standby_per_hour": standby_rate,
                "live_rate": self.live_consumption_rate,
            },
            "gpus": self.gpu_catalog(),
            "eligible_gpus": list(self.eligible_gpus),
            "hunt": {**self.hunt, "history": list(self.hunt_history)},
            "upgrade": {
                **self.upgrade,
                "history": list(self.upgrade_history),
                "remaining_hold_s": (
                    max(0, int(round(float(self.upgrade["hold_expires_at"]) - now)))
                    if self.upgrade.get("state") == "ready" and self.upgrade.get("hold_expires_at") is not None
                    else None
                ),
            },
            "backend_url": self.settings.backend_url,
            "clients": self.open_clients,
            "default_view": self.settings.default_view,
            "models": {"on_demand": list(self.on_demand), "fetching": list(self.fetching),
                       "fetch_error": self.fetch_error},
            "telemetry": dict(self.runtime_telemetry),
            "last_crash": dict(self.last_backend_crash) if self.last_backend_crash else None,
        }

    def reload_profiles(self) -> dict[str, str]:
        """Re-read profiles from disk (bind-mounted, read-only) so edits apply on the next wake without a
        restart. Updates the shared dict in place; a profile that fails to load keeps its last good version."""
        from .profiles import load_all
        fresh, errors = load_all(self.settings.profiles, REPO_ROOT)
        for ref, err in errors.items():
            log.warning("profile reload failed for %s: %s (keeping last good)", ref, err)
        # new/changed profiles apply now; removing one from PROFILES needs a restart
        self.profiles.update(fresh)
        return errors

    def _normalize_accelerators(self, accelerator: str | None = None,
                                accelerators: list[str] | None = None) -> tuple[str | None, list[str] | None]:
        allowed = self.allowed_accelerators()
        req_list: list[str] | None = None
        if accelerators is not None:
            if not isinstance(accelerators, list) or not accelerators:
                raise ValueError("accelerators must be a non-empty list of GPU names")
            cleaned: list[str] = []
            for raw_g in accelerators:
                if not isinstance(raw_g, str):
                    raise ValueError("each accelerator must be a string")
                cand = raw_g.strip().upper()
                if not cand:
                    continue
                if cand not in allowed:
                    raise ValueError(f"accelerator must be one of {sorted(allowed)}, got {raw_g!r}")
                if cand not in cleaned:
                    cleaned.append(cand)
            if not cleaned:
                raise ValueError("at least one accelerator must be enabled")
            req_list = cleaned

        req_accel: str | None = None
        if accelerator is not None:
            cand = accelerator.strip().upper()
            if cand and cand != "AUTO":
                if cand not in allowed:
                    raise ValueError(f"accelerator must be one of {sorted(allowed)}, got {accelerator!r}")
                req_accel = cand
        return req_accel, req_list

    def _normalize_gpu_profiles(self, gpu_profiles: dict[str, str] | None) -> dict[str, str]:
        if gpu_profiles is None:
            return {}
        if not isinstance(gpu_profiles, dict):
            raise ValueError("gpu_profiles must be a mapping of GPU tier -> profile id")
        allowed = self.allowed_accelerators()
        cleaned: dict[str, str] = {}
        for raw_g, raw_pid in gpu_profiles.items():
            if not isinstance(raw_g, str) or (raw_pid is not None and not isinstance(raw_pid, str)):
                raise ValueError("gpu_profiles keys and values must be strings")
            gpu = raw_g.strip().upper()
            if not gpu:
                continue
            if gpu not in allowed:
                raise ValueError(f"accelerator must be one of {sorted(allowed)}, got {raw_g!r}")
            pid = (raw_pid or "").strip()
            if not pid:
                continue
            if pid not in self.profiles:
                raise KeyError(pid)
            cleaned[gpu] = pid
        return cleaned

    def _resolve_wake_candidates(
        self,
        profile: Profile,
        requested_accelerator: str | None,
        requested_accelerators: list[str] | None = None,
    ) -> list[str]:
        if requested_accelerators:
            return list(requested_accelerators)
        primary = requested_accelerator or profile.accelerator or self.settings.colab_accelerator
        out: list[str] = []
        for g in [primary, *profile.fallback_accelerators, *self.settings.colab_fallback_accelerators]:
            g_up = (g or "").strip().upper()
            if g_up and g_up not in out:
                out.append(g_up)
        return out

    async def _retire_setup_task(self) -> None:
        # FAILED and READY can be visible before the setup stream closes. Finish
        # its local reader before handing the same GPU to the next setup.
        previous = self._task
        if previous is not None and not previous.done() and previous is not asyncio.current_task():
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)

    async def wake(self, profile_id: str | None, by: str = "", ip: str = "",
                   workflows: list[str] | None = None, accelerator: str | None = None,
                   accelerators: list[str] | None = None,
                   loop_until_allocated: bool | None = None,
                   gpu_profiles: dict[str, str] | None = None,
                   *,
                   pre_adopted_vm: tuple[str, bool, str] | None = None) -> WakeResult:
        req_accel, req_list = self._normalize_accelerators(accelerator, accelerators)
        async with self.lock:
            if self.machine.state in (State.SLEEPING, State.FAILED):
                self.reload_profiles()
            m = self.machine
            if m.state not in (State.SLEEPING, State.FAILED):
                # someone already started it: join the in-flight / running session
                return WakeResult(True, m.state.value, m.profile)
            pid = profile_id or self.settings.default_profile
            if pid not in self.profiles:
                raise KeyError(pid)
            norm_gpu_profs = self._normalize_gpu_profiles(gpu_profiles)
            ok, why = stopper.admit_wake(self.settings.auto_stop, self.clock(), self.ledger.today(),
                                         self.ledger.month(), self.ledger.balance)
            if not ok:
                return WakeResult(False, m.state.value, m.profile, refused=why)
            kept_vm_prev_profile = ""
            if m.state == State.FAILED and pre_adopted_vm is None:
                fail_reason = (m.reason or "").lower()
                stop_interrupted = "stop interrupted" in fail_reason or fail_reason.startswith("stop failed:")
                if self.active_accelerator and not stop_interrupted:
                    # Keep the already-allocated GPU VM alive and retry setup in place instead of releasing it.
                    # Use the profile actually installed on the VM (not a failed in-place switch target).
                    pre_adopted_vm = (self.active_accelerator, self.active_high_mem, "")
                    kept_vm_prev_profile = getattr(self, "_vm_installed_profile", "") or m.profile or ""
                else:
                    await self._stop_locked("restart after failure")
            await self._retire_setup_task()
            self._archive_logs()
            self.bus.clear_logs()
            self._reset_runtime_log_state()
            self.log_file.unlink(missing_ok=True)
            self.stage_durations = {"allocating": {"start": self.clock(), "duration": None}}
            self.woken_by = by or ""
            self.woken_by_ip = ip or ""
            self.active_accelerator = ""
            self.active_high_mem = False
            self._vm_installed_profile = ""
            self._vm_booted_in_process = False
            self.session_cu = 0.0
            self.standby_cu = 0.0
            self._had_ambiguous_alloc = False
            self._adopted_vm_result = pre_adopted_vm
            self.live_consumption_rate = None
            self._last_accrual = self.clock()
            self._hunt_loop = (
                self.settings.colab_loop_until_allocated
                if loop_until_allocated is None
                else bool(loop_until_allocated)
            )
            init_cands = self._resolve_wake_candidates(self.profiles[pid], req_accel, req_list)
            self._hunt_candidates = list(init_cands)
            self._hunt_gpu_profiles = dict(norm_gpu_profs)
            self.hunt_history.clear()
            self.hunt = {
                **self._empty_hunt(),
                "active": True,
                "loop": self._hunt_loop,
                "candidates": list(init_cands),
                "gpu_profiles": dict(norm_gpu_profs),
                "started_at": self.clock(),
            }
            m.profile, self.workflows, self.progress = pid, workflows, {}
            self.parallel = {}
            m.to(State.ALLOCATING, f"wake by {by or ip or 'unknown'}")
            self.last_activity = self.clock()
            self.persist()
            self._task = asyncio.create_task(
                self._boot(
                    pid,
                    requested_accelerator=req_accel,
                    requested_accelerators=req_list,
                    kept_vm_prev_profile=kept_vm_prev_profile,
                )
            )
            return WakeResult(False, m.state.value, pid)

    async def update_hunt(self, accelerators: list[str] | None = None,
                          profile_id: str | None = None,
                          gpu_profiles: dict[str, str] | None = None) -> dict[str, Any]:
        """Hot-update candidate GPUs, default profile, and/or per-GPU profiles while waiting in State.ALLOCATING."""
        _, req_list = self._normalize_accelerators(None, accelerators) if accelerators is not None else (None, None)
        async with self.lock:
            if self.machine.state != State.ALLOCATING or self.active_accelerator:
                raise RuntimeError("not_allocating")
            if (profile_id is not None and profile_id != "") or gpu_profiles is not None:
                self.reload_profiles()
            if profile_id is not None and profile_id != "":
                if profile_id not in self.profiles:
                    raise KeyError(profile_id)
                if self.machine.profile != profile_id:
                    self.machine.profile = profile_id
                    self.bus.publish("log", f"target profile updated to '{profile_id}' while waiting for GPU")
            if gpu_profiles is not None:
                norm_gp = self._normalize_gpu_profiles(gpu_profiles)
                self._hunt_gpu_profiles = dict(norm_gp)
                self.hunt["gpu_profiles"] = dict(norm_gp)
            if req_list is not None:
                self._hunt_candidates = list(req_list)
                self.hunt["candidates"] = list(req_list)
                cur_gpu = self.hunt.get("current_gpu") or ""
                phase = self.hunt.get("phase") or ""
                should_abort_subtask = (
                    (cur_gpu and cur_gpu not in req_list)
                    or phase in ("cooldown", "retry_wait", "switching")
                )
                if should_abort_subtask and self._alloc_subtask and not self._alloc_subtask.done():
                    self._subtask_aborted_by_user = True
                    self._alloc_subtask.cancel()
            self.persist()
            self.bus.publish("state", self.status())
            return self.status()

    async def inspect_web_gpu(self) -> dict[str, Any]:
        """Read-only check for an unassigned browser-connected Colab GPU while sleeping/failed.

        Coalesces concurrent tab polls into a single in-flight probe so multiple open browser
        tabs or rapid focus events never spawn duplicate `colab_cli` subprocesses.
        """
        if self.machine.state not in (State.SLEEPING, State.FAILED):
            return {
                "available": False,
                "accelerator": "",
                "high_mem": False,
                "vram": "",
                "endpoint": "",
            }
        if self._web_probe_task is not None and not self._web_probe_task.done():
            return await asyncio.shield(self._web_probe_task)

        async def _do_probe() -> dict[str, Any]:
            name = self.active_session_name or self.settings.colab_session_name
            exclude_own = bool(
                self.machine.state == State.FAILED
                or self.active_accelerator
                or self._had_ambiguous_alloc
            )
            hit = await self._probe_unassigned_gpu(
                name, [], allow_any_gpu=True, dry_run=True, ignore_target_local=exclude_own
            )
            if hit is None or self.machine.state not in (State.SLEEPING, State.FAILED):
                return {
                    "available": False,
                    "accelerator": "",
                    "high_mem": False,
                    "vram": "",
                    "endpoint": "",
                }
            gpu, hm, ep = hit
            vram = self.gpu_specs.get(gpu) or DEFAULT_GPU_VRAM.get(gpu, "")
            return {
                "available": True,
                "accelerator": gpu,
                "high_mem": hm,
                "vram": vram,
                "endpoint": ep,
            }

        task = asyncio.create_task(_do_probe())
        self._web_probe_task = task

        def _clear_when_done(done_task: asyncio.Task) -> None:
            if self._web_probe_task is done_task:
                self._web_probe_task = None
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_clear_when_done)
        return await asyncio.shield(task)

    async def adopt_now(
        self,
        *,
        profile_id: str | None = None,
        by: str = "",
        ip: str = "",
        workflows: list[str] | None = None,
        gpu_profiles: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Immediately probe the Colab account for an unassigned (browser-connected) GPU VM and adopt it.

        Works directly from `State.SLEEPING` / `State.FAILED` (adopting & starting setup in one step,
        or returning `adopted=False` cleanly without entering a background hunt loop when no browser GPU
        is connected) as well as mid-hunt during `State.ALLOCATING`.
        """
        _boot_transitional = (
            State.INSTALLING, State.DOWNLOADING, State.BOOTING, State.SMOKE_TESTING,
        )
        cur_state = self.machine.state
        if cur_state in (State.SLEEPING, State.FAILED):
            self.reload_profiles()
            pid = (profile_id or "").strip() or self.settings.default_profile
            if pid not in self.profiles:
                raise KeyError(pid)
            norm_gpu_profs = self._normalize_gpu_profiles(gpu_profiles)
            ok, why = stopper.admit_wake(
                self.settings.auto_stop,
                self.clock(),
                self.ledger.today(),
                self.ledger.month(),
                self.ledger.balance,
            )
            if not ok:
                return {"adopted": False, "woke": False, "refused": why, "accelerator": "", "message": f"算力预算受限：{why}"}
            name = self.active_session_name or self.settings.colab_session_name
            cands = self._resolve_wake_candidates(self.profiles[pid], None, None)
            # In State.FAILED, verify a genuinely unassigned Web GPU exists BEFORE stopping the old failed
            # CLI session, and stop the old failed CLI session BEFORE writing the new Web GPU into `name`
            # so `_stop_locked()` never unassigns the newly adopted Web GPU!
            if self.machine.state == State.FAILED:
                peek = await self._probe_unassigned_gpu(
                    name, cands, allow_any_gpu=True, dry_run=True, ignore_target_local=True
                )
                if peek is None:
                    if self.machine.state in (State.SLEEPING, State.FAILED):
                        return {
                            "adopted": False,
                            "woke": False,
                            "accelerator": "",
                            "message": "暂未检测到网页端已连接的 GPU 显卡，请先在 Colab 网页右上角连接显卡",
                        }
                    if self.active_accelerator and self.machine.state in (State.ALLOCATING, *_boot_transitional):
                        return {
                            "adopted": True,
                            "already_allocated": True,
                            "woke": False,
                            "accelerator": self.active_accelerator,
                            "message": f"实例 {self.active_accelerator} 已分配，正在部署环境",
                        }
                    raise RuntimeError("not_allocating")
                async with self.lock:
                    if self.machine.state == State.FAILED:
                        await self._stop_locked("restart after failure before web adopt")
                if self.machine.state == State.FAILED:
                    return {
                        "adopted": False,
                        "woke": False,
                        "accelerator": "",
                        "message": f"释放前次失败实例未成功，请先点击关机或稍后重试（{self.machine.reason}）",
                    }
                if self.machine.state != State.SLEEPING:
                    if self.active_accelerator and self.machine.state in (State.ALLOCATING, *_boot_transitional):
                        return {
                            "adopted": True,
                            "already_allocated": True,
                            "woke": False,
                            "accelerator": self.active_accelerator,
                            "message": f"实例 {self.active_accelerator} 已分配，正在部署环境",
                        }
                    raise RuntimeError("not_allocating")
                name = self.active_session_name or self.settings.colab_session_name
            hit = await self._probe_unassigned_gpu(
                name, cands, allow_any_gpu=True, ignore_target_local=(cur_state == State.FAILED)
            )
            if hit is None:
                if self.machine.state in (State.SLEEPING, State.FAILED):
                    return {
                        "adopted": False,
                        "woke": False,
                        "accelerator": "",
                        "message": "暂未检测到网页端已连接的 GPU 显卡，请先在 Colab 网页右上角连接显卡",
                    }
                if self.active_accelerator and self.machine.state in (State.ALLOCATING, *_boot_transitional):
                    return {
                        "adopted": True,
                        "already_allocated": True,
                        "woke": False,
                        "accelerator": self.active_accelerator,
                        "message": f"实例 {self.active_accelerator} 已分配，正在部署环境",
                    }
                raise RuntimeError("not_allocating")
            gpu, hm, ep = hit
            wake_res = await self.wake(
                pid,
                by=by,
                ip=ip,
                workflows=workflows,
                gpu_profiles=norm_gpu_profs or None,
                pre_adopted_vm=(gpu, hm, ep),
            )
            if wake_res.refused:
                return {
                    "adopted": False,
                    "woke": False,
                    "refused": wake_res.refused,
                    "accelerator": "",
                    "message": f"唤醒被拒绝：{wake_res.refused}",
                }
            if wake_res.joined:
                # Another request woke the session concurrently while the probe was in flight
                if self.machine.state == State.ALLOCATING and not self.active_accelerator:
                    self._adopted_vm_result = (gpu, hm, ep)
                    if self._alloc_subtask and not self._alloc_subtask.done():
                        self._subtask_aborted_by_user = True
                        self._alloc_subtask.cancel()
                    await asyncio.sleep(0)
                    return {
                        "adopted": True,
                        "woke": False,
                        "accelerator": gpu,
                        "high_mem": hm,
                        "profile": self.machine.profile or wake_res.profile,
                        "message": f"已接管网页端 {gpu} 实例，正在部署环境",
                    }
                cur_acc = self.active_accelerator
                if cur_acc and self.machine.state in (State.ALLOCATING, *_boot_transitional):
                    return {
                        "adopted": True,
                        "already_allocated": True,
                        "woke": False,
                        "accelerator": cur_acc,
                        "profile": self.machine.profile or wake_res.profile,
                        "message": f"实例 {cur_acc} 已分配，正在部署环境",
                    }
                raise RuntimeError("not_allocating")
            await asyncio.sleep(0)
            return {
                "adopted": True,
                "woke": True,
                "accelerator": gpu,
                "high_mem": hm,
                "profile": self.machine.profile or wake_res.profile,
                "message": f"已接管网页端 {gpu} 实例，正在部署环境",
            }

        if cur_state != State.ALLOCATING:
            if self.active_accelerator and cur_state in _boot_transitional:
                return {
                    "adopted": True,
                    "already_allocated": True,
                    "woke": False,
                    "accelerator": self.active_accelerator,
                    "message": f"实例 {self.active_accelerator} 已分配，正在部署环境",
                }
            raise RuntimeError("not_allocating")
        if self.active_accelerator:
            return {
                "adopted": True,
                "already_allocated": True,
                "woke": False,
                "accelerator": self.active_accelerator,
                "message": f"实例 {self.active_accelerator} 已分配，正在部署环境",
            }
        name = self.active_session_name or self.settings.colab_session_name
        hit = await self._probe_unassigned_gpu(name, list(self._hunt_candidates), allow_any_gpu=True)
        if self.machine.state != State.ALLOCATING or self.active_accelerator:
            cur_acc = self.active_accelerator
            if cur_acc and self.machine.state in (State.ALLOCATING, *_boot_transitional):
                return {
                    "adopted": True,
                    "already_allocated": True,
                    "woke": False,
                    "accelerator": cur_acc,
                    "message": f"实例 {cur_acc} 已分配，正在部署环境",
                }
            raise RuntimeError("not_allocating")
        if hit is None:
            return {
                "adopted": False,
                "woke": False,
                "accelerator": "",
                "message": "暂未检测到网页端已连接的 GPU 显卡",
            }
        gpu, hm, ep = hit
        self._adopted_vm_result = (gpu, hm, ep)
        if self._alloc_subtask and not self._alloc_subtask.done():
            self._subtask_aborted_by_user = True
            self._alloc_subtask.cancel()
        await asyncio.sleep(0)
        return {
            "adopted": True,
            "woke": False,
            "accelerator": gpu,
            "high_mem": hm,
            "message": f"已接管网页端 {gpu} 实例，正在部署环境",
        }

    def can_stop(self, email: str = "", ip: str = "", is_owner: bool = False) -> bool:
        """Evaluate if the caller is authorized to stop this session."""
        if self.machine.state == State.SLEEPING:
            return False

        # 1. Configured super-admin / owner email can always stop
        if is_owner and email and email != "dev@localhost" and self.settings.owner_emails:
            if email.lower() in self.settings.owner_emails:
                return True

        # If owner-only control is enabled, non-owners cannot stop
        if self.settings.owner_only_control and not is_owner:
            return False

        # 2. Check if the caller is the initiator who woke the session
        # 2a. Match by authenticated user email
        if self.woken_by and email and email != "dev@localhost":
            if email.lower() == self.woken_by.lower():
                return True

        # 2b. Match by client IP address
        if self.woken_by_ip and ip:
            if ip.strip() == self.woken_by_ip.strip():
                return True

        # 3. Dev / unauthenticated mode fallback:
        # If caller has dev/general owner identity
        if is_owner and (not self.settings.owner_emails or email.lower() in self.settings.owner_emails):
            # If auth is disabled and we have an initiator IP recorded, enforce IP match
            if email == "dev@localhost" and self.woken_by_ip:
                return False
            return True

        # 4. Fallback if no initiator was recorded (e.g. legacy state)
        if not self.woken_by and not self.woken_by_ip:
            return is_owner or not self.settings.owner_emails

        return False

    async def stop(self, reason: str) -> None:
        async with self.lock:
            await self._stop_locked(reason)

    async def extend(self, add_minutes: int | None = None, *, idle_only: bool = False) -> bool:
        async with self.lock:
            if self.machine.state == State.READY and self.dispatch_restricted():
                return False
            if idle_only:
                if self.machine.state != State.READY:
                    return False
            elif add_minutes is not None:
                mins = int(add_minutes)
                if mins < 1 or mins > 2880:
                    raise ValueError("minutes must be between 1 and 2880")
                if not self.machine.is_billing or self.machine.session_started is None:
                    return False
                self._cover_overtime()
                self.machine.extra_session_s += mins * 60.0
            else:
                if not stopper.can_extend(self.settings.auto_stop, self.machine.extends_used):
                    return False
                self._cover_overtime()
                self.machine.extends_used += 1
            self.touch()
            self.persist()
            self.bus.publish("state", self.status())
            return True

    def _cover_overtime(self) -> None:
        # A manual extension after a protected overrun starts now, not in the past.
        m = self.machine
        if m.session_started is not None:
            limit = stopper.session_limit_s(self.settings.auto_stop, m.extends_used, m.extra_session_s)
            m.extra_session_s += max(0.0, self.clock() - m.session_started - limit)

    async def switch(self, profile_id: str, by: str = "", ip: str = "", *, cold: bool = False) -> WakeResult:
        """Hot-update target profile if queued in ALLOCATING; in-place hot switch if READY on an active GPU; else cold switch."""
        self.reload_profiles()
        if profile_id not in self.profiles:
            raise KeyError(profile_id)
        if self.machine.state == State.ALLOCATING and not self.active_accelerator:
            await self.update_hunt(profile_id=profile_id)
            return WakeResult(False, self.machine.state.value, profile_id, mode="hot_hunt")
        async with self.lock:
            m = self.machine
            if (
                m.state in (
                    State.SWITCHING, State.ALLOCATING, State.INSTALLING,
                    State.DOWNLOADING, State.BOOTING, State.SMOKE_TESTING, State.STOPPING,
                )
                or self.upgrade.get("state") == "switching"
            ):
                return WakeResult(False, m.state.value, m.profile, refused="switch_in_progress")
            if m.state == State.READY:
                if profile_id == m.profile:
                    return WakeResult(True, m.state.value, profile_id, mode="noop")
                if not cold and self.active_accelerator:
                    await self._retire_setup_task()
                    if self._fetch_task and not self._fetch_task.done():
                        self._fetch_task.cancel()
                    m.profile = profile_id
                    if self.upgrade.get("state") == "hunting":
                        self.upgrade["target_profile"] = profile_id
                    self.workflows = None
                    self.progress = {}
                    self.parallel = {}
                    self.stage_durations = {}
                    self.on_demand = []
                    self._pending_models = {}
                    self.fetching = []
                    self.fetch_error = ""
                    self._reset_runtime_log_state()
                    self.boot_started = self.clock()
                    m.to(State.SWITCHING, f"in-place switch to {profile_id} by {by or ip}")
                    self.persist()
                    self.bus.publish("log", f"in-place profile switch -> {profile_id} (keeping {self.active_accelerator})")
                    self._task = asyncio.create_task(self._switch_in_place(profile_id))
                    return WakeResult(False, m.state.value, profile_id, mode="in_place")
                m.to(State.SWITCHING, f"switch to {profile_id} by {by or ip}")
                await self._stop_locked(f"switch to {profile_id}")
        res = await self.wake(profile_id, by=by, ip=ip)
        return WakeResult(res.joined, res.state, res.profile, refused=res.refused, mode="cold")

    @staticmethod
    def _initial_on_demand_workflows(profile: Profile, plan: dict) -> list[str]:
        installed_wfs = {w.get("id") for w in (plan.get("workflows") or []) if isinstance(w, dict)}
        pending = set(plan.get("on_demand") or {})
        for w in profile.workflows.values():
            if w.id not in installed_wfs:
                pending.add(w.id)
        return sorted(pending)

    def _unverified_workflows(self, profile_id: str | None, pending: list[str],
                              accelerator: str | None = None) -> list[str]:
        # Restarts lose the installation record, and a reused VM skips setup.
        # Re-fetch the graph when selected. The downloader skips existing weights.
        profile = self.profiles.get(profile_id or "")
        if not profile:
            return pending
        unknown = set(hunyuan.catalog(profile))
        if profile.app_default == "hy15-720p-t2v":
            unknown.discard(profile.app_default)  # Only the historical default predates the mode selector.
        # Both image editions and the new video graphs need an installation
        # marker. Older graphs can have all their weights but lack this marker.
        enhancers = h3.catalog(profile, accelerator)
        unknown.update(enhancers)
        if profile.family == h3.IMAGE_FAMILY:
            unknown.update(
                w.id for w in profile.workflows.values()
                if h3.uses_multi_ref_edit(w.id, w.app_inputs)
            )
        if profile.family == h3.VIDEO_FAMILY:
            if enhancers:
                # Mixed presets can omit any legacy graph except the default at
                # boot. Neither a restart nor a reused VM proves it was installed.
                unknown.update(wid for wid in profile.workflows if wid != profile.app_default)
            pending = [wid for wid in pending if wid != h3.FETCH_ID]
            if any(enhancers.values()):
                unknown.add(h3.FETCH_ID)
        return sorted(set(pending) | unknown) if unknown else pending

    @staticmethod
    def _pending_hy15_models(plan: dict) -> dict[str, list[str]]:
        return {w["id"]: plan["on_demand"][w["id"]] for w in plan["workflows"]
                if w.get("hy15") and w["id"] in plan["on_demand"]}

    def _begin_workflow_downloads(self, profile: Profile, plan: dict) -> None:
        self.on_demand = self._initial_on_demand_workflows(profile, plan)
        self._pending_models = self._pending_hy15_models(plan)
        self.fetching, self.fetch_error = [], ""

    def _mark_fetched(self, workflow_ids: list[str]) -> None:
        ready = set(workflow_ids)
        profile = self.profiles.get(self.machine.profile or "") if self._pending_models else None
        if profile:
            available = {m.id for wid in ready & hunyuan.catalog(profile, self.active_accelerator).keys()
                         for m in profile.models_for([wid], self.active_accelerator)}
            # Only graphs installed by this VM's plan can share a successful fetch.
            # A graph omitted at wake still needs its JSON, even with identical models.
            for wid, missing in list(self._pending_models.items()):
                remaining = [mid for mid in missing if mid not in available]
                if remaining and wid not in ready:
                    self._pending_models[wid] = remaining
                else:
                    del self._pending_models[wid]
                    ready.add(wid)
        self.on_demand = [wid for wid in self.on_demand if wid not in ready]

    _upload_retry_base_s: float = 2.0

    async def _upload_reliably(self, name: str, src: str, dst: str, *, label: str = "upload") -> None:
        for attempt in range(1, 4):
            try:
                await self.colab.upload(name, src, dst)
                return
            except Exception as exc:  # noqa: BLE001
                retryable = is_retryable_upload_error(exc)
                if attempt >= 3 or not retryable:
                    raise
                delay = float(attempt * self._upload_retry_base_s)
                self.bus.publish(
                    "log",
                    f"Colab {label} transient network timeout/reset ({clip_redacted(redact_secrets(str(exc)), 180)}); "
                    f"retrying ({attempt}/3) in {delay:.0f}s …",
                )
                await asyncio.sleep(delay)

    async def _switch_in_place(self, profile_id: str) -> None:
        name = self.active_session_name or self.settings.colab_session_name
        gpu = self.active_accelerator or self.profiles[profile_id].accelerator
        try:
            profile = self.profiles[profile_id]
            plan = build_plan(
                profile,
                self.settings,
                self.workflows,
                actual_accelerator=gpu,
                in_place_switch=True,
            )
            self._begin_workflow_downloads(profile, plan)
            tgz = self._kit_tarball(plan)
            try:
                await self._upload_reliably(name, tgz, "/content/kit.tgz", label="switch upload")
            finally:
                Path(tgz).unlink(missing_ok=True)
            if not await self.colab.wait_for_kernel(name):
                raise ColabError("kernel did not become ready after upload")
            timeout = self.settings.auto_stop.boot_timeout_min * 60
            for attempt in range(1, 4):
                try:
                    async for line in self.colab.exec_stream(name, self._bootstrap_code(), min(timeout, 900)):
                        self.handle_line(line)
                    break
                except ColabError as ce:
                    if self.machine.state not in (State.READY, State.FAILED) and attempt < 3 and not self.progress.get("stage"):
                        self.bus.publish("log", f"Colab kernel connection reset during switch; retrying ({attempt}/3) in 3s …")
                        await asyncio.sleep(3)
                        continue
                    raise
            if self.machine.state not in (State.READY, State.FAILED):
                self.machine.to(State.FAILED, "in-place switch ended without KIT_READY")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            clean_err = redact_secrets(str(e))
            log.warning("in-place switch failed: %s", clean_err)
            self.bus.publish("log", f"switch error: {clean_err}")
            if self.machine.state not in (State.FAILED, State.STOPPING, State.SLEEPING):
                self.machine.to(State.FAILED, clip_redacted(clean_err, 300))
        finally:
            self.persist()
            self.bus.publish("state", self.status())

    async def fetch(self, workflow_ids: list[str]) -> str:
        """Download the models of extra workflows onto the running VM (on demand). Returns '' or a refusal."""
        m = self.machine
        if m.state != State.READY or not m.profile:
            return "not_ready"
        if self._fetch_task and not self._fetch_task.done():
            return "fetch_in_progress"
        if self.dispatch_restricted():
            return "shutdown_restricted"
        try:
            plan = build_fetch_plan(
                self.profiles[m.profile],
                self.settings,
                list(workflow_ids),
                actual_accelerator=self.active_accelerator or None,
            )
        except ValueError:
            return "unknown_workflow"
        self.fetching, self.fetch_error = list(workflow_ids), ""
        total_bytes = int(sum((m.get("size_gb") or 0) * (1024 ** 3) for m in (plan.get("models") or [])))
        self.progress["download"] = {
            "bytes_done": 0,
            "bytes_total": total_bytes,
            "bytes_per_s": 0,
            "eta_s": 0,
            "files_done": 0,
            "files_total": len(plan.get("models") or []),
        }
        self.bus.publish("state", self.status())
        self.bus.publish("progress", self.progress)
        self._fetch_task = asyncio.create_task(self._fetch(plan))
        return ""

    async def _fetch(self, plan: dict) -> None:
        name = self.active_session_name or self.settings.colab_session_name
        fd = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        saw_fetched = False
        try:
            try:
                json.dump(plan, fd)
            finally:
                fd.close()
            await self._upload_reliably(name, fd.name, "/content/kit/fetch-plan.json", label="fetch plan upload")
            hf_tok = read_secret_file(self.settings.hf_token_file)
            hf_inject = (
                f"os.environ.update(json.loads({json.dumps(json.dumps({'HF_TOKEN': hf_tok}))}))\n"
                if hf_tok
                else "os.environ.pop('HF_TOKEN', None)\n"
            )
            h3_fetch = plan.get("h3_video_adapter") or plan.get("h3_image_adapter") or plan.get("h3_enhancer")
            hy15_fetch = any(w.get("hy15") for w in plan["workflows"])
            needs_fresh_setup = bool(
                not getattr(self, "_vm_booted_in_process", True)
                or plan.get("custom_nodes")
                or any(m.get("gated") for m in (plan.get("models") or []))
            )
            if h3_fetch or hy15_fetch:
                # An older live VM can report KIT_FETCHED without applying the new
                # settings. Run just this fetch with the matching installer.
                runner = "/content/kit/colab/fetch-h3.py" if h3_fetch else "/content/kit/colab/fetch-hy15.py"
                await self._upload_reliably(name, str(COLAB_DIR / "setup.py"), runner, label="fetch installer upload")
                code = (
                    "import os, json, runpy\n"
                    f"{hf_inject}"
                    "_kit_prev_plan = os.environ.get('KIT_PLAN')\n"
                    "try:\n"
                    "    os.environ['KIT_PLAN'] = '/content/kit/fetch-plan.json'\n"
                    f"    _kit = runpy.run_path('{runner}', run_name='__main__'); del _kit\n"
                    "finally:\n"
                    "    if _kit_prev_plan is None: os.environ.pop('KIT_PLAN', None)\n"
                    "    else: os.environ['KIT_PLAN'] = _kit_prev_plan\n"
                    "    del _kit_prev_plan\n"
                )
            else:
                if needs_fresh_setup:
                    await self._upload_reliably(
                        name, str(COLAB_DIR / "setup.py"), "/content/kit/colab/setup.py", label="fetch installer upload"
                    )
                    self._vm_booted_in_process = True
                code = (
                    "import os, json, runpy\n"
                    f"{hf_inject}"
                    "_kit_prev_plan = os.environ.get('KIT_PLAN')\n"
                    "try:\n"
                    "    os.environ['KIT_PLAN'] = '/content/kit/fetch-plan.json'\n"
                    "    _kit = runpy.run_path('/content/kit/colab/setup.py', run_name='__main__'); del _kit\n"
                    "finally:\n"
                    "    if _kit_prev_plan is None: os.environ.pop('KIT_PLAN', None)\n"
                    "    else: os.environ['KIT_PLAN'] = _kit_prev_plan\n"
                    "    del _kit_prev_plan\n"
                )
            async for line in self.colab.exec_stream(name, code, self.settings.auto_stop.boot_timeout_min * 60):
                clean = redact_secrets(line)
                if clean.startswith("KIT_FETCHED"):
                    saw_fetched = True
                self.handle_line(line)
            if not saw_fetched and not self.fetch_error:
                self.fetch_error = "fetch ended without KIT_FETCHED"
            elif h3_fetch and not self.fetch_error and set(self.fetching) & set(self.on_demand):
                self.fetch_error = "未收到所选内容的下载完成确认，请重试。"
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.fetch_error = clip_redacted(redact_secrets(str(e)), 300)
        finally:
            Path(fd.name).unlink(missing_ok=True)
            self.fetching = []
            self.work_finished(saved=False)

    def touch(self) -> None:
        self.last_activity = self.clock()

    def _reset_stop_timer(self) -> None:
        self._restricted = ""
        self._stop_not_before = 0.0
        self.queue_busy = self.queue_unknown = False
        self.direct_submissions = 0
        self._unknown_since = None
        self._unknown_warning = False
        self._saved = False

    def dispatch_restricted(self) -> str:
        """Check usage at dispatch too: a short job can finish between billing ticks."""
        if self.machine.state == State.READY and not self._restricted:
            self._accrue()
            now = self.clock()
            self._restricted = stopper.admit_wake(
                self.settings.auto_stop, now, self.ledger.today(now), self.ledger.month(now), self.ledger.balance
            )[1]
            if self._restricted:
                # Latch for the rest of this session. A day boundary must not
                # dispatch the next job before the agreed shutdown.
                self.ledger.save()
                self.machine.reason = "auto:" + self._restricted
                self.persist()
                self._saved = self._saved and self._stop_not_before >= now
                self._stop_not_before = now + stopper.COUNTDOWN_S
                self.bus.publish("state", self.status())
        return self._restricted

    def work_finished(self, *, saved: bool | None = None) -> None:
        if self.machine.state == State.READY:
            self.touch()
            if saved is not None:
                self._saved = saved
            self._stop_not_before = self.clock() + stopper.COUNTDOWN_S
            self.bus.publish("state", self.status())

    def observe_queue(self, busy: bool | None) -> None:
        if self.machine.state != State.READY:
            return
        was_busy, unknown = self.queue_busy, self.queue_unknown
        self.queue_unknown = busy is None
        if busy is None:
            if self._unknown_since is None:
                self._unknown_since = self.clock()
        else:
            self._unknown_since = None
            self._unknown_warning = False
        self.queue_busy = busy is True
        if busy is False and (was_busy or unknown):
            if was_busy:
                self.work_finished()
                return
            # Do not renew the idle period on probe failures alone.
            self._stop_not_before = self.clock() + stopper.COUNTDOWN_S
        if (was_busy, unknown) != (self.queue_busy, self.queue_unknown):
            self.bus.publish("state", self.status())

    def client_opened(self, cid: str = "") -> None:
        key = (cid or "").strip() or "default"
        self.client_conns[key] = self.client_conns.get(key, 0) + 1
        self.open_clients = len(self.client_conns)
        self.clients_zero_since = None
        self.bus.publish("state", self.status())

    def client_closed(self, cid: str = "") -> None:
        key = (cid or "").strip() or "default"
        if key in self.client_conns:
            self.client_conns[key] -= 1
            if self.client_conns[key] <= 0:
                self.client_conns.pop(key, None)
        self.open_clients = len(self.client_conns)
        if self.open_clients == 0:
            self.clients_zero_since = self.clock()
        self.bus.publish("state", self.status())

    # ── internals ─────────────────────────────────────────────────────────
    async def _stop_locked(self, reason: str) -> None:
        m = self.machine
        if m.state == State.SLEEPING:
            return
        if self._task and not self._task.done() and self._task is not asyncio.current_task():
            self._task.cancel()
        self._accrue()  # bill up to now while still in a billing state
        if m.state != State.STOPPING:
            if not m.can(State.STOPPING):
                m.to(State.FAILED, reason)
            m.to(State.STOPPING, reason)
        # Stop dispatch before the first await, including standby cleanup.
        await self._cancel_upgrade_internal("primary session stopped")
        self.persist()
        active_name = self.active_session_name or self.settings.colab_session_name
        # An unassigned hunt has no machine to stop. Ambiguous allocations
        # still require cleanup even if the model name is unavailable.
        need_remote_stop = bool(self.active_accelerator or self._had_ambiguous_alloc)
        if need_remote_stop:
            try:
                await self.colab.stop(active_name)
            except ColabError as e:
                msg = str(e).lower()
                if any(k in msg for k in ("not found", "no such", "404", "unknown", "already")):
                    log.info("colab stop %s: instance already gone (%s)", active_name, e)
                elif not self.active_accelerator and is_transient_network_error(e):
                    log.warning("colab stop %s hit transient network error while unallocated (%s); sleeping cleanly",
                                active_name, e)
                else:
                    if is_transient_network_error(e):
                        await asyncio.sleep(2.0)
                        try:
                            await self.colab.stop(active_name)
                        except ColabError as retry_err:
                            retry_msg = str(retry_err).lower()
                            if not any(k in retry_msg for k in ("not found", "no such", "404", "unknown", "already")):
                                self.bus.publish("log", f"stop error: {retry_err}")
                                m.to(State.FAILED, f"stop failed: {retry_err}")
                                self.persist()
                                return
                    else:
                        self.bus.publish("log", f"stop error: {e}")
                        m.to(State.FAILED, f"stop failed: {e}")
                        self.persist()
                        return
        m.to(State.SLEEPING, reason)
        self.active_accelerator = ""
        self.active_high_mem = False
        self.session_cu = 0.0
        self.standby_cu = 0.0
        self._had_ambiguous_alloc = False
        self._adopted_vm_result = None
        self._hunt_candidates = []
        self.live_consumption_rate = None
        self.hunt = self._empty_hunt()
        self.woken_by = ""
        self.woken_by_ip = ""
        self.progress = {}
        self.parallel = {}
        self.on_demand, self.fetching = [], []
        self._pending_models = {}
        self._reset_runtime_log_state()
        if self._fetch_task and not self._fetch_task.done():
            self._fetch_task.cancel()
        self.persist()
        self.ledger.save()

    def _accrue(self) -> bool:
        now = self.clock()
        dt_h = max(0.0, (now - self._last_accrual) / 3600.0)
        changed = False
        if self.machine.is_billing and not (
            self.machine.state in (State.ALLOCATING, State.FAILED) and not self.active_accelerator
        ):
            active_delta = dt_h * self._cu_per_hour()
            if active_delta > 0:
                self.ledger.add(active_delta, now)
                self.session_cu += active_delta
                changed = True
        if self.upgrade.get("state") in ("warming", "ready", "switching") and self.upgrade.get("allocated_gpu"):
            upg_rate = self.settings.cu_rate_for(
                str(self.upgrade["allocated_gpu"]),
                high_mem=bool(self.upgrade.get("allocated_high_mem")),
            )
            upg_delta = dt_h * upg_rate
            if upg_delta > 0:
                self.ledger.add(upg_delta, now)
                self.standby_cu += upg_delta
                changed = True
        self._last_accrual = now
        return changed

    def _snapshot(self) -> stopper.Snapshot:
        m = self.machine
        is_hunting = bool(m.state == State.ALLOCATING and not self.active_accelerator and self.hunt.get("active"))
        fail_reason = (m.reason or "").lower()
        stop_interrupted = m.state == State.FAILED and (
            "stop interrupted" in fail_reason or fail_reason.startswith("stop failed:")
        )
        now = self.clock()
        today, month = self.ledger.today(now), self.ledger.month(now)
        work, restricted = "", ""
        if m.state == State.READY:
            work = "running" if self.fetching else self.work_status()
            if self.direct_submissions or (self.queue_busy and not self.settings.queue_intercept_enabled and not work):
                work = "direct"
            restricted = self._restricted or stopper.admit_wake(
                self.settings.auto_stop, now, today, month, self.ledger.balance
            )[1]
        return stopper.Snapshot(
            now=now, state=m.state, state_since=m.since, session_started=m.session_started,
            last_activity=self.last_activity, queue_busy=self.queue_busy, open_clients=self.open_clients,
            clients_zero_since=self.clients_zero_since, extends_used=m.extends_used,
            cu_today=today, cu_month=month, cu_balance=self.ledger.balance,
            work=work, queue_unknown=self.queue_unknown or bool(restricted and not self._restricted),
            unknown_since=self._unknown_since, restricted=restricted, not_before=self._stop_not_before,
            hunting=is_hunting, extra_session_s=m.extra_session_s, boot_started=self.boot_started,
            has_active_vm=bool(self.active_accelerator), stop_interrupted=stop_interrupted)

    async def tick(self) -> stopper.Decision:
        accrued = self._accrue()
        self.ledger.save()
        if accrued:
            self.persist()
        await self._expire_upgrade_if_due(wait=False)
        self.dispatch_restricted()
        d = stopper.evaluate(self.settings.auto_stop, self._snapshot())
        if d.trigger == "unconfirmed" and not self._unknown_warning:
            # Start the full minute on the first broadcast, not an earlier poll boundary.
            self._unknown_warning = True
            self._stop_not_before = self.clock() + stopper.COUNTDOWN_S
            d = stopper.evaluate(self.settings.auto_stop, self._snapshot())
        if d.stop:
            m = self.machine
            identity = (m.state, m.since, self.active_session_name)
            if m.state == State.READY and self.confirm_idle:
                busy = await self.confirm_idle()
                if identity == (m.state, m.since, self.active_session_name):
                    self.observe_queue(busy)
            async with self.lock:
                if identity != (m.state, m.since, self.active_session_name):
                    return stopper.Decision(False)
                # A job, user extension or page reconnect may have arrived during I/O.
                self.dispatch_restricted()
                d = stopper.evaluate(self.settings.auto_stop, self._snapshot())
                if d.stop:
                    self.bus.publish("log", f"auto-stop: {d.reason}")
                    await self._stop_locked(f"auto:{d.reason}")
        elif d.warn:
            self.bus.publish("warn", {"warn": d.warn, "remaining_s": d.remaining_s})
        if self.machine.state == State.READY:
            self.bus.publish("state", self.status())
        return d

    def _kit_tarball(self, plan: dict) -> str:
        fd = tempfile.NamedTemporaryFile(suffix=".tgz", delete=False)
        with tarfile.open(fileobj=fd, mode="w:gz") as tar:
            tar.add(COLAB_DIR, arcname="colab",
                    filter=lambda ti: None if "__pycache__" in ti.name else ti)
            data = json.dumps(plan).encode()
            info = tarfile.TarInfo("plan.json")
            info.size = len(data)
            import io
            tar.addfile(info, io.BytesIO(data))
        fd.close()
        return fd.name

    def _bootstrap_code(self) -> str:
        secrets = {}
        tok = read_secret_file(self.settings.cf_tunnel_token_file)
        if tok:
            secrets["CF_TUNNEL_TOKEN"] = tok
        hf = read_secret_file(self.settings.hf_token_file)
        if hf:
            secrets["HF_TOKEN"] = hf
        # secrets travel on stdin only and live in the kernel's memory
        return (
            "import os, json, runpy, subprocess\n"
            "subprocess.run(['bash','-lc','rm -rf /content/kit && mkdir -p /content/kit && "
            "tar -xzf /content/kit.tgz -C /content/kit'], check=True)\n"
            f"os.environ.update(json.loads({json.dumps(json.dumps(secrets))}))\n"
            "os.environ['KIT_PLAN']='/content/kit/plan.json'\n"
            # pass the download tuning through the kernel env: setup.py reads these directly,
            # so they work even if the plan json on the VM is an older shape
            f"os.environ['KIT_MODEL_STORE']={json.dumps(self.settings.model_store)}\n"
            f"os.environ['KIT_DL_CONNS']={json.dumps(str(self.settings.download_connections))}\n"
            # assign the result: a bare expression would make IPython pretty-print setup.py's globals
            "_kit = runpy.run_path('/content/kit/colab/setup.py', run_name='__main__'); del _kit\n"
        )

    def handle_line(self, line: str) -> None:
        """Parse setup.py protocol lines; everything is also forwarded as a log line."""
        clean = redact_secrets(line)
        if clean.startswith("KIT_KEEPALIVE"):
            return  # keepalive ping to prevent Colab idle reaper; don't flood logs
        self.bus.publish("log", clean)
        vram_hit = parse_nvidia_smi_vram(clean)
        if vram_hit:
            tier, vram_lbl = vram_hit
            if self.gpu_specs.get(tier) != vram_lbl:
                self.gpu_specs[tier] = vram_lbl
                self._save_gpu_specs()
                self.bus.publish("state", self.status())
        parts = clean.split(" ", 3)
        if clean.startswith("KIT_STAGE ") and len(parts) >= 3:
            self.machine.on_stage(parts[1], parts[2])
            self.progress["stage"] = parts[1]
            if parts[2] == "done" and len(parts) >= 4:
                try:
                    dur = float(parts[3])
                    smap = {"bootstrap": "installing", "deps": "installing", "download": "downloading",
                            "comfy_boot": "booting", "smoke": "smoke_testing"}
                    gk = smap.get(parts[1])
                    if gk and gk in self.stage_durations:
                        # bootstrap and deps both map to "installing": accumulate instead of
                        # overwriting, so the UI shows the real install time
                        prev = self.stage_durations[gk].get("duration", 0.0) or 0.0
                        self.stage_durations[gk]["duration"] = round(prev + dur, 1)
                except ValueError:
                    pass
        elif clean.startswith("KIT_PARALLEL ") and len(parts) >= 3:
            name, what = parts[1], parts[2]
            info: dict[str, Any] = {"state": "running" if what == "start" else "done"}
            if what == "start":
                info["start"] = self.clock()
            elif len(parts) >= 4:
                try:
                    info["duration"] = round(float(parts[3]), 1)
                except ValueError:
                    pass
            self.parallel[name] = info
            self.bus.publish("state", self.status())
        elif clean.startswith("KIT_PROGRESS ") and len(parts) >= 3:
            try:
                self.progress[parts[1]] = json.loads(clean.split(" ", 2)[2])
            except ValueError:
                pass
            self.bus.publish("progress", self.progress)
        elif clean.startswith(("KIT_FETCHED", "KIT_FETCH_FAILED")):
            try:
                d = json.loads(clean.split(" ", 1)[1])
            except (IndexError, ValueError):
                d = {}
            if clean.startswith("KIT_FETCHED"):
                self._mark_fetched(d.get("workflows") or [])
            else:
                self.fetch_error = str(d.get("error", "fetch failed"))
            self.bus.publish("state", self.status())
        elif clean.startswith("KIT_READY"):
            if self.machine.state != State.READY and self.machine.can(State.READY):
                details = _ready_details(clean)
                if details.get("reused") is True:
                    self.on_demand = self._unverified_workflows(
                        self.machine.profile, self.on_demand, self.active_accelerator)
                    self._pending_models = {}
                elif details.get("h3_enhancer_ready") is True:
                    self._mark_fetched([h3.FETCH_ID])
                self.clients_zero_since = self.clock() if self.open_clients == 0 else None
                self.boot_started = None
                self._vm_installed_profile = self.machine.profile or ""
                self._vm_booted_in_process = True
                self.touch()
                self.machine.to(State.READY, "ComfyUI ready")
                prof_obj = self.profiles.get(self.machine.profile or "")
                self._emit_event("ready", {
                    "profile": self.machine.profile or "",
                    "profile_title": prof_obj.title if prof_obj else (self.machine.profile or ""),
                    "accelerator": self.active_accelerator,
                })
        elif clean.startswith("KIT_FAILED"):
            raw_detail = clean[len("KIT_FAILED"):].strip()
            capped = clip_redacted(redact_secrets(raw_detail), 300) if raw_detail else ""
            if self.machine.state not in (State.FAILED, State.STOPPING, State.SLEEPING):
                self.machine.to(State.FAILED, capped or "setup failed")
                return
            if (
                capped
                and self.machine.state == State.FAILED
                and re.fullmatch(r"stage \S+ failed", self.machine.reason or "")
                and capped != self.machine.reason
            ):
                # `KIT_STAGE <stage> fail` immediately precedes `KIT_FAILED stage=<stage> error=...`
                # in the same setup stream; replace the generic placeholder and sync history/listeners.
                self.machine.refine_reason(capped)
                return
        self.persist()

    async def _detect_session_specs(self, name: str) -> tuple[str, bool]:
        if not hasattr(self.colab, "session_details"):
            return "", False
        try:
            details = await self.colab.session_details()
        except Exception:  # noqa: BLE001
            return "", False
        info = details.get(name) or {}
        accel = str(info.get("accelerator") or "").strip().upper()
        hw = str(info.get("hardware") or "").upper()
        shape = str(info.get("shape") or "").lower()
        allowed = self.allowed_accelerators()
        if accel not in allowed and not is_valid_gpu_tier(accel):
            accel = ""
            for tier in allowed:
                if tier in hw:
                    accel = tier
                    break
        if accel and accel not in self.gpu_specs:
            self.gpu_specs[accel] = DEFAULT_GPU_VRAM.get(accel, "")
            self._save_gpu_specs()
        is_high_mem = "high" in shape or "80gb" in hw.lower()
        return accel, is_high_mem

    async def _colab_new(self, name: str, gpu: str, high_mem: bool, timeout: float) -> None:
        fn = self.colab.new
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kw: dict[str, Any] = {}
            if accepts_var_kw or "high_mem" in params:
                kw["high_mem"] = high_mem
            if accepts_var_kw or "timeout" in params:
                kw["timeout"] = timeout
            await fn(name, gpu, **kw)
        except (ValueError, TypeError):
            await fn(name, gpu)

    def _effective_hunt_profile_id(self, gpu: str, fallback_pid: str) -> str:
        ovr = self._hunt_gpu_profiles.get((gpu or "").upper(), "")
        if ovr and ovr in self.profiles:
            return ovr
        return self.machine.profile or fallback_pid

    def _push_hunt_history(self, round_no: int, gpu: str, attempt: str, state: str, detail: str,
                           profile_id: str = "") -> dict[str, Any]:
        self._hunt_seq += 1
        entry = {
            "id": self._hunt_seq,
            "ts": self.clock(),
            "round": round_no,
            "gpu": gpu,
            "profile": profile_id,
            "attempt": attempt,
            "state": state,
            "detail": detail,
        }
        self.hunt_history.appendleft(entry)
        return entry

    async def _run_subtask(self, coro) -> Any:
        task = asyncio.create_task(coro)
        self._alloc_subtask = task
        try:
            return await task
        finally:
            if self._alloc_subtask is task:
                self._alloc_subtask = None

    async def _probe_unassigned_gpu(
        self,
        name: str,
        candidates: list[str],
        *,
        allow_any_gpu: bool = True,
        dry_run: bool = False,
        ignore_target_local: bool = False,
    ) -> tuple[str, bool, str] | None:
        """Probe Colab server assignments for an unassigned GPU runtime and (unless `dry_run`) register it as `name`.

        Intentional graceful degradation: adoption probing is an auxiliary accelerator shortcut;
        any probe exception logs and returns `None` rather than failing the primary wake flow.
        """
        adopt_fn = getattr(self.colab, "adopt_unassigned", None)
        if not callable(adopt_fn):
            return None
        async with self._adopt_lock:
            if not dry_run and not ignore_target_local and self._adopted_vm_result is not None:
                return self._adopted_vm_result
            try:
                sig = inspect.signature(adopt_fn)
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                kw: dict[str, Any] = {
                    "candidates": list(candidates),
                    "allow_any_gpu": allow_any_gpu,
                }
                if "dry_run" in sig.parameters or accepts_var_kw:
                    kw["dry_run"] = dry_run
                if "ignore_target_local" in sig.parameters or accepts_var_kw:
                    kw["ignore_target_local"] = ignore_target_local
                res = await adopt_fn(name, **kw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("unassigned GPU adoption probe failed (continuing hunt): %s", exc)
                return None
            if not isinstance(res, dict) or not (res.get("adopted") or (dry_run and res.get("available"))):
                return None
            ep = str(res.get("endpoint") or "").strip()
            raw_acc = str(res.get("accelerator") or "").strip().upper()
            gpu = raw_acc if is_valid_gpu_tier(raw_acc) else ""
            if not gpu:
                from .colab import _detect_gpu_tier
                gpu = _detect_gpu_tier(raw_acc, ep) or (candidates[0] if candidates else "L4")
            hm = bool(res.get("high_mem"))
            return gpu, hm, ep

    def _finalize_adopted_vm(
        self, round_no: int, profile: Profile, gpu: str, detected_hm: bool, endpoint: str
    ) -> tuple[str, bool]:
        self._adopted_vm_result = None
        if gpu and gpu not in self.gpu_specs:
            self.gpu_specs[gpu] = DEFAULT_GPU_VRAM.get(gpu, "")
            self._save_gpu_specs()
        eff_pid = self._effective_hunt_profile_id(gpu, profile.id)
        cur_prof = self.profiles.get(eff_pid, profile)
        high_mem = bool(detected_hm or (cur_prof.high_mem and gpu in ("A100", "T4", "CPU")))
        if self.hunt_history and self.hunt_history[0].get("state") == "trying":
            self.hunt_history[0]["state"] = "skipped"
            self.hunt_history[0]["detail"] = "skipped"
        self._push_hunt_history(max(1, round_no), gpu, "网页接管", "allocated", "adopted", profile_id=eff_pid)
        self.hunt.update({
            "active": False,
            "phase": "allocated",
            "current_gpu": gpu,
            "cooldown_until": None,
        })
        ep_note = f" ({endpoint})" if endpoint else ""
        self.bus.publish("log", f"adopted existing Colab {gpu} VM{ep_note} …")
        self.bus.publish("state", self.status())
        return gpu, high_mem

    def _consume_pending_adopted_vm(self, round_no: int, profile: Profile) -> tuple[str, bool] | None:
        if self._adopted_vm_result is None:
            return None
        gpu, hm, ep = self._adopted_vm_result
        self._adopted_vm_result = None
        return self._finalize_adopted_vm(round_no, profile, gpu, hm, ep)

    async def _allocate_vm(self, name: str, profile: Profile,
                           requested_accelerator: str | None,
                           requested_accelerators: list[str] | None = None) -> tuple[str, bool]:
        candidates = self._resolve_wake_candidates(profile, requested_accelerator, requested_accelerators)
        self._hunt_candidates = list(candidates)
        retries = max(1, self.settings.colab_alloc_retries)
        alloc_timeout = self.settings.colab_alloc_timeout_s
        backoff_base = self.settings.colab_alloc_backoff_s
        started_at = self.hunt.get("started_at") or self.clock()
        self.hunt.update({
            "active": True,
            "loop": self._hunt_loop,
            "round": 1,
            "candidates": list(self._hunt_candidates),
            "current_gpu": "",
            "attempt": 0,
            "retries": retries,
            "phase": "trying",
            "started_at": started_at,
            "attempts_total": 0,
        })

        pending = self._consume_pending_adopted_vm(1, profile)
        if pending is not None:
            return pending

        try:
            existing = await asyncio.wait_for(self._run_subtask(self.colab.sessions()), timeout=20.0)
        except asyncio.CancelledError:
            if self._subtask_aborted_by_user:
                self._subtask_aborted_by_user = False
                pending = self._consume_pending_adopted_vm(1, profile)
                if pending is not None:
                    return pending
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("pre-wake sessions check failed (continuing to allocate): %s", exc)
            existing = []
        pending = self._consume_pending_adopted_vm(1, profile)
        if pending is not None:
            return pending
        if name in existing:
            detected, detected_hm = await self._detect_session_specs(name)
            gpu = detected or self._hunt_candidates[0]
            eff_pid = self._effective_hunt_profile_id(gpu, profile.id)
            cur_prof = self.profiles.get(eff_pid, profile)
            high_mem = detected_hm or (cur_prof.high_mem and gpu in ("A100", "T4", "CPU"))
            self.hunt.update({"active": False, "phase": "allocated", "current_gpu": gpu})
            self.bus.publish("log", f"reusing existing Colab {gpu} VM '{name}' …")
            return gpu, high_mem
        if "?" in existing:
            hit = await self._probe_unassigned_gpu(name, list(self._hunt_candidates), allow_any_gpu=True)
            if hit is not None:
                return self._finalize_adopted_vm(1, profile, *hit)

        last_err: Exception | None = None
        round_no = 1
        cursor = 0
        step_in_round = 0
        saw_rate_limit = False
        last_adopt_probe = self.clock()

        while True:
            pending = self._consume_pending_adopted_vm(round_no, profile)
            if pending is not None:
                return pending
            cands = list(self._hunt_candidates)
            if not cands:
                cands = list(candidates)
                self._hunt_candidates = list(cands)
            if cursor >= len(cands):
                cursor = 0
            gpu = cands[cursor]
            eff_pid = self._effective_hunt_profile_id(gpu, profile.id)
            cur_prof = self.profiles.get(eff_pid, profile)
            use_high_mem = bool(cur_prof.high_mem and gpu in ("A100", "T4", "CPU"))
            aborted_gpu = False
            gpu_rate_limited = False
            gpu_network_err = False

            for attempt in range(1, retries + 1):
                pending = self._consume_pending_adopted_vm(round_no, profile)
                if pending is not None:
                    return pending
                if gpu not in self._hunt_candidates:
                    aborted_gpu = True
                    break
                eff_pid = self._effective_hunt_profile_id(gpu, profile.id)
                cur_prof = self.profiles.get(eff_pid, profile)
                use_high_mem = bool(cur_prof.high_mem and gpu in ("A100", "T4", "CPU"))
                self.hunt.update({
                    "active": True,
                    "loop": self._hunt_loop,
                    "round": round_no,
                    "candidates": list(self._hunt_candidates),
                    "gpu_profiles": dict(self._hunt_gpu_profiles),
                    "current_gpu": gpu,
                    "attempt": attempt,
                    "retries": retries,
                    "phase": "trying",
                    "attempt_started_at": self.clock(),
                    "cooldown_until": None,
                    "attempts_total": int(self.hunt.get("attempts_total", 0)) + 1,
                })
                entry = self._push_hunt_history(round_no, gpu, f"{attempt}/{retries}", "trying", "trying", profile_id=eff_pid)
                self.bus.publish("state", self.status())
                self.bus.publish("log", f"allocating Colab {gpu} VM (attempt {attempt}/{retries}) …")
                try:
                    await self._run_subtask(
                        self._colab_new(name, gpu, high_mem=use_high_mem, timeout=alloc_timeout)
                    )
                    entry["state"] = "allocated"
                    entry["detail"] = "allocated"
                    self.hunt.update({
                        "active": False,
                        "phase": "allocated",
                        "current_gpu": gpu,
                        "cooldown_until": None,
                    })
                    self.bus.publish("state", self.status())
                    return gpu, use_high_mem
                except asyncio.CancelledError:
                    self._had_ambiguous_alloc = True
                    if not self._subtask_aborted_by_user:
                        self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                        raise
                    self._subtask_aborted_by_user = False
                    # Intentional trade-off: consume `_adopted_vm_result` synchronously without awaiting
                    # `_adopt_lock` inside a `CancelledError` handler so task cancellation / stop can never
                    # block on an external subprocess probe (`adopt_now` always sets `_adopted_vm_result`
                    # before cancelling `_alloc_subtask`).
                    pending = self._consume_pending_adopted_vm(round_no, profile)
                    if pending is not None:
                        return pending
                    entry["state"] = "skipped"
                    entry["detail"] = "skipped"
                    aborted_gpu = True
                    try:
                        after_names = await self.colab.sessions()
                    except Exception:  # noqa: BLE001
                        after_names = []
                    if name in after_names:
                        detected, detected_hm = await self._detect_session_specs(name)
                        actual = detected or gpu
                        if actual in self._hunt_candidates:
                            cur_prof = self.profiles.get(self.machine.profile or profile.id, profile)
                            actual_hm = detected_hm or (cur_prof.high_mem and actual in ("A100", "T4", "CPU"))
                            entry["state"] = "allocated"
                            entry["detail"] = "allocated"
                            self.hunt.update({
                                "active": False,
                                "phase": "allocated",
                                "current_gpu": actual,
                                "cooldown_until": None,
                            })
                            self.bus.publish("state", self.status())
                            return actual, actual_hm
                        try:
                            await self.colab.stop(name)
                        except Exception:  # noqa: BLE001
                            pass
                    self.bus.publish("state", self.status())
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    is_to = is_ambiguous_timeout_error(exc)
                    # Only probe remote sessions immediately on timeout; explicit 503/429/network rejections
                    # defer browser-GPU adoption checks to >=25s intervals and round boundaries.
                    if is_to:
                        self._had_ambiguous_alloc = True
                        last_adopt_probe = self.clock()
                        try:
                            after_names = await self.colab.sessions()
                        except Exception:  # noqa: BLE001
                            after_names = []
                        if name in after_names:
                            detected, detected_hm = await self._detect_session_specs(name)
                            actual = detected or gpu
                            cur_prof = self.profiles.get(self.machine.profile or profile.id, profile)
                            actual_hm = detected_hm or (cur_prof.high_mem and actual in ("A100", "T4", "CPU"))
                            entry["state"] = "allocated"
                            entry["detail"] = "allocated"
                            self.hunt.update({
                                "active": False,
                                "phase": "allocated",
                                "current_gpu": actual,
                                "cooldown_until": None,
                            })
                            self.bus.publish("log", f"Colab {actual} VM '{name}' confirmed active after timeout; adopting it")
                            self.bus.publish("state", self.status())
                            return actual, actual_hm
                        if "?" in after_names:
                            hit = await self._probe_unassigned_gpu(name, list(self._hunt_candidates), allow_any_gpu=True)
                            if hit is not None:
                                return self._finalize_adopted_vm(round_no, profile, *hit)
                    if not is_retryable_alloc_error(exc):
                        entry["state"] = "error"
                        entry["detail"] = "fatal"
                        self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                        self.bus.publish("state", self.status())
                        raise
                    is_sl = is_session_limit_alloc_error(exc)
                    is_rl = is_rate_limit_alloc_error(exc)
                    is_net = is_transient_network_error(exc)
                    if is_sl:
                        saw_rate_limit = True
                        gpu_rate_limited = True
                        entry["state"] = "session_limit"
                        entry["detail"] = "session_limit"
                    elif is_rl:
                        saw_rate_limit = True
                        gpu_rate_limited = True
                        entry["state"] = "rate_limited"
                        entry["detail"] = "rate_limited"
                    elif is_net:
                        gpu_network_err = True
                        entry["state"] = "network"
                        entry["detail"] = "network_reset"
                    else:
                        entry["state"] = "timeout" if is_to else "full"
                        entry["detail"] = "timeout" if is_to else "no_capacity"
                    self.bus.publish("state", self.status())
                    pending = self._consume_pending_adopted_vm(round_no, profile)
                    if pending is not None:
                        return pending
                    if self.clock() - last_adopt_probe >= 25.0:
                        last_adopt_probe = self.clock()
                        hit = await self._probe_unassigned_gpu(name, list(self._hunt_candidates), allow_any_gpu=True)
                        if hit is not None:
                            return self._finalize_adopted_vm(round_no, profile, *hit)
                    if gpu not in self._hunt_candidates:
                        aborted_gpu = True
                        break
                    if attempt < retries:
                        delay = backoff_base * attempt * random.uniform(0.75, 1.25)
                        self.hunt.update({
                            "phase": "retry_wait",
                            "cooldown_until": self.clock() + delay if delay > 0 else None,
                        })
                        self.bus.publish("state", self.status())
                        self.bus.publish("log", f"{gpu} allocation failed ({exc}); retrying in {delay:.1f}s …")
                        if delay > 0:
                            try:
                                await self._run_subtask(asyncio.sleep(delay))
                            except asyncio.CancelledError:
                                if not self._subtask_aborted_by_user:
                                    self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                                    raise
                                self._subtask_aborted_by_user = False
                                pending = self._consume_pending_adopted_vm(round_no, profile)
                                if pending is not None:
                                    return pending
                                if gpu not in self._hunt_candidates:
                                    aborted_gpu = True
                                    break

            pending = self._consume_pending_adopted_vm(round_no, profile)
            if pending is not None:
                return pending

            cands_after = list(self._hunt_candidates)
            if gpu in cands_after:
                next_idx = cands_after.index(gpu) + 1
            else:
                next_idx = cursor

            if next_idx < len(cands_after):
                cursor = next_idx
                next_gpu = cands_after[cursor]
                if not aborted_gpu:
                    raw_step = backoff_base * (2 ** min(step_in_round, 3))
                    if backoff_base >= 1.0:
                        raw_step = min(25.0, raw_step)
                    if gpu_rate_limited:
                        switch_delay = (max(60.0, backoff_base * 12.0) if backoff_base >= 1.0 else backoff_base * 12.0)
                    elif gpu_network_err:
                        net_floor = 8.0 if backoff_base >= 1.0 else backoff_base * 2.0
                        switch_delay = max(net_floor, raw_step) * random.uniform(0.9, 1.1)
                    else:
                        switch_delay = raw_step * random.uniform(0.9, 1.1)
                    step_in_round += 1
                    reason_tag = "network reset" if gpu_network_err else ("429 rate limit" if gpu_rate_limited else "503/capacity")
                    self.bus.publish("log", f"{gpu} unavailable ({reason_tag}); falling back to {next_gpu} in {switch_delay:.1f}s …")
                    if switch_delay > 0:
                        self.hunt.update({
                            "phase": "switching",
                            "current_gpu": next_gpu,
                            "cooldown_until": self.clock() + switch_delay,
                        })
                        self.bus.publish("state", self.status())
                        try:
                            await self._run_subtask(asyncio.sleep(switch_delay))
                        except asyncio.CancelledError:
                            if not self._subtask_aborted_by_user:
                                self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                                raise
                            self._subtask_aborted_by_user = False
                            pending = self._consume_pending_adopted_vm(round_no, profile)
                            if pending is not None:
                                return pending
                continue

            # End of round: hands-free check for any browser-connected Colab GPU before looping/ failing
            last_adopt_probe = self.clock()
            hit = await self._probe_unassigned_gpu(name, list(self._hunt_candidates), allow_any_gpu=True)
            if hit is not None:
                return self._finalize_adopted_vm(round_no, profile, *hit)

            if not self._hunt_loop:
                self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                self.bus.publish("state", self.status())
                assert last_err is not None
                raise last_err

            head_gpu = cands_after[0] if cands_after else candidates[0]
            base_cd = max(0.0, self.settings.colab_loop_cooldown_s)

            # Multi-GPU queues (>= 2 GPUs) already waited progressively on each intra-round GPU switch:
            # reset back to the short initial switch delay without an extra 30s stall or a noisy LOOP row!
            if len(cands_after) >= 2 and not saw_rate_limit:
                if aborted_gpu:
                    head_delay = 0.0
                elif gpu_network_err:
                    net_floor = 8.0 if backoff_base >= 1.0 else backoff_base * 2.0
                    head_delay = max(net_floor, backoff_base) * random.uniform(0.9, 1.1)
                elif backoff_base > 0:
                    head_delay = backoff_base * random.uniform(0.9, 1.1)
                else:
                    head_delay = min(0.02, base_cd) if base_cd > 0 else 0.0
                saw_rate_limit = False
                self.bus.publish("log", f"round {round_no} complete; restarting from {head_gpu} in {head_delay:.1f}s …")
                if head_delay > 0:
                    self.hunt.update({
                        "phase": "switching",
                        "current_gpu": head_gpu,
                        "cooldown_until": self.clock() + head_delay,
                    })
                    self.bus.publish("state", self.status())
                    try:
                        await self._run_subtask(asyncio.sleep(head_delay))
                    except asyncio.CancelledError:
                        if not self._subtask_aborted_by_user:
                            self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                            raise
                        self._subtask_aborted_by_user = False
                        pending = self._consume_pending_adopted_vm(round_no, profile)
                        if pending is not None:
                            return pending
                round_no += 1
                cursor = 0
                step_in_round = 0
                continue

            if saw_rate_limit:
                cooldown = max(60.0, base_cd * 2.0) if base_cd >= 1.0 else base_cd * 2.0
            else:
                single_base = min(15.0, base_cd) if base_cd >= 1.0 else base_cd
                cooldown = single_base * random.uniform(0.9, 1.1)
            saw_rate_limit = False

            self._push_hunt_history(round_no, "LOOP", f"{int(round(cooldown))}s", "loop", "cooldown_loop")
            self.hunt.update({
                "phase": "cooldown",
                "current_gpu": "",
                "cooldown_until": self.clock() + cooldown if cooldown > 0 else None,
            })
            self.bus.publish("state", self.status())
            self.bus.publish("log", f"round {round_no} exhausted; cooling down {cooldown:.0f}s before restarting from {head_gpu} …")
            if cooldown > 0:
                try:
                    await self._run_subtask(asyncio.sleep(cooldown))
                except asyncio.CancelledError:
                    if not self._subtask_aborted_by_user:
                        self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                        raise
                    self._subtask_aborted_by_user = False
                    # Intentional trade-off: consume `_adopted_vm_result` synchronously without awaiting
                    # `_adopt_lock` inside a `CancelledError` handler so task cancellation / stop can never
                    # block on an external subprocess probe (`adopt_now` always sets `_adopted_vm_result`
                    # before cancelling `_alloc_subtask`).
                    pending = self._consume_pending_adopted_vm(round_no, profile)
                    if pending is not None:
                        return pending
            round_no += 1
            cursor = 0
            step_in_round = 0

    async def _boot(self, pid: str, requested_accelerator: str | None = None,
                    requested_accelerators: list[str] | None = None,
                    kept_vm_prev_profile: str = "") -> None:
        name = self.active_session_name or self.settings.colab_session_name
        try:
            profile = self.profiles[pid]
            # a fresh boot must not inherit the previous session's download telemetry
            # (stale bytes/ETA would be shown next to "allocating")
            self.progress = {}
            self.parallel = {}
            allocated_gpu, allocated_high_mem = await self._allocate_vm(
                name, profile, requested_accelerator, requested_accelerators=requested_accelerators
            )
            base_pid = self.machine.profile or pid
            resolved_pid = self._effective_hunt_profile_id(allocated_gpu, base_pid)
            if resolved_pid != base_pid:
                self.machine.profile = resolved_pid
                self.workflows = None
                self.bus.publish("log", f"applying per-GPU profile '{resolved_pid}' for allocated {allocated_gpu}")
            pid = resolved_pid
            profile = self.profiles[pid]
            now = self.clock()
            self.machine.session_started = now
            self.boot_started = now
            self._last_accrual = now
            self.active_accelerator = allocated_gpu
            self.active_high_mem = allocated_high_mem
            self.persist()
            self.bus.publish("state", self.status())
            self._emit_event("allocated", {
                "profile": pid,
                "profile_title": profile.title,
                "accelerator": allocated_gpu,
                "high_mem": allocated_high_mem,
            })
            asyncio.create_task(self.refresh_usage())
            plan = build_plan(
                profile,
                self.settings,
                self.workflows,
                actual_accelerator=allocated_gpu,
                in_place_switch=bool(kept_vm_prev_profile and kept_vm_prev_profile != pid),
            )
            self._begin_workflow_downloads(profile, plan)
            self._reset_runtime_log_state()
            tgz = self._kit_tarball(plan)
            try:
                await self._upload_reliably(name, tgz, "/content/kit.tgz", label="boot upload")
            finally:
                Path(tgz).unlink(missing_ok=True)
            if not await self.colab.wait_for_kernel(name):
                raise ColabError("kernel did not become ready after upload")
            self.machine.to(State.INSTALLING, "setup started")
            self.persist()
            timeout = self.settings.auto_stop.boot_timeout_min * 60
            for attempt in range(1, 4):
                try:
                    async for line in self.colab.exec_stream(name, self._bootstrap_code(), min(timeout, 900)):
                        self.handle_line(line)
                    break
                except ColabError as ce:
                    if self.machine.state not in (State.READY, State.FAILED) and attempt < 3 and not self.progress.get("stage"):
                        self.bus.publish("log", f"Colab kernel connection reset; retrying ({attempt}/3) in 3s …")
                        await asyncio.sleep(3)
                        continue
                    raise
            if self.machine.state not in (State.READY, State.FAILED):
                self.machine.to(State.FAILED, "setup ended without KIT_READY")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            clean_err = redact_secrets(str(e))
            log.warning("boot failed: %s", clean_err)
            self.bus.publish("log", f"boot error: {clean_err}")
            if self.machine.state not in (State.FAILED, State.STOPPING, State.SLEEPING):
                self.machine.to(State.FAILED, clip_redacted(clean_err, 300))
        finally:
            self.persist()

    def boot_task_running(self) -> bool:
        return bool(self._task and not self._task.done())

    def is_boot_state(self) -> bool:
        return self.machine.state in BOOT_STATES

    # ── Background High-Tier GPU Upgrade Hunt, Pre-Warm & Manual Cutover ──────
    # NOTE (暂时隐藏下线): 前端入口已在 `apps/gate/web/studio.js` 中通过 `ENABLE_BACKGROUND_GPU_UPGRADE_UI = false`
    # 隐藏下线。原因：实测即便在最高级别 Colab Pro+ 账号下，已持有低级别付费显卡（如 L4）时申请第 2 台高级别显卡
    # （G4 / H100 / A100）仍会被 Colab 服务端前置资格校验 100% 秒拒。后端状态机、接口与单测完整保留，待未来官方政策变动可随时恢复。
    async def _stop_session_reliably(self, session_name: str) -> None:
        if not session_name:
            return
        try:
            await self.colab.stop(session_name)
        except ColabError as e:
            msg = str(e).lower()
            if any(k in msg for k in ("not found", "no such", "404", "unknown", "already")):
                return
            if is_transient_network_error(e):
                await asyncio.sleep(1.5)
                try:
                    await self.colab.stop(session_name)
                    return
                except ColabError as retry_err:
                    retry_msg = str(retry_err).lower()
                    if any(k in retry_msg for k in ("not found", "no such", "404", "unknown", "already")):
                        return
                    raise
            raise

    async def _stop_session_quietly(self, session_name: str) -> None:
        try:
            await self._stop_session_reliably(session_name)
        except Exception as exc:  # noqa: BLE001
            log.warning("failed stopping session %s: %s", session_name, exc)

    def _effective_upgrade_profile_id(self, gpu: str, fallback_pid: str) -> str:
        ovr = self._upgrade_gpu_profiles.get((gpu or "").upper(), "")
        if ovr and ovr in self.profiles:
            return ovr
        return fallback_pid

    def _push_upgrade_history(self, round_no: int, gpu: str, attempt: str, state: str, detail: str,
                              profile_id: str = "") -> dict[str, Any]:
        self._upgrade_seq += 1
        entry = {
            "id": self._upgrade_seq,
            "ts": self.clock(),
            "round": round_no,
            "gpu": gpu,
            "profile": profile_id,
            "attempt": attempt,
            "state": state,
            "detail": detail,
        }
        self.upgrade_history.appendleft(entry)
        return entry

    async def _run_upgrade_subtask(self, coro) -> Any:
        task = asyncio.create_task(coro)
        self._upgrade_subtask = task
        try:
            return await task
        finally:
            if self._upgrade_subtask is task:
                self._upgrade_subtask = None

    async def _expire_upgrade_if_due(self, *, wait: bool = True) -> bool:
        if self.upgrade.get("state") != "ready" or self.upgrade.get("hold_expires_at") is None:
            return False
        if self.clock() < float(self.upgrade["hold_expires_at"]) - 0.05:
            return False
        stop_task: asyncio.Task | None = None
        async with self.lock:
            if (
                self.upgrade.get("state") == "ready"
                and self.upgrade.get("hold_expires_at") is not None
                and self.clock() >= float(self.upgrade["hold_expires_at"]) - 0.05
            ):
                upg_gpu = self.upgrade.get("allocated_gpu") or "standby GPU"
                self.bus.publish("log", f"upgrade {upg_gpu} hold timer expired; auto-releasing standby VM")
                stop_task = await self._cancel_upgrade_internal(
                    "hold timeout expired",
                    defer_stop=True,
                    hold_stopping_state=True,
                )
            else:
                return False
        if wait and stop_task is not None:
            await asyncio.shield(stop_task)
        return True

    def _schedule_upgrade_hold_timer(self) -> None:
        if self._upgrade_hold_task and not self._upgrade_hold_task.done():
            self._upgrade_hold_task.cancel()
        exp = self.upgrade.get("hold_expires_at")
        if self.upgrade.get("state") != "ready" or exp is None:
            return
        wait_s = max(0.05, float(exp) - self.clock())

        async def _auto_release_on_expiry() -> None:
            try:
                await asyncio.sleep(wait_s)
                await self._expire_upgrade_if_due(wait=True)
            except asyncio.CancelledError:
                return

        self._upgrade_hold_task = asyncio.create_task(_auto_release_on_expiry())

    async def _stop_standby_and_refresh(self, upg_name: str, *, finalize_stopping: bool = False) -> None:
        try:
            await self._stop_session_quietly(upg_name)
        finally:
            if finalize_stopping and self.upgrade.get("state") == "stopping":
                if self.lock.locked():
                    self.upgrade = self._empty_upgrade()
                    self.persist()
                    self.bus.publish("state", self.status())
                else:
                    async with self.lock:
                        if self.upgrade.get("state") == "stopping":
                            self.upgrade = self._empty_upgrade()
                            self.persist()
                            self.bus.publish("state", self.status())
        if self.machine.state == State.READY:
            asyncio.create_task(self.refresh_usage())

    async def _cancel_upgrade_internal(
        self,
        reason: str,
        *,
        defer_stop: bool = False,
        hold_stopping_state: bool = False,
    ) -> asyncio.Task | None:
        if (
            self._upgrade_hold_task
            and not self._upgrade_hold_task.done()
            and self._upgrade_hold_task is not asyncio.current_task()
        ):
            self._upgrade_hold_task.cancel()
        self._upgrade_hold_task = None
        if (
            self._upgrade_task
            and not self._upgrade_task.done()
            and self._upgrade_task is not asyncio.current_task()
        ):
            self._upgrade_task.cancel()
            try:
                await self._upgrade_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._upgrade_task = None
        self._accrue()
        upg_name = str(self.upgrade.get("session_name") or "")
        need_stop = bool(upg_name and (self.upgrade.get("allocated_gpu") or self._upgrade_ambiguous_alloc))
        next_upg = self._empty_upgrade()
        if need_stop and defer_stop and hold_stopping_state:
            next_upg["state"] = "stopping"
            next_upg["phase"] = "stopping"
        self.upgrade = next_upg
        self._upgrade_gpu_profiles = {}
        self._upgrade_ambiguous_alloc = False
        self._upgrade_on_demand = []
        self._upgrade_pending_models = {}
        self.standby_cu = 0.0
        if need_stop:
            self.live_consumption_rate = None
        self.persist()
        self.ledger.save()
        stop_task: asyncio.Task | None = None
        if need_stop:
            if defer_stop:
                stop_task = asyncio.create_task(
                    self._stop_standby_and_refresh(upg_name, finalize_stopping=hold_stopping_state)
                )
                self._upgrade_stop_task = stop_task
            else:
                await self._stop_standby_and_refresh(upg_name)
        elif not defer_stop and self._upgrade_stop_task and not self._upgrade_stop_task.done():
            try:
                await asyncio.shield(self._upgrade_stop_task)
            except Exception:  # noqa: BLE001
                pass
        self.bus.publish("state", self.status())
        return stop_task

    async def cancel_upgrade(self, reason: str = "cancelled by user") -> dict[str, Any]:
        async with self.lock:
            stop_task = await self._cancel_upgrade_internal(reason, defer_stop=True)
            snap = self.status()
        if stop_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(stop_task), timeout=0.5)
            except asyncio.TimeoutError:
                pass
        return snap

    async def start_upgrade(self, accelerators: list[str], hold_minutes: int = 10,
                            gpu_profiles: dict[str, str] | None = None) -> dict[str, Any]:
        _, req_list = self._normalize_accelerators(None, accelerators)
        assert req_list is not None
        hold_min = max(1, min(120, int(hold_minutes or 10)))
        if gpu_profiles:
            await asyncio.to_thread(self.reload_profiles)
        async with self.lock:
            if self.machine.state != State.READY or not self.machine.profile:
                raise RuntimeError("session_not_ready")
            norm_gp = self._normalize_gpu_profiles(gpu_profiles)
            cur_gpu = (self.active_accelerator or "").upper()
            filtered = [g for g in req_list if g != cur_gpu]
            if not filtered:
                raise ValueError("请选择与当前运行显卡不同的目标高配显卡")
            cur_state = self.upgrade.get("state")
            if cur_state in ("warming", "ready", "switching"):
                raise RuntimeError("upgrade_already_allocated")
            ok, why = stopper.admit_wake(
                self.settings.auto_stop,
                self.clock(),
                self.ledger.today(),
                self.ledger.month(),
                self.ledger.balance,
            )
            if not ok:
                raise RuntimeError(f"budget_refused:{why}")
            if cur_state == "hunting" and self._upgrade_task and not self._upgrade_task.done():
                self._upgrade_candidates = list(filtered)
                self._upgrade_gpu_profiles = dict(norm_gp)
                self.upgrade["candidates"] = list(filtered)
                self.upgrade["gpu_profiles"] = dict(norm_gp)
                self.upgrade["hold_minutes"] = hold_min
                in_gpu = self.upgrade.get("current_gpu") or ""
                ph = self.upgrade.get("phase") or ""
                if ((in_gpu and in_gpu not in filtered) or ph in ("cooldown", "retry_wait", "switching")) and self._upgrade_subtask and not self._upgrade_subtask.done():
                    self._upgrade_subtask_aborted = True
                    self._upgrade_subtask.cancel()
                self.persist()
                self.bus.publish("state", self.status())
                return self.status()

            standby_name = self.standby_session_name()
            pid = self.machine.profile
            self._upgrade_candidates = list(filtered)
            self._upgrade_gpu_profiles = dict(norm_gp)
            self._upgrade_ambiguous_alloc = False
            self.standby_cu = 0.0
            self.upgrade_history.clear()
            self.upgrade = {
                **self._empty_upgrade(),
                "state": "hunting",
                "session_name": standby_name,
                "candidates": list(filtered),
                "gpu_profiles": dict(norm_gp),
                "round": 1,
                "retries": max(1, self.settings.colab_alloc_retries),
                "phase": "trying",
                "started_at": self.clock(),
                "hold_minutes": hold_min,
            }
            self.persist()
            self.bus.publish("state", self.status())
            self._upgrade_task = asyncio.create_task(self._run_upgrade_flow(standby_name, pid, hold_min))
            return self.status()

    async def extend_upgrade_hold(self, add_minutes: int = 10) -> dict[str, Any]:
        inc_s = max(1, min(60, int(add_minutes or 10))) * 60
        async with self.lock:
            if self.upgrade.get("state") != "ready" or self.upgrade.get("hold_expires_at") is None:
                raise RuntimeError("upgrade_not_ready")
            base_t = max(self.clock(), float(self.upgrade["hold_expires_at"]))
            self.upgrade["hold_expires_at"] = base_t + inc_s
            self.upgrade["extends_used"] = int(self.upgrade.get("extends_used", 0)) + 1
            self._schedule_upgrade_hold_timer()
            self.persist()
            self.bus.publish("state", self.status())
            return self.status()

    def _activate_tunnel_code(self) -> str:
        secrets_map = {}
        tok = read_secret_file(self.settings.cf_tunnel_token_file)
        if tok:
            secrets_map["CF_TUNNEL_TOKEN"] = tok
        return (
            "import os, json, runpy\n"
            f"os.environ.update(json.loads({json.dumps(json.dumps(secrets_map))}))\n"
            "os.environ['KIT_PLAN']='/content/kit/plan.json'\n"
            "os.environ['KIT_ACTIVATE_TUNNEL_ONLY']='1'\n"
            "try:\n"
            "    _kit = runpy.run_path('/content/kit/colab/setup.py', run_name='__main__'); del _kit\n"
            "finally:\n"
            "    os.environ.pop('KIT_ACTIVATE_TUNNEL_ONLY', None)\n"
        )

    async def switch_to_upgrade(self, by: str = "") -> dict[str, Any]:
        async with self.lock:
            if self.machine.state != State.READY or self.upgrade.get("state") != "ready":
                raise RuntimeError("upgrade_not_ready")
            new_name = str(self.upgrade.get("session_name") or "")
            new_gpu = str(self.upgrade.get("allocated_gpu") or "")
            new_hm = bool(self.upgrade.get("allocated_high_mem"))
            target_pid = str(self.upgrade.get("target_profile") or self.machine.profile or "")
            if not new_name or not new_gpu or target_pid not in self.profiles:
                raise RuntimeError("upgrade_not_ready")

            # Step 0 (Verify-before-destroy): ensure standby VM is still live & responsive before touching active VM
            try:
                live_sessions = await self.colab.sessions()
                standby_alive = new_name in live_sessions and await self.colab.touch_heartbeat(new_name)
            except Exception as exc:  # noqa: BLE001
                raise ColabError(
                    f"failed checking Colab sessions before switch: {redact_secrets(str(exc))}"
                ) from exc
            if not standby_alive:
                await self._cancel_upgrade_internal("standby VM lost before manual switch")
                raise RuntimeError("standby_unreachable")

            if self._upgrade_hold_task and not self._upgrade_hold_task.done():
                self._upgrade_hold_task.cancel()
            self._upgrade_hold_task = None

            old_name = self.active_session_name or self.settings.colab_session_name
            old_gpu = self.active_accelerator
            old_pid = self.machine.profile or target_pid
            self.upgrade["state"] = "switching"
            self.upgrade["phase"] = "switching"
            self.bus.publish("state", self.status())
            self._accrue()

            # Step 1: Stop old VM reliably FIRST so old cloudflared disconnects and dual-tunnel split-brain never happens
            try:
                await self._stop_session_reliably(old_name)
            except Exception as exc:  # noqa: BLE001
                clean_exc = redact_secrets(str(exc))
                log.warning("stopping old VM %s (%s) failed; aborting switch to prevent dual tunnel: %s", old_name, old_gpu, clean_exc)
                self.upgrade["state"] = "ready"
                self.upgrade["phase"] = "ready"
                self._schedule_upgrade_hold_timer()
                self.persist()
                self.bus.publish("state", self.status())
                raise ColabError(f"关闭旧实例 {old_gpu} 失败，已中止切换以防止隧道冲突: {clean_exc}") from exc

            # Cancel any in-flight on-demand fetch running against the old VM
            if self._fetch_task and not self._fetch_task.done():
                self._fetch_task.cancel()
            self._fetch_task = None
            self.fetching = []
            self.fetch_error = ""

            # Step 2: Activate cloudflared tunnel on the pre-warmed standby VM & verify KIT_TUNNEL_ACTIVE marker
            act_code = self._activate_tunnel_code()
            fail_detail = ""
            try:
                activated = False
                async for raw_line in self.colab.exec_stream(new_name, act_code, 45):
                    s_line = str(raw_line or "").strip()
                    if s_line.startswith("KIT_FAILED"):
                        fail_detail = s_line[len("KIT_FAILED"):].strip() or "tunnel setup failed"
                    elif "KIT_TUNNEL_ACTIVE" in s_line:
                        activated = True
                if fail_detail or not activated:
                    raise ColabError(fail_detail or "standby tunnel did not report KIT_TUNNEL_ACTIVE")
            except Exception as exc:  # noqa: BLE001
                detail = redact_secrets(fail_detail or str(exc))
                await self._stop_session_quietly(new_name)
                self.upgrade = self._empty_upgrade()
                self._upgrade_gpu_profiles = {}
                self._upgrade_on_demand = []
                self._upgrade_pending_models = {}
                self._force(State.FAILED, f"新实例隧道激活失败: {detail}")
                raise ColabError(f"新实例 {new_gpu} 隧道激活失败: {detail}") from exc

            # Step 3: Promote standby VM and target profile to primary active session
            # The disabled upgrade UI does not admit new client work on the standby.
            # Reset the same VM-local timers as a normal wake on explicit promotion.
            self._reset_stop_timer()
            promoted_on_demand = list(self.upgrade.get("on_demand") or self._upgrade_on_demand)
            self.active_session_name = new_name
            self.active_accelerator = new_gpu
            self.active_high_mem = new_hm
            self._vm_installed_profile = target_pid
            self._vm_booted_in_process = True
            if target_pid != old_pid:
                self.machine.profile = target_pid
                self.workflows = None
            self.live_consumption_rate = None
            self.session_cu = self.standby_cu
            self.standby_cu = 0.0
            self.on_demand = promoted_on_demand
            self._pending_models, self._upgrade_pending_models = self._upgrade_pending_models, {}
            self._reset_runtime_log_state()
            self.machine.session_started = self.upgrade.get("allocated_at") or self.clock()
            self.machine.extends_used = 0
            self.machine.extra_session_s = 0.0
            self.touch()
            self.upgrade = self._empty_upgrade()
            self._upgrade_gpu_profiles = {}
            self.upgrade_history.clear()
            self._upgrade_on_demand = []
            self.persist()
            self.ledger.save()

            # Notify listeners with explicit `vm_switched:` prefix so JobManager interrupts stale jobs & resets caches
            ev = Event(self.clock(), State.READY, f"vm_switched:{old_gpu}->{new_gpu}:{target_pid}")
            for fn in list(self.machine.listeners):
                if fn != self._on_state_event:
                    fn(ev)
            self.bus.publish("log", f"switched active GPU from {old_gpu} ({old_name}) to {new_gpu} ({new_name}, profile={target_pid})")
            self.bus.publish("state", self.status())
            asyncio.create_task(self.refresh_usage())
            return self.status()

    def _handle_upgrade_setup_line(self, line: str) -> bool:
        clean = redact_secrets(line)
        if clean.startswith("KIT_KEEPALIVE"):
            return False
        self.bus.publish("log", f"[upgrade] {clean}")
        vram_hit = parse_nvidia_smi_vram(clean)
        if vram_hit:
            tier, vram_lbl = vram_hit
            if self.gpu_specs.get(tier) != vram_lbl:
                self.gpu_specs[tier] = vram_lbl
                self._save_gpu_specs()
        parts = clean.split(" ", 3)
        if clean.startswith("KIT_STAGE ") and len(parts) >= 3:
            self.upgrade["progress"] = {**self.upgrade.get("progress", {}), "stage": parts[1]}
            self.bus.publish("state", self.status())
        elif clean.startswith("KIT_PROGRESS ") and len(parts) >= 3:
            try:
                p_obj = json.loads(clean.split(" ", 2)[2])
                prog = dict(self.upgrade.get("progress") or {})
                prog[parts[1]] = p_obj
                if parts[1] == "download":
                    tot = p_obj.get("core_bytes_total") or p_obj.get("bytes_total") or (p_obj.get("total_gb") or 0) * 1e9
                    done = p_obj.get("core_bytes_done") if p_obj.get("core_bytes_total") else (p_obj.get("bytes_done") or (p_obj.get("done_gb") or 0) * 1e9)
                    if tot and tot > 0:
                        prog["pct"] = min(99, max(1, int(round((done / tot) * 100))))
                self.upgrade["progress"] = prog
                self.bus.publish("state", self.status())
            except ValueError:
                pass
        elif clean.startswith("KIT_READY"):
            details = _ready_details(clean)
            if details.get("reused") is True:
                self._upgrade_on_demand = self._unverified_workflows(
                    self.upgrade.get("target_profile") or self.machine.profile, self._upgrade_on_demand,
                    self.upgrade.get("allocated_gpu"))
                self._upgrade_pending_models = {}
            elif details.get("h3_enhancer_ready") is True:
                self._upgrade_on_demand = [wid for wid in self._upgrade_on_demand if wid != h3.FETCH_ID]
            self.upgrade["on_demand"] = list(self._upgrade_on_demand)
            return True
        elif clean.startswith("KIT_FAILED"):
            raise ColabError(clean[len("KIT_FAILED"):].strip() or "upgrade setup failed")
        return False

    async def _allocate_upgrade_vm(self, name: str, profile: Profile) -> tuple[str, bool]:
        retries = max(1, self.settings.colab_alloc_retries)
        alloc_timeout = self.settings.colab_alloc_timeout_s
        backoff_base = self.settings.colab_alloc_backoff_s
        base_cd = max(0.0, self.settings.colab_loop_cooldown_s)

        if self._upgrade_stop_task and not self._upgrade_stop_task.done():
            try:
                await asyncio.shield(self._upgrade_stop_task)
            except Exception:  # noqa: BLE001
                pass

        # Ensure any stale leftover standby session with `name` is cleaned first without hanging forever
        try:
            existing = await asyncio.wait_for(self._run_upgrade_subtask(self.colab.sessions()), timeout=15.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("pre-upgrade sessions check failed (continuing to hunt): %s", exc)
            existing = []
        if name in existing:
            try:
                await self.colab.stop(name)
            except Exception:  # noqa: BLE001
                pass

        round_no = 1
        cursor = 0
        step_in_round = 0
        saw_rate_limit = False

        while True:
            if self.machine.state not in (State.READY, State.SWITCHING):
                raise asyncio.CancelledError()
            cands = [g for g in self._upgrade_candidates if g != (self.active_accelerator or "").upper()]
            if not cands:
                raise ColabError("no target upgrade GPUs enabled")
            if cursor >= len(cands):
                cursor = 0
            gpu = cands[cursor]
            base_pid = str(self.upgrade.get("target_profile") or self.machine.profile or profile.id)
            eff_pid = self._effective_upgrade_profile_id(gpu, base_pid)
            target_prof = self.profiles.get(eff_pid, profile)
            use_high_mem = bool(target_prof.high_mem and gpu in ("A100", "T4", "CPU"))
            aborted_gpu = False
            gpu_rate_limited = False
            gpu_network_err = False

            for attempt in range(1, retries + 1):
                if gpu not in self._upgrade_candidates:
                    aborted_gpu = True
                    break
                base_pid = str(self.upgrade.get("target_profile") or self.machine.profile or profile.id)
                eff_pid = self._effective_upgrade_profile_id(gpu, base_pid)
                target_prof = self.profiles.get(eff_pid, profile)
                use_high_mem = bool(target_prof.high_mem and gpu in ("A100", "T4", "CPU"))
                self.upgrade.update({
                    "round": round_no,
                    "candidates": list(cands),
                    "gpu_profiles": dict(self._upgrade_gpu_profiles),
                    "current_gpu": gpu,
                    "attempt": attempt,
                    "attempts_total": int(self.upgrade.get("attempts_total", 0)) + 1,
                    "retries": retries,
                    "phase": "trying",
                    "cooldown_until": None,
                })
                entry = self._push_upgrade_history(round_no, gpu, f"{attempt}/{retries}", "trying", "trying", profile_id=eff_pid)
                self.bus.publish("state", self.status())
                self.bus.publish("log", f"[upgrade] hunting Colab {gpu} VM (round {round_no}, profile={eff_pid}) …")
                try:
                    await self._run_upgrade_subtask(
                        self._colab_new(name, gpu, high_mem=use_high_mem, timeout=alloc_timeout)
                    )
                    entry["state"] = "allocated"
                    entry["detail"] = "allocated"
                    return gpu, use_high_mem
                except asyncio.CancelledError:
                    self._upgrade_ambiguous_alloc = True
                    if not self._upgrade_subtask_aborted:
                        raise
                    self._upgrade_subtask_aborted = False
                    entry["state"] = "skipped"
                    entry["detail"] = "skipped"
                    aborted_gpu = True
                    try:
                        after_names = await self.colab.sessions()
                    except Exception:  # noqa: BLE001
                        after_names = []
                    if name in after_names:
                        detected, detected_hm = await self._detect_session_specs(name)
                        actual = detected or gpu
                        if actual in self._upgrade_candidates and actual != (self.active_accelerator or "").upper():
                            live_base = str(self.upgrade.get("target_profile") or self.machine.profile or profile.id)
                            act_pid = self._effective_upgrade_profile_id(actual, live_base)
                            act_prof = self.profiles.get(act_pid, profile)
                            actual_hm = detected_hm or (act_prof.high_mem and actual in ("A100", "T4", "CPU"))
                            entry["state"] = "allocated"
                            entry["detail"] = "allocated"
                            return actual, actual_hm
                        await self._stop_session_quietly(name)
                    self.bus.publish("state", self.status())
                    break
                except Exception as exc:  # noqa: BLE001
                    is_to = is_ambiguous_timeout_error(exc)
                    if is_to:
                        self._upgrade_ambiguous_alloc = True
                        try:
                            after_names = await self.colab.sessions()
                        except Exception:  # noqa: BLE001
                            after_names = []
                        if name in after_names:
                            detected, detected_hm = await self._detect_session_specs(name)
                            actual = detected or gpu
                            actual_hm = detected_hm or use_high_mem
                            entry["state"] = "allocated"
                            entry["detail"] = "allocated"
                            return actual, actual_hm
                    if not is_retryable_alloc_error(exc):
                        entry["state"] = "error"
                        entry["detail"] = "fatal"
                        self.bus.publish("state", self.status())
                        raise
                    if is_session_limit_alloc_error(exc):
                        saw_rate_limit = True
                        gpu_rate_limited = True
                        entry["state"] = "session_limit"
                        entry["detail"] = "session_limit"
                    elif is_rate_limit_alloc_error(exc):
                        saw_rate_limit = True
                        gpu_rate_limited = True
                        entry["state"] = "rate_limited"
                        entry["detail"] = "rate_limited"
                    elif is_transient_network_error(exc):
                        gpu_network_err = True
                        entry["state"] = "network"
                        entry["detail"] = "network_reset"
                    else:
                        entry["state"] = "timeout" if is_to else "full"
                        entry["detail"] = "timeout" if is_to else "no_capacity"
                    self.bus.publish("log", f"[upgrade] {gpu} allocation refused ({entry['detail']}): {redact_secrets(str(exc))[:220]}")
                    self.bus.publish("state", self.status())
                    if gpu not in self._upgrade_candidates:
                        aborted_gpu = True
                        break
                    if attempt < retries:
                        r_delay = backoff_base * attempt * random.uniform(0.75, 1.25)
                        if r_delay > 0:
                            self.upgrade.update({"phase": "retry_wait", "cooldown_until": self.clock() + r_delay})
                            self.bus.publish("state", self.status())
                            try:
                                await self._run_upgrade_subtask(asyncio.sleep(r_delay))
                            except asyncio.CancelledError:
                                if not self._upgrade_subtask_aborted:
                                    raise
                                self._upgrade_subtask_aborted = False
                                if gpu not in self._upgrade_candidates:
                                    aborted_gpu = True
                                    break

            cands_after = [g for g in self._upgrade_candidates if g != (self.active_accelerator or "").upper()]
            next_idx = (cands_after.index(gpu) + 1) if gpu in cands_after else cursor
            if next_idx < len(cands_after):
                cursor = next_idx
                next_gpu = cands_after[cursor]
                if not aborted_gpu:
                    raw_step = backoff_base * (2 ** min(step_in_round, 3))
                    if backoff_base >= 1.0:
                        raw_step = min(25.0, raw_step)
                    if gpu_rate_limited:
                        sw_delay = max(60.0, backoff_base * 12.0) if backoff_base >= 1.0 else backoff_base * 12.0
                    elif gpu_network_err:
                        net_floor = 8.0 if backoff_base >= 1.0 else backoff_base * 2.0
                        sw_delay = max(net_floor, raw_step) * random.uniform(0.9, 1.1)
                    else:
                        sw_delay = raw_step * random.uniform(0.9, 1.1)
                    step_in_round += 1
                    if sw_delay > 0:
                        self.upgrade.update({"phase": "switching", "current_gpu": next_gpu, "cooldown_until": self.clock() + sw_delay})
                        self.bus.publish("state", self.status())
                        try:
                            await self._run_upgrade_subtask(asyncio.sleep(sw_delay))
                        except asyncio.CancelledError:
                            if not self._upgrade_subtask_aborted:
                                raise
                            self._upgrade_subtask_aborted = False
                continue

            head_gpu = cands_after[0] if cands_after else gpu
            if len(cands_after) >= 2 and not saw_rate_limit:
                head_delay = 0.0 if aborted_gpu else (
                    (backoff_base * random.uniform(0.9, 1.1)) if backoff_base > 0 else (min(0.02, base_cd) if base_cd > 0 else 0.0)
                )
                if head_delay > 0:
                    self.upgrade.update({"phase": "switching", "current_gpu": head_gpu, "cooldown_until": self.clock() + head_delay})
                    self.bus.publish("state", self.status())
                    try:
                        await self._run_upgrade_subtask(asyncio.sleep(head_delay))
                    except asyncio.CancelledError:
                        if not self._upgrade_subtask_aborted:
                            raise
                        self._upgrade_subtask_aborted = False
                round_no += 1
                cursor = 0
                step_in_round = 0
                continue

            cooldown = (max(60.0, base_cd * 2.0) if base_cd >= 1.0 else base_cd * 2.0) if saw_rate_limit else (
                (min(15.0, base_cd) if base_cd >= 1.0 else base_cd) * random.uniform(0.9, 1.1)
            )
            saw_rate_limit = False
            if cooldown > 0:
                self.upgrade.update({"phase": "cooldown", "current_gpu": "", "cooldown_until": self.clock() + cooldown})
                self.bus.publish("state", self.status())
                try:
                    await self._run_upgrade_subtask(asyncio.sleep(cooldown))
                except asyncio.CancelledError:
                    if not self._upgrade_subtask_aborted:
                        raise
                    self._upgrade_subtask_aborted = False
            round_no += 1
            cursor = 0
            step_in_round = 0

    async def _run_upgrade_flow(self, standby_name: str, pid: str, hold_min: int) -> None:
        try:
            base_profile = self.profiles[pid]
            alloc_gpu, alloc_hm = await self._allocate_upgrade_vm(standby_name, base_profile)
            if self.machine.state not in (State.READY, State.SWITCHING):
                raise ColabError("primary session stopped during upgrade allocation")
            live_base_pid = str(self.upgrade.get("target_profile") or self.machine.profile or pid)
            target_pid = self._effective_upgrade_profile_id(alloc_gpu, live_base_pid)
            target_profile = self.profiles[target_pid]
            now = self.clock()
            self._accrue()
            self.upgrade.update({
                "state": "warming",
                "phase": "warming",
                "target_profile": target_pid,
                "current_gpu": alloc_gpu,
                "allocated_gpu": alloc_gpu,
                "allocated_high_mem": alloc_hm,
                "allocated_at": now,
                "cooldown_until": None,
                "progress": {"stage": "bootstrap", "pct": 5},
            })
            self.persist()
            self.bus.publish("state", self.status())

            plan_wfs = self.workflows if target_pid == self.machine.profile else None
            plan = build_plan(target_profile, self.settings, plan_wfs, actual_accelerator=alloc_gpu, defer_tunnel=True)
            self._upgrade_on_demand = self._initial_on_demand_workflows(target_profile, plan)
            self.upgrade["on_demand"] = list(self._upgrade_on_demand)
            self._upgrade_pending_models = self._pending_hy15_models(plan)
            tgz = self._kit_tarball(plan)
            try:
                await self._upload_reliably(standby_name, tgz, "/content/kit.tgz", label="standby upload")
            finally:
                Path(tgz).unlink(missing_ok=True)
            if not await self.colab.wait_for_kernel(standby_name):
                raise ColabError("standby kernel did not become ready after upload")

            timeout = self.settings.auto_stop.boot_timeout_min * 60
            got_ready = False
            async for line in self.colab.exec_stream(standby_name, self._bootstrap_code(), min(timeout, 900)):
                if self._handle_upgrade_setup_line(line):
                    got_ready = True
            if not got_ready:
                raise ColabError("standby setup ended without KIT_READY")
            if self.machine.state not in (State.READY, State.SWITCHING):
                raise ColabError("primary session stopped during standby pre-warm")

            ready_now = self.clock()
            eff_hold = int(self.upgrade.get("hold_minutes") or hold_min)
            self.upgrade.update({
                "state": "ready",
                "phase": "ready",
                "target_profile": target_pid,
                "ready_at": ready_now,
                "hold_expires_at": ready_now + eff_hold * 60,
                "progress": {"stage": "ready", "pct": 100},
            })
            self._schedule_upgrade_hold_timer()
            self.persist()
            self.bus.publish("state", self.status())
            self._emit_event("upgrade_ready", {
                "profile": target_pid,
                "profile_title": target_profile.title,
                "accelerator": alloc_gpu,
                "current_accelerator": self.active_accelerator,
                "hold_minutes": eff_hold,
            })
            asyncio.create_task(self.refresh_usage())
        except asyncio.CancelledError:
            if self.machine.state not in (State.READY, State.SWITCHING) and self.upgrade.get("state") == "hunting":
                self.upgrade = self._empty_upgrade()
                self.persist()
                self.bus.publish("state", self.status())
            raise
        except Exception as exc:  # noqa: BLE001
            clean_exc = redact_secrets(str(exc))
            log.warning("background upgrade flow failed: %s", clean_exc)
            self.bus.publish("log", f"[upgrade] error: {clean_exc}")
            # Accrue any CU consumed by the standby VM before wiping upgrade state
            if self._accrue():
                self.ledger.save()
            # Safely release any half-allocated standby VM so it never leaks CU
            had_vm = bool(self.upgrade.get("allocated_gpu") or self._upgrade_ambiguous_alloc)
            if had_vm:
                self.live_consumption_rate = None
                await self._stop_session_quietly(standby_name)
                if self.machine.state == State.READY:
                    asyncio.create_task(self.refresh_usage())
            self.upgrade.update({
                **self._empty_upgrade(),
                "error": clip_redacted(clean_exc, 240),
            })
            self._upgrade_gpu_profiles = {}
            self._upgrade_ambiguous_alloc = False
            self.standby_cu = 0.0
            self.persist()
            self.bus.publish("state", self.status())
