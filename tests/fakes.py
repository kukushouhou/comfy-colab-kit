import asyncio


class FakeColab:
    """In-memory stand-in for the colab CLI. Counts calls; never touches Google."""

    def __init__(self, lines=None, new_delay=0.05, exec_gate: asyncio.Event | None = None):
        self.calls: list[str] = []
        self.new_kwargs: list[dict] = []
        self.live: set[str] = set()
        self.live_details: dict[str, dict[str, str]] = {}
        self.unassigned_vms: list[dict] = []
        self.lines = lines if lines is not None else [
            "KIT_STAGE bootstrap start", "KIT_STAGE bootstrap done 1.0",
            "KIT_STAGE download start", 'KIT_PROGRESS download {"done_gb": 1, "total_gb": 2}',
            "KIT_STAGE comfy_boot start", "KIT_STAGE smoke start", 'KIT_READY {"total_s": 5}']
        self.new_delay = new_delay
        self.exec_gate = exec_gate
        self.exec_code = ""

    def add_browser_gpu(self, accelerator: str = "L4", high_mem: bool = False, endpoint: str = "") -> dict:
        acc = accelerator.strip().upper()
        ep = endpoint or f"gpu-{acc.lower()}-s-web-{len(self.unassigned_vms) + 1}"
        vm = {"accelerator": acc, "high_mem": bool(high_mem), "endpoint": ep}
        self.unassigned_vms.append(vm)
        return vm

    def clear_browser_gpus(self) -> None:
        self.unassigned_vms.clear()

    async def sessions(self):
        self.calls.append("sessions")
        names = sorted(self.live)
        if self.unassigned_vms and "?" not in names:
            names.append("?")
        return names

    async def session_details(self):
        self.calls.append("session_details")
        out = {k: dict(v) for k, v in self.live_details.items() if k in self.live}
        if self.unassigned_vms and "?" not in out:
            u = self.unassigned_vms[0]
            out["?"] = {
                "endpoint": u["endpoint"],
                "hardware": u["accelerator"],
                "shape": "High-RAM" if u["high_mem"] else "Standard",
                "variant": "GPU",
                "accelerator": u["accelerator"],
            }
        return out

    async def adopt_unassigned(
        self,
        name: str,
        candidates: list[str] | None = None,
        allow_any_gpu: bool = True,
        *,
        dry_run: bool = False,
        ignore_target_local: bool = False,
    ):
        self.calls.append("peek_unassigned" if dry_run else "adopt_unassigned")
        if not ignore_target_local and name in self.live and name in self.live_details:
            d = self.live_details[name]
            acc = str(d.get("accelerator") or "L4").upper()
            return {
                "adopted": not dry_run,
                "available": True,
                "accelerator": acc,
                "high_mem": "high" in str(d.get("shape") or "").lower(),
                "endpoint": str(d.get("endpoint") or f"gpu-{acc.lower()}-s-fake"),
            }
        if not self.unassigned_vms:
            return None
        cands = [str(c).strip().upper() for c in (candidates or []) if str(c).strip()]
        chosen_idx = None
        for want in cands:
            for idx, vm in enumerate(self.unassigned_vms):
                if vm["accelerator"] == want:
                    chosen_idx = idx
                    break
            if chosen_idx is not None:
                break
        if chosen_idx is None and allow_any_gpu:
            chosen_idx = 0
        if chosen_idx is None:
            return None
        if dry_run:
            vm = self.unassigned_vms[chosen_idx]
            return {
                "adopted": False,
                "available": True,
                "accelerator": vm["accelerator"],
                "high_mem": bool(vm["high_mem"]),
                "endpoint": vm["endpoint"],
            }
        vm = self.unassigned_vms.pop(chosen_idx)
        acc = vm["accelerator"]
        hm = bool(vm["high_mem"])
        ep = vm["endpoint"]
        self.live.add(name)
        self.live_details[name] = {
            "endpoint": ep,
            "hardware": acc,
            "shape": "High-RAM" if hm else "Standard",
            "variant": "GPU",
            "accelerator": acc,
        }
        return {"adopted": True, "available": True, "accelerator": acc, "high_mem": hm, "endpoint": ep}

    async def new(self, name, accelerator, high_mem=False, timeout=180):
        self.calls.append(f"new:{name}:{accelerator}")
        self.new_kwargs.append({"name": name, "accelerator": accelerator, "high_mem": high_mem, "timeout": timeout})
        await asyncio.sleep(self.new_delay)
        self.live.add(name)
        self.live_details[name] = {
            "endpoint": f"gpu-{accelerator.lower()}-s-fake",
            "hardware": accelerator,
            "accelerator": accelerator,
        }

    async def upload(self, name, src, dst):
        self.calls.append("upload")

    async def exec_stream(self, name, code, timeout_s):
        self.calls.append("exec")
        self.exec_code = code
        if self.exec_gate:
            await self.exec_gate.wait()
        for line in self.lines:
            await asyncio.sleep(0)
            yield line

    async def stop(self, name):
        self.calls.append("stop")
        self.live.discard(name)

    async def ccu_info(self):
        return None

    async def touch_heartbeat(self, name: str) -> bool:
        self.calls.append("touch_heartbeat")
        return name in self.live

    async def inspect_runtime_logs(self, name: str, comfy_off: int = 0, wd_off: int = 0) -> dict:
        self.calls.append("inspect_runtime_logs")
        if hasattr(self, "diag_payload") and isinstance(self.diag_payload, dict):
            p = dict(self.diag_payload)
            if comfy_off >= int(p.get("comfy_off") or 0):
                p["comfy_lines"] = []
            if wd_off >= int(p.get("wd_off") or 0):
                p["watchdog_lines"] = []
            return p
        return {
            "ok": name in self.live,
            "comfy_alive": True,
            "comfy_lines": [],
            "comfy_off": comfy_off,
            "watchdog_lines": [],
            "wd_off": wd_off,
            "telemetry": {},
            "last_crash": None,
        }

    async def wait_for_kernel(self, name: str, attempts: int = 5) -> bool:
        self.calls.append("wait_for_kernel")
        return True
