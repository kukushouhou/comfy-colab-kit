# Auto-Stop, Wake Admission, and CU Budget Management

Comfy Colab Kit tracks compute units (CU) across the shared instance. The gate checks for work before releasing an active GPU. Completing work and showing the final countdown can consume CU beyond a configured limit.

---

## 1. Decision Flowchart (`Session.tick`)

The gate evaluates the timers about every 30 seconds and rechecks imminent shutdowns on its shorter background cycle.

```mermaid
flowchart TD
    Tick["Session.tick() (Runs Every 30 Seconds)"] --> CheckBilling{Is Session in\nBilling State?}
    CheckBilling -- No --> Sleep["Idle Wait (sleeping / stopping)"]
    CheckBilling -- Yes --> CheckFailed{State == failed?}

    CheckFailed -- Yes --> CheckGrace{"GPU attached, stop not interrupted,\nand retry window still open?"}
    CheckGrace -- Yes --> Retry["Keep GPU for retry or manual stop\n(3 min by default, CU still accrue)"]
    CheckGrace -- No --> StopVM["Trigger colab stop\n(Release GPU immediately)"]
    CheckFailed -- No --> CheckBootTimeout{Boot duration >\nBOOT_TIMEOUT_MIN?}

    CheckBootTimeout -- Yes --> StopVM
    CheckBootTimeout -- No --> IsReady{Ready?}
    IsReady -- No --> Startup{Time or usage limit reached?}
    Startup -- Yes --> StopVM
    Startup -- No --> Continue
    IsReady -- Yes --> CheckPolicy{Quiet hours or usage limit?}

    CheckPolicy -- Yes --> Pause[Pause new dispatch and finish current work]
    Pause --> CheckQueue
    CheckPolicy -- No --> CheckQueue{Protected work or still checking?}
    CheckQueue -- Yes --> Continue[Defer and recheck]
    CheckQueue -- No --> Countdown[Show earliest effective shutdown time]
    Countdown --> Confirm{Deadline reached and no protected work?}
    Confirm -- Yes --> StopVM
    Confirm -- No --> Continue
```

---

## 2. Wake Admission Rules (`admit_wake`)

Before `colab new` is called, the gate evaluates admission policies. If a rule triggers, the request is rejected with `409 Conflict`:

| Reason | Condition | Environment Variable |
|---|---|---|
| `quiet_hours` | Current local time is inside the prohibited window (supports midnight wrap, e.g. `23:30-07:00`) | `QUIET_HOURS`, `TZ` |
| `daily_budget` | Compute units accrued today ≥ daily threshold | `DAILY_CU_BUDGET` (0 = disabled) |
| `monthly_budget` | Compute units accrued this month ≥ monthly threshold | `MONTHLY_CU_BUDGET` (0 = disabled) |
| `low_balance` | Balance reported by `colab ccu-info` < safety threshold | `MIN_CU_BALANCE` |

---

## 3. Auto-Stop Rules (`evaluate`, in Priority Order)

| Reason | Trigger Condition | Knob / Variable |
|---|---|---|
| `failed` | Keep the attached GPU for a retry until the countdown expires. Compute units still accrue. Skip the countdown if no GPU is attached or a stop failed or was interrupted. | `FAILED_GRACE_MIN` (default 3 minutes, 0 disables the countdown) |
| `boot_timeout` | VM has been in a boot state longer than allowed limit | `BOOT_TIMEOUT_MIN` (default: 40m) |
| `quiet_hours` / `daily_budget` / `monthly_budget` / `low_balance` | Finish the active task and pause durable dispatch until next wake | Checked during billing and before dispatch |
| `max_session` | Session duration reaches the base cap plus default extensions and any extra time granted in minutes | `MAX_SESSION_HOURS` (default: 6h), `EXTEND_HOURS` |
| `idle` | No tasks or qualifying activity for N minutes | `IDLE_TIMEOUT_MIN` (default: 30m) |
| `page_closed` | ComfyUI queue is empty AND all browser tabs / overlays closed for N minutes | `STOP_ON_PAGE_CLOSE_MIN` (unset: off, example: 5m) |

