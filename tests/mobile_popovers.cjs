// Verify mobile/portrait/landscape popover CSS invariants, cascade menu responsive
// drill-down & viewport clamping, backdrop/iframe click-through dismissal, and Escape layering.
const fs = require("node:fs");
const assert = require("node:assert/strict");

const html = fs.readFileSync("apps/gate/web/index.html", "utf8");
const studioCss = fs.readFileSync("apps/gate/web/studio.css", "utf8");
const studioJs = fs.readFileSync("apps/gate/web/studio.js", "utf8");

// ── 1. CSS & Static Structural Contracts ──────────────────────────────────
function verifyCssContracts() {
  // Mobile <=640px block must NOT clip #proj-popover via .header-left { overflow: hidden }
  const mob640Idx = studioCss.indexOf("@media (max-width: 640px)");
  assert.ok(mob640Idx >= 0, "studio.css must contain @media (max-width: 640px)");
  const mob640Block = studioCss.slice(mob640Idx, studioCss.indexOf("/* Header mode switch", mob640Idx));
  assert.ok(!/\.header-left\s*\{[^}]*overflow\s*:\s*hidden/s.test(mob640Block),
    ".header-left under <=640px must not set overflow: hidden (clips #proj-popover)");
  assert.ok(/\.header-left\s*\{[^}]*overflow\s*:\s*visible/s.test(mob640Block),
    ".header-left under <=640px must keep overflow: visible");
  assert.ok(/\.proj-dropdown,\s*\.user-dropdown\s*\{[^}]*position\s*:\s*static/s.test(mob640Block),
    "<=640px .proj-dropdown and .user-dropdown must be position: static so popovers anchor to .site-header");
  assert.ok(/\.proj-popover,\s*\.user-popover\s*\{[^}]*left\s*:\s*10px[^}]*right\s*:\s*10px/s.test(mob640Block),
    "<=640px .proj-popover and .user-popover must span symmetric 10px margins");

  // Trigger button itself owns overflow: hidden for text truncation
  assert.ok(/\.proj-trigger-btn\s*\{[^}]*overflow\s*:\s*hidden/s.test(studioCss),
    ".proj-trigger-btn must own overflow: hidden");

  // Dynamic max-height & scrolling on #proj-popover and #user-popover (with --vvh & safe-area-inset-bottom)
  assert.ok(/\.proj-popover\s*\{[^}]*max-height\s*:\s*calc\(var\(--vvh,\s*100dvh\)\s*-\s*var\(--header-real-h[^}]*env\(safe-area-inset-bottom[^}]*overflow-y\s*:\s*auto/s.test(studioCss),
    ".proj-popover must clamp max-height to --vvh/100dvh minus real header height/safe-area-inset-bottom and allow overflow-y:auto on ultra-short viewports");
  assert.ok(/\.archive-trigger\s+\.archive-badge\s*\{[^}]*position\s*:\s*absolute/s.test(mob640Block),
    "<=640px .archive-badge must float on .archive-trigger without squeezing .proj-trigger-btn");
  const mob380Idx = studioCss.indexOf("@media (max-width: 380px)");
  assert.ok(mob380Idx >= 0, "studio.css must contain @media (max-width: 380px)");
  const mob380Block = studioCss.slice(mob380Idx, studioCss.indexOf("/* Header mode switch", mob380Idx));
  assert.ok(/#h-gpu\s*\{[^}]*max-width\s*:\s*76px/s.test(mob380Block),
    "<=380px must tighten #h-gpu budget so 320px .proj-trigger-btn stays legible");
  assert.ok(/\.proj-pop-list\s*\{[^}]*flex\s*:\s*1\s+1\s+auto[^}]*min-height\s*:\s*0/s.test(studioCss),
    ".proj-pop-list must flex-shrink inside clamped .proj-popover");
  assert.ok(/\.proj-row-btn\s*\{[^}]*flex-shrink\s*:\s*0/s.test(studioCss),
    ".proj-row-btn must declare flex-shrink: 0");
  assert.ok(/\.user-popover\{[^}]*min-width:0[^}]*max-height:calc\(var\(--vvh,100dvh\)\s*-\s*var\(--header-real-h[^}]*env\(safe-area-inset-bottom/s.test(html),
    ".user-popover must drop min-width:360px and clamp max-height to --vvh/100dvh with safe-area-inset-bottom");
  assert.ok(/\.user-popover>\*\{flex-shrink:0\}/.test(html),
    ".user-popover direct children must declare flex-shrink:0");
  assert.ok(/\.token-card\{flex-shrink:0;/.test(html),
    ".token-card must declare flex-shrink:0");
  assert.ok(/\.panel-metric-item\{[^}]*min-width:0/s.test(html),
    ".panel-metric-item must declare min-width:0");
  assert.ok(/\.panel-metric-lbl\{[^}]*overflow:hidden;text-overflow:ellipsis/s.test(html),
    ".panel-metric-lbl must truncate cleanly on narrow/large-font screens");
  assert.ok(/\.panel-stop-row\s+\.btn-panel-stop\s+span\{overflow:hidden;text-overflow:ellipsis;min-width:0\}/.test(html),
    ".panel-stop-row button labels must truncate cleanly");

  // --studio-top must reference --header-real-h so notched headers never cover #pro-fetch-banner
  assert.ok(/--studio-top:\s*calc\(var\(--header-real-h,\s*var\(--header-h\)\)\s*\+\s*var\(--shutdown-height,\s*0px\)\)/.test(studioCss),
    "--studio-top must use var(--header-real-h, var(--header-h))");

  // #pro-fetch-banner stacking order must sit below #dropdown-backdrop (90) and .site-header (100)
  const bannerMatch = studioCss.match(/\.pro-fetch-banner\s*\{([^}]*)\}/s);
  assert.ok(bannerMatch, ".pro-fetch-banner rule must exist");
  const zMatch = bannerMatch[1].match(/z-index\s*:\s*(\d+)/);
  assert.ok(zMatch && Number(zMatch[1]) < 90 && Number(zMatch[1]) > 65,
    `.pro-fetch-banner z-index (${zMatch?.[1]}) must be > 65 and < 90`);
  assert.ok(/max-height\s*:\s*min\(45dvh/s.test(bannerMatch[1]) && /overflow-y\s*:\s*auto/.test(bannerMatch[1]),
    ".pro-fetch-banner must scroll internally on short screens");

  // #token-modal, .cli-cmd-box, .mcp-config-box pre, .ai-toast, .ntf-pair-row, #shutdown-dialog, .studio-move-float, overscroll-behavior
  const tokenBackdropMatch = html.match(/\.token-modal-backdrop\{([^}]*)\}/);
  assert.ok(tokenBackdropMatch, ".token-modal-backdrop rule must exist");
  const tokenZ = Number(tokenBackdropMatch[1].match(/z-index:(\d+)/)?.[1] || 0);
  assert.ok(tokenZ >= 270 && tokenZ < 300,
    `.token-modal-backdrop z-index (${tokenZ}) must sit above .kit-cascade-sub (225)/.easy-fs-modal (260) and below .ai-toast (300)`);
  assert.ok(/var\(--vvt,0px\)/.test(tokenBackdropMatch[1]) && /var\(--vvb,0px\)/.test(tokenBackdropMatch[1]),
    ".token-modal-backdrop must center within visualViewport [--vvt, 100vh - --vvb] when soft keyboard opens");
  assert.ok(/\.token-modal-box\{[^}]*max-height:calc\(var\(--vvh,100dvh\)[^}]*overflow-y:auto/s.test(html),
    ".token-modal-box must scroll internally on short/keyboard viewports");
  assert.ok(/\.token-modal-box>\*\{flex-shrink:0\}/.test(html),
    ".token-modal-box direct children must declare flex-shrink:0");
  assert.ok(/\.cli-cmd-box\s+code\{[^}]*word-break:break-all/s.test(html),
    ".cli-cmd-box code must wrap unbroken token strings");
  assert.ok(/\.mcp-config-box\s+pre\{[^}]*word-break:break-all;overflow-wrap:anywhere/s.test(html),
    ".mcp-config-box pre must wrap 57-char token strings on narrow screens");
  assert.ok(/\.ai-toast\{[^}]*env\(safe-area-inset-bottom[^}]*width:max-content;max-width:calc\(100vw\s*-\s*24px\)[^}]*overflow-wrap:anywhere/s.test(html),
    ".ai-toast must use max-content, safe-area bottom inset, and overflow-wrap:anywhere");
  assert.ok(/\.ntf-pair-row\s*\{[^}]*minmax\(0,\s*1fr\)\s+minmax\(0,\s*1\.5fr\)\s+auto/s.test(studioCss),
    ".ntf-pair-row must allow columns to shrink below 286px on narrow phones");
  assert.ok(/#shutdown-dialog\s*\{[^}]*inset-block:\s*var\(--vvt,\s*0px\)\s+var\(--vvb,\s*0px\)[^}]*max-height\s*:\s*calc\(var\(--vvh,\s*100dvh\)[^}]*env\(safe-area-inset-bottom[^}]*overflow-y\s*:\s*auto/s.test(studioCss),
    "#shutdown-dialog must center above soft keyboard and respect safe-area insets");
  assert.ok(/\.studio-move-float\s*\{[^}]*top:\s*calc\(var\(--studio-top\)\s*\+\s*8px\)[^}]*overflow-y:\s*auto/s.test(studioCss),
    ".studio-move-float must anchor below --studio-top instead of hardcoded 58px");
  assert.ok(/\.upg-popover\s*>\s*\*,\s*\.sess-popover\s*>\s*\*,\s*\.kit-cascade-menu\s*>\s*\*\s*\{\s*flex-shrink:\s*0;/s.test(studioCss),
    "studio popovers and cascade menu direct children must declare flex-shrink: 0");
  assert.ok(/\.upg-popover\s*\{[^}]*overscroll-behavior:\s*contain/s.test(studioCss)
    && /\.sess-popover\s*\{[^}]*overscroll-behavior:\s*contain/s.test(studioCss)
    && /\.kit-cascade-menu\s*\{[^}]*overscroll-behavior:\s*contain/s.test(studioCss),
    ".upg-popover, .sess-popover, and .kit-cascade-menu must declare overscroll-behavior: contain");
  assert.ok(/\.sess-ext-custom\s*\{[^}]*flex-wrap:\s*wrap/s.test(studioCss),
    ".sess-ext-custom must allow flex-wrap on 320px screens");
  const land980Idx = studioCss.indexOf("@media (max-width: 980px) and (max-height: 480px)");
  assert.ok(land980Idx >= 0, "wide phone short-landscape stage scroll media query must exist");
  const land980Block = studioCss.slice(land980Idx, studioCss.indexOf("@media (max-width: 860px) and (max-height: 480px)", land980Idx));
  assert.ok(/touch-action:\s*pan-y/.test(land980Block),
    "wide phone short-landscape (<=980x480) must allow touch-action: pan-y on unzoomed hero viewport");
  assert.ok(!/\.easy-controls-col\s+\.easy-form-scroll\s*\{\s*min-height:\s*72px/s.test(studioCss),
    ".easy-form-scroll must not force min-height: 72px that clips .easy-form-foot");
}

// ── 2. Runtime Behavioral Harness (Real index.html + studio.js Handlers) ──
function makeClassList() {
  const set = new Set();
  return {
    add(...ks) { ks.forEach((k) => k && set.add(k)); },
    remove(...ks) { ks.forEach((k) => set.delete(k)); },
    toggle(k, force) {
      const on = force !== undefined ? Boolean(force) : !set.has(k);
      if (on) set.add(k); else set.delete(k);
      return on;
    },
    contains(k) { return set.has(k); },
  };
}

const docListeners = {};
const winListeners = {};
const elements = {};

function makeEl(id = "") {
  const attrs = new Map();
  const listeners = {};
  const el = {
    id,
    hidden: false,
    disabled: false,
    isConnected: true,
    innerHTML: "",
    get children() { return el.innerHTML ? [{}] : []; },
    textContent: "",
    value: "",
    dataset: {},
    style: {
      display: "",
      pointerEvents: "",
      setProperty(k, v) { this[k] = v; },
    },
    offsetHeight: 320,
    scrollHeight: 360,
    _rect: { top: 14, bottom: 48, left: 200, right: 340, width: 140, height: 34 },
    classList: makeClassList(),
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    removeAttribute(k) { attrs.delete(k); },
    click() { if (typeof el.onclick === "function") el.onclick({ stopPropagation() {}, preventDefault() {} }); },
    getBoundingClientRect() { return this._rect; },
    contains(target) { return target === el || (target && (target._parent === el || target.parentElement === el)); },
    prepend(child) { if (child) child.parentElement = el; },
    appendChild(child) { if (child) child.parentElement = el; return child; },
    remove() {},
    focus() {},
    addEventListener(ev, fn, opts) {
      el._lastOpts = opts;
      (el._listenerOpts ||= {})[ev] = opts;
      (listeners[ev] ||= []).push(fn);
    },
    dispatch(ev, payload = {}) {
      const evt = Object.assign({ preventDefault() {}, stopPropagation() {} }, payload);
      for (const fn of (listeners[ev] || [])) fn(evt);
    },
    querySelector(sel) {
      if (sel === "#kit-cas-back-btn") {
        if (!el.innerHTML.includes('id="kit-cas-back-btn"')) return null;
        if (!el._backBtn) { el._backBtn = makeEl("kit-cas-back-btn"); el._backBtn._parent = el; }
        return el._backBtn;
      }
      if (sel === "#sess-switch-btn" && el.innerHTML.includes('id="sess-switch-btn"')) return getEl("sess-switch-btn");
      if (sel === "#sess-sw-confirm" && el.innerHTML.includes('id="sess-sw-confirm"')) return getEl("sess-sw-confirm");
      if (sel === "#sess-pop-stop-btn" && el.innerHTML.includes('id="sess-pop-stop-btn"')) return getEl("sess-pop-stop-btn");
      if (sel.startsWith("[data-cas-fam-idx=")) {
        const idx = Number(sel.match(/"(\d+)"/)?.[1] ?? 0);
        return (el._famBtns || [])[idx] || null;
      }
      if (sel.includes(".kit-cas-fam-row")) return (el._famBtns || [])[0] || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-cas-fam-idx]") {
        const matches = [...el.innerHTML.matchAll(/data-cas-fam-idx="(\d+)"/g)];
        el._famBtns = matches.map((m) => {
          const b = makeEl();
          b._parent = el;
          b.dataset.casFamIdx = m[1];
          b._rect = { top: 80 + Number(m[1]) * 36, bottom: 112 + Number(m[1]) * 36, left: 200, right: 468, width: 268, height: 32 };
          return b;
        });
        return el._famBtns;
      }
      if (sel === "[data-cas-pid]") {
        const matches = [...el.innerHTML.matchAll(/data-cas-pid="([^"]+)"/g)];
        if (!el.innerHTML.includes('id="kit-cas-back-btn"')) el._backBtn = null;
        return matches.map((m) => {
          const b = makeEl();
          b._parent = el;
          b.dataset.casPid = m[1];
          return b;
        });
      }
      return [];
    },
  };
  return el;
}

