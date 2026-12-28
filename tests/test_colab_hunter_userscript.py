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

  // 3) XHR hook intercepts BEFORE pre-send addEventListener sees 200, and works on reused XHR & arraybuffer
  global.__xhrResponder = () => ({ status: 200, body: jspbL4 });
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
  assert.strictEqual(seenStatus, 503, "pre-send listener must see synthetic 503 failure for L4");
  assert(seenBody.includes("Blocked downgrade to L4"), "body must carry synthetic failure");

  // Reuse same XHR instance with arraybuffer responseType -> must still intercept!
  xhr.responseType = "arraybuffer";
  xhr.open("POST", "/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  xhr.send();
  assert.strictEqual(xhr.status, 503, "reused XHR with arraybuffer must still be blocked");

  // Reuse same XHR instance for A100 (allowed) -> must pass through with status 200!
  const jspbA100 = ")]}'\n" + JSON.stringify([
    5,
    "Requested entity was not found.",
    [[
      "type.googleapis.com/google.internal.colab.v1.NewAssignmentPrereqs",
      ["tokA100", 0, "VARIANT_GPU", "a100", "nbhA100"],
    ]],
  ]);
  global.__xhrResponder = () => ({ status: 200, body: jspbA100 });
  xhr.responseType = "";
  xhr.open("POST", "/$rpc/google.internal.colab.v1.RuntimeService/GetAssignment");
  xhr.send();
  assert.strictEqual(xhr.status, 200, "allowed A100 must pass through untouched");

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
