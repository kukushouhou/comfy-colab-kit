"""Pure auto-stop / wake-admission rules. No I/O: the app feeds in a Snapshot
and acts on the returned Decision, which keeps every rule unit-testable."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .config import AutoStop, in_quiet_hours
from .state import State

COUNTDOWN_S = 60
UNKNOWN_QUEUE_S = 20 * 60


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
    queue_unknown: bool = False
    unknown_since: float | None = None
    work: str = ""
    restricted: str = ""
    not_before: float = 0.0


@dataclass(frozen=True)
class Decision:
    stop: bool
    reason: str = ""
    warn: str = ""
    remaining_s: float | None = None
    deadline: float | None = None
    trigger: str = ""
    phase: str = ""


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
    restriction = s.restricted or admit_wake(cfg, s.now, s.cu_today, s.cu_month, s.cu_balance)[1]
    remaining = None
    deadlines: list[tuple[float, str]] = []
    if s.session_started is not None and not s.hunting:
        end = s.session_started + session_limit_s(cfg, s.extends_used, s.extra_session_s)
        remaining = max(0.0, end - s.now)
        deadlines.append((end, "max_session"))
    if s.state != State.READY:
        if restriction or remaining == 0:
            return Decision(True, restriction or "max_session", remaining_s=remaining)
        return Decision(False, remaining_s=remaining)

    if cfg.idle_timeout_min:
        deadlines.append((s.last_activity + cfg.idle_timeout_min * 60, "idle"))
    if cfg.stop_on_page_close_min and not s.open_clients and s.clients_zero_since is not None:
        deadlines.append((max(s.state_since + 180, s.last_activity + 60,
                              s.clients_zero_since + cfg.stop_on_page_close_min * 60), "page_closed"))
    if restriction:
        # A charge or schedule limit cannot be postponed by ordinary HTTP activity.
        at, trigger = s.not_before, restriction
    elif deadlines:
        at, trigger = min(deadlines)
    else:
        return Decision(False, remaining_s=remaining)

    # Only a durable job still waiting for dispatch can survive a restricted shutdown.
    if s.queue_busy or (s.work and (not restriction or s.work != "queued")):
        due = bool(restriction or at <= s.now)
        phase = s.work if s.work in ("saving", "direct", "save_failed") else "running"
        return Decision(False, remaining_s=remaining, trigger=trigger if due else "",
                        phase=phase if due or phase in ("saving", "save_failed") else "busy")
    if s.queue_unknown:
        # Only a sustained loss of both observations can expire. Positive evidence
        # of work always wins above, including a local save with an empty GPU queue.
        start = max(0 if restriction else at, (s.unknown_since or 0) + UNKNOWN_QUEUE_S)
        if s.unknown_since is None or s.now < start:
            return Decision(False, remaining_s=remaining, trigger=trigger, phase="checking")
        at, trigger = start + COUNTDOWN_S, "unconfirmed"
    at = max(at, s.not_before)
    due = s.now >= at
    warning = remaining is not None and remaining <= cfg.warn_before_min * 60
    return Decision(due, reason=trigger if due else "", remaining_s=remaining,
                    warn="session_ending" if warning and not due and not restriction else "",
                    deadline=at, trigger=trigger, phase="countdown")
