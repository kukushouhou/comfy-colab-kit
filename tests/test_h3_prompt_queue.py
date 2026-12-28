"""Exercise H3 prompt archival with the real job DB and an in-memory ComfyUI history."""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gate.app import DB_KEY, JOBS, VAULT, archive_stage_input_route
from gate.config import Settings
from gate.db import GateDB
from gate.profiles import load_profile
from gate.queue import JobManager, detect_enhancer_empty_output, extract_enhanced_prompt, extract_prompt_text
from gate.session import Session
from gate.state import State
from gate.storage import LocalArchiveStore
from gate.vault import create_vault_envelope, decrypt_text_field, is_encrypted_text
from tests.fakes import FakeColab


VIDEO = load_profile(Path(__file__).resolve().parents[1] / "profiles/examples/minimax-h3-video")
ORIGINAL = "镜头跟随小船，保留原声。"
POLISHED = "镜头平稳跟随小船，水声渐近，保留原声。"


def _prompt(enhance=True):
    return {
        "90": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "unrelated instructions"}},
        "91": {"class_type": "ComfySwitchNode", "inputs": {"switch": False, "on_false": "turbo disabled"}},
        "27": {"class_type": "LoadVideo", "inputs": {"file": "raw.mp4"}},
        "1": {"class_type": "KitH3Continue", "inputs": {
            "prompt_text": ["9101", 0], "seed": 52, "continue_existing_video": ["27", 0],
        }},
        "2": {"class_type": "MiniMaxH3MotionContextDiskFinalDecode", "inputs": {"cache": ["1", 0]}},
        "9101": {"class_type": "KitH3Prompt", "inputs": {
            "text": ORIGINAL, "enhance": enhance, "enhancer": Path(VIDEO.models["pe-27b"].dest).name,
        }},
        "9103": {"class_type": "KitH3VideoOutput", "inputs": {"video": ["2", 0]}},
    }


def _history(prompt, caption):
    return {
        "prompt": [0, "sample", prompt, {}, []],
        "outputs": {
            "90": {"text": ["an unrelated preview that must never be archived as an enhancement"]},
            "27": {"images": [{"filename": "raw.mp4", "type": "input"}], "animated": [True]},
            "1": {"videos": [{"filename": "preview.mp4", "type": "temp"}]},
            "2": {"h3_video": [{"filename": "/custom/clip.mp4", "type": "output"}], "videos": True},
            "9101": {"kit_h3_enhanced": [caption]},
            "9103": {"videos": [{"filename": "clip.mp4", "subfolder": "", "type": "output"}]},
        },
        "status": {"completed": True, "status_str": "success"},
    }


def test_h3_uses_its_own_text_and_result_independent_of_turbo_or_generic_preview_filters():
    graph = _prompt()
    long_text = ("沿岸行驶，不要 watermark。\n" * 100) + "最后停靠。"
    graph["9101"]["inputs"]["text"] = long_text
    assert extract_prompt_text(graph) == long_text
    for caption in ("船靠岸。", long_text * 4):
        item = _history(graph, caption)
        assert extract_enhanced_prompt(graph, item, long_text) == caption
        assert not detect_enhancer_empty_output(graph, item, long_text)
    graph["9101"]["inputs"]["enhance"] = False
    graph["91"]["inputs"]["switch"] = True
    assert extract_enhanced_prompt(graph, item, long_text) == ""
    assert not detect_enhancer_empty_output(graph, _history(graph, ""), long_text)


def test_linked_widgets_and_explicit_empty_output_are_distinct_from_missing_history():
    graph = _prompt(["92", 0])
    graph["92"] = {"class_type": "PrimitiveBoolean", "inputs": {"value": True}}
    graph["9101"]["inputs"]["text"] = ["93", 0]
    text = "  角色说：“watermark 和畸形。”\n"
    graph["93"] = {"class_type": "PrimitiveStringMultiline", "inputs": {"value": text}}
    assert extract_prompt_text(graph) == text
    graph["94"] = {"class_type": "ComfyNotNode", "inputs": {"value": ["95", 0]}}
    graph["95"] = {"class_type": "PrimitiveBoolean", "inputs": {"value": False}}
    graph["9101"]["inputs"]["enhance"] = ["94", 0]
    assert extract_enhanced_prompt(graph, _history(graph, POLISHED), text) == POLISHED
    item = _history(graph, "")
    assert detect_enhancer_empty_output(graph, item, ORIGINAL)
    assert extract_enhanced_prompt(graph, item, ORIGINAL) == ""
    del item["outputs"]["9101"]
    assert not detect_enhancer_empty_output(graph, item, ORIGINAL)
    assert extract_enhanced_prompt(graph, item, ORIGINAL) == ""
    graph["9101"]["inputs"]["enhance"] = ["92", 0]
    patched = JobManager._patch_prompt_disable_enhancer(graph, VIDEO.id, True)
    assert patched["9101"]["inputs"]["enhance"] is False
    assert patched["92"]["inputs"]["value"] is True
    assert graph["9101"]["inputs"]["enhance"] == ["92", 0]