function getEl(id) {
  if (!elements[id]) elements[id] = makeEl(id);
  return elements[id];
}

// Seed key elements referenced by index.html & studio.js
[
  "studio-header", "dropdown-backdrop", "proj-dropdown", "proj-trigger", "proj-popover",
  "proj-popover-list", "user-dropdown", "user-btn", "user-popover", "custom-select",
  "prof-trigger", "prof-popover", "prof-items", "plabel-txt", "sel-backdrop", "profile",
  "comfy-frame", "sess-popover", "upg-popover", "upg-dropdown", "upg-trigger-btn",
  "compute-capsule", "h-gpu", "kit-cascade-l1", "kit-cascade-l2", "shutdown-bar",
  "shutdown-dialog", "shutdown-fold", "shutdown-keep", "shutdown-continue",
  "shutdown-clock", "shutdown-countdown", "shutdown-label", "shutdown-reason",
  "shutdown-title", "shutdown-detail", "token-modal", "token-step-input",
  "token-step-result", "token-name-input", "token-confirm-btn", "token-cancel-btn",
  "token-modal-close", "token-done-btn", "passwd-modal", "gate-main",
  "easy-studio", "mode-seg", "mode-easy-btn", "mode-pro-btn", "studio-loading",
  "studio-loading-title", "studio-loading-detail", "studio-retry", "pro-fetch-banner",
  "pop-close", "notify-modal", "notify-modal-body", "easy-fs-modal", "easy-fs-title",
  "easy-fs-close", "easy-fs-img", "easy-fs-zout", "easy-fs-zin", "easy-fs-zreset", "easy-fs-zpct",
].forEach(getEl);

