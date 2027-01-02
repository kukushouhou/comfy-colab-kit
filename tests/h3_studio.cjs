// Only the DOM, media decoder, ComfyUI and HTTP transport are emulated.
const fs = require("node:fs");
const assert = require("node:assert/strict");
const profiles = JSON.parse(fs.readFileSync(0, "utf8"));
const S = { state: "ready", profile: profiles[0].id, accelerator: "A100", models: { on_demand: ["@h3-enhancer"], fetching: [] } };
const tick = () => new Promise((resolve) => setImmediate(resolve));
const elements = {}, controls = new Map();
function element() {
  return { classList: { toggle() {}, add() {}, remove() {} }, dataset: {}, style: {}, addEventListener() {},
    querySelectorAll: () => [], querySelector: () => null, focus() {}, setSelectionRange() {},
    checkValidity() {
      const raw = String(this.value ?? "").trim();
      if (raw === "") return true;
      const n = Number(raw);
      if (!Number.isFinite(n)) return false;
      if (this.min != null && this.min !== "" && n < Number(this.min) - 1e-9) return false;
      if (this.max != null && this.max !== "" && n > Number(this.max) + 1e-9) return false;
      if (this.step != null && this.step !== "" && this.step !== "any") {
        const stp = Number(this.step);
        const base = this.min != null && this.min !== "" ? Number(this.min) : 0;
        if (stp > 0 && Math.abs(Math.round((n - base) / stp) * stp + base - n) > 1e-6) return false;
      }
      return true;
    } };
}
for (const id of ["easy-model-strip", "easy-wf-tabs", "easy-form-scroll", "easy-fetch-card", "easy-run-btn", "easy-mobile-run",
  "comfy-frame", "easy-adv-toggle-btn", "easy-main-prompt", "easy-enh-btn", "easy-add-ref-btn", "h3-enhancement", "h3-length",
  "h3-download", "h3-duration", "h3-context", "h3-seconds", "pro-fetch-banner", "pro-fetch-toggle-btn",
  "studio-loading", "studio-loading-title", "studio-loading-detail", "studio-retry",
  "easy-controls-col", "easy-mobile-bar"]) elements[id] = element();
const form = elements["easy-form-scroll"], run = elements["easy-run-btn"], info = elements["h3-enhancement"];
const length = elements["h3-length"];
const click = (key, value) => controls.get(`${key}:${value}`).onclick({stopPropagation() {}});
form.querySelectorAll = (selector) => {
  const name = selector.match(/^\[data-([\w-]+)\]$/)?.[1];
  if (!name) return [];
  const camel = (s) => s.replace(/-(.)/g, (_, c) => c.toUpperCase());
  return Array.from(form.innerHTML.matchAll(/<(?:input|textarea|button|div)\s+[^>]*>/g)).flatMap(([tag]) => {
    if (!tag.includes(`data-${name}=`)) return [];
    const el = element();
    const unesc = (s) => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&amp;/g, "&");
    for (const [, attr, value] of tag.matchAll(/data-([\w-]+)="([^"]*)"/g)) el.dataset[camel(attr)] = unesc(value);
    for (const [, attr, value] of tag.matchAll(/(?<![-\w])(min|max|step|value|title)="([^"]*)"/g)) el[attr] = unesc(value);
    controls.set(`${name}:${el.dataset[camel(name)]}`, el);
    return [el];
  });
};
const filesRead = [], stages = [], probes = [], submissions = [], downloads = [], alerts = [], storage = new Map([["kit.enhancer_pref", "1"]]);
const dimensions = { tall: [900, 1600], wide: [1600, 900], tall2: [450, 800], square: [1024, 1024], ultra: [2100, 900],
  photo: [1500, 1000], movie: [1280, 720, 8.02, 1],
  short: [1280, 720, .5, 0], hd: [1920, 1080, 12.96], next: [1216, 672, 12.98, 1] };
let project = "alpha", corrupt = false, legacySingleEdit = false, stagePaused, compilePaused, probePaused, rejectPrompt = false;
const winListeners = new Map(), docListeners = new Map();
global.S = S;
global.window = { innerWidth: 1200, kitProjects: { getActiveProjectId: () => project }, __INIT__: { profiles },
  addEventListener: (evt, fn) => { if (!winListeners.has(evt)) winListeners.set(evt, []); winListeners.get(evt).push(fn); } };
const tabScrolls = [], toasts = [];
global.requestAnimationFrame = (callback) => setImmediate(callback);
global.setInterval = () => 0;
window.showToast = (message) => toasts.push(message);
elements["easy-wf-tabs"].querySelector = (selector) => selector === ".easy-wf-tab.active"
  ? {scrollIntoView: (options) => tabScrolls.push({id: harness.st.activeWorkflowId, open: harness.st.mobileDrawerOpen, options})}
  : null;
global.localStorage = global.sessionStorage = {
  getItem: (k) => storage.get(k),
  setItem: (k, v) => storage.set(k, v),
  removeItem: (k) => storage.delete(k),
};
global.alert = (msg) => alerts.push(msg);
global.Image = class {
  set src(url) {
    filesRead.push(url);
    const pair = url.includes("preview=webp") && url.includes("server-image") ? [800, 1600] : dimensions[url.split("/").pop()];
    if (!pair) return this.onerror();
    [this.naturalWidth, this.naturalHeight] = pair;
    this.onload();
  }
};
global.document = {
  readyState: "loading", getElementById: (id) => elements[id],
  addEventListener: (evt, fn) => { if (!docListeners.has(evt)) docListeners.set(evt, []); docListeners.get(evt).push(fn); },
  querySelector: () => null,
  querySelectorAll: () => [], createElement(type) {
    assert.equal(type, "video");
    return { set src(url) {
      filesRead.push(url);
      const fields = dimensions[url.split("/").pop()];
      if (!fields) return this.onerror();
      [this.videoWidth, this.videoHeight, this.duration] = fields;
      if (fields.length === 4) this.audioTracks = {length: fields[3]};
      this.onloadedmetadata();
    }, load() {}, removeAttribute() {} };
  },
};
const source = (name) => fs.readFileSync(`apps/gate/web/${name}.js`, "utf8");
eval(source("h3"));
const { frameCount, size, originalAllowed, RATIOS } = window.kitH3;
function graph(wf) {
  if (legacySingleEdit && wf.id === "h3-edit") {
    return {
      nodes: [{ id: 45, type: "LoadImage", mode: 0, widgets: [{ name: "image", value: "", options: {} }] }],
      extra: { kit_h3: { id: wf.id, enhancer: wf.h3_enhancer } },
    };
  }
  const nodes = [];
  for (const [id, name] of wf.app_inputs) {
    const type = id === 9101 ? "KitH3Prompt" : name === "file" ? "LoadVideo" : name === "image" ? "LoadImage" :
      id === 115 ? (wf.id === "h3-t2v" ? "ResolutionSelector" : "KitH3Resolution") :
      id === 1 ? (wf.id === "h3-continue" ? "KitH3Continue" : "MiniMaxH3Extender") : "Mock";
    let node = nodes.find((n) => n.id === id);
    if (!node) nodes.push(node = { id, type, mode: 0, widgets: [] });
    const defaults = { enhance: false, original_size: false, context_length: 22, seconds: 5, value_1: 5, seed: 100, noise_seed: 101,
      megapixels: ["h3-t2i", "h3-edit"].includes(wf.id) ? 4 : S.accelerator === "L4" ? .4 : .8,
      aspect_ratio: ["h3-controlnet", "h3-t2v"].includes(wf.id) ? RATIOS[6] : ["h3-t2i"].includes(wf.id) ? RATIOS[0] : "original",
      switch: true, value: id === 132 ? 5 : id === 61 ? true : "" };
    const options = name === "aspect_ratio"
      ? {values: type === "ResolutionSelector" ? RATIOS : ["original", "original_1", "original_2", "original_3", "original_4", "original_5", ...RATIOS]}
      : name === "megapixels" && ["h3-t2i", "h3-edit"].includes(wf.id) ? {min: 0.1, max: 16, step: 0.1, step2: 0.01} : {};
    node.widgets.push({ name, value: defaults[name] ?? "", options });
    if (id === 9101 && name === "text") node.widgets.push({name: "enhancer", value: wf.h3_enhancer.filename});
    if (name === "seed") node.widgets.push({name: "control_after_generate", value: "randomize"});
  }
  if (wf.id === "h3-edit") {
    nodes.push({id: 32, type: "MiniMaxH3ImageConditioning", mode: 0, widgets: []});
    nodes.push({id: 34, type: "TextGenerateV2", mode: 0, widgets: []});
    for (const rid of [56, 48, 67, 68, 69, 70, 71, 72, 73, 74]) {
      nodes.push({id: rid, type: "ResizeImageMaskNode", mode: 0, widgets: []});
    }
  }
  if (wf.id === "h3-extender-latent") nodes.push({id: 9102, type: "KitH3MotionPrompt", mode: 0, widgets: []});
  return {nodes, extra: corrupt || !wf.h3_enhancer ? {} : {kit_h3: {id: wf.id, enhancer: wf.h3_enhancer}}};
}
window.app = {
  canvas: {}, extensionManager: {}, graph: {nodes: [{}]},
  async loadGraphData(wf) { this.graph = wf; },
  async graphToPrompt() {
    if (compilePaused) await compilePaused;
    const output = Object.fromEntries(this.graph.nodes.map((n) => [n.id, { class_type: n.type,
      inputs: Object.fromEntries(n.widgets.map((w) => [w.name, w.value])) }]));
    if (output[139]) for (const id of [9101, 115]) output[id].inputs.image_2 = ["139", 0];
    if (output[718]) for (const id of [9101, 115]) output[id].inputs.image_1 = ["718", 0];
    if (output[32] && output[34] && output[115]) {
      [[45, 56, 48], [63, 67, 68], [64, 69, 70], [65, 71, 72], [66, 73, 74]].forEach(([nid, upId, alId], idx) => {
        const n = idx + 1;
        const muted = this.graph.nodes.find((node) => node.id === nid)?.mode === 2;
        if (muted) {
          delete output[nid];
        } else if (output[nid]) {
          output[upId].inputs.input = [String(nid), 0];
          output[115].inputs[`image_${n}`] = [String(nid), 0];
        }
        if (output[upId] && output[alId]) {
          output[alId].inputs.input = [String(upId), 0];
          output[32].inputs[`images.image_${n}`] = [String(alId), 0];
          output[34].inputs[`images.image${n}`] = [String(alId), 0];
        }
      });
    }
    if (output[9102]) {
      output[9102].inputs.text = ["9101", 0];
      output[1].inputs.prompt_pack = ["9102", 0];
      this.nativeMotion = output[9102];
    }
    return {output};
  },
};
global.fetch = async (url, opts) => {
  const ok = (obj) => ({ok: true, json: async () => obj});
  if (url.startsWith("/kit/workflows/")) {
    const id = url.split("/").pop().replace(/\.json$/, "");
    if (id === "missing-plain") return {ok: false, status: 404, json: async () => ({})};
    return ok(graph(harness.activeProfileObj().workflows.find((w) => w.id === id)));
  }
  if (url.includes("/stage_input")) {
    const id = url.split("/").at(-2);
    stages.push(url);
    if (stagePaused) await stagePaused;
    return ok({name: `staged-${id}`, thumb_url: "/cover"});
  }
  if (url === "/upload/image") {
    assert.equal(opts.body.get("overwrite"), "false");
    return ok({ name: "renamed-input.mkv" });
  }
  if (url === "/kit/h3/video-probe") {
    assert.equal(opts.method, "POST");
    const { file } = JSON.parse(opts.body);
    probes.push(file);
    if (probePaused) await probePaused;
    if (file.includes("missing")) return ok({ok: false});
    return ok({ok: true, video: {width: file.includes("portrait") ? 1080 : 1280, height: file.includes("portrait") ? 1920 : 720,
      fps: 30, frame_count: 240, duration: 8, has_audio: true}});
  }
  if (url === "/_gate/fetch") downloads.push(JSON.parse(opts.body).workflows);
  if (url === "/prompt") {
    if (rejectPrompt) return {ok: false, status: 400, json: async () => ({message: "Retry"})};
    submissions.push(JSON.parse(opts.body));
  }
  return ok({});
};
// Drive the real default-loader callback, including the initially empty graph.
eval(source("overlay").replace("setTimeout(openDefault, 800);", "global.openDefault = openDefault;"));
elements["comfy-frame"].contentWindow = window;
const bridge = window.__kitBridge;
eval(source("studio").replace("window.kitStudio = {", `
  global.harness = { st, activeProfileObj, syncEasyFormFromBridge, selectEasyWorkflow, runEasyGeneration, setWidgetVal, setMode,
    renderWorkflowTabs, renderEasyControls, resolveReferenceTagSpec, toggleAssetPickerForSlot, syncAssetPickerViewport,
    useCurrentOutputAsReference, renderOnDemandFetchUi, resetProfileStudioState, buildPipelinePlanFromPrompt,
    checkStudioLoading, retryStudioLoading, handleDirectFileUploadForSlot, computeOptimisticStagedName, renderStageAndFilmstrip,
    triggerOnDemandFetch, collectUnifiedAssetItems, fallbackInputsFromProfile };
  window.kitStudio = {`));
