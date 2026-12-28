"""Pure auto-stop / wake-admission rules. No I/O: the app feeds in a Snapshot
and acts on the returned Decision, which keeps every rule unit-testable."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .config import AutoStop, in_quiet_hours
from .state import State


@dataclass(frozen=True)
class Snapshot:
    now: float
    state: State
    state_since: float
    session_started: float | None
    last_activity: float  # last HTTP request or ws client message
    queue_busy: bool  # ComfyUI queue non-empty
    open_clients: int  # connected ws clients (tabs)
    clients_zero_since: float | None
    extends_used: int
    cu_today: float
    cu_month: float
    cu_balance: float | None
    hunting: bool = False
    extra_session_s: float = 0.0
    boot_started: float | None = None
    has_active_vm: bool = False
    stop_interrupted: bool = False


@dataclass(frozen=True)
class Decision:
    stop: bool
    reason: str = ""
    warn: str = ""
    remaining_s: float | None = None


def session_limit_s(cfg: AutoStop, extends_used: int, extra_session_s: float = 0.0) -> float:
    return (cfg.max_session_hours + extends_used * cfg.extend_hours) * 3600 + max(0.0, float(extra_session_s))


def can_extend(cfg: AutoStop, extends_used: int) -> bool:
    return extends_used < cfg.extend_max_times


def admit_wake(cfg: AutoStop, now: float, cu_today: float, cu_month: float, cu_balance: float | None) -> tuple[bool, str]:
    t = datetime.fromtimestamp(now).time()
    if in_quiet_hours(cfg.quiet_hours, t):
        return False, "quiet_hours"
    if cfg.daily_cu_budget and cu_today >= cfg.daily_cu_budget:
        return False, "daily_budget"
    if cfg.monthly_cu_budget and cu_month >= cfg.monthly_cu_budget:
        return False, "monthly_budget"
    if cu_balance is not None and cu_balance < cfg.min_cu_balance:
        return False, "low_balance"
    return True, ""


def evaluate(cfg: AutoStop, s: Snapshot) -> Decision:
    if s.state in (State.SLEEPING, State.STOPPING):
        return Decision(False)
    if s.state == State.FAILED:
        # Give a 3-minute grace countdown when a live GPU VM is still attached so the user can
        # retry on the same GPU without losing a hard-won A100/G4; auto-stop if unattended.
        if s.stop_interrupted or not s.has_active_vm or cfg.failed_grace_min <= 0:
            return Decision(True, "failed")
        left = cfg.failed_grace_min * 60 - (s.now - s.state_since)
        if left <= 0:
            return Decision(True, "failed", remaining_s=0)
        return Decision(False, warn="failed_countdown", remaining_s=left)
    boot_like = s.state in (
        State.ALLOCATING, State.SWITCHING, State.INSTALLING,
        State.DOWNLOADING, State.BOOTING, State.SMOKE_TESTING,
    )
    boot_origin = s.boot_started if s.boot_started is not None else (s.session_started or s.state_since)
    if boot_like and not s.hunting and s.now - boot_origin > cfg.boot_timeout_min * 60:
        return Decision(True, "boot_timeout")
    t = datetime.fromtimestamp(s.now).time()
    if in_quiet_hours(cfg.quiet_hours, t):
        return Decision(True, "quiet_hours")
    if cfg.daily_cu_budget and s.cu_today >= cfg.daily_cu_budget:
        return Decision(True, "daily_budget")
    if cfg.monthly_cu_budget and s.cu_month >= cfg.monthly_cu_budget:
        return Decision(True, "monthly_budget")
    if s.cu_balance is not None and s.cu_balance < cfg.min_cu_balance:
        return Decision(True, "low_balance")
    remaining = None
    if s.session_started is not None and not s.hunting:
        remaining = session_limit_s(cfg, s.extends_used, s.extra_session_s) - (s.now - s.session_started)
        if remaining <= 0:
            return Decision(True, "max_session", remaining_s=0)
    if s.state != State.READY:
        return Decision(False, remaining_s=remaining)
    if not s.queue_busy:
        if cfg.idle_timeout_min and s.now - s.last_activity >= cfg.idle_timeout_min * 60:
            return Decision(True, "idle", remaining_s=remaining)
        if (cfg.stop_on_page_close_min and s.open_clients == 0 and s.clients_zero_since is not None
                and (s.now - s.state_since >= 180)
                and (s.now - s.last_activity >= 60)
                and s.now - s.clients_zero_since >= cfg.stop_on_page_close_min * 60):
            return Decision(True, "page_closed", remaining_s=remaining)
    warn = ""
    if remaining is not None and remaining <= cfg.warn_before_min * 60:
        warn = "session_ending"
    return Decision(False, warn=warn, remaining_s=remaining)