getEl("notify-modal").open = false;
getEl("notify-modal").showModal = () => { getEl("notify-modal").open = true; };
getEl("notify-modal").close = () => { getEl("notify-modal").open = false; };

getEl("studio-header")._rect = { top: 0, bottom: 88, left: 0, right: 360, width: 360, height: 88 };
getEl("shutdown-bar").hidden = true;
getEl("shutdown-bar")._rect = { top: 88, bottom: 126, left: 0, right: 360, width: 360, height: 38 };
getEl("kit-cascade-l1").hidden = true;
getEl("kit-cascade-l2").hidden = true;
getEl("sess-popover").hidden = true;
getEl("upg-popover").hidden = true;
getEl("token-modal").style.display = "none";
getEl("passwd-modal").style.display = "none";
getEl("dropdown-backdrop").style.display = "none";

const profiles = [
  { id: "moss-fp8", family: "MOSS-Image", title: "MOSS-Image Fast", short_title: "Fast", quant: "FP8", size_gb_default: 18, workflows: [{ id: "t2i", title: "Txt2Img" }] },
  { id: "moss-bf16", family: "MOSS-Image", title: "MOSS-Image Full", short_title: "Full", quant: "BF16", size_gb_default: 32, workflows: [{ id: "t2i", title: "Txt2Img" }] },
  { id: "h3-bf16", family: "MiniMax-H3", title: "MiniMax-H3 Full", short_title: "BF16", quant: "BF16", size_gb_default: 64, workflows: [{ id: "v", title: "Video" }] },
  { id: "h3-fp8", family: "MiniMax-H3", title: "MiniMax-H3 Balanced", short_title: "FP8", quant: "FP8", size_gb_default: 36, workflows: [{ id: "v", title: "Video" }] },
];