class _Comfy:
    backend = "http://localhost"
    token_file = ""

    def __init__(self):
        self.history = {}
        self.caption = POLISHED
        self.original = None
        self.views = []
        self.files = {}
        self.reject_upload = False
        self.started = asyncio.Event()
        self.continue_upload = asyncio.Event()
        self.continue_upload.set()
        self.upload_count = 0

    async def client(self):
        return self

    @asynccontextmanager
    async def post(self, url, *, json=None, data=None, **kwargs):
        if url.endswith("/upload/image"):
            options, _, blob = next(field for field in data._fields if "filename" in field[0])
            name = options["filename"]
            sub = next((v for opt, _, v in data._fields if opt["name"] == "subfolder"), "")
            prefix = f"{sub}/" if sub else ""
            self.upload_count += 1
            self.started.set()
            await self.continue_upload.wait()
            if self.reject_upload:
                yield SimpleNamespace(status=503, headers={}, read=AsyncMock(return_value=b"unavailable"))
                return
            if prefix + name in self.files and self.files[prefix + name] != blob:
                assert any(opt["name"] == "overwrite" and v == "false" for opt, _, v in data._fields)
                name = f"{Path(name).stem} (1){Path(name).suffix}"
            self.files[prefix + name] = blob
            yield SimpleNamespace(status=200, json=AsyncMock(return_value={"name": name, "subfolder": sub}),
                                  read=AsyncMock(return_value=f'{{"name":"{name}","subfolder":"{sub}"}}'.encode()))
            return
        assert url == self.backend + "/prompt"
        pid = json["prompt_id"]
        self.history[pid] = _history(json["prompt"], self.caption)
        if self.original is not None:
            self.history[pid]["outputs"]["9101"]["kit_h3_original"] = [self.original]
        yield SimpleNamespace(status=200, json=AsyncMock(return_value={"prompt_id": pid}))

    @asynccontextmanager
    async def get(self, url, **kwargs):
        if url.startswith(self.backend + "/history"):
            yield SimpleNamespace(status=200, json=AsyncMock(return_value=self.history))
        else:
            self.views.append(url)

            async def iter_chunked(_size):
                yield b"test video"

            yield SimpleNamespace(status=200, headers={"Content-Type": "video/mp4"},
                                  content=SimpleNamespace(iter_chunked=iter_chunked))


@pytest.fixture
async def jobs(tmp_path, monkeypatch):
    settings = Settings.from_env({"AUTH_DISABLED": "true", "STATE_DIR": str(tmp_path / "state")})
    session = Session(settings, {VIDEO.id: VIDEO}, FakeColab())
    session.machine.profile = VIDEO.id
    for state in (State.ALLOCATING, State.INSTALLING, State.READY):
        session.machine.to(state)
    db = GateDB(tmp_path / "state/gate.db")
    # Fake video bytes need no external thumbnail decoder.
    monkeypatch.setattr("gate.queue.save_thumbnail", lambda *args, **kwargs: "")
    manager = JobManager(settings, session, _Comfy(), db, LocalArchiveStore(tmp_path / "archive"),
                         poll_interval_s=0.001)
    try:
        yield manager
    finally:
        await manager.wait_stopped()