---

## 🛡️ Fail-Safe 1: Queue-Aware Inactivity Guard

The gate evaluates inactivity using two complementary rules:
1. **`idle` (`IDLE_TIMEOUT_MIN`)** measures time since activity such as a proxied request, a client WebSocket message, task completion or a request to continue using the instance. Polling gate status and receiving server events do not restart it.
2. **`page_closed` (`STOP_ON_PAGE_CLOSE_MIN`)**: Measures elapsed time since the last active browser tab or client overlay disconnected.

> [!IMPORTANT]
> **Active generation protection**
> The session cap, idle timer and closed-page timer wait for runnable jobs on the current profile, input preparation, generation and output storage. If the timer has expired, the gate gives at least 60 seconds after the work finishes. Saving retries reuse the original job and any outputs already copied.

If the HTTP queue check fails, the gate asks the Colab kernel to check ComfyUI locally. Once the normal deadline has passed and both checks have been inconclusive for 20 continuous minutes, the gate starts a 60-second countdown. A positive work signal cancels shutdown. The gate checks again before requesting release. An undetectable job can still be interrupted in this case.

The studio shows a shutdown countdown only in the final minute. The dialog appears first. Minimize it to keep a countdown banner visible, or use **Keep using** to restart the idle timer. Extending an expired session adds time from now. A new runnable job dismisses an ordinary countdown. You can check the deadline in the GPU panel at any time.

At a usage limit or during quiet hours, extensions are unavailable. The active job finishes and the waiting jobs remain in the durable queue for the next permitted wake. With queue interception disabled, ComfyUI keeps its own queue on the VM. Already submitted prompts finish before release and further direct submissions are refused. Manual shutdown still takes effect immediately.

---

## 🛡️ Fail-Safe 2: The Colab-Side Heartbeat Watchdog

What happens if the VPS crashes, Docker daemon halts, or network connectivity between the VPS and Colab drops? Without a mechanism running directly on the VM, the remote Colab instance would continue running and draining Compute Units until your Google quota hit zero.

Comfy Colab Kit solves this with a Colab-side watchdog that runs as its **own process** on the VM
(`packages/colab/setup.py`, started with `KIT_WATCHDOG_ONLY=1`). It is deliberately *not* a thread
inside the setup cell: setup.py returns once ComfyUI is ready so the Jupyter kernel stays free for
later `colab exec` calls (the gate heartbeat and the on-demand model fetch both need the kernel),
and a separate process keeps the cost guard alive after that.
1. The gate touches the Colab kernel every ~90 seconds (the same exec that refreshes
   `/content/kit_heartbeat`), which is also what keeps an idle runtime from being reclaimed.
2. A responding gate controls the deadline. After the time cap, a stale heartbeat (over 150 seconds) starts local checks. Before the cap, the watchdog uses **`WATCHDOG_GATE_LOST_MIN`** (default 20 minutes). Local queued or running work defers release. If the gate is lost for the full timeout and ComfyUI is also unreachable, the watchdog still limits unattended spend.
3. After two consecutive overdue checks a minute apart without active work, the watchdog executes Google Colab's native kernel self-termination command:
   ```python
   from google.colab import runtime
   runtime.unassign()
   ```
   This requests release independently of the gate. If the management service is also unreachable, the gate must reconnect to confirm that the instance has stopped.

---

## 📊 Local Compute Unit (CU) Ledger

Compute units accrue continuously whenever the session is in a billing state (`allocating`, `installing`, `downloading`, `booting`, `smoke_testing`, `ready`, `switching`, `failed`).
- The gate updates an on-disk ledger (`data/state/cu_ledger.json`) tracking `today` and `month` usage based on `CU_PER_HOUR` (default: 1.71 for Colab L4).
- The background loop queries `colab ccu-info` periodically to refresh the ground-truth Google balance.
- Live CU metrics are surfaced to viewers on the Wake card and exposed via `GET /_gate/status`.