const { st, runEasyGeneration: runNow, syncEasyFormFromBridge: sync, renderOnDemandFetchUi: update, setMode } = harness;
const widget = (nodeId, name) => st.widgets.find((w) => w.nodeId == nodeId && w.requestedName === name);
const value = (id, name) => widget(id, name).value;
const select = async (id) => { await harness.selectEasyWorkflow(id); await tick(); };
const asset = (id, video) => ({ id, url: `/asset/${id}`, thumb_url: "/cover", filename: id + (video ? ".mp4" : ".png") });
const image = (node, id) => st.h3.selectMedia(widget(node, "image"), {asset: asset(id)});
const use = (id) => harness.useCurrentOutputAsReference(asset(id, true));
const type = (txt) => harness.setWidgetVal(widget(9101, "text"), txt, false, true);
const duration = (s) => { elements["h3-seconds"].value = String(s); elements["h3-seconds"].oninput(); };
const toggle = () => elements["easy-enh-btn"].onclick();
const result = () => submissions.at(-1).prompt;

async function checkColdStart() {
  const loading = elements["studio-loading"], controls = elements["easy-controls-col"];
  const mobile = elements["easy-mobile-bar"], frame = elements["comfy-frame"];
  const app = window.app;
  S.accelerator = "G4";
  st.activeWorkflowId = "h3-i2v";
  window.app = null;
  sync();
  assert.ok(!controls.inert && !mobile.inert && elements["easy-form-scroll"].inert && !loading.hidden);
  assert.match(elements["studio-loading-title"].textContent, /正在加载 ComfyUI/);
  assert.ok(elements["studio-retry"].hidden);
  setMode("pro");
  assert.ok(!frame.inert && loading.hidden);  // Pro view is never blocked or overlaid.
  setMode("easy");
  await runNow();
  assert.equal(submissions.length, 0);

  // A project can be restored during startup, before the default file is ready.
  project = "vault";
  window.kitStudio.onProjectChanged();
  setMode("pro");
  assert.equal(st.mode, "pro");
  assert.ok(!frame.inert && loading.hidden);
  setMode("easy");
  app.graph = {nodes: []};
  window.app = app;
  await global.openDefault();
  assert.equal(bridge.isReady(), false);
  assert.equal(bridge.canLoadWorkflow(), true);
  // No bridge_ready message is delivered in this stand-in. The existing
  // Studio clock must recover even with a non-empty fallback form.
  assert.ok(st.widgets.length);
  harness.checkStudioLoading();
  assert.match(elements["studio-loading-title"].textContent, /正在打开/);
  assert.ok(!controls.inert && elements["easy-form-scroll"].inert);
  await tick();
  assert.ok(loading.hidden && !controls.inert && !elements["easy-form-scroll"].inert && !mobile.inert && !frame.inert);
  assert.equal(st.h3.readyId, "h3-i2v");
  type("雨后的花园");
  click("h3-ratio", RATIOS[5]);
  await image(114, "tall");
  setMode("pro");
  assert.equal((await app.graphToPrompt()).output[9101].inputs.text, "雨后的花园");
  setMode("easy");
  await runNow();
  assert.equal(result()[9101].inputs.text, "雨后的花园");
  assert.equal(result()[115].inputs.aspect_ratio, RATIOS[5]);
  assert.equal(result()[114].inputs.image, "staged-tall");

  // Project switch synchronously wipes the previous project's graph; if the new workflow fails
  // to open, no blocking overlay is shown, Pro stays open, and Run shows disabled "工作流出错".
  corrupt = true;
  project = "another";
  window.kitStudio.onProjectChanged();
  assert.deepEqual((await app.graphToPrompt()).output, {});
  assert.equal(bridge.getActiveWorkflowId(), "");
  assert.equal(bridge.getH3Workflow(), null);
  assert.equal(window.__kitLoadedWf, "");
  assert.equal(storage.get("kit.loaded_wf"), undefined);
  await tick();
  assert.ok(loading.hidden && !controls.inert && !elements["easy-form-scroll"].inert);
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  assert.equal(elements["easy-mobile-run"].disabled, true);
  assert.equal(elements["easy-mobile-run"].textContent, "工作流出错");
  assert.match(run.title, /没有匹配的工作流/);
  // Restricted shutdown state combined with workflow error still shows "工作流出错".
  S.shutdown = { restricted: "daily" };
  window.kitStudio.onRender();
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  S.shutdown = null;
  window.kitStudio.onRender();
  setMode("pro");
  await tick();
  assert.ok(!st.h3.isolating && !frame.inert && loading.hidden);
  setMode("easy");
  corrupt = false;
  await select("h3-i2v");
  await tick();
  assert.ok(!st.h3.isolating && !frame.inert && loading.hidden);
  assert.equal(run.textContent, "运行");
  // Frame error without loadError also surfaces "工作流出错" and consistent reason tooltip.
  st.frameError = true;
  st.h3.update();
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  assert.equal(elements["easy-mobile-run"].textContent, "工作流出错");
  assert.match(run.title, /工作流未能打开/);
  st.frameError = false;
  st.h3.update();
  assert.equal(value(9101, "text"), "");
  assert.equal(value(114, "image"), "");
  setMode("easy");
  harness.resetProfileStudioState();
  assert.equal(bridge.getActiveWorkflowId(), "");
  assert.equal(window.__kitLoadedWf, "");
  project = "alpha";
  S.accelerator = "A100";
  for (const list of [submissions, stages, filesRead, tabScrolls, toasts]) list.length = 0;
}

