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
from typing import Any, Callable

from . import stopper
from .budget import Ledger
from .colab import (
    ColabError,
    ColabRunner,
    is_ambiguous_timeout_error,
    is_rate_limit_alloc_error,
    is_retryable_alloc_error,
    is_transient_network_error,
    parse_nvidia_smi_vram,
)
from .config import DEFAULT_GPU_VRAM, Settings, read_secret_file
from .plan import build_fetch_plan, build_plan
from .profiles import VALID_ACCELERATORS, Profile, is_valid_gpu_tier
from .state import BOOT_STATES, Event, Machine, State

log = logging.getLogger("gate.session")

_SECRET_PATTERNS = [
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{20,}", re.IGNORECASE),
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(r"ya29\.[A-Za-z0-9_\-\.]+"),
    re.compile(r"1//[A-Za-z0-9_\-\.]+"),
    re.compile(r"ey[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}"),
    re.compile(r"(?:CF_TUNNEL_TOKEN|HF_TOKEN)['\":= ]+([A-Za-z0-9_\-\.]{20,})"),
]


def redact_secrets(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED_SECRET]", text)
    return text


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


@dataclass
class WakeResult:
    joined: bool
    state: str
    profile: str | None
    refused: str = ""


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
            s = str(data)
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
        self.progress: dict[str, Any] = {}
        #: steps that run concurrently with the main one (e.g. ComfyUI booting during the download)
        self.parallel: dict[str, dict[str, Any]] = {}
        self.stage_durations: dict[str, dict[str, Any]] = {}
        self.workflows: list[str] | None = None
        self.active_accelerator: str = ""
        self.active_high_mem: bool = False
        self.live_consumption_rate: float | None = None
        self.eligible_gpus: list[str] = []
        self.gpu_specs: dict[str, str] = self._load_gpu_specs()
        self._hunt_seq: int = 0
        self._hunt_candidates: list[str] = []
        self._hunt_loop: bool = settings.colab_loop_until_allocated
        self._alloc_subtask: asyncio.Task | None = None
        self._subtask_aborted_by_user: bool = False
        self._had_ambiguous_alloc: bool = False
        self.hunt: dict[str, Any] = self._empty_hunt()
        self.hunt_history: deque[dict[str, Any]] = deque(maxlen=80)
        self.event_hooks: list[Callable[[str, dict[str, Any]], Any]] = []
        self._task: asyncio.Task | None = None
        self._fetch_task: asyncio.Task | None = None
        self.on_demand: list[str] = []      # installed workflows whose models are not on the VM yet
        self.fetching: list[str] = []
        self.fetch_error = ""
        self._last_accrual = clock()
        self.machine.listeners.append(self._on_state_event)

    @staticmethod
    def _empty_hunt() -> dict[str, Any]:
        return {
            "active": False,
            "loop": True,
            "round": 0,
            "candidates": [],
            "current_gpu": "",
            "attempt": 0,
            "retries": 0,
            "phase": "idle",
            "started_at": None,
            "attempt_started_at": None,
            "cooldown_until": None,
            "attempts_total": 0,
        }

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
        st = ev.state.value
        for k, v in self.stage_durations.items():
            if v.get("duration") is None:
                v["duration"] = round(max(0.1, now - v.get("start", now)), 1)
        if st in ("allocating", "installing", "downloading", "booting", "smoke_testing"):
            self.stage_durations[st] = {"start": now, "duration": None}
        elif ev.state == State.READY:
            self.clients_zero_since = now if self.open_clients == 0 else None
            self.touch()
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
                                   "active_accelerator": self.active_accelerator,
                                   "active_high_mem": self.active_high_mem,
                                   "woken_by": self.woken_by,
                                   "woken_by_ip": self.woken_by_ip,
                                   "last_activity": self.last_activity,
                                   "progress": self.progress,
                                   "stage_durations": self.stage_durations}))
        tmp.replace(self.state_file)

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
            m.state, m.profile, m.reason = st, d.get("profile"), d.get("reason", "")
            m.since, m.session_started = d.get("since", self.clock()), d.get("session_started")
            m.extends_used = int(d.get("extends_used", 0))
            self.workflows = d.get("workflows")
            self.active_accelerator = str(d.get("active_accelerator") or "")
            self.active_high_mem = bool(d.get("active_high_mem", False))
            self.woken_by = str(d.get("woken_by") or "")
            self.woken_by_ip = str(d.get("woken_by_ip") or "")
            self.last_activity = d.get("last_activity", self.clock())
            self.progress = d.get("progress") or {}
            self.stage_durations = d.get("stage_durations") or {}
            if st == State.STOPPING:
                m.state = State.FAILED  # stop was interrupted; tick() will retry it
                m.reason = "stop interrupted by gate restart"
        if self.log_file.is_file():
            try:
                lines = self.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                self.bus.clear_logs()
                self.bus.total_logs = len(lines)
                maxlen = self.bus.logs.maxlen or 1000
                for line in lines[-maxlen:]:
                    self.bus.logs.append(line)
            except Exception as e:
                log.warning("failed to restore logs from %s: %s", self.log_file, e)

    async def reconcile(self) -> None:
        """After restart: if we think a VM exists, check Colab still has it."""
        if not self.machine.is_billing:
            return
        try:
            names = await self.colab.sessions()
        except ColabError as e:
            log.warning("reconcile failed: %s", e)
            return
        if self.settings.colab_session_name not in names:
            if self.boot_task_running():
                # a VM that is still being allocated is not listed yet -- do not kill the boot
                return
            async with self.lock:
                self._force(State.SLEEPING, "VM gone (released outside the gate)")
        else:
            if not self.active_accelerator:
                detected, detected_hm = await self._detect_session_specs(self.settings.colab_session_name)
                if detected:
                    self.active_accelerator = detected
                    self.active_high_mem = detected_hm
                    self.persist()
            try:
                await self.colab.touch_heartbeat(self.settings.colab_session_name)
            except Exception as e:
                log.warning("colab touch_heartbeat failed: %s", e)
            if self.machine.is_booting:
                # setup output stream is lost on restart; the VM keeps booting, readiness is probed via the tunnel
                self.bus.publish("log", "gate restarted during boot; re-attaching and probing backend")

    def _force(self, st: State, reason: str) -> None:
        m = self.machine
        prev = m.state
        m.state, m.reason, m.since = st, reason, self.clock()
        if st == State.SLEEPING:
            m.session_started = None
            self.active_accelerator = ""
            self.active_high_mem = False
            self.woken_by = ""
            self.woken_by_ip = ""
        self.persist()
        self.bus.publish("state", self.status())
        if prev != st:
            ev = Event(m.since, st, reason)
            for fn in list(m.listeners):
                if fn != self._on_state_event:
                    fn(ev)

    def _cu_per_hour(self) -> float:
        if self.active_accelerator and self.live_consumption_rate is not None and self.live_consumption_rate > 0:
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
        return {
            **m.snapshot(),
            "accelerator": self.active_accelerator,
            "woken_by": self.woken_by,
            "server_time": now,
            "busy": m.state not in (State.SLEEPING, State.READY, State.FAILED),
            "progress": self.progress,
            "parallel": dict(self.parallel),
            "stage_durations": durs,
            "enable_smoke_test": self.settings.enable_smoke_test,
            "remaining_s": d.remaining_s,
            "warn": d.warn,
            "can_extend": stopper.can_extend(self.settings.auto_stop, m.extends_used),
            "cu": {"today": self.ledger.today(), "month": self.ledger.month(), "balance": self.ledger.balance,
                   "per_hour": self._cu_per_hour(), "live_rate": self.live_consumption_rate},
            "gpus": self.gpu_catalog(),
            "eligible_gpus": list(self.eligible_gpus),
            "hunt": {**self.hunt, "history": list(self.hunt_history)},
            "backend_url": self.settings.backend_url,
            "clients": self.open_clients,
            "default_view": self.settings.default_view,
            "models": {"on_demand": list(self.on_demand), "fetching": list(self.fetching),
                       "fetch_error": self.fetch_error},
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

    async def wake(self, profile_id: str | None, by: str = "", ip: str = "",
                   workflows: list[str] | None = None, accelerator: str | None = None,
                   accelerators: list[str] | None = None,
                   loop_until_allocated: bool | None = None) -> WakeResult:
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
            ok, why = stopper.admit_wake(self.settings.auto_stop, self.clock(), self.ledger.today(),
                                         self.ledger.month(), self.ledger.balance)
            if not ok:
                return WakeResult(False, m.state.value, m.profile, refused=why)
            if m.state == State.FAILED:
                await self._stop_locked("restart after failure")
            self._archive_logs()
            self.bus.clear_logs()
            self.log_file.unlink(missing_ok=True)
            self.stage_durations = {"allocating": {"start": self.clock(), "duration": None}}
            self.woken_by = by or ""
            self.woken_by_ip = ip or ""
            self.active_accelerator = ""
            self.active_high_mem = False
            self._had_ambiguous_alloc = False
            self.live_consumption_rate = None
            self._last_accrual = self.clock()
            self._hunt_loop = (
                self.settings.colab_loop_until_allocated
                if loop_until_allocated is None
                else bool(loop_until_allocated)
            )
            self.hunt_history.clear()
            self.hunt = {
                **self._empty_hunt(),
                "active": True,
                "loop": self._hunt_loop,
                "started_at": self.clock(),
            }
            m.profile, self.workflows, self.progress = pid, workflows, {}
            self.parallel = {}
            m.to(State.ALLOCATING, f"wake by {by or ip or 'unknown'}")
            self.last_activity = self.clock()
            self.persist()
            self._task = asyncio.create_task(
                self._boot(pid, requested_accelerator=req_accel, requested_accelerators=req_list)
            )
            return WakeResult(False, m.state.value, pid)

    async def update_hunt(self, accelerators: list[str] | None = None,
                          profile_id: str | None = None) -> dict[str, Any]:
        """Hot-update candidate GPUs and/or target profile while waiting in State.ALLOCATING."""
        _, req_list = self._normalize_accelerators(None, accelerators) if accelerators is not None else (None, None)
        async with self.lock:
            if self.machine.state != State.ALLOCATING or self.active_accelerator:
                raise RuntimeError("not_allocating")
            if profile_id is not None and profile_id != "":
                self.reload_profiles()
                if profile_id not in self.profiles:
                    raise KeyError(profile_id)
                if self.machine.profile != profile_id:
                    self.machine.profile = profile_id
                    self.bus.publish("log", f"target profile updated to '{profile_id}' while waiting for GPU")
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

    async def extend(self) -> bool:
        async with self.lock:
            if not stopper.can_extend(self.settings.auto_stop, self.machine.extends_used):
                return False
            self.machine.extends_used += 1
            self.persist()
            self.bus.publish("state", self.status())
            return True

    async def switch(self, profile_id: str, by: str = "", ip: str = "") -> WakeResult:
        """Hot-update target profile if still queued in ALLOCATING; else cold switch (stop, then wake)."""
        self.reload_profiles()
        if profile_id not in self.profiles:
            raise KeyError(profile_id)
        if self.machine.state == State.ALLOCATING and not self.active_accelerator:
            await self.update_hunt(profile_id=profile_id)
            return WakeResult(False, self.machine.state.value, profile_id)
        async with self.lock:
            if self.machine.state == State.READY:
                self.machine.to(State.SWITCHING, f"switch to {profile_id} by {by or ip}")
                await self._stop_locked(f"switch to {profile_id}")
        return await self.wake(profile_id, by=by, ip=ip)

    async def fetch(self, workflow_ids: list[str]) -> str:
        """Download the models of extra workflows onto the running VM (on demand). Returns '' or a refusal."""
        m = self.machine
        if m.state != State.READY or not m.profile:
            return "not_ready"
        if self._fetch_task and not self._fetch_task.done():
            return "fetch_in_progress"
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
        self.bus.publish("state", self.status())
        self._fetch_task = asyncio.create_task(self._fetch(plan))
        return ""

    async def _fetch(self, plan: dict) -> None:
        name = self.settings.colab_session_name
        fd = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        try:
            json.dump(plan, fd)
            fd.close()
            await self.colab.upload(name, fd.name, "/content/kit/fetch-plan.json")
            code = ("import os, runpy\nos.environ['KIT_PLAN']='/content/kit/fetch-plan.json'\n"
                    "_kit = runpy.run_path('/content/kit/colab/setup.py', run_name='__main__'); del _kit\n")
            async for line in self.colab.exec_stream(name, code, self.settings.auto_stop.boot_timeout_min * 60):
                self.handle_line(line)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.fetch_error = str(e)[:300]
        finally:
            Path(fd.name).unlink(missing_ok=True)
            self.fetching = []
            self.bus.publish("state", self.status())

    def touch(self) -> None:
        self.last_activity = self.clock()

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
        self.persist()
        need_remote_stop = bool(self.active_accelerator or self._had_ambiguous_alloc)
        if need_remote_stop:
            try:
                await self.colab.stop(self.settings.colab_session_name)
            except ColabError as e:
                msg = str(e).lower()
                if any(k in msg for k in ("not found", "no such", "404", "unknown", "already")):
                    log.info("colab stop %s: instance already gone (%s)", self.settings.colab_session_name, e)
                elif not self.active_accelerator and is_transient_network_error(e):
                    log.warning("colab stop %s hit transient network error while unallocated (%s); sleeping cleanly",
                                self.settings.colab_session_name, e)
                else:
                    if is_transient_network_error(e):
                        await asyncio.sleep(2.0)
                        try:
                            await self.colab.stop(self.settings.colab_session_name)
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
        self._had_ambiguous_alloc = False
        self.live_consumption_rate = None
        self.hunt = self._empty_hunt()
        self.woken_by = ""
        self.woken_by_ip = ""
        self.progress = {}
        self.parallel = {}
        self.on_demand, self.fetching = [], []
        if self._fetch_task and not self._fetch_task.done():
            self._fetch_task.cancel()
        self.persist()
        self.ledger.save()

    def _accrue(self) -> None:
        now = self.clock()
        if self.machine.is_billing and not (
            self.machine.state in (State.ALLOCATING, State.FAILED) and not self.active_accelerator
        ):
            self.ledger.add((now - self._last_accrual) / 3600 * self._cu_per_hour(), now)
        self._last_accrual = now

    def _snapshot(self) -> stopper.Snapshot:
        m = self.machine
        is_hunting = bool(m.state == State.ALLOCATING and not self.active_accelerator and self.hunt.get("active"))
        return stopper.Snapshot(
            now=self.clock(), state=m.state, state_since=m.since, session_started=m.session_started,
            last_activity=self.last_activity, queue_busy=self.queue_busy, open_clients=self.open_clients,
            clients_zero_since=self.clients_zero_since, extends_used=m.extends_used,
            cu_today=self.ledger.today(), cu_month=self.ledger.month(), cu_balance=self.ledger.balance,
            hunting=is_hunting)

    async def tick(self) -> stopper.Decision:
        self._accrue()
        self.ledger.save()
        d = stopper.evaluate(self.settings.auto_stop, self._snapshot())
        if d.stop:
            self.bus.publish("log", f"auto-stop: {d.reason}")
            await self.stop(f"auto:{d.reason}")
        elif d.warn:
            self.bus.publish("warn", {"warn": d.warn, "remaining_s": d.remaining_s})
        return d

    def _kit_tarball(self, plan: dict) -> str:
        fd = tempfile.NamedTemporaryFile(suffix=".tgz", delete=False)
        colab_dir = REPO_ROOT / "packages/colab" if (REPO_ROOT / "packages/colab").is_dir() else REPO_ROOT / "colab"
        with tarfile.open(fileobj=fd, mode="w:gz") as tar:
            tar.add(colab_dir, arcname="colab",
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
                self.on_demand = [w for w in self.on_demand if w not in (d.get("workflows") or [])]
            else:
                self.fetch_error = str(d.get("error", "fetch failed"))
            self.bus.publish("state", self.status())
        elif clean.startswith("KIT_READY"):
            if self.machine.state != State.READY and self.machine.can(State.READY):
                self.clients_zero_since = self.clock() if self.open_clients == 0 else None
                self.touch()
                self.machine.to(State.READY, "ComfyUI ready")
                prof_obj = self.profiles.get(self.machine.profile or "")
                self._emit_event("ready", {
                    "profile": self.machine.profile or "",
                    "profile_title": prof_obj.title if prof_obj else (self.machine.profile or ""),
                    "accelerator": self.active_accelerator,
                })
        elif clean.startswith("KIT_FAILED"):
            if self.machine.state not in (State.FAILED, State.STOPPING, State.SLEEPING):
                self.machine.to(State.FAILED, clean[len("KIT_FAILED"):].strip() or "setup failed")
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

    def _push_hunt_history(self, round_no: int, gpu: str, attempt: str, state: str, detail: str) -> dict[str, Any]:
        self._hunt_seq += 1
        entry = {
            "id": self._hunt_seq,
            "ts": self.clock(),
            "round": round_no,
            "gpu": gpu,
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

    async def _allocate_vm(self, name: str, profile: Profile,
                           requested_accelerator: str | None,
                           requested_accelerators: list[str] | None = None) -> tuple[str, bool]:
        if requested_accelerators:
            candidates = list(requested_accelerators)
        else:
            primary = requested_accelerator or profile.accelerator or self.settings.colab_accelerator
            candidates = []
            for g in [primary, *profile.fallback_accelerators, *self.settings.colab_fallback_accelerators]:
                g_up = (g or "").strip().upper()
                if g_up and g_up not in candidates:
                    candidates.append(g_up)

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

        existing = await self.colab.sessions()
        if name in existing:
            detected, detected_hm = await self._detect_session_specs(name)
            cur_prof = self.profiles.get(self.machine.profile or profile.id, profile)
            gpu = detected or self._hunt_candidates[0]
            high_mem = detected_hm or (cur_prof.high_mem and gpu in ("A100", "T4", "CPU"))
            self.hunt.update({"active": False, "phase": "allocated", "current_gpu": gpu})
            self.bus.publish("log", f"reusing existing Colab {gpu} VM '{name}' …")
            return gpu, high_mem

        last_err: Exception | None = None
        round_no = 1
        cursor = 0
        step_in_round = 0
        saw_rate_limit = False

        while True:
            cands = list(self._hunt_candidates)
            if not cands:
                cands = list(candidates)
                self._hunt_candidates = list(cands)
            if cursor >= len(cands):
                cursor = 0
            gpu = cands[cursor]
            cur_prof = self.profiles.get(self.machine.profile or profile.id, profile)
            use_high_mem = bool(cur_prof.high_mem and gpu in ("A100", "T4", "CPU"))
            aborted_gpu = False
            gpu_rate_limited = False
            gpu_network_err = False

            for attempt in range(1, retries + 1):
                if gpu not in self._hunt_candidates:
                    aborted_gpu = True
                    break
                self.hunt.update({
                    "active": True,
                    "loop": self._hunt_loop,
                    "round": round_no,
                    "candidates": list(self._hunt_candidates),
                    "current_gpu": gpu,
                    "attempt": attempt,
                    "retries": retries,
                    "phase": "trying",
                    "attempt_started_at": self.clock(),
                    "cooldown_until": None,
                    "attempts_total": int(self.hunt.get("attempts_total", 0)) + 1,
                })
                entry = self._push_hunt_history(round_no, gpu, f"{attempt}/{retries}", "trying", "trying")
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
                    # Only probe remote sessions when a timeout left assignment ambiguous;
                    # explicit 503/429/network/auth rejections skip the extra CLI round-trip.
                    if is_to:
                        self._had_ambiguous_alloc = True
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
                    if not is_retryable_alloc_error(exc):
                        entry["state"] = "error"
                        entry["detail"] = "fatal"
                        self.hunt.update({"active": False, "phase": "idle", "cooldown_until": None})
                        self.bus.publish("state", self.status())
                        raise
                    is_rl = is_rate_limit_alloc_error(exc)
                    is_net = is_transient_network_error(exc)
                    if is_rl:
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
                                if gpu not in self._hunt_candidates:
                                    aborted_gpu = True
                                    break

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
                continue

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
            round_no += 1
            cursor = 0
            step_in_round = 0

    async def _boot(self, pid: str, requested_accelerator: str | None = None,
                    requested_accelerators: list[str] | None = None) -> None:
        name = self.settings.colab_session_name
        try:
            profile = self.profiles[pid]
            # a fresh boot must not inherit the previous session's download telemetry
            # (stale bytes/ETA would be shown next to "allocating")
            self.progress = {}
            self.parallel = {}
            allocated_gpu, allocated_high_mem = await self._allocate_vm(
                name, profile, requested_accelerator, requested_accelerators=requested_accelerators
            )
            pid = self.machine.profile or pid
            profile = self.profiles[pid]
            now = self.clock()
            self.machine.session_started = now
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
            plan = build_plan(profile, self.settings, self.workflows, actual_accelerator=allocated_gpu)
            self.on_demand, self.fetching, self.fetch_error = sorted(plan.get("on_demand") or {}), [], ""
            tgz = self._kit_tarball(plan)
            try:
                await self.colab.upload(name, tgz, "/content/kit.tgz")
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
            log.exception("boot failed")
            self.bus.publish("log", f"boot error: {e}")
            if self.machine.state not in (State.FAILED, State.STOPPING, State.SLEEPING):
                self.machine.to(State.FAILED, str(e)[:300])
        finally:
            self.persist()

    def boot_task_running(self) -> bool:
        return bool(self._task and not self._task.done())

    def is_boot_state(self) -> bool:
        return self.machine.state in BOOT_STATES
