// Only the DOM, media decoder, ComfyUI and HTTP transport are emulated.
const fs = require("node:fs");
const assert = require("node:assert/strict");
const profiles = JSON.parse(fs.readFileSync(0, "utf8"));
const S = { state: "ready", profile: profiles[0].id, accelerator: "A100", models: { on_demand: ["@h3-enhancer"], fetching: [] } };
const tick = () => new Promise((resolve) => setImmediate(resolve));
const elements = {}, controls = new Map();
function element() {
  return { classList: { toggle() {}, add() {}, remove() {} }, dataset: {}, style: {}, addEventListener() {},
    querySelectorAll: () => [], querySelector: () => null, focus() {}, setSelectionRange() {} };
}
for (const id of ["easy-wf-tabs", "easy-form-scroll", "easy-fetch-card", "easy-run-btn", "easy-mobile-run",
  "comfy-frame", "easy-adv-toggle-btn", "easy-main-prompt", "easy-enh-btn", "h3-enhancement", "h3-length",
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
    for (const [, attr, value] of tag.matchAll(/data-([\w-]+)="([^"]*)"/g)) el.dataset[camel(attr)] = value;
    controls.set(`${name}:${el.dataset[camel(name)]}`, el);
    return [el];
  });
};
const filesRead = [], stages = [], probes = [], submissions = [], downloads = [], alerts = [], storage = new Map([["kit.enhancer_pref", "1"]]);
const dimensions = { tall: [900, 1600], wide: [1600, 900], tall2: [450, 800], movie: [1280, 720, 8.02, 1],
  short: [1280, 720, .5, 0], hd: [1920, 1080, 12.96], next: [1216, 672, 12.98, 1] };
let project = "alpha", corrupt = false, stagePaused, compilePaused, probePaused, rejectPrompt = false;
global.S = S;
global.window = { innerWidth: 1200, kitProjects: { getActiveProjectId: () => project }, __INIT__: { profiles } };
const tabScrolls = [], toasts = [];
global.requestAnimationFrame = (callback) => setImmediate(callback);
window.showToast = (message) => toasts.push(message);
elements["easy-wf-tabs"].querySelector = (selector) => selector === ".easy-wf-tab.active"
  ? {scrollIntoView: (options) => tabScrolls.push({id: harness.st.activeWorkflowId, open: harness.st.mobileDrawerOpen, options})}
  : null;
global.localStorage = global.sessionStorage = { getItem: (k) => storage.get(k), setItem: (k, v) => storage.set(k, v) };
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
  readyState: "loading", getElementById: (id) => elements[id], addEventListener() {}, querySelector: () => null,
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
  const nodes = [];
  for (const [id, name] of wf.app_inputs) {
    const type = id === 9101 ? "KitH3Prompt" : name === "file" ? "LoadVideo" : name === "image" ? "LoadImage" :
      id === 115 ? (wf.id === "h3-t2v" ? "ResolutionSelector" : "KitH3Resolution") :
      id === 1 ? (wf.id === "h3-continue" ? "KitH3Continue" : "MiniMaxH3Extender") : "Mock";
    let node = nodes.find((n) => n.id === id);
    if (!node) nodes.push(node = { id, type, mode: 0, widgets: [] });
    const defaults = { enhance: false, original_size: false, context_length: 22, seconds: 5, value_1: 5, seed: 100, noise_seed: 101,
      megapixels: S.accelerator === "L4" ? .4 : .8, aspect_ratio: ["h3-controlnet", "h3-t2v"].includes(wf.id) ? RATIOS[6] : "original",
      switch: true, value: id === 132 ? 5 : id === 61 ? true : "" };
    const options = name === "aspect_ratio" ? {values: type === "ResolutionSelector" ? RATIOS : ["original", "original_1", "original_2", ...RATIOS]} : {};
    node.widgets.push({ name, value: defaults[name] ?? "", options });
    if (id === 9101 && name === "text") node.widgets.push({name: "enhancer", value: wf.h3_enhancer.filename});
    if (name === "seed") node.widgets.push({name: "control_after_generate", value: "randomize"});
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
    useCurrentOutputAsReference, renderOnDemandFetchUi, resetProfileStudioState, buildPipelinePlanFromPrompt,
    checkStudioLoading, retryStudioLoading, handleDirectFileUploadForSlot, computeOptimisticStagedName, renderStageAndFilmstrip,
    triggerOnDemandFetch, collectUnifiedAssetItems };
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
  assert.ok(controls.inert && mobile.inert && !loading.hidden);
  assert.match(elements["studio-loading-title"].textContent, /正在加载 ComfyUI/);
  assert.ok(elements["studio-retry"].hidden);
  setMode("pro");
  assert.ok(frame.inert);  // The native loader is visible but not editable.
  setMode("easy");
  await runNow();
  assert.equal(submissions.length, 0);

  // A project can be restored during startup, before the default file is ready.
  project = "vault";
  window.kitStudio.onProjectChanged();
  setMode("pro");
  assert.equal(st.mode, "pro");
  assert.ok(frame.inert && !loading.hidden);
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
  await tick();
  assert.ok(loading.hidden && !controls.inert && !mobile.inert && !frame.inert);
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

  // A matching filename after a failed replacement still belongs to the old project.
  corrupt = true;
  project = "another";
  window.kitStudio.onProjectChanged();
  await tick();
  setMode("pro");
  await tick();
  assert.ok(st.h3.isolating && frame.inert && !elements["studio-retry"].hidden);
  assert.match(elements["studio-loading-detail"].textContent, /没有匹配的工作流/);
  corrupt = false;
  harness.retryStudioLoading();
  await tick();
  assert.ok(!st.h3.isolating && !frame.inert && loading.hidden);
  assert.equal(value(9101, "text"), "");
  assert.equal(value(114, "image"), "");
  setMode("easy");
  harness.resetProfileStudioState();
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
  assert.ok(elements["comfy-frame"].inert);
  respond();
  await upload;
  await tick();
  assert.equal(value(25,"image"), "");
  assert.equal(value(27,"text"), "");
  assert.equal(st._pendingTextWrites.size,0);
  assert.equal(elements["comfy-frame"].inert,false);
  assert.equal(st.uploadedThumbs["25:image"], undefined);
  global.fetch = oldFetch;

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
  assert.equal(value(23, "switch"), true);
  assert.match(info.innerHTML, /Qwen3.5 9B/);
  toggle();
  assert.equal(storage.get("kit.enhancer_pref"), "0");
  harness.resetProfileStudioState(); S.profile = profiles[0].id; S.accelerator = "L4";
  sync(); await tick();
  assert.equal(value(115, "megapixels"), .4);
  toggle(); assert.match(info.innerHTML, /Qwen3.5 9B/);
  console.log("H3_STUDIO_OK");
})().catch((err) => { console.error(err); process.exitCode = 1; });
