"""Tests for the Colab anti-downgrade Tampermonkey userscript (AJAX hook + UI driver) and gateway route."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from gate.app import build_app
from gate.config import Settings
from gate.profiles import load_profile
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parent.parent
USERSCRIPT = ROOT / "apps" / "gate" / "web" / "colab-gpu-hunter.user.js"


async def test_userscript_route_serves_javascript_with_no_cache_and_auth_public(tmp_path):
    s = Settings.from_env({
        "AUTH_MODE": "local",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "tiny",
        "AGENT_TOKEN_FILE": "",
    })
    prof = {"tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny")}
    app = build_app(s, FakeColab(), prof, run_background=False)
    async with TestClient(TestServer(app)) as c:
        r = await c.get("/_gate/static/colab-gpu-hunter.user.js")
        assert r.status == 200
        assert "javascript" in (r.headers.get("Content-Type") or "").lower()
        assert "no-cache" in (r.headers.get("Cache-Control") or "").lower()
        text = await r.text()
        assert "// ==UserScript==" in text
        assert "@match        https://colab.research.google.com/*" in text


def test_userscript_syntax_xhr_and_fetch_ajax_hook_and_url_filter():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node is not installed")

    syntax = subprocess.run([node_bin, "--check", str(USERSCRIPT)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    src = USERSCRIPT.read_text(encoding="utf-8")
    harness = r"""
const assert = require("assert");

global.localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.has(k) ? this._m.get(k) : null; },
  setItem(k, v) { this._m.set(k, String(v)); },
};

class FakeResponse {
  constructor(body, init = {}) {
    this.status = init.status || 200;
    this.ok = this.status >= 200 && this.status < 300;
    this._body = typeof body === "string" ? body : JSON.stringify(body);
  }
  clone() { return new FakeResponse(this._body, { status: this.status }); }
  async text() { return this._body; }
}

class FakeXHR {
  constructor() {
    this.readyState = 0;
    this.status = 0;
    this.statusText = "";
    this.responseType = "";
    this.responseText = "";
    this.response = "";
    this._listeners = {};
    this.onreadystatechange = null;
    this.onload = null;
  }
  open(method, url) {
    this._method = method;
    this._url = url;
    this.readyState = 1;
  }
  addEventListener(type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  }
  send() {
    const resp = global.__xhrResponder(this._url, this._method, this);
    this.status = resp.status;
    this.statusText = resp.statusText || "OK";
    if (this.responseType === "arraybuffer") {
      this.response = new TextEncoder().encode(resp.body).buffer;
    } else if (this.responseType === "json") {
      this.response = JSON.parse(resp.body);
    } else {
      this.responseText = resp.body;
      this.response = resp.body;
    }
    this.readyState = 4;
    if (typeof this.onreadystatechange === "function") this.onreadystatechange();
    for (const fn of (this._listeners.readystatechange || [])) fn.call(this);
    if (typeof this.onload === "function") this.onload();
    for (const fn of (this._listeners.load || [])) fn.call(this);
  }
}

global.Response = FakeResponse;
global.XMLHttpRequest = FakeXHR;
global.window = global;
global.fetch = async (url) => global.__fetchResponder(String(url));

""" + src + r"""