global.S = {
  state: "ready",
  profile: "moss-fp8",
  accelerator: "L4",
  session_started: 100,
  session_limit_s: 3600,
  cu: { per_hour: 1.71, today: 1.2, month: 14.5, balance: 85.5 },
  you: { email: "admin", owner: true, auth_mode: "local" },
};
global.profiles = profiles;
global.selectedProfileId = "moss-fp8";
global.lang = "zh";
global.ResizeObserver = class { observe() {} };
global.setInterval = () => 1;
global.clearInterval = () => {};
global.localStorage = { getItem: () => null, setItem() {} };
global.sessionStorage = { getItem: () => null, setItem() {} };
global.fetch = async () => ({ ok: true, status: 200, json: async () => ({ tokens: [], jobs: [], items: [] }) });

const rootDocEl = makeEl("html");
global.Node = Object;
global.Event = class { constructor(type) { this.type = type; } };
global.document = {
  readyState: "complete",
  documentElement: rootDocEl,
  getElementById: (id) => getEl(id),
  querySelector: (sel) => {
    if (sel === ".site-header") return getEl("studio-header");
    if (sel === "#prof-trigger") return getEl("prof-trigger");
    if (sel === "#sess-switch-btn") return getEl("sess-switch-btn");
    if (sel === "dialog[open]") return getEl("notify-modal").open ? getEl("notify-modal") : null;
    return null;
  },
  querySelectorAll: () => [],
  addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },
};

global.window = {
  innerWidth: 360,
  innerHeight: 640,
  visualViewport: {
    height: 640,
    offsetTop: 0,
    scale: 1,
    addEventListener(ev, fn) { (winListeners["vv:" + ev] ||= []).push(fn); },
  },
  location: { origin: "http://localhost:8787", pathname: "/", search: "", hash: "" },
  __INIT__: { status: global.S, profiles: { profiles, default: "moss-fp8" }, logs: [] },
  addEventListener(ev, fn) { (winListeners[ev] ||= []).push(fn); },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
};

