// Drive the actual Studio callbacks with only the DOM, server time and network substituted.
const fs = require("node:fs");
const assert = require("node:assert/strict");
const ids = {}, requests = [];
const html = fs.readFileSync("apps/gate/web/index.html", "utf8");
for (const [, id] of html.matchAll(/id="(shutdown-[\w-]+)"/g)) {
  ids[id] = {
    classList: {toggle(k, v) { this[k] = v; }},
    showModal() { this.open = true; }, close() { this.open = false; }
  };
}
global.window = {addEventListener() {}};
global.document = { getElementById: id => ids[id], querySelectorAll: () => [], readyState: "loading", addEventListener() {} };
global.localStorage = global.sessionStorage = {getItem: () => null};
global.ResizeObserver = class { observe() {} };
global.S = {state:"ready", session_started:10, session_limit_s:21600};
global.lang = "zh";
global.fetch = async (path, options) => {
  requests.push([path, JSON.parse(options.body)]);
  return {ok:true, json:async () => ({server_time:100, shutdown:{phase:"countdown",at:1900,reason:"idle"}})};
};
global.render = () => window.kitStudio.renderShutdown(S);
eval(html.slice(html.indexOf("function applyGateStatus("), html.indexOf("let activeEventSource=null;")));
global.applyGateStatus = applyGateStatus;
global.alert = msg => { throw Error(msg); };
Date.now = () => 100000;
const source = fs.readFileSync("apps/gate/web/studio.js", "utf8");
eval(source.replace("window.kitStudio = {", "window.kitStudio = {initShutdown, renderShutdown,"));
const { initShutdown, renderShutdown } = window.kitStudio;
const dialog = ids["shutdown-dialog"], bar = ids["shutdown-bar"];
function show(at, phase="countdown", reason="idle", restricted=false) {
  S.shutdown = {at, phase, reason, restricted};
  renderShutdown(S);
}
function checkSaveReminders() {
  // Normal save, followed by a fresh 20-minute idle allowance.
  show(null, "saving", "");
  assert.ok(!dialog.open && bar.hidden, "ordinary saves must not announce a shutdown");
  show(1300);
  assert.ok(!dialog.open && bar.hidden);

  // A save supersedes both an open dialog and a minimized countdown.
  for (const folded of [false, true]) {
    show(160, "countdown", "max_session");
    assert.ok(dialog.open);
    if (folded) ids["shutdown-fold"].onclick({preventDefault() {}});
    show(null, "saving", "max_session");
    assert.ok(!dialog.open && bar.hidden);
    show(160, "countdown", "max_session");
    assert.ok(dialog.open && bar.hidden);
    assert.equal(ids["shutdown-countdown"].textContent, "01:00");
    show(null, "busy");
  }

  show(null, "save_failed", "");
  assert.ok(!dialog.open && !bar.hidden && ids["shutdown-reason"].textContent.includes("重试"));
  show(null, "saving", "quiet_hours", true);
  assert.ok(!dialog.open && !bar.hidden && ids["shutdown-reason"].textContent.includes("禁用时段"));
  assert.equal(requests.length, 0);
}
async function main() {
initShutdown();
checkSaveReminders();
for (const deadline of [1300, 161, 161.01]) {
  show(deadline);
  assert.ok(!dialog.open && bar.hidden);
}
show(160);
assert.ok(dialog.open && bar.hidden);
assert.equal(ids["shutdown-countdown"].textContent, "01:00");
ids["shutdown-fold"].onclick({preventDefault() {}});
show(160);
assert.ok(!dialog.open && !bar.hidden);
show(null, "busy");
assert.ok(!dialog.open && bar.hidden);
show(130);
assert.ok(dialog.open && ids["shutdown-countdown"].classList.urgent);
ids["shutdown-keep"].onclick();
await new Promise(resolve => setImmediate(resolve));
assert.deepEqual(requests[0], ["/_gate/extend", {idle_only:true}]);
assert.ok(!dialog.open && bar.hidden);
applyGateStatus({server_time:95, shutdown:{phase:"countdown",at:120}});
assert.equal(S.shutdown.at, 1900);
show(135, "countdown", "max_session");
S.shutdown.saved = true;
renderShutdown(S);
assert.equal(ids["shutdown-detail"].textContent, "已到关机时间，作品已保存");
assert.equal(ids["shutdown-keep"].textContent, "加时 30 分钟");
ids["shutdown-keep"].onclick();
await new Promise(resolve => setImmediate(resolve));
assert.deepEqual(requests[1], ["/_gate/extend", {minutes:30}]);
assert.ok(!dialog.open && bar.hidden);
S.can_extend_any = false;
show(139);
assert.ok(ids["shutdown-keep"].hidden);
S.can_extend_any = true;
show(null, "saving", "daily_budget", true);
assert.ok(!dialog.open && !bar.hidden && ids["shutdown-reason"].textContent.includes("保存"));
show(152, "countdown", "daily_budget", true);
assert.ok(dialog.open && ids["shutdown-keep"].hidden);
show(100);
assert.ok(!dialog.open && ids["shutdown-clock"].hidden);
show(null, "checking");
assert.ok(!bar.hidden && ids["shutdown-reason"].textContent.includes("确认"));
S.private_task_gate = {locked:true};
show(130);
assert.ok(!dialog.open && bar.hidden);
}
main().catch(e => { console.error(e); process.exitCode=1; });