async function checkPlainHandoff() {
  const generic = {id:"plain", title:"Test", app_inputs:[[25,"image"], [26,"seed"], [27,"text"]]};
  profiles[0].workflows.push(generic);
  await select(generic.id);
  const pic = widget(25, "image");
  const oldFetch = global.fetch;
  let respond;
  global.fetch = async (url, opts) => {
    if (url === "/upload/image") return new Promise(resolve => {
      assert.equal(opts.body.get("overwrite"), "false");
      respond = (name="previous.png") => resolve({ok:true, json:async () => ({name})});
    });
    return oldFetch(url, opts);
  };
  const file = new File(["test"],"ref.png");
  const sameProject = harness.handleDirectFileUploadForSlot(pic, file);
  setMode("pro");
  setMode("easy");
  assert.ok(widget(25,"image")._assetRequest);
  respond("first.png");
  await sameProject;
  assert.equal(value(25,"image"), "first.png");
  const upload = harness.handleDirectFileUploadForSlot(widget(25,"image"), file);
  harness.setWidgetVal(widget(27,"text"),"private",false,true);
  project = "new-project";
  window.kitStudio.onProjectChanged();
  assert.equal(elements["comfy-frame"].inert, false);
  respond();
  await upload;
  await tick();
  assert.equal(value(25,"image"), "");
  assert.equal(value(27,"text"), "");
  assert.equal(st._pendingTextWrites.size,0);
  assert.equal(elements["comfy-frame"].inert,false);
  assert.equal(st.uploadedThumbs["25:image"], undefined);
  global.fetch = oldFetch;

  // Missing plain workflow file: no blocking overlay, workflow tabs & Pro remain open, Run shows disabled "工作流出错".
  // Clear inactive H3 session so pure-plain Pro <-> Easy roundtrip (`r2-shard3#3`) is also exercised directly.
  st.h3Session?.dispose();
  st.h3 = st.h3Session = null;
  const brokenPlain = {id:"missing-plain", title:"Missing Plain", app_inputs:[[27,"text"]]};
  profiles[0].workflows.push(brokenPlain);
  await select(brokenPlain.id);
  await tick();
  assert.equal(st.plainError, true);
  assert.equal(elements["studio-loading"].hidden, true);
  assert.equal(elements["easy-controls-col"].inert, false);
  assert.equal(elements["easy-form-scroll"].inert, false);
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  assert.match(run.title, /工作流未能打开/);
  assert.equal(elements["easy-mobile-run"].disabled, true);
  assert.equal(elements["easy-mobile-run"].textContent, "工作流出错");
  S.shutdown = { restricted: "daily" };
  window.kitStudio.onRender();
  assert.equal(run.textContent, "工作流出错");
  S.shutdown = null;
  window.kitStudio.onRender();
  setMode("pro");
  assert.equal(elements["studio-loading"].hidden, true);
  assert.equal(elements["comfy-frame"].inert, false);
  setMode("easy");
  assert.equal(st.activeWorkflowId, brokenPlain.id);
  assert.equal(st.plainError, true);
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");
  // Switching to a working plain workflow tab immediately shows `#studio-loading` and recovers on completion.
  const switchingPlain = select(generic.id);
  assert.equal(elements["studio-loading"].hidden, false);
  assert.equal(run.disabled, true);
  await switchingPlain;
  await tick();
  assert.equal(st.plainError, false);
  assert.equal(run.disabled, false);
  assert.equal(run.textContent, "运行");
  assert.equal(run.title, "");
  assert.equal(elements["easy-mobile-run"].disabled, false);
  assert.equal(elements["easy-mobile-run"].textContent, "运行");
  profiles[0].workflows.pop();

  const compile = bridge.compileAndSubmit;
  bridge.compileAndSubmit = () => new Promise(resolve => {
    respond = () => resolve({prompt_id:"previous", applied_seeds:[{nodeId:26, widgetName:"seed", value:999}]});
  });
  harness.setWidgetVal(widget(25,"image"),"new.png");
  const submitted = runNow();
  await tick();
  project = "third-project";
  window.kitStudio.onProjectChanged();
  await tick();
  st.mobileDrawerOpen = true;
  respond();
  await submitted;
  assert.notEqual(value(26,"seed"), 999);
  assert.notEqual(st.selectedJobId, "previous");
  assert.equal(st.mobileDrawerOpen, true);
  st.mobileDrawerOpen = false;
  bridge.compileAndSubmit = compile;
  profiles[0].workflows.pop();
  harness.resetProfileStudioState();
  const original = profiles[0].workflows;
  profiles[0].workflows = [];
  window.app.graph = {nodes:[]};
  setMode("pro");
  assert.equal(elements["comfy-frame"].inert,false);
  setMode("easy");
  assert.equal(elements["easy-controls-col"].inert,true);
  profiles[0].workflows = original;
}