function fireDoc(ev, payload) {
  let stopped = false;
  const e = Object.assign({
    preventDefault() {},
    stopPropagation() { stopped = true; },
  }, payload);
  for (const fn of (docListeners[ev] || [])) fn(e);
  if (!stopped) {
    for (const fn of (winListeners[ev] || [])) fn(e);
  }
}

function fireResize(w, h, hdrBottom = 60) {
  window.innerWidth = w;
  window.innerHeight = h;
  window.visualViewport.height = h;
  window.visualViewport.offsetTop = 0;
  getEl("studio-header")._rect = { top: 0, bottom: hdrBottom, left: 0, right: w, width: w, height: hdrBottom };
  for (const fn of (winListeners.resize || [])) fn();
}

function fireVisualViewport(vvHeight, offsetTop = 0) {
  window.visualViewport.height = vvHeight;
  window.visualViewport.offsetTop = offsetTop;
  for (const fn of (winListeners["vv:resize"] || [])) fn();
  for (const fn of (winListeners["vv:scroll"] || [])) fn();
}

// Extract and load index.html's real menu/modal controller functions into global scope
global.$ = (id) => getEl(id);
global.syncThemeMenuUI = () => {};
global.renderProjectSwitcherUI = () => {};
global.refreshProjects = () => Promise.resolve();
global.loadAgentTokens = () => Promise.resolve();
global.renderCustomSelect = () => {};
const menuStart = html.indexOf("// Unified Menu State & Backdrop Management");
const menuEnd = html.indexOf("function setLanguage(l){");
assert.ok(menuStart > 0 && menuEnd > menuStart, "locate index.html menu block");
const userStart = html.indexOf("// User Account & Connected Agents Popover Implementation");
const userEnd = html.indexOf("function updateUserUI(you){");
const tokStart = html.indexOf("// Agent Token Creation Modal Handlers");
const tokEnd = html.indexOf("$(\"create-token-btn\").onclick=", tokStart);
const pwStart = html.indexOf("// Local Admin Password Change & Logout Handlers");
const pwEnd = html.indexOf("if($(\"open-passwd-btn\"))", pwStart);
const selStart = html.indexOf("// Custom Select Implementation");
const selEnd = html.indexOf("function formatGpuLabel(", selStart);
assert.ok(tokStart > 0 && tokEnd > tokStart && pwStart > 0 && pwEnd > pwStart
  && selStart > 0 && selEnd > selStart,
  "locate index.html modal/passwd/select/keydown blocks");

global.alert = () => {};
eval([
  html.slice(menuStart, menuEnd),
  html.slice(userStart, userEnd),
  html.slice(tokStart, tokEnd),
  html.slice(pwStart, pwEnd),
  html.slice(selStart, selEnd),
].join("\n"));

// Load full studio.js
eval(studioJs);