@pytest.mark.parametrize("encrypted", [False, True])
async def test_video_job_details_and_manifest_keep_both_prompts(jobs, encrypted):
    pid, dek = "default", None
    if encrypted:
        pid = "private"
        envelope, dek = create_vault_envelope(secrets.token_hex(12), pid)
        project = jobs.db.create_project("Video", project_id=pid, mode="vault", vault_envelope=envelope)
        jobs.vault.mount_created_project("session", project, dek=dek)
    graph = _prompt()
    graph["9101"]["inputs"]["text"] = ["91", 0]
    graph["91"]["inputs"].update(switch=True, on_true=ORIGINAL)
    jobs.proxy.original = ORIGINAL
    extra = {"extra_pnginfo": {"workflow": {"nodes": [{"id": 9101, "title": "用户画布"}]}}}
    job = await jobs.enqueue_prompt(graph, VIDEO.id, project_id=pid, workflow_id="h3-continue", extra_data=extra)
    await jobs._execute_job(jobs.db.get_job(job["id"]))
    stored = jobs.db.get_job(job["id"])
    assert stored["status"] == "completed"
    assert [(a["node_id"], a["filename"]) for a in stored["outputs"]] == [("9103", "clip.mp4")]
    assert jobs.proxy.views == ["http://localhost/view?filename=clip.mp4&subfolder=&type=output"]
    assert stored["warning_message"] == ""
    manifest_path, = jobs.store.archive_dir.rglob("job.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if encrypted:
        assert is_encrypted_text(stored["prompt_text"]) and is_encrypted_text(stored["enhanced_prompt"])
        assert manifest["encrypted"] and "prompt_text" not in manifest and "enhanced_prompt" not in manifest
        manifest = json.loads(decrypt_text_field(dek, manifest["ciphertext"], aad=job["client_prompt_id"]))
        stored = jobs.decrypt_job_for_view(stored, dek)
        retry, err = await jobs.retry_job(job["id"])
        assert not err and retry["extra_data"] == extra
        clone = jobs.db.get_job(retry["id"])
        assert is_encrypted_text(clone["_raw_extra_data_json"]) and not clone["extra_data"]
        assert jobs.decrypt_job_for_view(clone, dek)["extra_data"] == extra
    assert stored["prompt_text"] == manifest["prompt_text"] == ORIGINAL
    assert stored["enhanced_prompt"] == manifest["enhanced_prompt"] == POLISHED
    assert [o["filename"] for o in manifest["outputs"]] == ["clip.mp4"]


async def test_empty_answer_and_disabled_retry_preserve_original_video_job(jobs):
    jobs.proxy.caption = ""
    job = await jobs.enqueue_prompt(_prompt(), VIDEO.id)
    await jobs._execute_job(job)
    done = jobs.db.get_job(job["id"])
    assert done["status"] == "completed" and done["enhanced_prompt"] == ""
    assert "原文" in done["warning_message"] and "视频" in done["warning_message"]
    retry, error = await jobs.retry_job(job["id"], disable_enhancer=True)
    assert not error and retry["id"] != job["id"]
    assert retry["prompt"]["9101"]["inputs"]["enhance"] is False
    assert retry["prompt_text"] == ORIGINAL and retry["seed"] == 52
    assert jobs.db.get_job(job["id"])["prompt"]["9101"]["inputs"]["enhance"] is True
    await jobs._execute_job(retry)
    rerun = jobs.db.get_job(retry["id"])
    assert rerun["status"] == "completed" and rerun["warning_message"] == rerun["enhanced_prompt"] == ""


@pytest.mark.parametrize("disable", [False, True])
async def test_failed_job_retry_only_changes_selected_enhancement(jobs, disable):
    graph = _prompt()
    job = await jobs.enqueue_prompt(graph, VIDEO.id)
    jobs.db.update_job_status(job["id"], "failed", error_node="9101 (KitH3Prompt)",
                              error_message="model loading failed", warning_message="old", enhanced_prompt="old")
    retry, error = await jobs.retry_job(job["id"], disable_enhancer=disable)
    assert not error and retry["id"] == job["id"] and retry["status"] == "queued"
    stored = jobs.db.get_job(job["id"])
    graph["9101"]["inputs"]["enhance"] = not disable
    assert stored["prompt"] == graph
    assert stored["prompt_text"] == ORIGINAL and stored["enhanced_prompt"] == stored["warning_message"] == ""
    assert stored["error_node"] == stored["error_message"] == ""


async def test_untracked_comfyui_history_sync_has_the_same_details_and_warning(jobs):
    jobs.proxy.history = {"one": _history(_prompt(), POLISHED), "two": _history(_prompt(), "")}
    custom = _history(_prompt(), "")
    custom["outputs"]["9103"]["videos"] = []
    jobs.proxy.history["elsewhere"] = custom
    assert await jobs.sync_backend_history() == 2
    assert await jobs.sync_backend_history() == 0
    good = jobs.db.get_job("one")
    empty = jobs.db.get_job("two")
    assert good["prompt_text"] == empty["prompt_text"] == ORIGINAL
    assert good["enhanced_prompt"] == POLISHED and not good["warning_message"]
    assert not empty["enhanced_prompt"] and "原文" in empty["warning_message"]
    assert jobs.db.get_job("elsewhere") is None
    assert [o["filename"] for o in good["outputs"]] == ["clip.mp4"]
    assert jobs.proxy.views == ["http://localhost/view?filename=clip.mp4&subfolder=&type=output"] * 2


@pytest.mark.parametrize("enhance", [True, False])
async def test_history_uses_exact_joined_text_and_warns_even_when_graph_cannot_resolve_it(jobs, enhance):
    graph = _prompt(enhance)
    graph["9101"]["inputs"]["text"] = ["88", 0]
    graph["88"] = {"class_type": "StringConcatenate", "inputs": {"string_a": "  甲", "string_b": "乙\n"}}
    raw = "  甲乙\n"
    item = _history(graph, "")
    item["outputs"]["9101"]["kit_h3_original"] = [raw]
    if not enhance:
        del item["outputs"]["9101"]["kit_h3_enhanced"]
    assert extract_prompt_text(graph) == ""
    assert detect_enhancer_empty_output(graph, item) is enhance
    jobs.proxy.history["joined"] = item
    assert await jobs.sync_backend_history() == 1
    job = jobs.db.get_job("joined")
    assert job["prompt_text"] == raw
    assert bool(job["warning_message"]) is enhance


@pytest.mark.parametrize("node", ["MiniMaxH3ReferenceToVideo", "MiniMaxH3ImageToVideo", "MiniMaxH3Extender"])
async def test_unadapted_h3_video_does_not_archive_sources_or_temp_previews(jobs, node):
    jobs.proxy.history["old"] = _history({"1": {"class_type": node, "inputs": {}}}, "")
    assert await jobs.sync_backend_history() == 1
    assert [a["filename"] for a in jobs.db.get_job("old")["outputs"]] == ["clip.mp4"]


async def test_non_h3_history_keeps_its_existing_preview_behavior(jobs):
    item = _history({"1": {"class_type": "PreviewImage", "inputs": {}}}, "")
    item["outputs"] = {"1": {"images": [{"filename": "preview.png", "type": "temp"}]}}
    jobs.proxy.history["preview"] = item
    assert await jobs.sync_backend_history() == 1
    assert jobs.db.get_job("preview")["outputs"][0]["filename"] == "preview.png"


@pytest.mark.parametrize("h3", [False, True])
async def test_custom_media_slots_survive_restart_and_backend_rename(jobs, h3):
    asset = await jobs.store_input_bytes("take.mp4", b"original", "video/mp4")
    fields = ("take", "input_path", "clip", "sourceFilename")
    graph = {"42": {"class_type": "CustomReader", "inputs": dict.fromkeys(fields, "take.mp4")}}
    if h3:
        graph["9101"] = {"class_type": "KitH3Prompt", "inputs": {"text": "take.mp4"}}
    job = await jobs.enqueue_prompt(graph, VIDEO.id if h3 else "custom")
    assert [a["id"] for a in job["inputs"]] == [asset["id"]]
    jobs._filename_aliases.clear()
    jobs.proxy.files["take.mp4"] = b"unrelated"
    restored = jobs.db.get_job(job["id"])
    prompt = restored["prompt"]
    assert await jobs._rehydrate_inputs(restored, prompt) == (True, False, "")
    assert prompt["42"]["inputs"] == dict.fromkeys(fields, "take (1).mp4")
    assert jobs.proxy.files["take (1).mp4"] == b"original"
    if h3:
        assert prompt["9101"]["inputs"]["text"] == "take.mp4"


async def test_same_name_archived_inputs_stage_in_parallel_and_rehydrate_independently(jobs):
    assets = [await jobs.store_input_bytes("scene.png", b, "image/png") for b in (b"first", b"second")]
    jobs.proxy.continue_upload.clear()
    staged = [await jobs.stage_archive_asset_as_input(asset["id"]) for asset in assets]
    names = [s["name"] for s in staged]
    assert names == [f"ref_{a['sha256'][:10]}_scene.png" for a in assets]
    assert set(jobs._staging_tasks) == set(names)
    graph = {str(n): {"class_type": "LoadImage", "inputs": {"image": name}} for n, name in enumerate(names)}
    job = await jobs.enqueue_prompt(graph, VIDEO.id)
    assert [a["id"] for a in job["inputs"]] == [a["id"] for a in assets]
    jobs.proxy.continue_upload.set()
    assert await jobs._rehydrate_inputs(job, graph) == (True, False, "")
    expected = dict(zip(names, (b"first", b"second")))
    assert jobs.proxy.files == expected and jobs.proxy.upload_count == 2
    for asset in assets:
        assert (await jobs.stage_archive_asset_as_input(asset["id"]))["cached"]
    jobs._vm_uploaded_files.clear()
    jobs._filename_aliases.clear()
    jobs.proxy.files.clear()
    restored = jobs.db.get_job(job["id"])
    assert await jobs._rehydrate_inputs(restored, restored["prompt"]) == (True, False, "")
    assert jobs.proxy.files == expected
    assert [jobs._match_input_asset(n)["id"] for n in names] == [a["id"] for a in assets]


async def test_direct_upload_rename_and_older_job_cannot_rebind_each_other(jobs, monkeypatch):
    request = SimpleNamespace(path="/upload/image")
    parsed = dict(filename="raw.mp4", mime="video/mp4", field_name="image", overwrite="false",
                  type="input", subfolder="")
    monkeypatch.setattr(jobs, "_parse_upload_multipart", AsyncMock(
        side_effect=[dict(parsed, data=b"old"), dict(parsed, data=b"new")],
    ))
    jobs.proxy.continue_upload.clear()
    uploads = [asyncio.create_task(jobs.handle_upload_proxy(request)) for _ in range(2)]
    await asyncio.wait_for(jobs.proxy.started.wait(), 2)
    assert not jobs.db.list_library_assets()
    jobs.proxy.continue_upload.set()
    replies = await asyncio.gather(*uploads)
    actual = [json.loads(r.text)["name"] for r in replies]
    assert set(actual) == {"raw.mp4", "raw (1).mp4"}
    jobs._filename_aliases.clear()
    with jobs.db._get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM assets WHERE filename='raw.mp4'").fetchone()[0] == 1
    for name, blob in zip(actual, (b"old", b"new")):
        assert jobs.proxy.files[name] == blob == await jobs.read_asset_bytes(jobs._match_input_asset(name))
    graph = _prompt()
    graph["9101"]["inputs"]["text"] = "raw.mp4"
    text_only = await jobs.enqueue_prompt({"9101": graph["9101"]}, VIDEO.id)
    assert not text_only["inputs"]
    graph["29"] = {"class_type": "ExampleLoader", "inputs": {"reference_video": "raw.mp4", "text": "raw.mp4"}}
    graph["90"]["inputs"]["value"] = "raw.mp4"
    graph["32"] = {"class_type": "LoadVideo", "inputs": {"file": "raw.mp4"}}
    old_job = await jobs.enqueue_prompt(graph, VIDEO.id)
    assert len(old_job["inputs"]) == 1 and old_job["inputs"][0]["node_id"] == "27"
    original = jobs.proxy.files["raw.mp4"]
    replacement = await jobs.store_input_bytes("raw.mp4", b"replacement", "video/mp4")
    jobs.proxy.files["raw.mp4"] = b"replacement"
    jobs._vm_uploaded_files.add("raw.mp4", replacement["sha256"])
    await jobs._execute_job(old_job)
    sent = jobs.proxy.history[old_job["client_prompt_id"]]["prompt"][2]
    assert jobs.proxy.files[sent["27"]["inputs"]["file"]] == original
    assert jobs.proxy.files["raw.mp4"] == b"replacement"
    assert jobs.db.get_job(old_job["id"])["prompt"]["27"]["inputs"]["file"] == "raw.mp4"
    retry, error = await jobs.retry_job(old_job["id"])
    assert not error
    assert [a["id"] for a in retry["inputs"]] == [old_job["inputs"][0]["id"]]
    assert jobs.proxy.files[retry["prompt"]["27"]["inputs"]["file"]] == original
    for prompt in (sent, retry["prompt"]):
        staged = prompt["27"]["inputs"]["file"]
        assert staged != "raw.mp4"
        assert prompt["29"]["inputs"]["reference_video"] == prompt["32"]["inputs"]["file"] == staged
        assert prompt["9101"]["inputs"]["text"] == prompt["90"]["inputs"]["value"] == "raw.mp4"
        assert prompt["29"]["inputs"]["text"] == "raw.mp4"


async def test_folder_receipts_and_failed_proxy_upload_remain_distinct_after_restart(jobs, monkeypatch):
    request = SimpleNamespace(path="/upload/image")
    parsed = dict(filename="raw.mp4", mime="video/mp4", field_name="image", overwrite="false", type="input")
    monkeypatch.setattr(jobs, "_parse_upload_multipart", AsyncMock(side_effect=[
        dict(parsed, data=b"root", subfolder=""), dict(parsed, data=b"sub", subfolder="a/b"),
        dict(parsed, data=b"retry", subfolder=""),
    ]))
    for _ in range(2):
        assert (await jobs.handle_upload_proxy(request)).status == 200
    jobs.proxy.reject_upload = True
    assert (await jobs.handle_upload_proxy(request)).status == 503
    assert set(jobs._vm_uploaded_files) == {"raw.mp4", "a/b/raw.mp4"}
    for _ in range(2):
        assert await jobs.read_asset_bytes(jobs._match_input_asset("raw.mp4")) == b"root"
        assert await jobs.read_asset_bytes(jobs._match_input_asset("a/b/raw.mp4")) == b"sub"
        jobs._filename_aliases.clear()
    recovery, = [a for a in jobs.db.list_library_assets() if a["filename"].startswith("ref_")]
    assert await jobs.read_asset_bytes(recovery) == b"retry"
    jobs.proxy.reject_upload = False
    jobs._vm_uploaded_files.clear()
    jobs.proxy.files.clear()
    graph = _prompt()
    graph["28"] = {"class_type": "LoadVideo", "inputs": {"file": "a/b/raw.mp4"}}
    job = await jobs.enqueue_prompt(graph, VIDEO.id)
    assert await jobs._rehydrate_inputs(job, graph) == (True, False, "")
    assert jobs.proxy.files == {"raw.mp4": b"root", "a/b/raw.mp4": b"sub"}


async def test_staged_unicode_names_keep_digest_and_extension_only_truncating_when_needed(jobs):
    for count in (78, 79):
        filename = "图" * count + ".mp4"
        asset = await jobs.store_input_bytes(filename, b"video", "video/mp4")
        staged = await jobs.stage_archive_asset_as_input(asset["id"], wait_ready=True)
        assert staged["name"] == f"ref_{asset['sha256'][:10]}_" + "图" * 78 + ".mp4"
        assert len(staged["name"].encode()) <= 255
        assert jobs.db.get_asset(asset["id"])["filename"] == filename


async def test_stage_route_waits_for_shared_upload_returns_real_name_and_reports_failure(jobs, monkeypatch):
    asset = await jobs.store_input_bytes("clip.mp4", b"video", "video/mp4")
    request = SimpleNamespace(app={DB_KEY: jobs.db, JOBS: jobs, VAULT: jobs.vault},
                              match_info={"asset_id": asset["id"]}, query={}, get={}.get, cookies={}, headers={})
    name = jobs.staged_input_name_for_asset(asset)
    jobs.proxy.files[name] = b"occupied"
    jobs.proxy.continue_upload.clear()
    staged = await archive_stage_input_route(request)
    assert json.loads(staged.text)["name"] == name
    await asyncio.wait_for(jobs.proxy.started.wait(), 2)
    request.query["wait_ready"] = "1"
    waiting = asyncio.create_task(archive_stage_input_route(request))
    await asyncio.sleep(0)
    assert not waiting.done()
    jobs.proxy.continue_upload.set()
    completed = await waiting
    actual = json.loads(completed.text)["name"]
    assert actual != name and jobs.proxy.files[actual] == b"video"
    assert json.loads((await archive_stage_input_route(request)).text)["name"] == actual
    assert jobs.proxy.upload_count == 1
    jobs._vm_uploaded_files.clear()
    monkeypatch.setattr(jobs, "_upload_bytes_to_vm_input", AsyncMock(side_effect=RuntimeError("internal path")))
    failed = await archive_stage_input_route(request)
    assert failed.status == 502 and "internal path" not in failed.text
    assert not jobs._staging_tasks and not jobs._vm_uploaded_files
