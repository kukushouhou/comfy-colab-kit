"""Use actual WS frames on both sides of the gateway, including delayed cleanup."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from aiohttp import web

from gate.app import JOBS, SESSION
from gate.state import State
from tests.test_durable_queue import FakeComfyBackend, _make_gate_client, _sample_prompt, _wait_for
from tests.test_setup_helpers import setup


class ProgressBackend(FakeComfyBackend):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__()
        self.hold_event = asyncio.Event()
        self.release = asyncio.Event()
        self.cleaned = asyncio.Event()
        self.waiting = asyncio.Event()
        self.same_turn = False
        self.sockets = {}
        self.sockets_metadata = {}
        self.serial = 0
        self.client_id = None
        self.last_node_id = None
        self.state = SimpleNamespace(prompt_id="", handlers={"webui": self}, nodes={})
        self.prompt_queue = SimpleNamespace(get_current_queue_volatile=lambda: (
            [(0, pid, {}, {"client_id": self.client_id}, []) for pid in self.active_prompts], []
        ))
        monkeypatch.setitem(sys.modules, "server", SimpleNamespace(PromptServer=SimpleNamespace(instance=self)))
        monkeypatch.setitem(sys.modules, "comfy_execution.progress", SimpleNamespace(get_progress_state=lambda: self.state))
        self.hb = str(tmp_path / "hb")

    def _add_sockets(self, app):
        self.app = app
        self.routes = web.RouteTableDef()
        self.kit = {}

        async def release_old_before_snapshot(req, response):
            if self.same_turn and self.serial == 1 and isinstance(response, web.WebSocketResponse):
                self.release.set()

        app.on_response_prepare.append(release_old_before_snapshot)
        exec(setup.HEARTBEAT_NODE, self.kit)
        self.kit["HB"] = self.hb
        self.kit["KIT"] = self.hb + ".json"
        app.router.add_get("/kit/info", self.kit["_info"])
        app.router.add_get("/ws", self._ws)
        app.router.add_get("/api/ws", self._ws)

    async def _ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.serial += 1
        first = self.serial == 1
        sid = request.query["clientId"]
        self.sockets[sid] = ws
        self.sockets_metadata[sid] = {"feature_flags": {}}
        try:
            await ws.send_json({"type": "status", "data": {"sid": sid}})
            async for msg in ws:
                if msg.data.startswith("{"):
                    obj = json.loads(msg.data)
                    if obj["type"] == "feature_flags":
                        self.sockets_metadata[sid]["feature_flags"] = obj["data"]
                await ws.send_str(msg.data)
        finally:
            if first:
                self.waiting.set()
                # Simulate the old reader being slow to notice the disconnect.
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    await self.release.wait()
            # Just like the upstream server, remove by id even if reused.
            self.sockets.pop(sid, None)
            self.sockets_metadata.pop(sid, None)
            if first:
                self.cleaned.set()
        return ws

    async def close(self):
        self.release.set()
        await super().close()

    async def _prompt(self, request):
        self.client_id = (await request.json()).get("client_id")
        response = await super()._prompt(request)
        if response.status == 200:
            self.state.prompt_id = self.submitted_prompts[-1]["prompt_id"]
        return response

    def _send_progress_state(self, prompt_id, nodes):
        ws = self.sockets.get(self.client_id)
        if ws is not None and not ws.closed:
            self._tasks.append(asyncio.create_task(ws.send_json({
                "type": "progress_state", "data": {"prompt_id": prompt_id, "nodes": nodes}
            })))

    def step(self, value):
        self.last_node_id = "3"
        self.state.nodes = {"3": {"state": "running", "value": value, "max": 8,
                                  "node_id": "3", "prompt_id": self.state.prompt_id}}
        self._send_progress_state(self.state.prompt_id, self.state.nodes)


async def connect(client, path, sid="current"):
    ws = await client.ws_connect(f"{path}?clientId={sid}")
    assert (await ws.receive_json(timeout=2))["data"]["sid"] == sid
    return ws


async def check_step(ws, pid, step):
    event = await ws.receive_json(timeout=2)
    assert event["type"] == "progress_state"
    assert event["data"]["prompt_id"] == pid
    assert event["data"]["nodes"]["3"]["value"] == step


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("cut_backend", [True, False])
async def test_progress_catches_up_and_survives_late_close(tmp_path, monkeypatch, managed, cut_backend):
    async with ProgressBackend(tmp_path, monkeypatch) as backend:
        backend.same_turn = managed == cut_backend
        app, client = _make_gate_client(tmp_path, backend.base_url, QUEUE_INTERCEPT_ENABLED=str(managed))
        path = "/ws" if managed else "/api/ws"
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: app[SESSION].machine.state == State.READY)
            # Check while idle: the managed queue intentionally records activity
            # on every history poll once a generation starts.
            activity = app[SESSION].last_activity
            old = await connect(client, path)
            await old.send_json({"type": "feature_flags", "data": {"serial": 1}})
            assert (await old.receive_json(timeout=2))["type"] == "feature_flags"
            assert app[SESSION].last_activity == activity
            receipt = await (await client.post("/prompt", json={
                "client_id": "current", "prompt": _sample_prompt()
            })).json()
            await _wait_for(lambda: backend.active_prompts)
            pid = backend.state.prompt_id
            assert backend.client_id == "current"
            backend.step(1)
            await check_step(old, pid, 1)
            if cut_backend:
                await backend.sockets["current"].close()
                await old.receive(timeout=3)
                assert old.closed
            else:
                await old.close()
            await asyncio.wait_for(backend.waiting.wait(), 3)
            backend.step(6)
            new = await connect(client, path)
            await check_step(new, pid, 6)
            if backend.same_turn:
                assert backend.cleaned.is_set()
            await new.send_json({"type": "feature_flags", "data": {"serial": 2}})
            assert (await new.receive_json(timeout=2))["type"] == "feature_flags"
            backend.release.set()
            await asyncio.wait_for(backend.cleaned.wait(), 3)
            assert backend.sockets_metadata["current"]["feature_flags"]["serial"] == 2
            # A late listener after F5 can recover even during a long step.
            info = await client.get("/kit/info", headers={"X-Kit-Progress": "current"})
            assert await info.json() == {}
            await check_step(new, pid, 6)
            backend.step(7)
            await check_step(new, pid, 7)
            # A different tab must not receive this client's snapshot.
            other = await connect(client, path, "other")
            await other.send_str("ping")
            assert await other.receive_str(timeout=2) == "ping"
            await other.close()
            backend.step(8)
            await check_step(new, pid, 8)
            await new.close()
            await _wait_for(lambda: not backend.sockets and not backend.kit["_kit_rejoined"])
            assert not backend.kit["_kit_previous_readers"]
            backend.hold_event.set()
            await _wait_for(lambda: pid in backend.history)
            if managed:
                await _wait_for(lambda: app[JOBS].db.get_job(receipt["job_id"])["status"] == "completed")
            # The registry retains the final values, but the job has left the queue.
            final = await connect(client, path)
            await final.send_str("done")
            assert await final.receive_str(timeout=2) == "done"
            await final.close()
            assert len(backend.submitted_prompts) == 1


async def test_missing_snapshot_serializer_does_not_block_live_steps(tmp_path, monkeypatch):
    async with ProgressBackend(tmp_path, monkeypatch) as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url)
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: app[SESSION].machine.state == State.READY)
            backend.state.handlers.clear()
            backend.client_id = "current"
            backend.state.prompt_id = "existing"
            backend.active_prompts.add("existing")
            backend.step(3)
            backend.release.set()
            ws = await connect(client, "/ws")
            backend.step(4)
            await check_step(ws, "existing", 4)
            await ws.close()


def test_editor_identity_and_recovering_job_events():
    import subprocess
    from tests.test_setup_helpers import ROOT

    check = r"""
    const fs = require("fs"), assert = require("assert/strict"), crypto = require("node:crypto").webcrypto;
    const read = name => fs.readFileSync("apps/gate/web/" + name,"utf8");
    const page = read("index.html"), studio = read("studio.js");
    const mount = new Function("frame", "crypto", "curP", "render", "S", "projectState", "performance", "sessionStorage",
      page.slice(page.indexOf("const targetUrl=`/?embed=1"), page.indexOf("document.title=`ComfyUI")));
    const S = {state:"ready",session_started:10}, project = {activeId:"default"};
    const tab=new Map(), storage={getItem:k=>tab.get(k),setItem:(k,v)=>tab.set(k,v)};
    function editor(type="navigate") {
      const frame = {contentWindow: {name: ""}, set src(url){this.atStart=this.contentWindow.name}};
      mount(frame, crypto, "tiny", {}, S, project, {getEntriesByType:()=>[{type}]}, storage);
      return frame;
    }
    const frame = editor();
    assert.match(frame.atStart, /^kit-ws-/);
    assert.notEqual(frame.atStart, editor().atStart);
    const same = editor();
    assert.equal(editor("reload").atStart,same.atStart);
    project.activeId="another";
    assert.notEqual(editor("reload").atStart,same.atStart);
    const archiveModal={open:true};let gallery=0;
    const archiveProjectCache=new Map([["old",{}]]);let archiveInvalidated=false;
    const scheduleArchiveRefresh=()=>gallery++;
    const cid = "sse", logCursor = 0, lastSt = "ready", t = s => s, $ = () => ({});
    let count = 0, es;
    const window = {kitStudio:{onJobEvent:()=>count++}}, applyGateStatus = s => Object.assign(S,s);
    class EventSource {
      constructor(){es=this}
      addEventListener(k, fn){this[k]=fn}
    }
    eval(page.slice(page.indexOf("let activeEventSource="),page.indexOf("// Archive & Queue + Lightbox Modals")) + "\nconnect()");
    const state = locked => es.state({data:JSON.stringify({state:"ready",private_task_gate:{locked}})});
    state(false); assert.equal(count,0);
    es.onerror(); state(false); state(false); assert.equal(count,1);
    assert.equal(archiveProjectCache.size,0);assert(archiveInvalidated);
    es.onerror(); state(true); assert.equal(count,1); assert.equal(gallery,1);

    const st = {jobs:[{id:"original"}]}, currentActiveProjectId=()=>"project", currentStatus=()=>({state:"ready"});
    const renderStageAndFilmstrip=()=>{};
    const refresh = eval(studio.slice(studio.indexOf("async function refreshEasyJobs("),studio.indexOf("function isVideoMimeOrName(")) + "\nrefreshEasyJobs");
    const archiveState={projectId:"project",jobs:[{id:"kept"}],tab:"queue",mediaType:"all"};
    const archivePage={key:"k"}, currentArchiveKey=()=>"k", archScroll={scrollTop:0}, archSearchTimer=0;
    const getSelectedArchiveProject=()=>({id:"project",unlocked:true}), showArchiveFooter=()=>{};
    const renderArchiveGrid=()=>{},renderArchiveSummary=()=>{},resumeArchiveRefresh=()=>{};
    const findProjectById=getSelectedArchiveProject,renderArchiveProfiles=()=>{},upsertArchiveProjectCache=()=>{};
    const lightboxModal={open:false};let archiveJobsReqSeq=0;
    const load=eval(page.slice(page.indexOf("async function loadArchiveJobs("),page.indexOf("async function refreshArchiveAll("))+"\nloadArchiveJobs");
    let response;
    const gateApi = async path=>{assert.match(path,/progress_sync=1/);return response};
    const api = gateApi;
    (async()=>{
      response = {}; // a truncated response parsed by gateApi
      await refresh(false,true);
      assert.equal(st.jobs[0].id,"original"); assert.equal(st._missedJobUpdate,true);
      await load(false,true);
      assert(archivePage.failed);assert.equal(archiveState.jobs[0].id,"kept");
      response={items:[{id:"updated"}]};
      await load(false,true);
      assert(!archivePage.failed);assert.equal(archiveState.jobs[0].id,"updated");
      response={jobs:[{id:"recovered"}]};
      await refresh(false,true);
      assert.equal(st.jobs[0].id,"recovered"); assert.equal(st._missedJobUpdate,false);
    })().catch(e=>{console.error(e);process.exitCode=1});
    """
    subprocess.run(["node", "-"], cwd=ROOT, input=check, encoding="utf-8", check=True)


async def test_completed_during_dispatch_backup_is_saved_again(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        jobs = app[JOBS]
        snapshots = []
        uploading = asyncio.Event()
        release = asyncio.Event()

        async def capture(path, meta):
            with closing(sqlite3.connect(path)) as snap:
                snapshots.append(snap.execute("SELECT status FROM jobs WHERE id = ?", (row["id"],)).fetchone()[0])
            if len(snapshots) == 1:
                uploading.set()
                await release.wait()
            return True

        assert jobs.db.count_jobs() == 0
        monkeypatch.setattr(jobs.store, "backup_db", capture)
        row = jobs.db.create_job("dispatch", "tiny", _sample_prompt(), status="running")
        jobs.mark_db_dirty()
        await asyncio.wait_for(uploading.wait(), 3)
        jobs.db.update_job_status(row["id"], "completed")
        jobs.mark_db_dirty()
        release.set()
        await asyncio.wait_for(jobs._backup_task, 3)
        assert snapshots == ["running", "completed"]
        assert not jobs.db_dirty
        assert not list((tmp_path / "state").glob("gate.db.snap.*.tmp"))


@pytest.mark.parametrize("late", [False, True])
async def test_reused_vm_without_extension_has_only_native_events(tmp_path, monkeypatch, late):
    class LegacyBackend(ProgressBackend):
        def _add_sockets(self, app):
            # An already-running instance has no Kit resume middleware or snapshot.
            app.router.add_get("/ws", self._ws)

    async with LegacyBackend(tmp_path, monkeypatch) as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url)
        async with client:
            await client.post("/_gate/wake", json={"profile": "tiny"})
            await _wait_for(lambda: app[SESSION].machine.state == State.READY)
            backend.client_id = "current"
            backend.state.prompt_id = "one-job"
            old = await connect(client, "/ws")
            backend.step(1)
            await check_step(old, "one-job", 1)
            await old.close()
            await asyncio.wait_for(backend.waiting.wait(), 3)
            if late:
                new = await connect(client, "/ws")
            backend.release.set()
            await asyncio.wait_for(backend.cleaned.wait(), 3)
            if late:
                # Without the extension stale cleanup still loses the mapping.
                assert "current" not in backend.sockets
                await new.close()
            new = await connect(client, "/ws")
            backend.step(7)
            await check_step(new, "one-job", 7)
            assert not backend.submitted_prompts
            await new.close()