async function verifyRuntimeBehaviors() {
  // A) Header real height syncs to --header-real-h + pinch-zoom (scale > 1.01) does not squash --vvh
  fireResize(360, 640, 88);
  assert.equal(rootDocEl.style["--header-real-h"], "88px");
  window.visualViewport.scale = 2.0;
  fireVisualViewport(320, 90);
  assert.equal(rootDocEl.style["--vvh"], "640px", "pinch-zoom must not overwrite --vvh with zoomed visualViewport.height");
  assert.equal(rootDocEl.style["--vvt"], "0px");
  window.visualViewport.scale = 1.0;
  fireResize(360, 640, 88);

  // Backdrop touchstart must register passive:false and preventDefault to block WebKit synthetic click-through
  assert.equal(getEl("dropdown-backdrop")._listenerOpts?.touchstart?.passive, false,
    "#dropdown-backdrop touchstart listener must be passive: false");
  let touchDefaultPrevented = false;
  getEl("dropdown-backdrop").dispatch("touchstart", { preventDefault() { touchDefaultPrevented = true; } });
  assert.equal(touchDefaultPrevented, true, "#dropdown-backdrop touchstart must call preventDefault()");

  // B) Mutual exclusion + #comfy-frame pointer-events shield across #proj-popover, #user-popover, #sess-popover
  toggleProjMenu(true);
  assert.equal(getEl("proj-popover").classList.contains("open"), true);
  assert.equal(getEl("dropdown-backdrop").style.display, "block");
  assert.equal(getEl("comfy-frame").style.pointerEvents, "none");

  // Opening #h-gpu (#sess-popover) must close #proj-popover and keep backdrop/frame-shield active!
  getEl("h-gpu").onclick({ stopPropagation() {} });
  assert.equal(getEl("proj-popover").classList.contains("open"), false, "opening #sess-popover must close #proj-popover");
  assert.equal(getEl("sess-popover").hidden, false, "#sess-popover must open");
  assert.equal(getEl("dropdown-backdrop").style.display, "block", "backdrop must cover Pro iframe while #sess-popover is open");
  assert.equal(getEl("comfy-frame").style.pointerEvents, "none", "Pro iframe pointer-events must be disabled while #sess-popover is open");

  // Notch header (88px) + active #shutdown-bar (bottom 126px) -> #sess-popover top & maxHeight clamp cleanly inside 640px!
  getEl("shutdown-bar").hidden = false;
  fireResize(360, 640, 88);
  assert.equal(getEl("sess-popover").style.top, "132px");
  assert.equal(getEl("sess-popover").style.maxHeight, `${640 - 132 - 10}px`);
  getEl("shutdown-bar").hidden = true;

  // Tapping #dropdown-backdrop (simulating clicking outside onto Pro canvas) dismisses #sess-popover & restores iframe!
  getEl("dropdown-backdrop").dispatch("pointerdown", { preventDefault() {} });
  assert.equal(getEl("sess-popover").hidden, true, "tapping backdrop must dismiss #sess-popover");
  assert.equal(getEl("dropdown-backdrop").style.display, "none");
  assert.equal(getEl("comfy-frame").style.pointerEvents, "");

  // C) Opening #token-modal from #user-popover closes #user-popover behind it, and Escape closes #token-modal
  toggleUserMenu(true);
  assert.equal(getEl("user-popover").classList.contains("open"), true);
  openTokenModal();
  assert.equal(getEl("user-popover").classList.contains("open"), false, "openTokenModal must close #user-popover");
  assert.equal(getEl("token-modal").style.display, "flex");
  assert.equal(getEl("dropdown-backdrop").style.display, "none");
  fireDoc("keydown", { key: "Escape" });
  assert.equal(getEl("token-modal").style.display, "none", "Escape must close #token-modal");

  // D) Hot-switch cascade inside #sess-popover MUST keep #sess-popover open, and Escape peels layers one by one!
  const swBtn = getEl("sess-switch-btn");
  swBtn._parent = getEl("sess-popover");
  swBtn._rect = { top: 140, bottom: 166, left: 210, right: 310, width: 100, height: 26 };
  getEl("h-gpu").onclick({ stopPropagation() {} });
  assert.equal(getEl("sess-popover").hidden, false);
  assert.equal(typeof swBtn.onclick, "function", "#sess-popover must wire #sess-switch-btn");
  swBtn.onclick({ stopPropagation() {} });
  assert.equal(getEl("sess-popover").hidden, false, "opening hot-switch cascade must keep #sess-popover open");
  assert.equal(getEl("kit-cascade-l1").hidden, false, "hot-switch cascade must open #kit-cascade-l1");
  fireDoc("keydown", { key: "Escape" });
  assert.equal(getEl("kit-cascade-l1").hidden, true, "first Escape must close #kit-cascade-l1");
  assert.equal(getEl("sess-popover").hidden, false, "first Escape must leave #sess-popover open");
  assert.equal(getEl("dropdown-backdrop").style.display, "block", "backdrop stays active while #sess-popover remains open");
  fireDoc("keydown", { key: "Escape" });
  assert.equal(getEl("sess-popover").hidden, true, "second Escape must close #sess-popover");
  assert.equal(getEl("dropdown-backdrop").style.display, "none", "backdrop clears after #sess-popover closes");

  // E) Two-level cascade menu (#kit-cascade-l1 / #kit-cascade-l2) in mobile landscape (667x375 & 844x390) vs desktop (1280x800)
  fireResize(667, 375, 48);
  getEl("prof-trigger")._rect = { top: 160, bottom: 204, left: 135, right: 532, width: 397, height: 44 };
  getEl("kit-cascade-l1").scrollHeight = 390;
  window.kitStudio.openMainProfileCascade(getEl("prof-trigger"));
  const l1 = getEl("kit-cascade-l1");
  const l2 = getEl("kit-cascade-l2");
  assert.equal(l1.hidden, false);
  assert.equal(l2.hidden, true, "667x375 phone landscape MUST use single-column drill-down instead of overlapping L2 onto L1");
  const l1TopLand = parseInt(l1.style.top, 10);
  const l1MaxHLand = parseInt(l1.style.maxHeight, 10);
  assert.ok(l1TopLand >= 10 && l1TopLand + l1MaxHLand <= 375 - 10,
    `667x375 cascade L1 (${l1TopLand} + ${l1MaxHLand}) must fit inside [10, 365]`);

  // Drill into family #1 in landscape -> shows Back button, then Back returns to family list!
  l1._famBtns[1].onclick({ stopPropagation() {} });
  assert.ok(l1.innerHTML.includes("kit-cas-back-btn"), "drilling into family on landscape phone must render Back button");
  assert.equal(l2.hidden, true);
  l1._backBtn.onclick({ stopPropagation() {} });
  assert.ok(!l1.innerHTML.includes("kit-cas-back-btn"), "Back button must return to family list");

  // Rotate from 667x375 landscape to 1280x800 desktop while cascade is open -> dynamically switches to non-overlapping 2-column!
  getEl("prof-trigger")._rect = { top: 220, bottom: 270, left: 420, right: 860, width: 440, height: 50 };
  l1._rect = { top: 276, bottom: 556, left: 420, right: 688, width: 268, height: 280 };
  fireResize(1280, 800, 60);
  assert.equal(l1.hidden, false);
  assert.equal(l2.hidden, false, "1280x800 desktop must expand L2 side-by-side");
  // Resizing within 2-column desktop mode must NOT rebuild DOM or reset l2.scrollTop
  l2.scrollTop = 77;
  fireResize(1240, 780, 60);
  assert.equal(l2.scrollTop, 77, "non-flipping resize/visualViewport event must preserve l2.scrollTop");
  const l1LeftDesk = parseInt(l1.style.left, 10);
  const l1WDesk = parseInt(l1.style.width, 10);
  const l2LeftDesk = parseInt(l2.style.left, 10);
  const l2WDesk = parseInt(l2.style.width, 10);
  const noOverlap = (l2LeftDesk >= l1LeftDesk + l1WDesk + 6) || (l2LeftDesk + l2WDesk + 6 <= l1LeftDesk);
  assert.ok(noOverlap, `Desktop L1 [${l1LeftDesk}, ${l1LeftDesk + l1WDesk}] and L2 [${l2LeftDesk}, ${l2LeftDesk + l2WDesk}] must never overlap`);

  // Rotate back to 844x390 wide-phone landscape -> switches back to single-column drill-down!
  getEl("prof-trigger")._rect = { top: 170, bottom: 214, left: 224, right: 620, width: 396, height: 44 };
  fireResize(844, 390, 48);
  assert.equal(l2.hidden, true, "844x390 wide phone landscape (vh<=480) must switch back to single-column drill-down");
  const l1Top844 = parseInt(l1.style.top, 10);
  const l1MaxH844 = parseInt(l1.style.maxHeight, 10);
  assert.ok(l1Top844 >= 10 && l1Top844 + l1MaxH844 <= 380,
    `844x390 cascade L1 (${l1Top844} + ${l1MaxH844}) must fit inside [10, 380]`);

  // Escape closes cascade and clears backdrop
  fireDoc("keydown", { key: "Escape" });
  assert.equal(l1.hidden, true);
  assert.equal(getEl("dropdown-backdrop").style.display, "none");

  // F) openPasswdModal closes all open menus (including cascade) & Escape closes #passwd-modal
  window.kitStudio.openMainProfileCascade(getEl("prof-trigger"));
  assert.equal(l1.hidden, false);
  toggleUserMenu(true);
  assert.equal(l1.hidden, true, "toggleUserMenu(true) must close open cascade");
  openPasswdModal();
  assert.equal(getEl("user-popover").classList.contains("open"), false, "real openPasswdModal must close #user-popover");
  assert.equal(getEl("passwd-modal").style.display, "flex");
  fireDoc("keydown", { key: "Escape" });
  assert.equal(getEl("passwd-modal").style.display, "none", "Escape must close #passwd-modal");

  // Clicking #plabel-txt while main profile cascade is open must toggle it CLOSED (not close-on-pointerdown + reopen-on-click)
  getEl("prof-trigger")._rect = { top: 170, bottom: 214, left: 224, right: 620, width: 396, height: 44 };
  window.kitStudio.openMainProfileCascade(getEl("prof-trigger"));
  assert.equal(l1.hidden, false);
  fireDoc("pointerdown", { target: getEl("plabel-txt") });
  getEl("plabel-txt").onclick({ preventDefault() {}, stopPropagation() {} });
  assert.equal(l1.hidden, true, "tapping #plabel-txt when main cascade is open must close it cleanly without reopening");

  // G) Capture-phase scroll listener + negative anchor rect.bottom clamping + l1.scrollTop reset on drill/back
  assert.equal(getEl("upg-popover")._lastOpts?.capture, true, "#upg-popover scroll listener must use capture: true");
  fireResize(360, 568, 60);
  getEl("prof-trigger")._rect = { top: 200, bottom: 244, left: 24, right: 336, width: 312, height: 44 };
  l1.scrollHeight = 460;
  window.kitStudio.openMainProfileCascade(getEl("prof-trigger"));
  l1.scrollTop = 145;
  // Scroll anchor above viewport top (rect.bottom = -100): must still clamp top >= 10 and bottom <= 558!
  getEl("prof-trigger")._rect = { top: -144, bottom: -100, left: 24, right: 336, width: 312, height: 44 };
  getEl("gate-main").dispatch("scroll");
  const negTop = parseInt(l1.style.top, 10);
  const negMaxH = parseInt(l1.style.maxHeight, 10);
  assert.ok(negTop >= 10 && negTop + negMaxH <= 568 - 10,
    `scrolled negative anchor (${negTop} + ${negMaxH}) must stay inside [10, 558]`);
  // Scroll anchor BELOW viewport bottom (rect.top = 900 > maxBottom 558): upward branch must still clamp inside [10, 558]!
  getEl("prof-trigger")._rect = { top: 900, bottom: 944, left: 24, right: 336, width: 312, height: 44 };
  getEl("gate-main").dispatch("scroll");
  const lowTop = parseInt(l1.style.top, 10);
  const lowMaxH = parseInt(l1.style.maxHeight, 10);
  assert.ok(lowTop >= 10 && lowTop + lowMaxH <= 568 - 10,
    `scrolled below-bottom anchor (${lowTop} + ${lowMaxH}) must stay inside [10, 558]`);

  // Hidden (0x0) anchor on resize/scroll must close cascade instead of jumping to (10, 10)
  getEl("prof-trigger")._rect = { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 };
  fireResize(360, 568, 60);
  assert.equal(l1.hidden, true, "0x0 hidden anchor must auto-close cascade menu");
  getEl("prof-trigger")._rect = { top: 200, bottom: 244, left: 24, right: 336, width: 312, height: 44 };
  window.kitStudio.openMainProfileCascade(getEl("prof-trigger"));
  l1.scrollTop = 145;
  assert.equal(l1.scrollTop, 145, "scroll/resize must not reset user's current l1.scrollTop");
  l1._famBtns[0].onclick({ stopPropagation() {} });
  assert.equal(l1.scrollTop, 0, "drilling into family must reset l1.scrollTop to 0");
  l1.scrollTop = 90;
  l1._backBtn.onclick({ stopPropagation() {} });
  assert.equal(l1.scrollTop, 0, "returning from family tiers must reset l1.scrollTop to 0");
  closeAllMenus();

  // H) iOS soft-keyboard visualViewport shrink + offsetTop pan (without innerHeight change)
  fireResize(360, 640, 60);
  getEl("h-gpu").onclick({ stopPropagation() {} });
  fireVisualViewport(260, 180); // visible window is [180, 440]
  assert.equal(rootDocEl.style["--vvh"], "260px");
  const vvSessTop = parseInt(getEl("sess-popover").style.top, 10);
  const vvSessMaxH = parseInt(getEl("sess-popover").style.maxHeight, 10);
  assert.ok(vvSessTop >= 190 && vvSessTop + vvSessMaxH <= 430,
    `shifted visualViewport #sess-popover (${vvSessTop} + ${vvSessMaxH}) must fit inside [190, 430]`);

  // I) Layered pointerdown: clicking inside #sess-popover closes only hot-switch cascade; bindStop failure & leaving ready clean up!
  fireResize(360, 640, 60);
  swBtn.onclick({ stopPropagation() {} });
  assert.equal(l1.hidden, false);
  fireDoc("pointerdown", { target: getEl("sess-popover") });
  assert.equal(l1.hidden, true, "pointerdown inside #sess-popover must close hot-switch cascade");
  assert.equal(getEl("sess-popover").hidden, false, "pointerdown inside #sess-popover must keep #sess-popover open");
  assert.equal(getEl("dropdown-backdrop").style.display, "block");

  // Re-open hot-switch cascade and simulate bindStop secondary confirm failure
  swBtn.onclick({ stopPropagation() {} });
  window.kitProjects = { stopGpu: async () => { throw new Error("stop_failed"); } };
  const stopPopBtn = getEl("sess-pop-stop-btn");
  stopPopBtn._parent = getEl("sess-popover");
  await stopPopBtn.onclick({ stopPropagation() {} }); // 1st click arms confirm
  await stopPopBtn.onclick({ stopPropagation() {} }); // 2nd click executes stop & cleans up immediately
  assert.equal(getEl("sess-popover").hidden, true, "bindStop confirm must close #sess-popover immediately");
  assert.equal(l1.hidden, true, "bindStop confirm must close owned hot-switch cascade");
  assert.equal(getEl("dropdown-backdrop").style.display, "none", "bindStop confirm must clear backdrop even if stop fails");
  assert.equal(getEl("comfy-frame").style.pointerEvents, "");
  delete window.kitProjects;

  // Desktop #sess-popover must never overlap 60px .site-header even when #h-gpu rect.bottom + 8 = 55 < 60
  fireResize(1280, 800, 60);
  getEl("h-gpu")._rect = { top: 13, bottom: 47, left: 900, right: 1020, width: 120, height: 34 };
  getEl("h-gpu").onclick({ stopPropagation() {} });
  assert.ok(parseInt(getEl("sess-popover").style.top, 10) >= 66,
    `desktop #sess-popover top (${getEl("sess-popover").style.top}) must sit >= 6px below 60px .site-header`);

  // openNotifyModal must close open #sess-popover & clear backdrop, and native dialog[open] must suppress studio Escape
  window.kitStudio.openNotifyModal();
  assert.equal(getEl("notify-modal").open, true);
  assert.equal(getEl("sess-popover").hidden, true, "openNotifyModal must close #sess-popover");
  assert.equal(getEl("dropdown-backdrop").style.display, "none", "openNotifyModal must clear backdrop");
  getEl("notify-modal").close();

  // Leaving ready state while hot-switch cascade is open must close both popover & cascade and clear backdrop
  fireResize(360, 640, 60);
  getEl("h-gpu").onclick({ stopPropagation() {} });
  swBtn.onclick({ stopPropagation() {} });
  assert.equal(l1.hidden, false);
  global.S.state = "stopping";
  window.kitStudio.onRender();
  assert.equal(getEl("sess-popover").hidden, true);
  assert.equal(l1.hidden, true, "leaving ready must close owned hot-switch cascade");
  assert.equal(getEl("dropdown-backdrop").style.display, "none", "leaving ready must clear backdrop");
  global.S.state = "ready";
}

(async () => {
  verifyCssContracts();
  await verifyRuntimeBehaviors();
  console.log("MOBILE_POPOVERS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
