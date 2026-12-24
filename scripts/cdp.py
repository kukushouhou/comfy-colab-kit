"""Minimal Chrome DevTools Protocol client (no external deps).

Used by the SVG layout checker to measure real rendered text boxes in a
browser, which is the only way to know whether a label overflows its card —
font metrics differ per platform, so estimating from character counts is
guesswork.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from typing import Any


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _chrome() -> str:
    """First Chrome binary that exists, so the checker works across macOS, Linux, and Windows."""
    from pathlib import Path
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    for candidate in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome") or "",
        shutil.which("google-chrome-stable") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("chrome") or "",
        os.path.join(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(prog_x86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe") if local_app else "",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return ""


CHROME = _chrome()


class CDP:
    """A CDP session on a headless Chrome instance."""

    def __init__(self, url: str, port: int = 0, timeout: float = 20.0):
        self.port = port if port > 0 else _free_port()
        self._profile_dir = tempfile.mkdtemp(prefix="ckit-cdp-")
        args = [
            CHROME,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            f"--user-data-dir={self._profile_dir}",
            f"--remote-debugging-port={self.port}",
            "--window-size=1400,1300",
            "--hide-scrollbars",
        ]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            # a container that runs as root cannot start Chrome without this
            args.append("--no-sandbox")
        args.append(url)
        self._id = 0
        self.ws = None
        self.proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"Chrome exited early with code {self.proc.returncode}")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json", timeout=2) as resp:
                        tabs = json.loads(resp.read())
                    pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                    if pages:
                        self.ws = self._connect(pages[0]["webSocketDebuggerUrl"], timeout)
                        return
                except Exception:
                    time.sleep(0.15)
            raise RuntimeError("could not attach to Chrome")
        except Exception:
            self.close()
            raise

    # ── websocket ──────────────────────────────────────────────────────────
    def _connect(self, url: str, timeout: float) -> socket.socket:
        path = url.split(f":{self.port}", 1)[1]
        s = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        s.send(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += s.recv(4096)
        return s

    def _send(self, obj: dict) -> None:
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        n = len(masked)
        if n < 126:
            hdr = bytes([0x81, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x81, 0x80 | 126]) + n.to_bytes(2, "big")
        else:
            hdr = bytes([0x81, 0x80 | 127]) + n.to_bytes(8, "big")
        self.ws.send(hdr + mask + masked)

    def _recv(self) -> dict:
        def rd(n: int) -> bytes:
            b = b""
            while len(b) < n:
                chunk = self.ws.recv(n - len(b))
                if not chunk:
                    raise ConnectionError("socket closed")
                b += chunk
            return b
        h = rd(2)
        ln = h[1] & 0x7F
        if ln == 126:
            ln = int.from_bytes(rd(2), "big")
        elif ln == 127:
            ln = int.from_bytes(rd(8), "big")
        payload = rd(ln)
        if h[1] & 0x80:
            mk = rd(4)
            payload = bytes(b ^ mk[i % 4] for i, b in enumerate(payload))
        return json.loads(payload)

    # ── protocol ───────────────────────────────────────────────────────────
    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> Any:
        self._id += 1
        mid = self._id
        self._send({"id": mid, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = self._recv()
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result")
        raise TimeoutError(method)

    def evaluate(self, expression: str, timeout: float = 60.0) -> Any:
        res = self.call("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            raise RuntimeError(json.dumps(res["exceptionDetails"])[:400])
        return res.get("result", {}).get("value")

    def wait_for_svg_ready(self, expected_url: str = "", timeout: float = 15.0) -> None:
        self.call("Runtime.enable", timeout=timeout)
        deadline = time.monotonic() + timeout
        transient = (
            "Execution context was destroyed",
            "Cannot find context with specified id",
            "Inspected target navigated or closed",
        )
        while True:
            remaining = max(0.5, deadline - time.monotonic())
            ready_js = f"""
        new Promise((resolve, reject) => {{
          const norm = (u) => {{
            try {{ return decodeURIComponent(String(u || '')).replace(/\\/+$/, '').toLowerCase(); }}
            catch (_) {{ return String(u || '').replace(/\\/+$/, '').toLowerCase(); }}
          }};
          const expected = norm({json.dumps(expected_url)});
          const deadline = Date.now() + {int(remaining * 1000)};
          const poll = () => {{
            try {{
              const cur = norm(location.href);
              if (expected && cur !== expected && !cur.endsWith(expected)) {{
                if (Date.now() > deadline) return reject(new Error('navigation timeout waiting for ' + expected));
                return setTimeout(poll, 25);
              }}
              const svg = document.querySelector('svg');
              const vb = svg && svg.viewBox && svg.viewBox.baseVal;
              const rect = svg ? svg.getBoundingClientRect() : null;
              if (
                document.readyState === 'complete' &&
                svg && vb && vb.width > 0 && vb.height > 0 &&
                rect && rect.width > 0 && rect.height > 0
              ) {{
                const finish = () => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true)));
                if (document.fonts && document.fonts.ready) {{
                  document.fonts.ready.then(finish, finish);
                }} else {{
                  finish();
                }}
                return;
              }}
              if (Date.now() > deadline) {{
                return reject(new Error('SVG layout did not become ready before timeout'));
              }}
              setTimeout(poll, 25);
            }} catch (err) {{
              reject(err);
            }}
          }};
          poll();
        }})
        """
            try:
                self.evaluate(ready_js, timeout=remaining + 5.0)
                return
            except RuntimeError as exc:
                msg = str(exc)
                if any(t in msg for t in transient) and time.monotonic() < deadline:
                    time.sleep(0.05)
                    continue
                raise

    def navigate(self, url: str, expected_url: str = "", timeout: float = 15.0) -> None:
        self.call("Page.enable", timeout=timeout)
        self.call("Page.navigate", {"url": url}, timeout=timeout)
        self.wait_for_svg_ready(expected_url=expected_url or url, timeout=timeout)

    def close(self) -> None:
        try:
            if self.ws:
                try:
                    self.ws.close()
                except OSError:
                    pass
                self.ws = None
        finally:
            if getattr(self, "proc", None) is not None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=5)
                    except Exception:
                        pass
                except OSError:
                    pass
            prof_dir = getattr(self, "_profile_dir", "")
            if prof_dir:
                shutil.rmtree(prof_dir, ignore_errors=True)
