// ==UserScript==
// @name         Comfy Colab Kit - 高配卡防降级抢卡助手
// @namespace    https://github.com/kukushouhou/comfy-colab-kit
// @version      0.4.0
// @description  Hook Google Colab 网页原生 AJAX（XHR/fetch），拦截自动降级到 L4/T4 并直接构造失败；同时驱动 Colab 原生界面按自定义高配显卡顺序（如 G4 → H100 → A100）自动点选轮询抢卡。
// @author       Comfy Colab Kit
// @match        https://colab.research.google.com/*
// @require      https://unpkg.com/ajax-hook@3.0.3/dist/ajaxhook.min.js
// @run-at       document-start
// @grant        GM_notification
// @grant        unsafeWindow
// ==/UserScript==
/*
 * 安装说明：
 * 如果您点开后看到的是代码文本而不是安装界面，请先在浏览器安装 Tampermonkey（油猴）
 * 或 Violentmonkey 扩展，然后重新点击 Comfy Colab Kit 页面中的「安装抢卡脚本」即可一键安装。
 */
(function () {
  "use strict";

  const STORAGE_KEY = "ckit.colab_hunter.v2";
  const XSSI_PREFIX = ")]}'\n";
  const DEFAULT_GPUS = [
    { id: "G4", vram: "96 GB", enabled: true },
    { id: "H100", vram: "80 GB", enabled: true },
    { id: "A100", vram: "40/80 GB", enabled: true },
    { id: "L4", vram: "24 GB", enabled: false },
    { id: "T4", vram: "16 GB", enabled: false },
  ];
  const KNOWN_GPUS = new Set(["G4", "H100", "A100", "L4", "T4", "B200", "H200"]);

  const pageWin = (typeof unsafeWindow !== "undefined" && unsafeWindow) ? unsafeWindow : window;
  const nativeFetch = typeof pageWin.fetch === "function" ? pageWin.fetch.bind(pageWin) : null;

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeGpu(raw) {
    const s = String(raw || "").trim().toUpperCase();
    if (!s || s === "NONE" || s === "CPU" || s === "NULL") return "";
    const cleaned = s.replace(/[^A-Z0-9_-]/g, "");
    return cleaned;
  }

  function gpuFromEndpoint(endpoint) {
    const m = String(endpoint || "").match(/^gpu-([a-z0-9]+)-/i);
    return m ? normalizeGpu(m[1]) : "";
  }

  function stripXssi(text) {
    const s = String(text || "");
    if (s.startsWith(XSSI_PREFIX)) return s.slice(XSSI_PREFIX.length);
    if (s.startsWith(")]}'")) return s.replace(/^\)\]\}'\r?\n?/, "");
    return s;
  }

  function _findNewAssignmentPrereqs(node, depth) {
    if (!node || depth > 8) return null;
    if (Array.isArray(node)) {
      if (
        node.length >= 2 &&
        typeof node[0] === "string" &&
        node[0].includes("NewAssignmentPrereqs") &&
        Array.isArray(node[1]) &&
        node[1].length >= 4
      ) {
        const inner = node[1];
        return {
          token: typeof inner[0] === "string" ? inner[0] : "",
          shape: inner[1],
          variant: typeof inner[2] === "string" ? inner[2] : "",
          acc: normalizeGpu(inner[3]),
          nbh: typeof inner[4] === "string" ? inner[4] : "",
        };
      }
      for (let i = 0; i < node.length; i++) {
        const hit = _findNewAssignmentPrereqs(node[i], depth + 1);
        if (hit) return hit;
      }
    }
    return null;
  }

  function _findEndpointInArray(node, depth) {
    if (!node || depth > 6) return "";
    if (typeof node === "string" && /^(?:gpu|tpu|m)-[a-z0-9-]+$/i.test(node)) {
      return node;
    }
    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i++) {
        const hit = _findEndpointInArray(node[i], depth + 1);
        if (hit) return hit;
      }
    }
    return "";
  }

  function parseAssignPayload(text) {
    const out = { acc: "", token: "", nbh: "", endpoint: "", kind: "unknown" };
    const clean = stripXssi(text).trim();
    if (!clean) return out;
    let parsed;
    try {
      parsed = JSON.parse(clean);
    } catch (_) {
      return out;
    }
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      out.endpoint = typeof parsed.endpoint === "string" ? parsed.endpoint : "";
      out.acc = normalizeGpu(parsed.accelerator || parsed.acc || "") || gpuFromEndpoint(out.endpoint);
      out.token = typeof parsed.token === "string" ? parsed.token : "";
      out.nbh = typeof parsed.nbh === "string" ? parsed.nbh : "";
      out.kind = out.endpoint ? "assigned" : (out.token ? "prereq" : "object");
      return out;
    }
    if (Array.isArray(parsed)) {
      const prereq = _findNewAssignmentPrereqs(parsed, 0);
      if (prereq) {
        out.acc = prereq.acc;
        out.token = prereq.token;
        out.nbh = prereq.nbh;
        out.kind = "prereq_jspb";
        return out;
      }
      const ep = _findEndpointInArray(parsed, 0);
      if (ep) {
        out.endpoint = ep;
        out.acc = gpuFromEndpoint(ep);
        out.kind = "assigned_jspb";
      }
    }
    return out;
  }

  // Strictly match assignment endpoints while excluding Unassign and ListAssignments
  function isAssignUrl(url) {
    const s = String(url || "");
    if (/unassign|listassignment|assignments(?:\/|\?|$)/i.test(s)) return false;
    if (/\/tun\/m\/assign(?:\?|$)/i.test(s)) return true;
    if (/google\.internal\.colab\.v1\./i.test(s) && /(?:^|\/|\.)(?:Get|Create|New|Acquire)?Assign(?:ment)?(?:\?|$)/i.test(s)) {
      return true;
    }
    return false;
  }

  function looksLikeAssignResponse(url, text) {
    if (isAssignUrl(url)) return true;
    // Also catch renamed/opaque Colab RPC URLs whose response carries NewAssignmentPrereqs
    if (typeof text === "string" && text.includes("NewAssignmentPrereqs")) return true;
    return false;
  }

  function loadConfig() {
    const fallback = {
      gpus: DEFAULT_GPUS.map((g) => ({ ...g })),
      blockDowngrade: true,
      cooldownSec: 20,
      collapsed: false,
    };
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return fallback;
      const d = JSON.parse(raw);
      if (Array.isArray(d.gpus) && d.gpus.length) {
        const seen = new Set();
        const merged = [];
        for (const item of d.gpus) {
          const id = normalizeGpu(item?.id);
          if (!id || seen.has(id) || !KNOWN_GPUS.has(id)) continue;
          seen.add(id);
          const def = DEFAULT_GPUS.find((x) => x.id === id);
          merged.push({
            id,
            vram: String(def?.vram || item.vram || "").slice(0, 20),
            enabled: Boolean(item.enabled),
          });
        }
        for (const def of DEFAULT_GPUS) {
          if (!seen.has(def.id)) merged.push({ ...def });
        }
        fallback.gpus = merged;
      }
      if (typeof d.blockDowngrade === "boolean") fallback.blockDowngrade = d.blockDowngrade;
      const cd = Number(d.cooldownSec);
      if (Number.isFinite(cd) && cd >= 10 && cd <= 300) fallback.cooldownSec = Math.round(cd);
      if (typeof d.collapsed === "boolean") fallback.collapsed = d.collapsed;
    } catch (_) {
      /* ignore corrupt storage */
    }
    return fallback;
  }

  function saveConfig(cfg) {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          gpus: cfg.gpus,
          blockDowngrade: cfg.blockDowngrade,
          cooldownSec: cfg.cooldownSec,
          collapsed: cfg.collapsed,
        }),
      );
    } catch (_) {
      /* ignore storage quota */
    }
  }

  const config = loadConfig();
  const runtime = {
    running: false,
    runEpoch: 0,
    round: 0,
    phaseText: "待机",
    tone: "idle", // idle | hunting | ok | warn | err
    logs: [],
    sleepTimer: null,
    sleepResolve: null,
    pendingWaiter: null,
  };

  let renderFn = null;
  let updatePhaseDomFn = null;

  function allowedGpuSet() {
    return new Set(config.gpus.filter((g) => g.enabled).map((g) => g.id));
  }

  function enabledGpuOrder() {
    return config.gpus.filter((g) => g.enabled).map((g) => g.id);
  }

  function nowClock() {
    const d = new Date();
    return [d.getHours(), d.getMinutes(), d.getSeconds()]
      .map((n) => String(n).padStart(2, "0"))
      .join(":");
  }

  function pushLog(msg, tone = "muted") {
    runtime.logs.unshift({ t: nowClock(), msg: String(msg), tone });
    if (runtime.logs.length > 30) runtime.logs.length = 30;
    if (renderFn) renderFn();
  }

  function setStatus(phaseText, tone, lightweight = false) {
    runtime.phaseText = String(phaseText || "");
    runtime.tone = tone || "idle";
    if (lightweight && updatePhaseDomFn) {
      updatePhaseDomFn(runtime.phaseText, runtime.tone);
      return;
    }
    if (renderFn) renderFn();
  }

  function emitAssignOutcome(ev) {
    if (runtime.pendingWaiter) {
      const resolve = runtime.pendingWaiter;
      runtime.pendingWaiter = null;
      resolve(ev);
    }
  }

  function waitAssignOutcome(timeoutMs, epoch) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (val) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        if (runtime.pendingWaiter === finish) runtime.pendingWaiter = null;
        resolve(val);
      };
      runtime.pendingWaiter = finish;
      const timer = setTimeout(() => {
        finish({ outcome: runtime.runEpoch !== epoch ? "stopped" : "timeout" });
      }, timeoutMs);
    });
  }

  function playChime() {
    try {
      const Ctx = pageWin.AudioContext || pageWin.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      [587.33, 880].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        const start = ctx.currentTime + idx * 0.14;
        gain.gain.setValueAtTime(0.001, start);
        gain.gain.exponentialRampToValueAtTime(0.12, start + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, start + 0.25);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.28);
      });
    } catch (_) {
      /* audio optional */
    }
  }

  function notifySuccess(gpu) {
    playChime();
    try {
      if (typeof GM_notification === "function") {
        GM_notification({
          title: `Colab 已连上 ${gpu}`,
          text: "请切回 Comfy Colab Kit 点击「立即接管并部署」。",
          timeout: 8000,
        });
      }
    } catch (_) {
      /* notification optional */
    }
  }

  function makeSyntheticFailBody(isJspb, acc) {
    if (isJspb) {
      return XSSI_PREFIX + JSON.stringify([14, `Blocked downgrade to ${acc}`, []]);
    }
    return JSON.stringify({
      blockedBy: "comfy-colab-kit-hunter",
      error: `Blocked downgrade to ${acc}`,
    });
  }

  function inspectAssignText(url, status, rawText) {
    if (!looksLikeAssignResponse(url, rawText)) return { block: false };

    if (status === 429 || /captcha|recaptcha/i.test(rawText || "")) {
      emitAssignOutcome({ outcome: "rate_limit", status });
      return { block: false };
    }
    if (status === 412) {
      emitAssignOutcome({ outcome: "too_many", status });
      return { block: false };
    }

    // Parse payload BEFORE checking status === 404: Colab's GetAssignment returns HTTP 404
    // with NewAssignmentPrereqs (including the proposed accelerator like "l4") in its body.
    const info = parseAssignPayload(rawText);
    const allowed = allowedGpuSet();
    if (info.acc) {
      if (config.blockDowngrade && allowed.size && !allowed.has(info.acc)) {
        pushLog(`已拦截自动降级（服务端企图给 ${info.acc}）`, "warn");
        setStatus(`已拦截降级 (${info.acc})`, "warn");
        emitAssignOutcome({ outcome: "downgrade_blocked", got: info.acc, kind: info.kind });
        return {
          block: true,
          acc: info.acc,
          isJspb: info.kind === "prereq_jspb" || info.kind === "assigned_jspb",
        };
      }
      if (info.endpoint && allowed.has(info.acc)) {
        emitAssignOutcome({ outcome: "assigned", got: info.acc, endpoint: info.endpoint });
      }
      // Valid prereq (e.g. 404 NewAssignmentPrereqs for an allowed GPU): let Colab continue to CreateAssignment
      return { block: false };
    }

    if (status >= 500 || status === 404) {
      emitAssignOutcome({ outcome: "unavailable", status });
    }
    return { block: false };
  }

  // 1) Hook window.fetch
  function installFetchGuard() {
    if (!nativeFetch || pageWin.__ckitFetchGuarded) return;
    pageWin.__ckitFetchGuarded = true;
    pageWin.fetch = async function (input, init) {
      const url = typeof input === "string" ? input : (input && input.url ? input.url : "");
      const res = await nativeFetch(input, init);
      try {
        // Avoid cloning binary/unrelated media streams when URL doesn't look like RPC/assign
        const maybeColabRpc = isAssignUrl(url) || /\$rpc|colab\.v1|\/tun\/m\//i.test(url);
        if (!maybeColabRpc) return res;
        const text = await res.clone().text();
        const verdict = inspectAssignText(url, res.status, text);
        if (verdict.block) {
          const body = makeSyntheticFailBody(verdict.isJspb, verdict.acc);
          if (typeof Response === "function") {
            return new Response(body, {
              status: 503,
              statusText: "Downgrade Blocked",
              headers: { "Content-Type": "application/json" },
            });
          }
          return { ok: false, status: 503, text: async () => body };
        }
      } catch (_) {
        /* never break unrelated page fetches */
      }
      return res;
    };
  }

  function readXhrTextSafely(xhr) {
    try {
      const rt = xhr.responseType;
      if (!rt || rt === "text") {
        return typeof xhr.responseText === "string" ? xhr.responseText : "";
      }
      if (rt === "json" && xhr.response != null) {
        return JSON.stringify(xhr.response);
      }
      if (rt === "arraybuffer" && xhr.response instanceof ArrayBuffer && typeof TextDecoder === "function") {
        return new TextDecoder("utf-8").decode(xhr.response);
      }
    } catch (_) {
      /* ignore unreadable responseType */
    }
    return "";
  }

  // 2) Hook XMLHttpRequest via ajax-hook@3.0.3 (ah.proxy) when available, with native fallback for tests
  function installXhrGuard() {
    if (pageWin.__ckitXhrGuarded) return;
    pageWin.__ckitXhrGuarded = true;

    if (typeof ah !== "undefined" && ah && typeof ah.proxy === "function") {
      ah.proxy(
        {
          onRequest: (cfg, handler) => handler.next(cfg),
          onError: (err, handler) => {
            try {
              const url = String(err?.config?.url || "");
              if (isAssignUrl(url)) {
                emitAssignOutcome({ outcome: "unavailable", status: err?.type || "network" });
              }
            } catch (_) {
              /* ignore */
            }
            handler.next(err);
          },
          onResponse: (response, handler) => {
            try {
              const url = String(response?.config?.url || "");
              const maybeColabRpc = isAssignUrl(url) || /\$rpc|colab\.v1|\/tun\/m\//i.test(url);
              if (maybeColabRpc) {
                let rawText = "";
                if (typeof response.response === "string") {
                  rawText = response.response;
                } else if (response.response instanceof ArrayBuffer && typeof TextDecoder === "function") {
                  rawText = new TextDecoder("utf-8").decode(response.response);
                } else if (response.response != null && typeof response.response === "object") {
                  rawText = JSON.stringify(response.response);
                }
                const verdict = inspectAssignText(url, Number(response.status) || 200, rawText);
                if (verdict.block) {
                  const body = makeSyntheticFailBody(verdict.isJspb, verdict.acc);
                  response.status = 503;
                  response.statusText = "Downgrade Blocked";
                  if (response.response instanceof ArrayBuffer && typeof TextEncoder === "function") {
                    response.response = new TextEncoder().encode(body).buffer;
                  } else if (response.response != null && typeof response.response === "object") {
                    response.response = JSON.parse(stripXssi(body));
                  } else {
                    response.response = body;
                  }
                }
              }
            } catch (_) {
              /* never break unrelated page XHR */
            }
            handler.next(response);
          },
        },
        pageWin,
      );
      return;
    }

    const XHR = pageWin.XMLHttpRequest;
    if (!XHR || !XHR.prototype) return;
    const origOpen = XHR.prototype.open;
    const origSend = XHR.prototype.send;
    const origAdd = XHR.prototype.addEventListener;

    function runXhrGuardOnce(xhr) {
      if (xhr.readyState !== 4 || xhr._ckitChecked) return;
      xhr._ckitChecked = true;
      const url = xhr._ckitUrl || "";
      const maybeColabRpc = isAssignUrl(url) || /\$rpc|colab\.v1|\/tun\/m\//i.test(url);
      if (!maybeColabRpc) return;
      const rawText = readXhrTextSafely(xhr);
      const verdict = inspectAssignText(url, xhr.status, rawText);
      if (!verdict.block) return;
      const body = makeSyntheticFailBody(verdict.isJspb, verdict.acc);
      try {
        Object.defineProperty(xhr, "status", { configurable: true, value: 503 });
        Object.defineProperty(xhr, "statusText", { configurable: true, value: "Downgrade Blocked" });
        if (!xhr.responseType || xhr.responseType === "text") {
          Object.defineProperty(xhr, "responseText", { configurable: true, value: body });
          Object.defineProperty(xhr, "response", { configurable: true, value: body });
        } else if (xhr.responseType === "json") {
          Object.defineProperty(xhr, "response", { configurable: true, value: JSON.parse(stripXssi(body)) });
        } else if (xhr.responseType === "arraybuffer" && typeof TextEncoder === "function") {
          Object.defineProperty(xhr, "response", { configurable: true, value: new TextEncoder().encode(body).buffer });
        }
      } catch (_) {
        /* read-only in exotic runtimes */
      }
    }

    XHR.prototype.open = function (method, url) {
      this._ckitMethod = String(method || "GET").toUpperCase();
      this._ckitUrl = String(url || "");
      this._ckitChecked = false;
      // Clear previous synthetic overrides when an XHR instance is reused
      ["status", "statusText", "responseText", "response"].forEach((k) => {
        if (Object.prototype.hasOwnProperty.call(this, k)) {
          try { delete this[k]; } catch (_) { /* ignore */ }
        }
      });
      return origOpen.apply(this, arguments);
    };

    XHR.prototype.addEventListener = function (type, listener, options) {
      if ((type === "readystatechange" || type === "load") && typeof listener === "function") {
        const wrapped = function (ev) {
          runXhrGuardOnce(this);
          return listener.call(this, ev);
        };
        return origAdd.call(this, type, wrapped, options);
      }
      return origAdd.apply(this, arguments);
    };

    XHR.prototype.send = function () {
      const xhr = this;
      const origOnReady = xhr.onreadystatechange;
      if (typeof origOnReady === "function") {
        xhr.onreadystatechange = function () {
          runXhrGuardOnce(xhr);
          return origOnReady.apply(this, arguments);
        };
      }
      const origOnLoad = xhr.onload;
      if (typeof origOnLoad === "function") {
        xhr.onload = function () {
          runXhrGuardOnce(xhr);
          return origOnLoad.apply(this, arguments);
        };
      }
      origAdd.call(xhr, "readystatechange", () => runXhrGuardOnce(xhr));
      return origSend.apply(this, arguments);
    };
  }

  // 3) Deep DOM helpers (pierce Colab's Shadow DOM custom elements cleanly)
  function collectDeepElements(root, out = []) {
    if (!root) return out;
    const children = root.children || [];
    for (let i = 0; i < children.length; i++) {
      const el = children[i];
      if (el.id === "ckit-colab-hunter-host") continue;
      out.push(el);
      if (el.shadowRoot) collectDeepElements(el.shadowRoot, out);
      collectDeepElements(el, out);
    }
    return out;
  }

  function isVisible(el) {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function elText(el) {
    return String(el?.textContent || el?.getAttribute?.("aria-label") || el?.getAttribute?.("title") || "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function findDeepByText(regex, tagFilter) {
    const all = collectDeepElements(document.body);
    let best = null;
    for (const el of all) {
      if (!isVisible(el)) continue;
      if (tagFilter && !tagFilter(el)) continue;
      const txt = elText(el);
      if (!txt || txt.length > 80 || !regex.test(txt)) continue;
      // Prefer the deepest/most specific clickable element
      if (!best || txt.length < elText(best).length) best = el;
    }
    return best;
  }

  function isClickableTag(el) {
    const tag = String(el.tagName || "").toUpperCase();
    const role = String(el.getAttribute?.("role") || "").toLowerCase();
    const cls = String(el.className || "");
    return (
      tag === "BUTTON" ||
      tag === "A" ||
      tag === "MD-TEXT-BUTTON" ||
      tag === "MD-FILLED-BUTTON" ||
      tag === "MD-OUTLINED-BUTTON" ||
      tag === "MD-MENU-ITEM" ||
      tag === "MWC-BUTTON" ||
      tag === "MWC-LIST-ITEM" ||
      tag === "PAPER-BUTTON" ||
      tag === "PAPER-ITEM" ||
      tag === "COLAB-TOOLBAR-BUTTON" ||
      tag === "COLAB-CONNECT-BUTTON" ||
      role === "button" ||
      role === "menuitem" ||
      role === "menuitemradio" ||
      role === "option" ||
      /goog-menu-button|goog-menuitem/i.test(cls)
    );
  }

  function isRadioTag(el) {
    const tag = String(el.tagName || "").toUpperCase();
    const role = String(el.getAttribute?.("role") || "").toLowerCase();
    return (
      (tag === "INPUT" && String(el.type || "").toLowerCase() === "radio") ||
      tag === "MD-RADIO" ||
      tag === "MWC-RADIO" ||
      tag === "PAPER-RADIO-BUTTON" ||
      tag === "LABEL" ||
      role === "radio"
    );
  }

  function safeClick(el) {
    if (!el) return false;
    try {
      // Google Closure menus (e.g. #runtime-menu-button / goog-menuitem) require mousedown+mouseup to open
      const opts = { bubbles: true, cancelable: true, composed: true, view: pageWin };
      if (typeof PointerEvent === "function") {
        el.dispatchEvent(new PointerEvent("pointerdown", opts));
      }
      el.dispatchEvent(new MouseEvent("mousedown", opts));
      if (typeof PointerEvent === "function") {
        el.dispatchEvent(new PointerEvent("pointerup", opts));
      }
      el.dispatchEvent(new MouseEvent("mouseup", opts));
      el.click();
      return true;
    } catch (_) {
      try { el.click(); return true; } catch (__) { return false; }
    }
  }

  function sleepCancelable(ms) {
    return new Promise((resolve) => {
      runtime.sleepResolve = resolve;
      runtime.sleepTimer = setTimeout(() => {
        runtime.sleepTimer = null;
        runtime.sleepResolve = null;
        resolve();
      }, ms);
    });
  }

  async function waitForDeep(finderFn, timeoutMs, epoch) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (runtime.runEpoch !== epoch) return null;
      const found = finderFn();
      if (found) return found;
      await sleepCancelable(150);
    }
    return null;
  }

  function detectConnectedGpuFromUi(fallbackGpu = "") {
    const all = collectDeepElements(document.body);
    for (const el of all) {
      if (!isVisible(el)) continue;
      const tag = String(el.tagName || "").toUpperCase();
      if (tag === "COLAB-CONNECT-BUTTON" || /connect-button/i.test(String(el.id || el.className || ""))) {
        const txt = elText(el);
        // Never treat disconnected/connecting states ("连接 H100 高 RAM", "正在连接", "正在分配") as connected!
        if (/连接|重新连接|正在分配|正在初始化|connect|reconnect|allocat|initializ/i.test(txt)) {
          return "";
        }
        // Real connected state shows both RAM and Disk/磁盘 resource gauges
        if (/RAM/i.test(txt) && /(磁盘|Disk)/i.test(txt)) {
          const m = txt.match(/\b(G4|H100|A100|L4|T4|B200|H200)\b/i);
          return m ? normalizeGpu(m[1]) : normalizeGpu(fallbackGpu);
        }
      }
    }
    return "";
  }

  async function dismissFallbackDialogs(epoch) {
    if (runtime.runEpoch !== epoch) return;
    // Never click "连接其他 GPU / Switch to L4"; only click Cancel / Close / OK on error popups
    const cancelBtn = findDeepByText(/^(取消|关闭|不用了|知道了|Cancel|Close|Dismiss|No thanks|OK)$/i, isClickableTag);
    if (cancelBtn) {
      safeClick(cancelBtn);
      await sleepCancelable(250);
    }
  }

  function clickInnerButton(host) {
    if (!host) return false;
    // Pierce Material Web 3 / colab-toolbar-button nested shadow DOMs to the real <button>
    let cur = host;
    for (let depth = 0; depth < 4 && cur; depth++) {
      if (cur.shadowRoot) {
        const inner =
          cur.shadowRoot.querySelector("button#button, button, md-text-button#button, input.mdc-radio__native-control") ||
          null;
        if (inner) {
          cur = inner;
          continue;
        }
      }
      break;
    }
    return safeClick(cur);
  }

  function getRuntimeDialog() {
    return document.querySelector("md-dialog.change-runtime-type[open]") || null;
  }

  function isRuntimeDialogOpen() {
    if (getRuntimeDialog()) return true;
    if (findDeepByText(/硬件加速器|Hardware accelerator/i)) return true;
    const hasSave = Boolean(findDeepByText(/^(保存|Save)$/i, isClickableTag));
    const hasGpuRadio = Boolean(
      findGpuOptionInDialog("A100") || findGpuOptionInDialog("L4") || findGpuOptionInDialog("G4") || findGpuOptionInDialog("T4"),
    );
    return hasSave && hasGpuRadio;
  }

  async function openChangeRuntimeDialog(epoch) {
    if (isRuntimeDialogOpen()) return true;
    // Path A: real Colab Closure menu (#runtime-menu-button -> [command="change-runtime-type"])
    const runtimeMenu =
      document.getElementById("runtime-menu-button") ||
      findDeepByText(/^(代码执行程序|Runtime)$/i, isClickableTag);
    if (runtimeMenu) {
      safeClick(runtimeMenu);
      const menuItem = await waitForDeep(
        () =>
          document.querySelector('[command="change-runtime-type"]') ||
          findDeepByText(/更改运行时类型|Change runtime type/i, isClickableTag),
        2500,
        epoch,
      );
      if (menuItem) {
        safeClick(menuItem);
        const dlg = await waitForDeep(() => (isRuntimeDialogOpen() ? true : null), 4000, epoch);
        if (dlg) return true;
      }
    }
    // Path B: colab-connect-button -> #connect-dropdown -> [command="change-runtime-type"]
    const connHost = document.querySelector("colab-connect-button");
    const arrow =
      connHost?.shadowRoot?.querySelector("#connect-dropdown") ||
      collectDeepElements(document.body).find(
        (el) =>
          isVisible(el) &&
          isClickableTag(el) &&
          /additional connection options|其他连接选项|更改运行时/i.test(elText(el)),
      );
    if (arrow) {
      clickInnerButton(arrow);
      const menuItem = await waitForDeep(
        () =>
          document.querySelector('[command="change-runtime-type"]') ||
          findDeepByText(/更改运行时类型|Change runtime type/i, isClickableTag),
        2500,
        epoch,
      );
      if (menuItem) {
        safeClick(menuItem);
        const dlg = await waitForDeep(() => (isRuntimeDialogOpen() ? true : null), 4000, epoch);
        if (dlg) return true;
      }
    }
    return false;
  }

  function findGpuOptionInDialog(gpu) {
    // Exact live Colab Shadow DOM path: md-dialog.change-runtime-type[open] -> colab-runtime-attributes-selector -> shadowRoot -> mwc-radio[value="GPU,<GPU>"]
    const dlg = getRuntimeDialog();
    const attrSel = dlg ? dlg.querySelector("colab-runtime-attributes-selector") : document.querySelector("colab-runtime-attributes-selector");
    if (attrSel && attrSel.shadowRoot) {
      const mwc = attrSel.shadowRoot.querySelector(`mwc-radio[name="accelerator"][value="GPU,${gpu}"]`);
      if (mwc) {
        const disabled = Boolean(mwc.disabled || mwc.hasAttribute("disabled") || mwc.closest?.("mwc-formfield[disabled]"));
        return { disabled, el: mwc };
      }
    }
    const re = new RegExp(`\\b${gpu}\\b(?:\\s*GPU)?`, "i");
    const all = collectDeepElements(document.body);
    for (const el of all) {
      if (!isVisible(el)) continue;
      if (!isRadioTag(el)) continue;
      const txt = elText(el) || String(el.value || "");
      if (re.test(txt)) {
        if (el.disabled || el.getAttribute?.("aria-disabled") === "true") return { disabled: true, el };
        return { disabled: false, el };
      }
    }
    for (const el of all) {
      if (!isVisible(el)) continue;
      const txt = elText(el);
      if (txt.length <= 24 && re.test(txt)) {
        const parent = el.parentElement;
        const radio = parent && (parent.querySelector?.('input[type="radio"], md-radio, mwc-radio, [role="radio"]') || el);
        if (radio) {
          if (radio.disabled || radio.getAttribute?.("aria-disabled") === "true") return { disabled: true, el: radio };
          return { disabled: false, el: radio };
        }
      }
    }
    return null;
  }

  async function tryGpuViaPageUi(gpu, epoch) {
    const opened = await openChangeRuntimeDialog(epoch);
    if (runtime.runEpoch !== epoch) return { outcome: "stopped" };
    if (!opened) {
      return { outcome: "ui_not_found", detail: "未找到「更改运行时类型」弹窗" };
    }

    const opt = findGpuOptionInDialog(gpu);
    if (!opt || opt.disabled) {
      const dlg = getRuntimeDialog();
      const cancelBtn =
        dlg?.querySelector('md-text-button[value="cancel"]') ||
        findDeepByText(/^(取消|Cancel)$/i, isClickableTag);
      if (cancelBtn) clickInnerButton(cancelBtn);
      return { outcome: "option_unavailable", detail: opt?.disabled ? `${gpu} 不可选` : `未找到 ${gpu} 选项` };
    }

    clickInnerButton(opt.el);
    await sleepCancelable(200);
    if (runtime.runEpoch !== epoch) return { outcome: "stopped" };

    // Start listening for the AJAX assign verdict BEFORE clicking Save
    const waitPromise = waitAssignOutcome(15000, epoch);

    const dlg = getRuntimeDialog();
    const saveBtn =
      dlg?.querySelector('md-filled-button[value="ok"]') ||
      findDeepByText(/^(保存|Save)$/i, isClickableTag);
    if (!saveBtn) {
      return { outcome: "ui_not_found", detail: "未找到「保存」按钮" };
    }
    clickInnerButton(saveBtn);
    await sleepCancelable(350);

    // Handle Colab's "terminate existing session?" confirmation if shown
    const confirmBtn =
      document.querySelector('md-dialog[open]:not(.change-runtime-type) md-filled-button[value="ok"]') ||
      findDeepByText(/^(确定|是|OK|Yes|继续|Continue)$/i, isClickableTag);
    if (confirmBtn) {
      clickInnerButton(confirmBtn);
      await sleepCancelable(300);
    }

    // If saving didn't auto-connect (e.g. colab-connect-button shows "连接 H100 高 RAM" or "重新连接"), click #connect
    const connHost = document.querySelector("colab-connect-button");
    const connToolbar = connHost?.shadowRoot?.querySelector("colab-toolbar-button#connect") || null;
    if (connToolbar && /^(连接|重新连接|Connect|Reconnect)(?:\s|$)/i.test(elText(connToolbar))) {
      clickInnerButton(connToolbar);
    } else {
      const connectBtn = findDeepByText(/^(连接|重新连接|Connect|Reconnect)(?:\s|$)/i, isClickableTag);
      if (connectBtn) clickInnerButton(connectBtn);
    }

    const ev = await waitPromise;
    if (runtime.runEpoch !== epoch) return { outcome: "stopped" };

    // Also check top-right UI gauge (RAM + 磁盘) in case Colab connected via an unhooked channel
    if (ev.outcome === "timeout") {
      const uiGpu = detectConnectedGpuFromUi(gpu);
      if (uiGpu && allowedGpuSet().has(uiGpu)) {
        return { outcome: "assigned", got: uiGpu };
      }
    }
    if (ev.outcome !== "assigned") {
      await dismissFallbackDialogs(epoch);
    }
    return ev;
  }

  async function disconnectViaPageUi() {
    setStatus("正在断开旧实例…", "hunting");
    const epoch = runtime.runEpoch;
    const runtimeMenu =
      document.getElementById("runtime-menu-button") ||
      findDeepByText(/^(代码执行程序|Runtime)$/i, isClickableTag);
    if (runtimeMenu) {
      safeClick(runtimeMenu);
      const discItem = await waitForDeep(
        () =>
          document.querySelector('[command="powerwash-current-vm"]') ||
          findDeepByText(/断开连接并删除运行时|Disconnect and delete runtime/i, isClickableTag),
        2500,
        epoch,
      );
      if (discItem) {
        if (discItem.getAttribute?.("aria-disabled") === "true" || /disabled/i.test(String(discItem.className || ""))) {
          safeClick(runtimeMenu);
          pushLog("当前没有运行中的实例可清理", "muted");
          setStatus("待机", "idle");
          return;
        }
        safeClick(discItem);
        const okBtn = await waitForDeep(
          () =>
            document.querySelector('md-dialog[open] md-filled-button[value="ok"]') ||
            findDeepByText(/^(是|确定|Yes|OK)$/i, isClickableTag),
          2000,
          epoch,
        );
        if (okBtn) clickInnerButton(okBtn);
        pushLog("已触发「断开连接并删除运行时」", "ok");
        setStatus("已清理旧实例", "idle");
        return;
      }
    }
    pushLog("未找到「断开连接并删除运行时」菜单，请手动在右上角断开", "warn");
    setStatus("请手动断开旧实例", "warn");
  }

  function stopHunt(reasonText, tone = "idle") {
    runtime.runEpoch += 1;
    runtime.running = false;
    if (runtime.sleepTimer) {
      clearTimeout(runtime.sleepTimer);
      runtime.sleepTimer = null;
    }
    if (runtime.sleepResolve) {
      const fn = runtime.sleepResolve;
      runtime.sleepResolve = null;
      fn();
    }
    emitAssignOutcome({ outcome: "stopped" });
    setStatus(reasonText || "已停止", tone);
  }

  async function startHunt() {
    if (runtime.running) return;
    const queue = enabledGpuOrder();
    if (!queue.length) {
      setStatus("请至少勾选一张显卡", "warn");
      pushLog("请先勾选至少一张目标显卡", "warn");
      return;
    }
    const epoch = runtime.runEpoch + 1;
    runtime.runEpoch = epoch;
    runtime.running = true;
    runtime.round = 0;

    while (runtime.runEpoch === epoch) {
      runtime.round += 1;
      const curQueue = enabledGpuOrder();
      if (!curQueue.length) {
        stopHunt("已取消全部候选卡", "warn");
        return;
      }

      for (const gpu of curQueue) {
        if (runtime.runEpoch !== epoch) return;
        setStatus(`第 ${runtime.round} 轮 · 页面选 ${gpu}`, "hunting");
        const res = await tryGpuViaPageUi(gpu, epoch);
        if (runtime.runEpoch !== epoch) return;

        if (res.outcome === "assigned") {
          pushLog(`第 ${runtime.round} 轮 · ${res.got} 已连上！请回网关点「立即接管」`, "ok");
          notifySuccess(res.got);
          stopHunt(`已连 ${res.got}`, "ok");
          return;
        }
        if (res.outcome === "downgrade_blocked") {
          pushLog(`第 ${runtime.round} 轮 · ${gpu} 已拦截降级（企图给 ${res.got}）`, "warn");
        } else if (res.outcome === "rate_limit") {
          pushLog("触发 Google 频率限制或验证，已自动暂停", "err");
          stopHunt("已暂停（需等待或验证）", "err");
          return;
        } else if (res.outcome === "too_many") {
          pushLog("账号已有运行中的实例，已暂停；请先点「清理旧实例」", "err");
          stopHunt("实例名额已满", "err");
          return;
        } else if (res.outcome === "ui_not_found" || res.outcome === "option_unavailable") {
          pushLog(`第 ${runtime.round} 轮 · ${gpu} 跳过（${res.detail}）`, "muted");
        } else if (res.outcome === "unavailable") {
          pushLog(`第 ${runtime.round} 轮 · ${gpu} 无空闲（${res.status || "busy"}）`, "muted");
        } else {
          pushLog(`第 ${runtime.round} 轮 · ${gpu} 等待响应超时，跳过`, "muted");
        }
        if (runtime.runEpoch === epoch) await sleepCancelable(1200);
      }

      if (runtime.runEpoch !== epoch) return;
      const cd = Math.max(10, Number(config.cooldownSec) || 20);
      pushLog(`第 ${runtime.round} 轮未抢到，冷却 ${cd}s 后继续`, "muted");
      for (let left = cd; left > 0 && runtime.runEpoch === epoch; left--) {
        setStatus(`第 ${runtime.round} 轮冷却 · ${left}s`, "hunting", true);
        await sleepCancelable(1000);
      }
    }
  }

  function mountUi() {
    if (!document.body || document.getElementById("ckit-colab-hunter-host")) return;
    const host = document.createElement("div");
    host.id = "ckit-colab-hunter-host";
    host.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:2147483000;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;";
    const shadow = host.attachShadow({ mode: "open" });
    shadow.innerHTML = `
      <style>
        *{box-sizing:border-box}
        .card{width:316px;background:#ffffff;color:#18181b;border:1px solid rgba(15,23,42,0.14);border-radius:14px;box-shadow:0 12px 34px rgba(15,23,42,0.18);overflow:hidden;font-size:12.5px}
        .pill-min{display:inline-flex;align-items:center;gap:8px;padding:8px 13px;border-radius:999px;background:#ffffff;color:#18181b;border:1px solid rgba(217,119,6,0.45);box-shadow:0 8px 24px rgba(15,23,42,0.16);cursor:pointer;font-size:12.5px;font-weight:600}
        .hdr{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;border-bottom:1px solid rgba(15,23,42,0.08);background:#fffbeb}
        .hdr-l{display:flex;align-items:center;gap:7px;min-width:0}
        .title{font-weight:700;font-size:13px;white-space:nowrap}
        .dot{width:8px;height:8px;border-radius:50%;background:#a1a1aa;flex-shrink:0}
        .dot.hunting,.dot.warn{background:#d97706}
        .dot.ok{background:#10b981}
        .dot.err{background:#ef4444}
        .hdr-r{display:flex;align-items:center;gap:6px;flex-shrink:0}
        .phase{font-size:11.5px;color:#52525b;max-width:128px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .btn-mini{padding:2px 7px;border-radius:6px;border:1px solid rgba(15,23,42,0.14);background:#fff;color:#52525b;font-size:11.5px;cursor:pointer}
        .body{padding:11px 12px;display:flex;flex-direction:column;gap:10px}
        .row-between{display:flex;align-items:center;justify-content:space-between;gap:8px}
        .switch-lbl{font-weight:600;cursor:pointer;display:flex;align-items:center;justify-content:space-between;width:100%}
        .switch-lbl input{accent-color:#d97706;width:15px;height:15px;cursor:pointer}
        .sub{font-size:11.5px;color:#71717a}
        .gpu-list{display:flex;flex-direction:column;gap:5px}
        .gpu-item{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:6px 9px;border-radius:9px;border:1px solid rgba(15,23,42,0.1);background:#fafafa}
        .gpu-item.on{border-color:rgba(217,119,6,0.45);background:rgba(217,119,6,0.08)}
        .gpu-item.off{opacity:0.58}
        .gpu-l{display:flex;align-items:center;gap:7px;cursor:pointer;min-width:0}
        .gpu-l input{accent-color:#d97706;cursor:pointer}
        .gpu-id{font-weight:700}
        .gpu-vram{color:#71717a;font-size:11.5px}
        .gpu-btns{display:flex;gap:4px}
        .cd-row{display:flex;gap:4px}
        .cd-pill{padding:3px 7px;border-radius:6px;border:1px solid rgba(15,23,42,0.14);background:#fff;color:#3f3f46;font-size:11.5px;cursor:pointer}
        .cd-pill.on{background:#d97706;border-color:#d97706;color:#fff;font-weight:600}
        .act-row{display:flex;gap:7px}
        .btn-main{flex:1;padding:8px 10px;border-radius:9px;border:none;background:#d97706;color:#fff;font-weight:700;font-size:12.5px;cursor:pointer}
        .btn-main:hover{background:#b45309}
        .btn-main.stop{background:rgba(239,68,68,0.12);color:#dc2626;border:1px solid rgba(239,68,68,0.38)}
        .btn-sec{padding:8px 10px;border-radius:9px;border:1px solid rgba(15,23,42,0.14);background:#fff;color:#52525b;font-size:12px;cursor:pointer}
        .logs{max-height:112px;overflow-y:auto;border:1px solid rgba(15,23,42,0.1);border-radius:9px;background:#fafafa;padding:6px 8px;display:flex;flex-direction:column;gap:4px;font:11.5px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace}
        .log-line{display:flex;gap:6px;color:#52525b;word-break:break-all}
        .log-line.ok{color:#059669;font-weight:600}
        .log-line.warn{color:#b45309}
        .log-line.err{color:#dc2626}
        .log-t{opacity:0.55;flex-shrink:0}
      </style>
      <div id="root"></div>
    `;
    document.body.appendChild(host);
    const root = shadow.getElementById("root");

    updatePhaseDomFn = (text, tone) => {
      const pEl = root.querySelector("#phase-text");
      if (pEl) {
        pEl.textContent = text;
        pEl.title = text;
      }
      const pillEl = root.querySelector("#pill-phase-text");
      if (pillEl) pillEl.textContent = `抢高配卡 · ${text}`;
      const dotEl = root.querySelector("#status-dot");
      if (dotEl) dotEl.className = `dot ${tone}`;
    };

    function render() {
      if (config.collapsed) {
        root.innerHTML = `
          <button type="button" class="pill-min" id="expand-btn">
            <span class="dot ${escHtml(runtime.tone)}" id="status-dot"></span>
            <span id="pill-phase-text">抢高配卡 · ${escHtml(runtime.phaseText)}</span>
          </button>
        `;
        root.querySelector("#expand-btn").onclick = () => {
          config.collapsed = false;
          saveConfig(config);
          render();
        };
        return;
      }

      const gpuRows = config.gpus
        .map(
          (g, i) => `
          <div class="gpu-item ${g.enabled ? "on" : "off"}">
            <label class="gpu-l">
              <input type="checkbox" data-gpu-idx="${i}" ${g.enabled ? "checked" : ""} />
              <span class="gpu-id">${escHtml(g.id)}</span>
              <span class="gpu-vram">${escHtml(g.vram)}</span>
            </label>
            <div class="gpu-btns">
              <button type="button" class="btn-mini" data-move="${i}:-1" ${i === 0 ? "disabled" : ""}>↑</button>
              <button type="button" class="btn-mini" data-move="${i}:1" ${i === config.gpus.length - 1 ? "disabled" : ""}>↓</button>
            </div>
          </div>
        `,
        )
        .join("");

      const cdPills = [15, 20, 30, 60]
        .map(
          (sec) =>
            `<button type="button" class="cd-pill ${config.cooldownSec === sec ? "on" : ""}" data-cd="${sec}">${sec}s</button>`,
        )
        .join("");

      const logHtml = runtime.logs.length
        ? runtime.logs
            .map(
              (l) =>
                `<div class="log-line ${escHtml(l.tone)}"><span class="log-t">${escHtml(l.t)}</span><span>${escHtml(l.msg)}</span></div>`,
            )
            .join("")
        : `<div class="log-line"><span class="log-t">--:--:--</span><span>已就绪，仅接受上方勾选显卡</span></div>`;

      root.innerHTML = `
        <div class="card">
          <div class="hdr">
            <div class="hdr-l">
              <span class="dot ${escHtml(runtime.tone)}" id="status-dot"></span>
              <span class="title">Colab 高配卡抢卡</span>
            </div>
            <div class="hdr-r">
              <span class="phase" id="phase-text" title="${escHtml(runtime.phaseText)}">${escHtml(runtime.phaseText)}</span>
              <button type="button" class="btn-mini" id="collapse-btn">收起</button>
            </div>
          </div>
          <div class="body">
            <label class="switch-lbl">
              <span>拦截网页自动降级</span>
              <input type="checkbox" id="block-dg-chk" ${config.blockDowngrade ? "checked" : ""} />
            </label>
            <div>
              <div class="row-between" style="margin-bottom:5px">
                <span class="sub">仅接受以下显卡（按顺序）</span>
                <span class="sub">间隔 ${escHtml(config.cooldownSec)}s</span>
              </div>
              <div class="gpu-list">${gpuRows}</div>
            </div>
            <div class="row-between">
              <span class="sub">轮询冷却</span>
              <div class="cd-row">${cdPills}</div>
            </div>
            <div class="act-row">
              <button type="button" class="btn-main ${runtime.running ? "stop" : ""}" id="toggle-run-btn">
                ${runtime.running ? "停止抢卡" : "开始抢卡"}
              </button>
              <button type="button" class="btn-sec" id="clear-btn">清理旧实例</button>
            </div>
            <div class="logs">${logHtml}</div>
          </div>
        </div>
      `;

      root.querySelector("#collapse-btn").onclick = () => {
        config.collapsed = true;
        saveConfig(config);
        render();
      };
      root.querySelector("#block-dg-chk").onchange = (e) => {
        config.blockDowngrade = Boolean(e.target.checked);
        saveConfig(config);
      };
      root.querySelectorAll("[data-gpu-idx]").forEach((chk) => {
        chk.onchange = () => {
          const idx = Number(chk.dataset.gpuIdx);
          if (config.gpus[idx]) {
            config.gpus[idx].enabled = Boolean(chk.checked);
            saveConfig(config);
            render();
          }
        };
      });
      root.querySelectorAll("[data-move]").forEach((btn) => {
        btn.onclick = () => {
          const [idxStr, dirStr] = String(btn.dataset.move).split(":");
          const idx = Number(idxStr);
          const ni = idx + Number(dirStr);
          if (ni < 0 || ni >= config.gpus.length) return;
          const tmp = config.gpus[idx];
          config.gpus[idx] = config.gpus[ni];
          config.gpus[ni] = tmp;
          saveConfig(config);
          render();
        };
      });
      root.querySelectorAll("[data-cd]").forEach((btn) => {
        btn.onclick = () => {
          config.cooldownSec = Number(btn.dataset.cd) || 20;
          saveConfig(config);
          render();
        };
      });
      root.querySelector("#toggle-run-btn").onclick = () => {
        if (runtime.running) stopHunt("已停止", "idle");
        else startHunt();
      };
      root.querySelector("#clear-btn").onclick = () => disconnectViaPageUi();
    }

    renderFn = render;
    render();
  }

  installFetchGuard();
  installXhrGuard();

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", mountUi, { once: true });
    } else {
      mountUi();
    }
  }

  pageWin.__ckitColabHunter = {
    parseAssignPayload,
    isAssignUrl,
    looksLikeAssignResponse,
    getConfig: () => config,
    getRuntime: () => runtime,
    startHunt,
    stopHunt,
    disconnectViaPageUi,
  };
})();