async function checkDetails() {
  const index = fs.readFileSync("apps/gate/web/index.html", "utf8");
  const $ = (id) => elements[id], lang = "zh", t = (s) => s;
  const event = {preventDefault() {}, stopPropagation() {}};
  const archiveState = {lbJob: {profile_id: profiles[0].id, workflow_id: "h3-continue",
    prompt_text: "  Move\n", enhanced_prompt: "  Move\n"}};
  for (const id of ["lb-copy-prompt", "lb-copy-enhanced", "lb-prompt", "lb-enhanced-wrap", "lb-enhanced-prompt"]) {
    elements[id] = element();
  }
  let copied, selected, fallback;
  const navigator = {clipboard: {writeText(text) { copied = text; }}};
  const prompt = (_, txt) => { fallback = txt; };
  const setTimeout = () => {};
  document.createRange = () => ({selectNodeContents(node) { this.node = node; }});
  window.getSelection = () => ({removeAllRanges() {}, addRange(range) { selected = range.node; }});
  const render = eval(index.slice(index.indexOf("function isH3Job("), index.indexOf("function renderLightbox(){")) +
    index.slice(index.indexOf("async function copyLightboxPrompt("), index.indexOf("function checkArchiveHash(){")) +
    "\nrenderLightboxPrompts");
  render(archiveState.lbJob);
  assert.equal($("lb-enhanced-wrap").hidden, false);
  assert.equal($("lb-enhanced-wrap").dataset.h3, "true");
  assert.match(index, /#lb-enhanced-wrap\[data-h3="true"\]\{background:#0F1420/);
  assert.equal($("lb-enhanced-prompt").textContent, "  Move\n");
  await $("lb-copy-prompt").onclick(event);
  assert.equal(copied, "  Move\n");
  navigator.clipboard.writeText = () => { throw Error("Denied"); };
  await $("lb-copy-enhanced").onclick(event);
  assert.equal(selected, $("lb-enhanced-prompt"));
  assert.equal($("lb-enhanced-wrap").open, true);
  assert.equal($("lb-copy-enhanced").textContent, "已选中");
  await $("lb-copy-prompt").onclick(event);
  assert.equal(selected, $("lb-prompt"));
  assert.equal(fallback, undefined);
  archiveState.lbJob.profile_id = "other";
  render(archiveState.lbJob);
  assert.equal($("lb-enhanced-wrap").hidden, true);
  assert.equal($("lb-enhanced-wrap").dataset.h3, "false");
  await $("lb-copy-prompt").onclick(event);
  assert.equal(fallback, "Move");
}

async function checkResultAndReuse() {
  assert.equal(harness.computeOptimisticStagedName({kind: "input", filename: "same.mp4", sha256: "abcdef123456"}),
    "ref_abcdef1234_same.mp4");
  const name = harness.computeOptimisticStagedName({filename: "镜".repeat(78) + "🎥.mp4", sha256: "abcdef123456"});
  assert.equal(name, "ref_abcdef1234_" + "镜".repeat(78) + ".mp4");
  assert.ok(Buffer.byteLength(name, "utf8") <= 255);
  assert.equal(harness.computeOptimisticStagedName({filename: name, sha256: "abcdef123456"}), name);
  const ids = ["easy-stage-meta", "easy-stage-actions", "easy-hero-viewport", "easy-filmstrip", "easy-use-ref-btn"];
  for (const id of ids) elements[id] = element();
  const meta = elements["easy-stage-meta"], clip = {readyState: 0, duration: 12.98, videoWidth: 1216, videoHeight: 672, getAttribute: () => null};
  let visible;
  meta.classList.toggle = (cls, show) => { if (cls === "h3-result") visible = show; };
  elements["easy-hero-viewport"].querySelector = (sel) => sel === "video" ? clip : null;
  window.innerWidth = 320;
  st.jobs = [{id: "one", workflow_id: "h3-continue", status: "completed", outputs: [asset("next", true)]}];
  harness.renderStageAndFilmstrip();
  assert.ok(visible);
  const hero = elements["easy-hero-viewport"];
  assert.match(hero.innerHTML, /preload="metadata"/);
  assert.doesNotMatch(elements["easy-filmstrip"].innerHTML, /<video/);
  const src = hero.innerHTML.match(/<video src="([^"]+)"/)[1];
  clip.getAttribute = () => src;
  hero.innerHTML = "same player";
  harness.renderStageAndFilmstrip();
  assert.equal(hero.innerHTML, "same player");
  clip.readyState = 1;
  clip.onloadedmetadata();
  assert.match(meta.textContent, /成片 12.98 秒 · 1216 × 672/);
  assert.match(elements["easy-stage-actions"].innerHTML, /用此视频续接/);
  const css = fs.readFileSync("apps/gate/web/studio.css", "utf8");
  assert.match(css, /@media \(max-width: 860px\) \{[^@]*\.easy-stage-meta\.h3-result \{ display: inline;/);
  const count = toasts.length;
  await elements["easy-use-ref-btn"].onclick(); await tick();
  assert.equal(value(27, "file"), "staged-next");
  assert.equal(st.mobileDrawerOpen, true);
  assert.equal(toasts.length, count);
  assert.deepEqual(tabScrolls.at(-1), {id: "h3-continue", open: true, options: {block: "nearest", inline: "nearest"}});
  const scrollCount = tabScrolls.length;
  update(); sync(); await tick();
  assert.equal(tabScrolls.length, scrollCount);
  window.innerWidth = 1200;
  for (const id of ids) delete elements[id];
}

(async () => {
  await checkDetails();
  await checkColdStart();
  assert.deepEqual([3, 5, 8, 10, 15].map((s) => frameCount(s, false)), [73, 124, 192, 243, 362]);
  assert.equal(frameCount(5, true), 119);
  assert.equal(frameCount(5.1875, false), 124);
  assert.deepEqual(size(.4, 16 / 9, false), { w: 864, h: 480 });
  assert.deepEqual(size(.4, 16 / 9, true), { w: 832, h: 480 });
  assert.equal(size(16, 10, true).w, 4096);
  assert.ok(originalAllowed({w: 32, h: 4096}));
  assert.ok(!originalAllowed({w: 1920, h: 1080}));

  sync(); await tick();
  assert.equal(st.h3.readyId, "h3-r2v");
  assert.equal(value(9101, "enhance"), false); // Image preference is independent.
  assert.equal(form.innerHTML.match(/data-h3-ratio=/g).length, 9);
  assert.match(form.innerHTML, /预计 5.17 秒 · 124 帧/);
  assert.ok(run.disabled);
  S.models.on_demand.push("h3-controlnet", "h3-t2v");
  setMode("pro");
  elements["pro-fetch-toggle-btn"].onclick();
  const banner = elements["pro-fetch-banner"];
  assert.match(banner.className, /hy15-banner/);
  assert.match(banner.innerHTML, /2 个工作流和润色模型可按需下载/);
  assert.match(banner.innerHTML, /data-pro-dl="@h3-enhancer"/);
  assert.doesNotMatch(banner.innerHTML, /42\.98G|49\.11G/);
  setMode("easy");
  await image(137, "tall");
  assert.match(form.innerHTML, /672 × 1216 \(图 1\)/);
  assert.ok(!run.disabled);
  await runNow();
  assert.ok(!result()[139] && !result()[115].inputs.image_2 && !result()[9101].inputs.image_2);
  assert.equal((await window.app.graphToPrompt()).output[139], undefined);
  await image(139, "tall2");
  assert.match(form.innerHTML, /相同比例/);
  await image(139, "wide");
  assert.match(form.innerHTML, /选择要跟随的参考图/);
  assert.ok(run.disabled);
  await runNow(); assert.equal(submissions.length, 1);
  click("h3-ratio", "original_2");
  click("h3-size", 1);
  assert.match(form.innerHTML, /1376 × 768 \(图 2\)/);
  assert.equal(value(115, "aspect_ratio"), "original_2");
  click("h3-ratio", RATIOS[5]);
  await image(137, "tall2");
  assert.equal(value(115, "aspect_ratio"), RATIOS[5]);
  click("h3-ratio", "original"); assert.ok(run.disabled);
  click("h3-ratio", "original_1");
  await image(139, "wide"); assert.ok(run.disabled);
  click("h3-ratio", "original_1");
  type("<Picture 1> and <Picture 2>.");
  click("h3-seconds", 10);
  assert.match(form.innerHTML, /243 帧/);
  duration(18);
  assert.match(elements["h3-duration"].outerHTML, /单段超过 15 秒/);
  assert.ok(!run.disabled);
  duration(""); assert.ok(run.disabled);
  duration(8); assert.ok(!run.disabled);
  toggle();
  assert.ok(run.disabled);
  assert.match(info.innerHTML, /润色前需要下载模型/);
  assert.match(info.innerHTML, /Qwen3.8 27B/);
  await elements["h3-download"].onclick();
  assert.deepEqual(downloads, [["@h3-enhancer"]]);
  S.progress = { download: { bytes_done: 5, bytes_total: 10 } };
  update();
  assert.match(info.innerHTML, /50%/);
  S.models.fetching = []; S.models.fetch_error = "failed";
  window.kitStudio.onRender();
  assert.match(info.innerHTML, /尚未运行/);
  toggle(); assert.ok(!run.disabled);
  assert.equal(storage.get("kit.enhancer_pref"), "1");
  toggle(); await elements["h3-download"].onclick();
  S.models = {fetching: [], on_demand: []};
  window.kitStudio.onRender(); await tick();
  assert.equal(submissions.length, 1);
  assert.match(info.innerHTML, /结合两张参考图/);
  assert.ok(!run.disabled);
  type("  ");
  await runNow();
  assert.match(st.easyFormWarn, /请先填写提示词/);
  assert.equal(submissions.length, 1);
  type("<Picture 1> and <Picture 2>.");
  rejectPrompt = true;
  await runNow();
  assert.equal(alerts.pop(), "Retry");
  assert.equal(value(115, "aspect_ratio"), "original_1");
  rejectPrompt = false;
  await runNow();
  assert.equal(result()[9101].inputs.text, "<Picture 1> and <Picture 2>.");
  assert.equal(result()[9101].inputs.enhance, true);
  assert.equal(result()[115].inputs.aspect_ratio, "original_1");
  assert.equal(result()[132].inputs.value, 8);
  assert.equal(value(115, "aspect_ratio"), "original");
  assert.ok(run.disabled);
  click("h3-ratio", "original_2");
  await select("h3-i2v"); await select("h3-r2v");
  assert.equal(value(115, "aspect_ratio"), "original");
  assert.equal(value(139, "image"), "staged-wide");
  assert.equal(value(9101, "text"), "<Picture 1> and <Picture 2>.");
  click("h3-ratio", "original_2");
  setMode("pro");
  const native = window.app.graph.nodes.find((n) => n.id === 115).widgets.find((w) => w.name === "aspect_ratio");
  assert.equal((await window.app.graphToPrompt()).output[115].inputs.aspect_ratio, "original_2");
  native.afterQueued();
  assert.equal(native.value, "original");
  setMode("easy");
  click("h3-ratio", RATIOS[6]);
  await runNow();
  assert.equal(value(115, "aspect_ratio"), RATIOS[6]);
  click("h3-ratio", "original");
  click("h3-ratio", "original_2");

  setMode("pro");
  bridge.writeWidgetValue(9101, "text", "Changed in Pro.");
  bridge.writeWidgetValue(139, "image", "");
  assert.equal((await window.app.graphToPrompt()).output[115].inputs.aspect_ratio, "original");
  setMode("easy");
  assert.equal(value(9101, "text"), "Changed in Pro.");
  await select("h3-i2v");
  assert.equal(value(114, "image"), "");
  await select("h3-r2v");
  assert.equal(value(137, "image"), "staged-tall2");
  assert.equal(value(9101, "text"), "Changed in Pro.");
  toggle();
  assert.equal(probes.length, 0);
  assert.ok(!stages.some((path) => path.includes("wait_ready")));
  await image(137, "server-image");
  assert.equal(value(137, "image"), "staged-server-image");
  assert.ok(stages.at(-1).endsWith("/stage_input?wait_ready=1"));
  assert.match(form.innerHTML, /staged-server-image&amp;preview=webp/);
  assert.match(form.innerHTML, /1:2/);
  await image(137, "missing");
  assert.equal(value(137, "image"), "staged-server-image");
  click("h3-ratio", RATIOS[6]);
  await image(137, "missing");
  assert.equal(value(137, "image"), "staged-missing");
  assert.ok(!run.disabled);
  elements["easy-adv-toggle-btn"].onclick();
  assert.doesNotMatch(form.innerHTML, /h3-mp|百万像素/);
  setMode("pro");
  bridge.writeWidgetValue(115, "megapixels", .72);
  setMode("easy");
  assert.equal(value(115, "megapixels"), .72);
  assert.match(form.innerHTML, /自定义尺寸 1152 × 640/);
  await use("movie"); await tick();
  assert.equal(st.activeWorkflowId, "h3-continue");
  assert.equal(value(27, "file"), "staged-movie");
  assert.equal(value(1, "context_length"), 22);
  assert.match(form.innerHTML, /片尾 22 帧（约 0.92 秒）的画面和声音/);
  assert.match(length.innerHTML, /原片 8.02 秒 .*成片约 12.98 秒/);
  assert.deepEqual(tabScrolls.at(-1), {id: "h3-continue", open: false, options: {block: "nearest", inline: "nearest"}});
  assert.ok(!form.innerHTML.includes("Video 1"));
  assert.ok(!run.disabled);
  type("Continue the walk");
  click("h3-size", "original");
  await runNow();
  assert.equal(result()[1].inputs.original_size, true);
  assert.equal(result()[27].inputs.file, "staged-movie");
  assert.equal(result()[9101].inputs.text, "Continue the walk");
  await checkResultAndReuse();
  assert.equal(value(9101, "text"), "Continue the walk");
  assert.equal(value(1, "original_size"), true);
  assert.match(length.innerHTML, /原片 12.98 秒 .*成片约 17.94 秒/);
  click("clear-ref", 0);
  assert.equal(value(1, "original_size"), false);
  assert.doesNotMatch(form.innerHTML, /data-h3-size="original" aria-pressed="true" disabled/);
  await use("movie");
  click("h3-size", "original");
  await use("hd");
  assert.equal(value(1, "original_size"), false);
  assert.match(form.innerHTML, /16 的倍数/);
  assert.match(form.innerHTML, /原片有声音时，也会参考这段声音/);
  await use("short");
  assert.ok(run.disabled);
  assert.match(form.innerHTML, /视频只有 0.5 秒/);
  elements["h3-context"].value = "5"; elements["h3-context"].onchange();
  assert.match(form.innerHTML, /无声/);
  assert.ok(!run.disabled);
  duration(150); assert.ok(run.disabled);
  duration(5);
  await use("missing");
  assert.equal(value(27, "file"), "staged-short");
  assert.ok(!filesRead.includes("/cover"));
  assert.deepEqual(probes, ["staged-missing"]);
  assert.match(stages.at(-1), /missing\/stage_input\?wait_ready=1/);
  await use("server-video");
  assert.equal(probes.at(-1), "staged-server-video");
  assert.match(form.innerHTML, /1280 × 720 · 有声/);
  const file = Object.assign(new Blob(["video"], { type: "video/x-matroska" }), { name: "input.mkv" });
  await st.h3.selectMedia(widget(27, "file"), { file });
  assert.equal(probes.at(-1), "renamed-input.mkv");
  assert.equal(value(27, "file"), "renamed-input.mkv");

  let release;
  click("h3-size", "original");
  setMode("pro");
  bridge.writeWidgetValue(27, "file", "手机/竖版 #2/portrait.mp4");
  probePaused = new Promise((resolve) => { release = resolve; });
  setMode("easy"); await tick();
  assert.equal(value(1, "original_size"), true);
  assert.doesNotMatch(form.innerHTML, /data-h3-size="original" aria-pressed="true" disabled/);
  let blur;
  document.activeElement = { tagName: "TEXTAREA", addEventListener: (_, fn) => { blur = fn; } };
  form.contains = () => true;
  const whileTyping = form.innerHTML;
  release(); probePaused = null; await tick();
  assert.equal(form.innerHTML, whileTyping);
  assert.equal(value(1, "original_size"), false);
  assert.equal(value(1, "megapixels"), .8);
  document.activeElement = null;
  blur(); await new Promise((resolve) => setTimeout(resolve, 5));
  assert.match(form.innerHTML, /1080 × 1920/);
  assert.equal(probes.at(-1), "手机/竖版 #2/portrait.mp4");
  const preview = new URL(filesRead.at(-1), "http://localhost");
  assert.equal(preview.searchParams.get("filename"), "portrait.mp4");
  assert.equal(preview.searchParams.get("subfolder"), "手机/竖版 #2");
  assert.equal(value(27, "file"), "手机/竖版 #2/portrait.mp4");
  assert.equal(value(9101, "text"), "Continue the walk");
  stagePaused = new Promise((resolve) => {release = resolve;});
  const stale = use("movie"); await tick();
  assert.ok(run.disabled);
  stagePaused = null;
  await use("next"); release(); await stale;
  assert.equal(value(27, "file"), "staged-next");
  await select("h3-extend");
  assert.match(elements["easy-wf-tabs"].innerHTML, /末帧续拍（图片）/);
  assert.ok(widget(114, "image") && !widget(27, "file"));
  const sourceImage = "项目 A/图集/server-image #2.tiff";
  const slot = widget(114, "image");
  slot.options.values = [sourceImage];
  const chosen = harness.collectUnifiedAssetItems(slot).find((x) => x.filename === sourceImage);
  const parsed = new URL(chosen.thumbUrl, "http://localhost");
  assert.equal(parsed.searchParams.get("filename"), "server-image #2.tiff");
  assert.equal(parsed.searchParams.get("subfolder"), "项目 A/图集");
  await st.h3.selectMedia(slot, {asset: chosen});
  assert.equal(value(114, "image"), sourceImage);
  assert.equal(filesRead.at(-1), chosen.thumbUrl + "&preview=webp");
  await select("h3-extender-latent");
  assert.equal(widget(1, "context_length").nodeType, "MiniMaxH3Extender");
  assert.ok(!widget(1, "seconds"));
  await st.h3.selectMedia(widget(27, "file"), {asset: asset("movie", true)});
  type("Fresh first clip");
  await runNow();
  assert.equal(result()[9102].inputs.studio_submit, true);
  assert.deepEqual(result()[9102].inputs.text, ["9101", 0]);
  assert.equal(window.app.nativeMotion.inputs.studio_submit, undefined);
  assert.equal((await window.app.graphToPrompt()).output[9102].inputs.studio_submit, undefined);
  await select("h3-controlnet");
  await st.h3.selectMedia(widget(174, "file"), {asset: asset("movie", true)});
  await runNow();
  assert.equal(result()[718], undefined);
  assert.equal(result()[9101].inputs.image_1, undefined);
  await select("h3-t2v");
  assert.equal(widget(115, "aspect_ratio").nodeType, "ResolutionSelector");
  assert.equal(form.innerHTML.match(/data-h3-ratio=/g).length, 8);
  const count = submissions.length;
  compilePaused = new Promise((resolve) => {release = resolve;});
  const pendingRun = runNow();
  await select("h3-continue");
  compilePaused = null;
  release();
  await pendingRun;
  assert.equal(submissions.length, count);
  assert.match(alerts.pop(), /已切换工作流/);
  stagePaused = new Promise((resolve) => {release = resolve;});
  const pendingMedia = use("movie"); await tick();
  project = "beta"; window.kitStudio.onProjectChanged(); await tick();
  stagePaused = null;
  release(); await pendingMedia;
  assert.equal(value(27, "file"), "");
  assert.equal(value(9101, "text"), "");
  const plan = harness.buildPipelinePlanFromPrompt({
    "1": {class_type: "KitH3Continue", inputs: {steps: 8, prompt_text: ["9101", 0]}},
    "9101": {class_type: "KitH3Prompt", inputs: {enhance: true}},
  });
  assert.equal(plan.nodeStageMap[1], "sampler");
  assert.equal(plan.nodeStageMap[9101], "prompt_llm");
  assert.deepEqual(alerts, []);
  corrupt = true;
  await select("h3-i2v");
  assert.ok(run.disabled && st.h3.loadError);
  const before = submissions.length;
  await runNow();
  assert.equal(submissions.length, before);
  corrupt = false;
  await select("h3-i2v");
  assert.equal(st.h3.readyId, "h3-i2v");
  type("Keep this input");
  const legacy = {id: "h3-enhancer", title: "Legacy", app_inputs: [[138, "value", "提示词"]]};
  profiles[0].workflows.push(legacy);
  await image(114, "wide");
  stagePaused = new Promise((resolve) => { release = resolve; });
  const staged = image(114, "tall");
  await tick();
  await select(legacy.id);
  stagePaused = null;
  release(); await staged;
  assert.equal(st.h3, null);
  assert.equal(widget(138, "value").kind, "multiline");
  S.models.on_demand.push("@h3-enhancer");
  assert.doesNotMatch(form.innerHTML, /h3-enhancement/);
  setMode("pro");
  st.graphFetchMenuOpen = true;
  update();
  assert.match(banner.innerHTML, /data-pro-dl="@h3-enhancer"/);
  setMode("easy");
  S.models.on_demand.push(legacy.id);
  await harness.triggerOnDemandFetch(legacy.id);
  assert.equal(st._pendingLoadWfAfterFetch, legacy.id);
  assert.deepEqual(downloads.at(-1), [legacy.id]);
  S.models = {fetching: [], on_demand: []};
  await select("h3-i2v");
  assert.equal(value(114, "image"), "staged-wide");
  assert.ok(!run.disabled);
  assert.equal(value(9101, "text"), "Keep this input");
  profiles[0].workflows.pop();
  const originalList = profiles[0].workflows;
  const textOnly = originalList.find((wf) => wf.id === "h3-t2v");
  const adapted = originalList.find((wf) => wf.id === "h3-i2v");
  const generic = {id: "legacy-image", title: "Legacy image", app_inputs: [[25, "image", "参考图"]]};
  profiles[0].workflows = [generic, textOnly, adapted];
  await select(textOnly.id);
  await harness.useCurrentOutputAsReference(asset("tall2")); await tick();
  assert.equal(st.activeWorkflowId, adapted.id);
  assert.equal(value(114, "image"), "staged-tall2");
  profiles[0].workflows = [generic, textOnly];
  await select(textOnly.id);
  await harness.useCurrentOutputAsReference(asset("wide"));
  assert.equal(st.activeWorkflowId, generic.id);
  assert.equal(value(25, "image"), "staged-wide");
  profiles[0].workflows = originalList;
  await checkPlainHandoff();
  harness.resetProfileStudioState(); S.profile = profiles[1].id;
  sync(); await tick();
  // Verify model nameplate strip above workflow tabs shows active model title, quant badge, and GPU
  const strip = elements["easy-model-strip"];
  assert.equal(strip.hidden, false);
  assert.match(strip.innerHTML, /MiniMax-H3-Image 省显存版/);
  assert.match(strip.innerHTML, /W4A8/);
  assert.match(strip.innerHTML, /A100/);
  // Fallback GPU precision (minimax-h3-video on L4 swaps INT8 -> W6A8 via quant_by_gpu)
  S.profile = profiles[0].id; S.accelerator = "L4";
  harness.renderWorkflowTabs();
  assert.match(strip.innerHTML, /MiniMax-H3-Video 写实加速版/);
  assert.match(strip.innerHTML, /W6A8/);
  assert.doesNotMatch(strip.innerHTML, /INT8/);
  assert.match(strip.innerHTML, /L4/);
  // Unlisted/deleted custom profile shows its actual ID (never falls back to profiles[0]) and omits empty quant/gpu cleanly
  S.profile = "custom-unlisted-model"; S.accelerator = "";
  harness.renderWorkflowTabs();
  assert.equal(strip.hidden, false);
  assert.match(strip.innerHTML, /custom-unlisted-model/);
  assert.doesNotMatch(strip.innerHTML, /MiniMax-H3-Video/);
  assert.doesNotMatch(strip.innerHTML, /kit-quant-badge/);
  assert.doesNotMatch(strip.innerHTML, /easy-model-strip-gpu/);
  // Non-ready state hides and clears the strip
  S.state = "booting";
  harness.renderWorkflowTabs();
  assert.equal(strip.hidden, true);
  assert.equal(strip.innerHTML, "");
  // Restore ready profiles[1] on A100 and verify private_task_gate lock/unlock restores full innerHTML
  S.state = "ready"; S.profile = profiles[1].id; S.accelerator = "A100";
  harness.resetProfileStudioState();
  sync(); await tick();
  assert.equal(strip.hidden, false);
  assert.match(strip.innerHTML, /MiniMax-H3-Image 省显存版/);
  S.private_task_gate = { locked: true };
  harness.resetProfileStudioState();
  sync(); await tick();
  assert.equal(strip.hidden, true);
  assert.equal(strip.innerHTML, "");
  delete S.private_task_gate;
  sync(); await tick();
  assert.equal(strip.hidden, false);
  assert.match(strip.innerHTML, /MiniMax-H3-Image 省显存版/);
  assert.match(strip.innerHTML, /W4A8/);
  assert.match(strip.innerHTML, /A100/);
  assert.equal(value(23, "switch"), true);
  assert.match(info.innerHTML, /Qwen3.5 9B/);
  toggle();
  assert.equal(storage.get("kit.enhancer_pref"), "0");

  // Multi-reference H3 image editing: progressive 1..5 slots, Media Center non-auto-append, and 5-image aspect ratios
  await harness.useCurrentOutputAsReference(asset("tall")); await tick();
  assert.equal(st.activeWorkflowId, "h3-edit");
  assert.equal(value(45, "image"), "staged-tall");
  assert.equal(value(63, "image"), "");
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 1);
  assert.match(form.innerHTML, /已选 1\/5/);
  assert.equal(controls.get("clear-ref:0").title, "清除已选素材");
  assert.ok(!run.disabled);

  // Clicking "Use as reference" again in Media Center MUST replace slot 1 without auto-appending slot 2!
  await harness.useCurrentOutputAsReference(asset("wide")); await tick();
  assert.equal(value(45, "image"), "staged-wide");
  assert.equal(value(63, "image"), "");
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 1);

  // Manually clicking "+ 添加参考图" opens empty slot 2; empty optional slot can be collapsed directly without dead-end
  elements["easy-add-ref-btn"].onclick();
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 2);
  assert.equal(controls.get("clear-ref:1").title, "收起参考图槽位");
  click("clear-ref", 1);
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 1);

  // Re-open slot 2; Media Center then fills that manually-opened empty slot 2 without opening slot 3
  elements["easy-add-ref-btn"].onclick();
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 2);
  await harness.useCurrentOutputAsReference(asset("square")); await tick();
  assert.equal(value(45, "image"), "staged-wide");
  assert.equal(value(63, "image"), "staged-square");
  assert.equal(value(64, "image"), "");
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 2);
  assert.equal(controls.get("clear-ref:1").title, "移除并收起参考图槽位");

  // Clearing non-collapsing slot 1 must NOT close an open asset popover on slot 2
  st.openAssetSlotIdx = 1;
  click("clear-ref", 0);
  assert.equal(st.openAssetSlotIdx, 1);
  st.openAssetSlotIdx = -1;

  // With both open slots filled, Media Center "Use as reference" replaces slot 1 instead of auto-appending slot 3
  await harness.useCurrentOutputAsReference(asset("tall")); await tick();
  await harness.useCurrentOutputAsReference(asset("tall")); await tick();
  assert.equal(value(45, "image"), "staged-tall");
  assert.equal(value(63, "image"), "staged-square");
  assert.equal(value(64, "image"), "");
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 2);

  // Verify <Picture N> quick-insert bar works on h3-edit (strictly HTML-escaped, mid-cursor insertion, hidden when 0 images)
  assert.match(form.innerHTML, /data-insert-ref-tag="&lt;Picture 2&gt;"/);
  elements["easy-main-prompt"].value = "合并到场景";
  elements["easy-main-prompt"].selectionStart = 2;
  elements["easy-main-prompt"].selectionEnd = 2;
  click("insert-ref-tag", "<Picture 2>");
  assert.equal(value(43, "value"), "合并 <Picture 2> 到场景");

  // Verify megapixels custom input step=0.01/min=0.1/max=16, 2-decimal validity, 3-decimal stepMismatch ("0.755"), invalid input revert, and seed non-rerender
  st.easyAdvOpen = true;
  st.seedLocked["38:seed"] = true;
  harness.renderEasyControls();
  const mpInput = controls.get("wkey:115:megapixels");
  assert.equal(mpInput.step, "0.01");
  assert.equal(mpInput.min, "0.1");
  assert.equal(mpInput.max, "16");
  mpInput.value = "0.75";
  mpInput.onchange();
  assert.equal(value(115, "megapixels"), 0.75);
  for (const badMp of ["", "-1", "0.05", "0.755", "20"]) {
    const curInp = controls.get("wkey:115:megapixels");
    curInp.value = badMp;
    curInp.onchange();
    assert.equal(value(115, "megapixels"), 0.75);
    assert.equal(curInp.value, "0.75");
    assert.doesNotMatch(form.innerHTML, /NaN/);
  }
  mpInput.value = "4";
  controls.get("wkey:115:megapixels").value = "4";
  controls.get("wkey:115:megapixels").onchange();
  assert.equal(value(115, "megapixels"), 4);
  let formRebuilds = 0;
  let rawHtml = form.innerHTML;
  Object.defineProperty(form, "innerHTML", {
    get: () => rawHtml,
    set: (v) => { formRebuilds += 1; rawHtml = v; },
    configurable: true,
  });
  const seedInp = controls.get("wkey:38:seed");
  seedInp.value = "777";
  seedInp.onchange();
  delete form.innerHTML;
  form.innerHTML = rawHtml;
  assert.equal(value(38, "seed"), 777);
  assert.equal(formRebuilds, 0);

  // Different aspect ratios under "original" require explicit reference pick; leaving workflow resets temporary original_2
  assert.ok(run.disabled);
  assert.match(form.innerHTML, /选择要跟随的参考图/);
  click("h3-ratio", "original_2");
  assert.ok(!run.disabled);
  assert.match(form.innerHTML, /2048 × 2048/);
  await harness.selectEasyWorkflow("h3-t2i"); await tick();
  await harness.selectEasyWorkflow("h3-edit"); await tick();
  assert.equal(value(115, "aspect_ratio"), "original");
  click("h3-ratio", "original_2");
  assert.ok(!run.disabled);

  // Expand all the way to 5 slots, verify add button hides at 5/5, and test removing middle slot resets original_N & compacts cleanly
  elements["easy-add-ref-btn"].onclick();
  elements["easy-add-ref-btn"].onclick();
  elements["easy-add-ref-btn"].onclick();
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 5);
  assert.doesNotMatch(form.innerHTML, /id="easy-add-ref-btn"/);
  await image(64, "ultra");
  await image(65, "photo");
  await image(66, "tall2");
  assert.match(form.innerHTML, /已选 5\/5/);
  assert.ok(run.disabled); // Adding new image resets original_2 -> original
  click("h3-ratio", "original_5");
  assert.ok(!run.disabled);
  await runNow();
  assert.equal(result()[115].inputs.aspect_ratio, "original_5");
  assert.deepEqual(result()[32].inputs["images.image_5"], ["74", 0]);
  assert.deepEqual(result()[34].inputs["images.image5"], ["74", 0]);
  assert.deepEqual(result()[115].inputs.image_5, ["66", 0]);
  // After submission, temporary original_5 resets back to original
  assert.equal(value(115, "aspect_ratio"), "original");

  // Re-pick original_5, then remove middle optional slot 2 (node 63, idx 1) -> resets original_5 -> original, compacts 3..5 into 63..65, closes open popover
  click("h3-ratio", "original_5");
  assert.equal(value(115, "aspect_ratio"), "original_5");
  st.openAssetSlotIdx = 3;
  click("clear-ref", 1);
  assert.equal(st.openAssetSlotIdx, -1);
  assert.equal(value(115, "aspect_ratio"), "original");
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 4);
  assert.equal(value(63, "image"), "staged-ultra");
  assert.equal(value(64, "image"), "staged-photo");
  assert.equal(value(65, "image"), "staged-tall2");
  assert.equal(value(66, "image"), "");
  click("h3-ratio", "16:9 (Widescreen)");
  assert.ok(!run.disabled);
  await runNow();
  assert.equal(result()[66], undefined);
  assert.equal(result()[73], undefined);
  assert.equal(result()[74], undefined);
  assert.equal(result()[32].inputs["images.image_5"], undefined);
  assert.equal(result()[34].inputs["images.image5"], undefined);
  assert.equal(result()[115].inputs.image_5, undefined);
  assert.equal(result()[115].inputs.aspect_ratio, "16:9 (Widescreen)");

  // Removing a slot while another extra slot upload is in-flight (pending) defers compaction until the upload completes, then closes the gap
  elements["easy-add-ref-btn"].onclick();
  let releasePending;
  stagePaused = new Promise((r) => { releasePending = r; });
  const inflight = st.h3.selectMedia(widget(66, "image"), { asset: asset("square") });
  click("clear-ref", 1); // clears node 63 without shifting 64..66 while 66 is uploading
  assert.equal(value(63, "image"), "");
  releasePending();
  await inflight; await tick();
  assert.equal(value(65, "image"), "staged-square");
  assert.equal(value(66, "image"), "");
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 4);
  click("clear-ref", 1);
  click("clear-ref", 1);
  click("clear-ref", 1);
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 1);

  // VM-decodable / browser-unreadable image on slot 2 is accepted when slot 1 has readable dimensions (original_2 card is disabled; original_1 runs)
  click("h3-ratio", "original");
  elements["easy-add-ref-btn"].onclick();
  const acceptedVmOnly = await st.h3.selectMedia(widget(63, "image"), { asset: asset("missing") });
  assert.equal(acceptedVmOnly, true);
  assert.equal(value(63, "image"), "staged-missing");
  assert.ok(run.disabled); // requires choosing reference since slot 2 dimensions are unknown in browser
  assert.match(form.innerHTML, /尺寸未知/);
  assert.match(form.innerHTML, /data-h3-ratio="original_2"[^>]*disabled/);
  click("h3-ratio", "original_1");
  assert.ok(!run.disabled);
  await runNow();
  assert.equal(result()[115].inputs.aspect_ratio, "original_1");
  assert.equal(result()[63].inputs.image, "staged-missing");
  click("clear-ref", 1);
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 1);

  // Clearing slot 1 hides <Picture N> quick-insert bar (0 images selected); collapsing empty optional slot preserves required-slot-1 warning
  click("clear-ref", 0);
  assert.doesNotMatch(form.innerHTML, /data-insert-ref-tag=/);
  st.missingReqSlotKey = "45:image";
  st.easyFormWarn = "请先选择参考图 1";
  elements["easy-add-ref-btn"].onclick();
  click("clear-ref", 1);
  assert.equal(st.missingReqSlotKey, "45:image");
  await image(45, "tall");

  // Reused legacy VM serving single-slot h3-edit.json without node 115 / 63..66 reports not_installed restart prompt
  legacySingleEdit = true;
  harness.resetProfileStudioState();
  st.activeWorkflowId = "h3-edit";
  sync(); await tick(); await tick();
  assert.ok(run.disabled);
  assert.match(run.title, /重新启动显卡会话/);
  legacySingleEdit = false;
  harness.resetProfileStudioState();
  st.activeWorkflowId = "h3-edit";
  sync(); await tick(); await tick();
  await image(45, "tall");

  // Pro-mode edits on extra slots do not permanently stick in Easy's expanded set once cleared back in Pro
  setMode("pro");
  bridge.writeWidgetValue(64, "image", "staged-square");
  setMode("easy"); await tick();
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 2);
  setMode("pro");
  bridge.writeWidgetValue(64, "image", "");
  setMode("easy"); await tick();
  assert.equal(form.innerHTML.match(/data-ref-slot-wrap=/g).length, 1);

  // Pro mode native graphToPrompt also strips empty optional slots [63..66] + their ResizeImageMaskNode pairs and resets original_4 afterQueued
  elements["easy-add-ref-btn"].onclick();
  await image(63, "square");
  setMode("pro");
  bridge.writeWidgetValue(64, "image", "");
  bridge.writeWidgetValue(65, "image", "");
  bridge.writeWidgetValue(115, "aspect_ratio", "original_4");
  const nativeCompiled = (await window.app.graphToPrompt()).output;
  for (const prunedId of [64, 65, 66, 69, 70, 71, 72, 73, 74]) {
    assert.equal(nativeCompiled[prunedId], undefined);
  }
  assert.deepEqual(nativeCompiled[32].inputs["images.image_2"], ["68", 0]);
  assert.deepEqual(nativeCompiled[34].inputs["images.image2"], ["68", 0]);
  assert.deepEqual(nativeCompiled[115].inputs.image_2, ["63", 0]);
  assert.equal(nativeCompiled[32].inputs["images.image_3"], undefined);
  assert.equal(nativeCompiled[34].inputs["images.image3"], undefined);
  assert.equal(nativeCompiled[115].inputs.image_3, undefined);
  const ratioWidget = window.app.graph.nodes.find((n) => n.id === 115).widgets.find((w) => w.name === "aspect_ratio");
  ratioWidget.afterQueued();
  assert.equal(ratioWidget.value, "original");
  setMode("easy"); await tick();

  harness.resetProfileStudioState(); S.profile = profiles[0].id; S.accelerator = "L4";
  sync(); await tick();
  assert.equal(value(115, "megapixels"), .4);
  toggle(); assert.match(info.innerHTML, /Qwen3.5 9B/);

  // R3-7: Workflow-level H3 reference tag recognition across custom renamed, mixed, and qwen-image profiles
  const imgOnly = [{ kind: "image", value: "" }, { kind: "image", value: "" }];
  const imgFilled = [{ kind: "image", value: "a.png" }, { kind: "image", value: "b.png" }];
  const customImgProf = { id: "my-custom", family: "MiniMax-H3-Image" };
  const customSpaceProf = { id: "my-custom", family: "MiniMax H3 Image" };
  const titleOnlyProf = { id: "my-video-frame-h3", family: "MiniMax-H3", title: "MiniMax-H3-Image 自定义版" };
  const emptySpec = harness.resolveReferenceTagSpec(customImgProf, { id: "multi-ref", app_inputs: [[45, "image"]] }, imgOnly);
  assert.equal(emptySpec.scheme, "minimax-h3");
  assert.deepEqual(emptySpec.activeEntries, []); // No ghost + 图1 pill when 0 images selected
  const filledSpec = harness.resolveReferenceTagSpec(customSpaceProf, { id: "multi-ref", app_inputs: [[45, "image"]] }, imgFilled);
  assert.deepEqual(filledSpec.activeEntries.map((e) => e.tag), ["<Picture 1>", "<Picture 2>"]);
  assert.deepEqual(
    harness.resolveReferenceTagSpec(titleOnlyProf, { id: "multi-ref", app_inputs: [[45, "image"]] }, imgFilled).activeEntries.map((e) => e.tag),
    ["<Picture 1>", "<Picture 2>"],
  );
  // h3-r2v and qwen-image keep their tag specs
  assert.deepEqual(
    harness.resolveReferenceTagSpec(profiles[0], { id: "h3-r2v", app_inputs: [[137, "image"], [139, "image"]] }, imgFilled).activeEntries.map((e) => e.tag),
    ["<Picture 1>", "<Picture 2>"],
  );
  assert.equal(
    harness.resolveReferenceTagSpec({ id: "qwen-image", family: "Qwen-Image" }, { id: "qwen-edit" }, imgFilled).scheme,
    "qwen-image",
  );
  // Mixed H3-Image profile containing non-r2v video workflows must return null on all of them (including h3-edit-video, flf2v, continue, extend, extender-latent)
  for (const vidWf of [
    { id: "h3-i2v", app_inputs: [[114, "image"], [9101, "text"], [9101, "enhance"]] },
    { id: "h3-extend", app_inputs: [[114, "image"], [9101, "text"], [9101, "enhance"]] },
    { id: "h3-continue", app_inputs: [[27, "file"], [9101, "text"], [9101, "enhance"]] },
    { id: "h3-extender-latent", app_inputs: [[27, "file"], [9101, "text"], [9101, "enhance"]] },
    { id: "h3-controlnet", app_inputs: [[718, "image"], [174, "file"], [9101, "text"]] },
    { id: "custom-i2v", app_inputs: [[114, "image"]] },
    { id: "custom-flf2v", app_inputs: [[114, "image"]] },
    { id: "h3-edit-video", app_inputs: [[114, "image"]] },
  ]) {
    assert.equal(
      harness.resolveReferenceTagSpec({ id: "my-h3-image", family: "MiniMax-H3-Image" }, vidWf, [{ kind: "image", value: "a.png" }]),
      null,
      `expected null for ${vidWf.id}`,
    );
  }
  // End-to-end renderEasyControls() on H3 video h3-i2v renders zero <Picture N> insert pills even when image is filled
  await select("h3-i2v");
  await image(114, "tall");
  assert.doesNotMatch(form.innerHTML, /data-insert-ref-tag=/);
  // Mixed H3-Video profile containing h3-edit still recognizes h3-edit
  const mixedEditSpec = harness.resolveReferenceTagSpec(
    { id: "my-h3-video", family: "MiniMax-H3-Video" },
    { id: "h3-edit", app_inputs: [[45, "image"], [115, "aspect_ratio"]] },
    imgFilled,
  );
  assert.deepEqual(mixedEditSpec.activeEntries.map((e) => e.tag), ["<Picture 1>", "<Picture 2>"]);

  // R4-7: Real DOMContentLoaded -> initStudio() window resize listener cleans up mobilePickerSlotIdx / openAssetSlotIdx across 860px
  for (const fn of docListeners.get("DOMContentLoaded") || []) fn();
  const fireResize = () => { for (const fn of winListeners.get("resize") || []) fn(); };
  window.innerWidth = 430;
  harness.toggleAssetPickerForSlot(0);
  assert.equal(st.mobilePickerSlotIdx, 0);
  assert.match(form.innerHTML, /easy-mobile-picker-view/);
  // Soft-keyboard resize staying within mobile width (<= 860px) must NOT close the mobile picker
  window.innerWidth = 420;
  fireResize();
  assert.equal(st.mobilePickerSlotIdx, 0);
  assert.match(form.innerHTML, /easy-mobile-picker-view/);
  // Widening across 860px to desktop clears mobilePickerSlotIdx and immediately restores the normal desktop form
  window.innerWidth = 1200;
  fireResize();
  assert.equal(st.mobilePickerSlotIdx, -1);
  assert.doesNotMatch(form.innerHTML, /easy-mobile-picker-view/);
  assert.match(form.innerHTML, /data-ref-slot-wrap=/);
  // Symmetric desktop -> mobile resize closes desktop inline popover and preserves normal form
  harness.toggleAssetPickerForSlot(0);
  assert.equal(st.openAssetSlotIdx, 0);
  assert.match(form.innerHTML, /data-ref-popover="0"/);
  window.innerWidth = 430;
  fireResize();
  assert.equal(st.openAssetSlotIdx, -1);
  assert.doesNotMatch(form.innerHTML, /data-ref-popover=/);
  assert.match(form.innerHTML, /data-ref-slot-wrap=/);
  // Pro mode resize clears stale index without overwriting form incorrectly
  window.innerWidth = 1200;
  harness.toggleAssetPickerForSlot(0);
  assert.equal(st.openAssetSlotIdx, 0);
  setMode("pro");
  window.innerWidth = 430;
  fireResize();
  assert.equal(st.openAssetSlotIdx, -1);
  setMode("easy");
  window.innerWidth = 1200;
  fireResize();

  // Q10/Q11 newly included 8 studio.js edge fixes verification:
  // 1) P3-7: fallbackInputsFromProfile keeps numeric trim/step inputs as kind="number" even when labels contain "裁剪"/"裁切"/"8步"
  const trimFallback = harness.fallbackInputsFromProfile({
    id: "seedvr2-video",
    app_inputs: [
      [10, "switch", "启用视频片段裁剪"],
      [11, "start_time", "裁剪起始时间（秒）"],
      [12, "start_index", "裁剪起始帧"],
      [13, "duration", "裁切时长（秒）"],
      [14, "steps", "8步采样步数"],
    ],
  });
  assert.equal(trimFallback[0].kind, "boolean");
  assert.equal(trimFallback[1].kind, "number");
  assert.equal(trimFallback[2].kind, "number");
  assert.equal(trimFallback[3].kind, "number");
  assert.equal(trimFallback[4].kind, "number");

  // 2) P3-3: plainIsolating transfers cleanly into st.h3.isolating when switching to H3 workflow
  st.plainIsolating = true;
  await select("h3-i2v");
  assert.equal(st.plainIsolating, false);
  assert.equal(st.h3.isolating, false); // cleared once h3-i2v finishes loading

  // 3) P3-2: frameError with live bridge (!canLoadWorkflow) reloads frame and preserves pendingUpload into fallback slot
  const savedApp = window.app;
  window.app = null; // bridge exists, bridge.canLoadWorkflow() === false
  st.frameError = true;
  elements["comfy-frame"].src = "http://localhost/comfy";
  await harness.selectEasyWorkflow("h3-i2v", { uploadedName: "staged-tall", previewUrl: "/cover" });
  assert.equal(st.frameError, false);
  assert.equal(st.pendingRefUpload, null);
  assert.equal(value(114, "image"), "staged-tall");
  window.app = savedApp;
  st.replacedBridge = null;
  await select("h3-i2v");

  // 4) P4-11: invalidateMedia while non-ready preserves _refreshMovedJobs until state becomes ready
  S.state = "booting";
  window.kitStudio.invalidateMedia({ event: "deleted", id: "job-x" });
  assert.equal(st._refreshMovedJobs, true);
  await new Promise((r) => setTimeout(r, 230));
  assert.equal(st._refreshMovedJobs, true); // not prematurely cleared before ready
  S.state = "ready";
  window.kitStudio.invalidateMedia({ event: "moved", id: "job-y" });
  await new Promise((r) => setTimeout(r, 230));
  assert.equal(st._refreshMovedJobs, false);

  // 5) Plain-workflow checks: P3-10 (video_trim min>=0 & start_index integer), P4-4 (plain outOfRange revert, decimals allowed),
  //    P4-6 (runEasyGeneration finally preserves plainError button state), P4-10 (paste skips audio/video offset), P4-11 (Escape closes plain desktop popover)
  const plainProf = {
    id: "plain-test",
    title: "Plain Test",
    family: "Plain",
    quant: "FP8",
    workflows: [{
      id: "plain-wf",
      title: "普通测试工作流",
      app_inputs: [
        [201, "audio", "配乐音频"],
        [202, "image", "参考图 1"],
        [203, "image", "参考图 2"],
        [204, "switch", "启用视频片段裁剪"],
        [205, "start_time", "裁剪起始时间（秒）"],
        [206, "start_index", "裁剪起始帧"],
        [207, "steps", "采样步数"],
        [208, "denoise", "重绘幅度"],
      ],
    }],
  };
  profiles.push(plainProf);
  S.profile = "plain-test";
  harness.resetProfileStudioState();
  st.activeWorkflowId = "plain-wf";
  st.preparedBridge = bridge;
  st.widgets = [
    { nodeId: 202, widgetName: "image", requestedName: "image", kind: "image", label: "参考图 1", value: "ref1.png" },
    { nodeId: 203, widgetName: "image", requestedName: "image", kind: "image", label: "参考图 2", value: "" },
    { nodeId: 204, widgetName: "switch", requestedName: "switch", kind: "boolean", label: "裁切视频片段", value: true },
    { nodeId: 205, widgetName: "start_time", requestedName: "start_time", kind: "number", label: "裁剪起始时间（秒）", value: 1.0, options: { min: -5, step: 0.5 } },
    { nodeId: 206, widgetName: "start_index", requestedName: "start_index", kind: "number", label: "裁剪起始帧", value: 2, options: { min: -10, step: 1 } },
    { nodeId: 207, widgetName: "steps", requestedName: "steps", kind: "number", label: "采样步数", value: 20, options: { min: 1, max: 50, step: 5 } },
    { nodeId: 208, widgetName: "cfg", requestedName: "cfg", kind: "number", label: "引导系数", value: 3.5, options: { min: 0, max: 10, step: 0.5 } },
  ];
  st.advOpen = true;
  harness.renderEasyControls();
  // P3-10: min=-5 / min=-10 clamped to min="0" in HTML; start_time accepts 0.25s float, start_index rejects 1.5 float
  const stTimeInp = controls.get("wkey:205:start_time");
  const stIdxInp = controls.get("wkey:206:start_index");
  const stepsInp = controls.get("wkey:207:steps");
  const cfgInp = controls.get("wkey:208:cfg");
  assert.equal(stTimeInp.min, "0");
  assert.equal(stIdxInp.min, "0");
  stTimeInp.value = "0.25"; stTimeInp.onchange();
  assert.equal(widget(205, "start_time").value, 0.25);
  stIdxInp.value = "1.5"; stIdxInp.onchange();
  assert.equal(stIdxInp.value, "2");
  assert.equal(widget(206, "start_index").value, 2);
  // P4-4: plain workflow rejects outOfRange (steps=99 > 50) while accepting in-range non-step decimals (cfg=3.73 with step=0.5)
  stepsInp.value = "99"; stepsInp.onchange();
  assert.equal(stepsInp.value, "20");
  assert.equal(widget(207, "steps").value, 20);
  cfgInp.value = "3.73"; cfgInp.onchange();
  assert.equal(widget(208, "cfg").value, 3.73);
  // Now prepend an audio slot to verify P4-11 Escape & P4-10 paste with [audio, image1, image2] indexing
  st.widgets.unshift({ nodeId: 201, widgetName: "audio", requestedName: "audio", kind: "audio", label: "配乐音频", value: "a.mp3" });
  // P4-11: Escape closes plain-workflow desktop inline asset popover
  st.openAssetSlotIdx = 1; // mediaWidgets[1] is 202:image (after 201:audio!)
  harness.renderEasyControls();
  assert.match(form.innerHTML, /data-ref-popover="1"/);
  for (const fn of docListeners.get("keydown") || []) fn({ key: "Escape", stopPropagation() {} });
  assert.equal(st.openAssetSlotIdx, -1);
  assert.doesNotMatch(form.innerHTML, /data-ref-popover=/);
  // P4-10: paste with openAssetSlotIdx=1 ([audio, image1, image2]) targets image1 (202), NOT image2 (203)!
  st.openAssetSlotIdx = 1;
  for (const fn of docListeners.get("paste") || []) {
    await fn({
      preventDefault() {},
      clipboardData: { items: [{ kind: "file", type: "image/png", getAsFile: () => new Blob(["png"], { type: "image/png" }) }] },
    });
  }
  assert.equal(widget(202, "image").value, "renamed-input.mkv");
  assert.equal(widget(203, "image").value, "");
  // P4-6: runEasyGeneration finally preserves disabled "工作流出错" button after mid-submit workflow error
  st.plainError = false;
  await bridge.loadWorkflow("plain-wf");
  let releasePlainCompile;
  compilePaused = new Promise((r) => { releasePlainCompile = r; });
  const plainPendingRun = runNow();
  await tick();
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "提交中…");
  st.plainError = true; // simulated mid-submit workflow error while compileAndSubmit awaits
  releasePlainCompile();
  compilePaused = null;
  await plainPendingRun;
  assert.equal(run.disabled, true);
  assert.equal(run.textContent, "工作流出错");

  console.log("H3_STUDIO_OK");
})().catch((err) => { console.error(err); process.exitCode = 1; });
