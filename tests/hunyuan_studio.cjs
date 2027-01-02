// Exercise the real handlers and the native bridge. The DOM and Comfy runtime
// are small offline stand-ins; no browser, server, model or GPU is needed.
const fs = require("node:fs");
const assert = require("node:assert/strict");
const profiles = JSON.parse(fs.readFileSync(0, "utf8"));
const S = { profile: profiles[0].id, accelerator: "A100", state: "ready", models: { fetching: [], on_demand: [] } };
const get = (id) => profiles[0].workflows.find((w) => w.id === id);
const fast = "hy15-720p-t2v-fast", fine = "hy15-720p-t2v-fine", preview = "hy15-480p-t2v-fast";
const image = (id) => id.replace("t2v", "i2v");
const tick = () => new Promise((resolve) => setImmediate(resolve));
const elements = {};
function element() {
  return {
    classList: { toggle() {}, remove() {}, add() {} }, addEventListener() {}, prepend() {},
    querySelector: () => null, querySelectorAll: () => [],
  };
}
for (const name of ["easy-wf-tabs", "easy-run-btn", "easy-mobile-run", "easy-form-scroll", "easy-fetch-card",
  "easy-adv-toggle-btn", "hy15-details-toggle", "hy15-plan-state", "comfy-frame",
  "studio-loading", "studio-loading-title", "studio-loading-detail", "studio-retry",
  "easy-stage-col", "easy-controls-col", "easy-mobile-bar"]) elements[name] = element();
const form = elements["easy-form-scroll"], tabs = elements["easy-wf-tabs"], run = elements["easy-run-btn"];
const card = elements["easy-fetch-card"], download = element();
card.querySelector = () => download;
const controls = new Map();
const field = (data, value) => controls.get(data + ":" + value);
const click = (data, value) => field(data, value).onclick({ stopPropagation() {} });
const change = (key, value) => {
  const input = field("wkey", key);
  input.value = String(value);
  input.onchange();
};
form.querySelectorAll = (selector) => {
  const data = selector.match(/^\[data-([\w-]+)\]$/)?.[1];
  if (!data) return [];
  const key = data.replace(/-(.)/g, (_, c) => c.toUpperCase());
  return Array.from(form.innerHTML.matchAll(/<(?:input|textarea|button|div)\s+[^>]*>/g)).flatMap(([tag]) => {
    if (!tag.includes("data-" + data + "=")) return [];
    const el = element();
    el.dataset = {};
    for (const [, name, value] of tag.matchAll(/data-([\w-]+)="([^"]*)"/g)) {
      el.dataset[name.replace(/-(.)/g, (_, c) => c.toUpperCase())] = value;
    }
    controls.set(data + ":" + el.dataset[key], el);
    return [el];
  });
};
let project = "alpha", pausedLoad, pausedStage, pausedCompile, corrupt = false, custom = false;
const submissions = [], downloads = [], alerts = [], toasts = [], uploads = [];
global.document = { readyState: "loading", getElementById: (id) => elements[id], addEventListener() {},
  querySelector: () => null, querySelectorAll: () => [] };