(async () => {
  const api = global.__ckitColabHunter;
  assert(api, "hunter API should be exposed");

  // 1) URL filter must match Assign and strictly ignore Unassign / ListAssignments
  assert.strictEqual(api.isAssignUrl("/tun/m/assign?nbh=abc&accelerator=G4"), true);
  assert.strictEqual(api.isAssignUrl("/$rpc/google.internal.colab.v1.RuntimeService/Assign"), true);
  assert.strictEqual(api.isAssignUrl("/$rpc/google.internal.colab.v1.RuntimeService/Unassign"), false);
  assert.strictEqual(api.isAssignUrl("/$rpc/google.internal.colab.v1.RuntimeService/ListAssignments"), false);
  assert.strictEqual(api.isAssignUrl("/tun/m/assignments"), false);

  // 2) Parse real Colab NewAssignmentPrereqs JSPB payload & endpoint-only JSON object
  const jspbL4 = ")]}'\n" + JSON.stringify([
    5,
    "Requested entity was not found.",
    [[
      "type.googleapis.com/google.internal.colab.v1.NewAssignmentPrereqs",
      ["tok123:1798476393912", 0, "VARIANT_GPU", "l4", "KL8rekbAbs8mB9UpuGoeMZKvlI0vbgv5W1_soMIufUk."],
    ]],
  ]);
  const p1 = api.parseAssignPayload(jspbL4);
  assert.strictEqual(p1.acc, "L4");
  assert.strictEqual(p1.kind, "prereq_jspb");

  const p2 = api.parseAssignPayload(")]}'\n" + JSON.stringify({ endpoint: "gpu-l4-s-abc123" }));
  assert.strictEqual(p2.acc, "L4", "must infer L4 from endpoint when accelerator key is absent");

  // 3) XHR hook intercepts HTTP 404 NewAssignmentPrereqs L4 downgrade BEFORE pre-send listener, and allows 404 A100 prereq
  global.__xhrResponder = () => ({ status: 404, body: jspbL4 });
  const xhr = new FakeXHR();
  let seenStatus = 0;
  let seenBody = "";
  xhr.open("POST", "/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  xhr.addEventListener("readystatechange", function () {
    if (this.readyState === 4) {
      seenStatus = this.status;
      seenBody = this.responseText;
    }
  });
  xhr.send();
  assert.strictEqual(seenStatus, 503, "HTTP 404 NewAssignmentPrereqs L4 downgrade must be blocked as 503");
  assert(seenBody.includes("Blocked downgrade to L4"), "body must carry synthetic failure");

  // Reuse same XHR instance with arraybuffer responseType -> must still intercept!
  xhr.responseType = "arraybuffer";
  xhr.open("POST", "/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  xhr.send();
  assert.strictEqual(xhr.status, 503, "reused XHR with arraybuffer must still be blocked");

  // Reuse same XHR instance for HTTP 404 A100 prereq (allowed) -> must pass through with status 404 untouched!
  const jspbA100 = ")]}'\n" + JSON.stringify([
    5,
    "Requested entity was not found.",
    [[
      "type.googleapis.com/google.internal.colab.v1.NewAssignmentPrereqs",
      ["tokA100", 0, "VARIANT_GPU", "a100", "nbhA100"],
    ]],
  ]);
  global.__xhrResponder = () => ({ status: 404, body: jspbA100 });
  xhr.responseType = "";
  xhr.open("POST", "/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  xhr.send();
  assert.strictEqual(xhr.status, 404, "allowed A100 404 prereq must pass through untouched");

  // 4) Fetch hook also blocks L4 downgrade as 503 and lets A100 pass
  global.__fetchResponder = async () => new FakeResponse(jspbL4, { status: 200 });
  const blocked = await global.fetch("/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  assert.strictEqual(blocked.status, 503);

  global.__fetchResponder = async () => new FakeResponse(jspbA100, { status: 200 });
  const allowedRes = await global.fetch("/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  assert.strictEqual(allowedRes.status, 200);

  console.log("AJAX_HOOK_AND_UI_DRIVER_TESTS_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    res = subprocess.run([node_bin, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, res.stderr + "\n" + res.stdout
    assert "AJAX_HOOK_AND_UI_DRIVER_TESTS_OK" in res.stdout


async def test_failed_state_3min_grace_countdown_and_inplace_gpu_retry(tmp_path):
    """Init failure with a live GPU waits 3 minutes before auto-stop and retries in place without releasing the GPU."""
    from gate import stopper
    from gate.session import Session
    from gate.state import State

    now = [1000.0]
    s = Settings.from_env({
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(tmp_path),
        "DEFAULT_PROFILE": "tiny",
        "AGENT_TOKEN_FILE": "",
        "FAILED_GRACE_MIN": "3",
    })
    prof = {"tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny")}
    colab = FakeColab()
    sess = Session(s, prof, colab, clock=lambda: now[0])

    # Simulate an active A100 failing during download
    sess.machine.profile = "tiny"
    sess.machine.to(State.ALLOCATING, "wake")
    sess.active_accelerator = "A100"
    sess.active_high_mem = True
    sess.machine.to(State.INSTALLING, "install")
    sess.machine.to(State.DOWNLOADING, "download")
    sess.machine.to(State.FAILED, "ReadTimeout during model download")

    # 1) Within 3 minutes: tick() must NOT auto-stop, and status exposes remaining countdown
    now[0] = 1060.0  # 60s elapsed -> 120s left
    dec = await sess.tick()
    assert dec.stop is False
    assert dec.warn == "failed_countdown"
    assert dec.remaining_s == pytest.approx(120.0)
    assert sess.machine.state == State.FAILED
    assert "stop" not in colab.calls
    st = sess.status()
    assert st["failed_auto_stop_in_s"] == pytest.approx(120.0)

    # 2) Retrying while within grace window reuses the live A100 without calling colab.stop()
    res = await sess.wake(profile_id="tiny", by="owner@example.com")
    assert res.refused == ""
    assert "stop" not in colab.calls
    assert sess._adopted_vm_result is not None or sess.active_accelerator == "A100"
    if sess._task:
        sess._task.cancel()

    # 3) If unattended past 3 minutes, tick() auto-stops and releases the GPU
    sess2 = Session(s, prof, FakeColab(), clock=lambda: now[0])
    now[0] = 2000.0
    sess2.machine.profile = "tiny"
    sess2.machine.to(State.ALLOCATING, "wake")
    sess2.active_accelerator = "A100"
    sess2.machine.to(State.FAILED, "setup crashed")
    now[0] = 2181.0  # 181s > 180s grace
    dec2 = await sess2.tick()
    assert dec2.stop is True and dec2.reason == "failed"
    assert sess2.machine.state == State.SLEEPING

    # 4) Pure stopper rule: stop_interrupted or no active VM stops immediately
    cfg = s.auto_stop
    snap_no_vm = stopper.Snapshot(
        now=2010.0, state=State.FAILED, state_since=2000.0, session_started=None,
        last_activity=2000.0, queue_busy=False, open_clients=0, clients_zero_since=None,
        extends_used=0, cu_today=0.0, cu_month=0.0, cu_balance=100.0, has_active_vm=False,
    )
    assert stopper.evaluate(cfg, snap_no_vm).stop is True
    snap_int = stopper.Snapshot(
        now=2010.0, state=State.FAILED, state_since=2000.0, session_started=2000.0,
        last_activity=2000.0, queue_busy=False, open_clients=0, clients_zero_since=None,
        extends_used=0, cu_today=0.0, cu_month=0.0, cu_balance=100.0, has_active_vm=True, stop_interrupted=True,
    )
    assert stopper.evaluate(cfg, snap_int).stop is True