global.localStorage = global.sessionStorage = { getItem: () => null, setItem() {} };
global.alert = (msg) => alerts.push(msg);
global.window = { innerWidth: 1200, kitProjects: { getActiveProjectId: () => project }, __INIT__: { profiles } };
window.showToast = (msg) => toasts.push(msg);
global.S = S;
function node(id, type, values, mode = 0) {
  const widgets = Object.entries(values).map(([name, value]) => ({ name, value, options: {} }));
  return { id: String(id), type, widgets, mode };
}
function graph(wf) {
  const p = wf.hy15 || get(wf.id + "-fast").hy15, t = p.task === "t2v";
  return { extra: corrupt ? {} : { kit_hy15: wf.id }, nodes: [
    node(12, "UNETLoader", { unet_name: p.model }),
    node(44, "CLIPTextEncode", { text: "example" }), node(93, "CLIPTextEncode", { text: "" }),
    node(t ? 124 : 78, "Video", { width: custom ? 896 : p.width, height: p.height, length: custom ? 49 : p.frames }),
    node(t ? 129 : 127, "RandomNoise", { noise_seed: 17, control_after_generate: "randomize" }),
    node(101, "CreateVideo", { fps: p.fps }), node(t ? 130 : 128, "KSamplerSelect", { sampler_name: p.sampler }),
    node(t ? 132 : 130, "ModelSamplingSD3", { shift: p.shift }), node(t ? 131 : 129, "CFGGuider", { cfg: p.cfg }),
    node(t ? 128 : 126, "BasicScheduler", { scheduler: p.scheduler, steps: custom ? 39 : p.steps }),
    node(137, "BasicScheduler", { scheduler: "other", steps: 100 }),
    node(105, "EasyCache", { reuse_threshold: 0.2, start_percent: 0.15, end_percent: 0.95 }, p.cache ? 0 : 4),
    ...(t ? [] : [node(80, "LoadImage", { image: "sample.png" })]),
    ...(p.lora ? [node(t ? 148 : 142, "LoraLoaderModelOnly", { lora_name: p.lora, strength_model: p.lora_strength })] : []),
  ] };
}
window.app = {
  graph: graph(get(fast)), canvas: {}, extensionManager: {},
  async loadGraphData(wf) { if (pausedLoad) await pausedLoad; this.graph = wf; },
  async graphToPrompt() {
    if (pausedCompile) await pausedCompile;
    return { output: Object.fromEntries(this.graph.nodes.map((n) => [n.id, {
      class_type: n.type, inputs: Object.fromEntries(n.widgets.map((w) => [w.name, w.value])),
    }])) };
  },
};
global.fetch = async (url, opts) => {
  if (url === "/upload/image") {
    assert.equal(opts.body.get("overwrite"), "false");
    return new Promise((resolve) => uploads.push((name) => resolve({ok: true, json: async () => ({name})})));
  }
  if (url === "/_gate/fetch") downloads.push(JSON.parse(opts.body).workflows[0]);
  if (url === "/prompt") submissions.push(JSON.parse(opts.body));
  if (url.endsWith("/stage_input") && pausedStage) await pausedStage;
  const wf = url.startsWith("/kit/workflows/") && get(url.split("/").pop().replace(".json", ""));
  return {ok: true, json: async () => wf ? graph(wf) : { name: "staged.png" }};
};
const source = (name) => fs.readFileSync("apps/gate/web/" + name + ".js", "utf8");
eval(source("overlay").replace("setTimeout(openDefault, 800);", "workflowReady = true;"));
const bridge = window.__kitBridge;
elements["comfy-frame"].contentWindow = window;
eval(source("studio").replace("window.kitStudio = {", `
  global.harness = {st, initStudio, hy15Default, syncEasyFormFromBridge, selectEasyWorkflow, setWidgetVal, runEasyGeneration,
    setMode, useCurrentOutputAsReference, renderEasyControls, renderOnDemandFetchUi, setHy15Reference, activeProfileObj};
  window.kitStudio = {`));
const { st, hy15Default, syncEasyFormFromBridge: sync, selectEasyWorkflow: select, runEasyGeneration: submit } = harness;
const widget = (id, name) => st.widgets.find((w) => w.nodeId == id && w.widgetName === name);
const text = (id, val) => harness.setWidgetVal(widget(id, "text"), val, false, true);
const write = (id, name, value) => bridge.writeWidgetValue(id, name, value);
const live = (id) => window.app.graph.nodes.find((n) => n.id == id);
const active = (id) => {
  assert.equal(st.activeWorkflowId, id);
  assert.equal(bridge.getActiveWorkflowId(), id);
  assert.equal(st.hy15.readyId, id);
  assert.equal(run.disabled, false);
};

(async () => {
  for (const gpu of ["L4", "A100", "G4"]) {
    S.accelerator = gpu;
    assert.equal(hy15Default(profiles[0]).id, gpu === "L4" ? preview : fast);
    assert.equal(hy15Default(profiles[1]).id, preview);
  }
  assert.match(window.kitStudio.formatProfileSummaryLine(profiles[0]), /480p 快速试片 \/ 720p 快速 \/ 720p 精细/);
  sync(); await tick();
  active(fast);
  assert.equal(tabs.innerHTML.match(/data-wf=/g).length, 2);
  assert.match(form.innerHTML, /20 步 · EasyCache/);
  elements["hy15-details-toggle"].onclick();
  elements["easy-adv-toggle-btn"].onclick();
  assert.match(form.innerHTML, /15% – 95%/);
  assert.match(form.innerHTML, /data-text-key="93:text"/);
  // The cache can be left unmuted but disconnected in Pro.
  const connect = (target, source) => {
    live(target).inputs = [{ name: "model", type: "MODEL", link: target }];
    live(target).getInputNode = (slot) => slot === 0 ? live(source) : null;
  };
  connect(131, 132); connect(132, 12); sync();
  assert.equal(st.hy15.spec.cache, false);
  assert.equal(st.hy15.spec.model, get(fast).hy15.model);
  connect(132, 105); connect(105, 12); sync();
  assert.equal(st.hy15.spec.cache, true);
  text(44, "lake"); text(93, "rain");
  const lock = field("seed-lock", "129:noise_seed");
  lock.checked = false; lock.onchange();
  change("129:noise_seed", 0);
  click("dur-key", "124:length");
  change("124:length", 73); change("124:width", 992);
  click("hy15-mode", fine); await tick();
  active(fine);
  assert.equal(st.hy15.spec.shift, 9);
  assert.equal(widget(124, "width").value, 992);
  assert.equal(widget(124, "length").value, 73);
  assert.equal(st.hy15.spec.cache, false);

  // A pending selection cannot overwrite widgets of the same ID in the old graph.
  S.models.on_demand = [preview];
  click("dim-clarity", "sd");
  assert.equal(run.disabled, true);
  assert.match(card.innerHTML, /立即下载/);
  assert.match(form.innerHTML, /4 步 · LightX2V LoRA/);
  assert.doesNotMatch(form.innerHTML, /data-text-key="93:text"/);
  assert.equal(widget(124, "width").value, 848);
  await download.onclick();
  assert.deepEqual(downloads, [preview]);
  assert.equal(submissions.length, 0);
  text(44, "after click");
  assert.equal(bridge.readPromotedInputs(get(fine).app_inputs)[0].value, "lake");
  S.models.fetching = []; S.models.fetch_error = "failed";
  window.kitStudio.onRender();
  assert.match(card.innerHTML, /重试/);
  await download.onclick();
  S.models.fetching = []; S.models.on_demand = [];
  window.kitStudio.onRender(); await tick();
  active(preview);
  assert.equal(submissions.length, 0);
  assert.equal(widget(44, "text").value, "after click");
  click("dim-clarity", "hd"); await tick();
  active(fine);
  assert.equal(widget(93, "text").value, "rain");
  assert.equal(widget(124, "width").value, 992);

  const asset = { id: "one", filename: "lake.png", thumb_url: "/lake" };
  await harness.useCurrentOutputAsReference(asset); await tick();
  active(image(fine));
  assert.equal(widget(80, "image").value, "staged.png");
  assert.equal(widget(127, "noise_seed").value, 0);
  assert.equal(st.seedLocked["127:noise_seed"], true);
  click("dim-ratio", "ref");
  st.refDimsCache["/lake"] = { w: 9, h: 16 };
  click("dim-clarity", "sd"); await tick();
  active(image(preview));
  assert.equal(widget(78, "height").value, 848);
  assert.match(form.innerHTML, /8 步 · 步数蒸馏/);
  assert.match(form.innerHTML, /src="\/lake"/);
  let release;
  pausedStage = new Promise((r) => { release = r; });
  const late = harness.useCurrentOutputAsReference(asset);
  click("clear-ref", "0"); release(); await late;
  click("dim-clarity", "hd"); await tick();
  assert.equal(widget(80, "image").value, "");
  await submit();
  assert.equal(submissions.length, 0);
  await harness.useCurrentOutputAsReference(asset);
  await submit();
  assert.equal(submissions[0].workflow_id, image(fine));
  assert.equal(submissions[0].prompt["127"].inputs.noise_seed, 0);
  assert.equal(submissions[0].prompt["78"].inputs.length, 73);

  // Native edits must replace previous displayed values, even on a CFG change.
  harness.setMode("pro");
  write(126, "steps", 37); write(129, "cfg", 1); write(78, "width", 832);
  write(44, "text", "edited"); write(80, "image", "manual.png");
  harness.setMode("easy");
  assert.match(form.innerHTML, /37 步 · 关闭缓存/);
  assert.doesNotMatch(form.innerHTML, /data-text-key="93:text"|src="\/lake"/);
  assert.equal(widget(78, "width").value, 832);
  assert.equal(widget(44, "text").value, "edited");
  harness.setMode("pro");
  const lora = "hy15-720p-i2v-lora";
  await bridge.loadWorkflow(lora);
  write(142, "strength_model", 0.7);
  harness.setMode("easy");
  active(lora);
  assert.match(form.innerHTML, /LightX2V · 强度 0.7/);
  assert.doesNotMatch(form.innerHTML, /data-text-key="93:text"/);
  click("hy15-mode", lora); click("dim-clarity", "hd");
  active(lora);
  live(129).inputs = [{ name: "model", link: 1 }];
  live(130).inputs = [{ name: "model", link: 2 }];
  live(142).inputs = [{ name: "model", link: 3 }];
  window.app.graph.links = [[1, 130, 0, 129, 0, "MODEL"], [2, 12, 0, 130, 0, "MODEL"], [3, 12, 0, 142, 0, "MODEL"]];
  sync(); assert.equal(st.hy15.spec.lora, "");
  window.app.graph.links[1][1] = 142;
  sync(); assert.equal(st.hy15.spec.lora, get(lora).hy15.lora);
  write(142, "strength_model", 0); sync();
  assert.doesNotMatch(form.innerHTML, /LightX2V/);

  // Reject an old install, then let the user retry. A late load may not replace
  // either the latest selection or edits made before the next graph was ready.
  corrupt = true; await select(fast); await tick();
  assert.equal(elements["studio-loading"].hidden, true);
  assert.equal(elements["easy-controls-col"].inert, false);
  assert.equal(elements["easy-form-scroll"].inert, false);
  assert.equal(elements["comfy-frame"].inert, false);
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  assert.equal(elements["easy-mobile-run"].disabled, true);
  assert.equal(elements["easy-mobile-run"].textContent, "工作流出错");
  await submit(); assert.equal(submissions.length, 1);
  corrupt = false; await select(fast); await tick();
  active(fast);
  assert.equal(run.disabled, false);
  assert.equal(run.textContent, "运行");
  assert.equal(run.title, "");
  // A valid workflow opened manually after an error becomes the source on return.
  corrupt = true; await select(fine); await tick();
  assert.ok(st.hy15.loadError);
  assert.equal(elements["studio-loading"].hidden, true);
  assert.equal(elements["easy-controls-col"].inert, false);
  assert.equal(elements["easy-form-scroll"].inert, false);
  assert.equal(elements["comfy-frame"].inert, false);
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  assert.equal(elements["easy-mobile-run"].disabled, true);
  assert.equal(elements["easy-mobile-run"].textContent, "工作流出错");
  corrupt = false;
  harness.setMode("pro"); await bridge.loadWorkflow(fine);
  write(44, "text", "native recovery");
  harness.setMode("easy"); await tick();
  active(fine);
  assert.equal(run.disabled, false);
  assert.equal(run.textContent, "运行");
  assert.equal(widget(44, "text").value, "native recovery");
  await select(fast); await tick();
  pausedLoad = new Promise((r) => { release = r; });
  await select(fine); await select(image(fast)); text(44, "latest");
  await submit(); assert.equal(submissions.length, 1);
  release(); await tick();
  active(image(fast));
  assert.equal(widget(44, "text").value, "latest");
  pausedCompile = new Promise((r) => { release = r; });
  const oldRun = submit();
  await select(preview); release(); await oldRun; await tick();
  assert.equal(submissions.length, 1);
  assert.match(alerts.pop(), /未提交/);
  project = "beta"; custom = true;
  window.kitStudio.onProjectChanged(); await tick();
  assert.equal(widget(44, "text").value, "example");
  assert.equal(widget(124, "width").value, 896);
  assert.equal(widget(124, "length").value, 49);
  assert.equal(st.hy15.spec.steps, 39);
  assert.equal(st.hy15.values.image, undefined);
  assert.deepEqual(st.uploadedThumbs, {});

  // No phantom step values or prompt validation for externally wired inputs.
  custom = false;
  await select(fast); await tick();
  write(124, "length", 5); sync();
  assert.match(form.innerHTML, /0\.17 秒/);
  write(124, "length", 69); sync();
  assert.match(form.innerHTML, /2\.83 秒/);
  assert.match(form.innerHTML, /data-dur-sec="3" aria-pressed="false"/);
  write(101, "fps", 4); sync();
  assert.match(form.innerHTML, /17 秒/);
  write(44, "text", ""); sync(); await submit();
  assert.match(toasts.at(-1), /填写提示词/);
  live(44).inputs = [{name: "text", link: 3}];
  live(124).inputs = [{name: "width", link: 4}, {name: "height", link: 5}];
  live(128).inputs = [{name: "steps", link: 6}];
  sync(); active(fast);
  assert.match(form.innerHTML, /采样步数<\/dt><dd>由高级视图控制/);
  assert.doesNotMatch(form.innerHTML, /NaN|undefined|easy-main-prompt/);
  assert.equal(widget(124, "width"), undefined);
  const noise = live(129).widgets[0], ctrl = live(129).widgets[1];
  noise.value = 81; ctrl.value = "increment";
  ctrl.beforeQueued = () => noise.value++;
  ctrl.afterQueued = () => {};
  sync();
  assert.match(form.innerHTML, /每次递增/);
  await submit();
  assert.equal(submissions.at(-1).prompt["129"].inputs.noise_seed, 82);
  ctrl.value = "decrement"; ctrl.beforeQueued = () => {}; ctrl.afterQueued = () => noise.value--;
  sync(); await submit();
  assert.equal(submissions.at(-1).prompt["129"].inputs.noise_seed, 82);
  assert.equal(widget(129, "noise_seed").value, 81);
  assert.equal(ctrl.value, "decrement");

  // A legacy or unmarked same-name native graph is not one of the presets.
  const legacy = "hy15-720p-i2v";
  harness.setMode("pro"); await bridge.loadWorkflow(legacy);
  write(44, "text", "legacy edits");
  harness.setMode("easy");
  active(legacy);
  assert.match(form.innerHTML, /高级设置/);
  assert.equal(widget(44, "text").value, "legacy edits");
  write(12, "unet_name", "legacy_480p_fp8_scaled.safetensors"); sync();
  click("dim-ratio", "16:9");
  assert.equal(widget(78, "width").value, 848);
  harness.setMode("pro"); corrupt = true; await bridge.loadWorkflow(fast); corrupt = false;
  write(44, "text", "keep my version");
  harness.setMode("easy");
  assert.equal(st.hy15.spec.mode, "native");
  assert.equal(widget(44, "text").value, "keep my version");
  assert.doesNotMatch(form.innerHTML, /easy-mode-card active/);
  S.models.on_demand = [preview];
  click("dim-clarity", "sd");
  text(44, "pending draft");
  assert.equal(bridge.getActiveWorkflowId(), fast);
  assert.equal(bridge.getHy15WorkflowId(), "");
  click("dim-clarity", "hd");
  assert.equal(run.disabled, true);
  await tick(); active(fast);
  assert.equal(bridge.getHy15WorkflowId(), fast);
  assert.equal(widget(44, "text").value, "pending draft");
  S.models.on_demand = [];
  assert.equal(st.hy15.spec.mode, "fast");

  // Project switch removes access to the previous graph synchronously without locking Pro.
  harness.setMode("pro");
  project = "gamma";
  window.kitStudio.onProjectChanged();
  assert.equal(bridge.getActiveWorkflowId(), "");
  assert.equal(bridge.getHy15WorkflowId(), "");
  assert.equal(window.app.graph.nodes.length, 0);
  assert.equal(window.__kitLoadedWf, "");
  assert.equal(elements["comfy-frame"].inert, false);
  await tick();
  assert.equal(elements["comfy-frame"].inert, false);
  assert.equal(live(44).widgets[0].value, "example");
  harness.setMode("easy");

  // The completed download belongs to a different mode. Do not offer to run the
  // current mode until its own model has arrived.
  S.models.on_demand = [preview, image(preview)];
  S.models.fetch_error = "unknown workflow";
  await select(preview);
  assert.doesNotMatch(card.innerHTML, /重试/);
  await download.onclick();
  await select(image(preview));
  const before = toasts.length;
  S.models.on_demand = [image(preview)]; S.models.fetching = [];
  window.kitStudio.onRender(); await tick();
  assert.equal(st.hy15.waiting, true);
  assert.equal(toasts.length, before);
  assert.equal(run.disabled, true);
  assert.match(card.innerHTML, /立即下载/);
  // Project switch onto an on-demand workflow clears isolating so the draft form is never inert-locked.
  project = "delta";
  window.kitStudio.onProjectChanged(); await tick();
  assert.equal(st.hy15.isolating, false);
  assert.equal(elements["easy-form-scroll"].inert, false);
  profiles[0].workflows_by_gpu = { G4: [{ id: "gpu-override" }] };
  assert.equal(harness.activeProfileObj().workflows[0].id, "gpu-override");
  delete profiles[0].workflows_by_gpu;
  S.models.on_demand = []; window.kitStudio.onRender(); await tick();
  active(image(preview));
  live(126).inputs = [{ name: "steps", link: 10 }];
  sync();
  assert.doesNotMatch(form.innerHTML, /undefined|NaN/);
  live(78).inputs = [{name: "height", link: 11}];
  controls.clear(); sync();
  assert.doesNotMatch(form.innerHTML, /data-dim-ratio/);
  assert.match(form.innerHTML, /data-dim-clarity="hd"/);
  click("dim-clarity", "hd"); await tick(); active(image(fast));
  click("dim-clarity", "sd"); await tick(); active(image(preview));

  // A stale upload must not overwrite the active filename, thumbnail or its
  // dimensions. Invalid local files never reach the upload endpoint.
  const choose = (opts) => harness.setHy15Reference(widget(80, "image"), opts);
  const file = new Blob(["sample"], { type: "image/png" });
  file.name = "cover.png";
  let invalid = true, pendingProbe = false;
  global.Image = class {
    set src(url) {
      this.naturalWidth = 400; this.naturalHeight = 100;
      const done = () => invalid ? this.onerror() : this.onload();
      if (pendingProbe) release = done; else done();
    }
  };
  const previousName = widget(80, "image").value;
  assert.equal(await choose({file}), false);
  assert.equal(await choose({file: {type: "text/plain"}}), false);
  assert.equal(uploads.length, 0);
  assert.equal(widget(80, "image").value, previousName);
  invalid = false;
  const older = choose({file}); await tick();
  const newer = choose({file}); await tick();
  uploads[1]("cover (1).png"); await newer;
  uploads[0]("cover.png"); await older;
  assert.equal(widget(80, "image").value, "cover (1).png");
  assert.equal(widget(78, "width").value, 1280);
  assert.equal(widget(78, "height").value, 320);
  assert.match(form.innerHTML, /hy15-ref-pick/);
  assert.match(form.innerHTML, /data-dim-ratio="ref" aria-pressed="true"/);
  pendingProbe = true;
  const remote = choose({asset: {src: "comfy", filename: "other.png", thumbUrl: "/other"}});
  assert.equal(run.disabled, true);
  invalid = true; release(); await remote;
  assert.equal(widget(80, "image").value, "other.png");
  assert.equal(run.disabled, false);
  let keydown;
  window.addEventListener = () => {};
  document.addEventListener = (type, handler) => { if (type === "keydown") keydown = handler; };
  const timer = global.setInterval;
  global.setInterval = () => {};
  harness.initStudio();
  global.setInterval = timer;
  click("open-library", "0");
  assert.match(form.innerHTML, /data-open-library="0" aria-expanded="true"/);
  keydown({ key: "Escape" });
  assert.equal(st.openAssetSlotIdx, -1);
  assert.match(form.innerHTML, /data-open-library="0" aria-expanded="false"/);
  assert.deepEqual(alerts, []);
  console.log("HY15_STUDIO_OK");
})().catch((e) => { console.error(e); process.exitCode = 1; });
