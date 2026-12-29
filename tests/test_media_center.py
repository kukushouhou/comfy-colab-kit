"""Mixed archive views, input ownership and actual seekable video posters."""
from __future__ import annotations

import asyncio
import json
from io import BytesIO

import av
import pytest
from PIL import Image

from gate.app import DB_KEY, JOBS
from gate.db import GateDB
from tests.fake_gdrive import FakeGDriveServer
from tests.test_durable_queue import FakeComfyBackend, _make_gate_client, _sample_prompt
from tests.test_projects_and_vault import REAL_PNG, _force_ready, _make_real_png


@pytest.fixture(scope="module")
def large_clip():
    buf = BytesIO()
    with av.open(buf, mode="w", format="mp4") as movie:
        stream = movie.add_stream("mjpeg", rate=12)
        stream.codec_context.width = 1280
        stream.codec_context.height = 720
        stream.codec_context.pix_fmt = "yuvj420p"
        image = Image.effect_noise((1280, 720), 70).convert("RGB")
        for i in range(140):
            frame = av.VideoFrame.from_image(image)
            frame.pts = i
            movie.mux(stream.encode(frame))
            if buf.tell() > 21 * 1024**2:
                break
        movie.mux(stream.encode())
    clip = buf.getvalue()
    assert clip.rfind(b"moov") > 20 * 1024**2
    return clip


async def vault(client):
    res = await client.post("/_gate/projects", json={
        "name": "Travel", "mode": "vault", "secret": "sample-only", "set_active": False,
    })
    assert res.status == 201
    return (await res.json())["project"]["id"]


async def page(client, **params):
    res = await client.get("/_gate/archive/media", params=params)
    assert res.status == 200, await res.text()
    return await res.json()


@pytest.mark.parametrize("cloud,protected", [(False, False), (False, True), (True, True)])
async def test_large_tail_index_video_has_persistent_poster(tmp_path, cloud, protected, large_clip, monkeypatch):
    async with FakeComfyBackend() as backend, FakeGDriveServer(tmp_path / "cloud") as drive:
        oauth = drive.write_oauth_file(tmp_path / "drive.json") if cloud else None
        app, client = _make_gate_client(tmp_path, backend.base_url, oauth)
        async with client:
            pid = await vault(client) if protected else "default"
            await _force_ready(app, backend.base_url)
            jm, db = app[JOBS], app[DB_KEY]
            job = db.create_job("sample", "tiny", {}, status="completed", project_id=pid)
            backend.outputs["movie.mp4"] = large_clip
            ranges = []
            stream = jm.store.open_output_stream

            async def record(key, remote, range_header=None):
                ranges.append(range_header)
                return await stream(key, remote, range_header=range_header)

            monkeypatch.setattr(jm.store, "open_output_stream", record)
            await jm._archive_outputs(job, {}, 1690000000, media=[("1", "videos", "movie.mp4", "", "output")])
            asset = db.get_job(job["id"])["outputs"][0]
            assert asset["size_bytes"] == len(large_clip)
            assert asset["has_thumb"] and ranges and all(ranges)
            assert sum(int(r.split("-")[1]) - int(r.split("=")[1].split("-")[0]) + 1 for r in ranges) < len(large_clip)
            path = jm.thumbs_dir / asset["thumb_relpath"]
            assert path.name.endswith(".enc") == protected
            assert path.read_bytes().startswith(b"RIFF") == (not protected)
            ranges.clear()
            meta = await page(client, project_id=pid, type="video")
            assert meta["items"][0]["outputs"][0]["cover_ratio"] == pytest.approx(16 / 9)
            cover = await client.get(asset["thumb_url"])
            assert cover.status == 200 and cover.content_type == "image/webp"
            assert Image.open(BytesIO(await cover.read())).size == (384, 216)
            assert not ranges  # displaying a saved cover never opens a video
            path.write_bytes(b"corrupted preview")
            repaired = await client.get(asset["thumb_url"])
            assert repaired.status == 200 and Image.open(BytesIO(await repaired.read())).size == (384, 216)
            latest = db.get_asset(asset["id"])
            (jm.thumbs_dir / latest["thumb_relpath"]).unlink()
            with db._get_conn() as conn:
                conn.execute("UPDATE assets SET thumb_relpath='' WHERE id=?", (asset["id"],))
            old = db.get_asset(asset["id"])
            assert not old["has_thumb"] and old["thumb_url"]
            repairs = await asyncio.gather(*(client.get(old["thumb_url"]) for _ in range(3)))
            assert all(r.status == 200 for r in repairs)
            again = GateDB(db.path).get_asset(old["id"])
            poster = jm.thumbs_dir / again["thumb_relpath"]
            assert poster.is_file() and poster.name.endswith(".enc") == protected
            ranges.clear()
            assert (await client.get(old["thumb_url"])).status == 200
            assert not ranges
            if protected:
                await client.post(f"/_gate/projects/{pid}/lock")
                assert (await client.get(old["thumb_url"])).status == 423
                assert (await client.get("/_gate/archive/media", params={"project_id": pid})).status == 423
                assert not any(p.read_bytes().startswith(b"RIFF") for p in jm.thumbs_dir.rglob("*") if p.is_file())


def seed_gallery(db, total=251):
    with db._get_conn() as conn:
        for i in range(total):
            video = i >= 120
            model = "tiny" if not video else "moss-image"
            mime = "video/mp4" if video else "image/png"
            jid, aid = f"job_{i:04}", f"ast_{i:04}"
            conn.execute("""INSERT INTO jobs (id,client_prompt_id,profile_id,status,prompt_json,created_at,
                         pinned,prompt_text) VALUES (?,?,?,'completed','{}',?,?,?)""",
                         (jid, jid, model, 1000 - i // 7, i % 2, f"demo {i}"))
            conn.execute("""INSERT INTO assets (id,sha256,kind,filename,mime,size_bytes,storage_backend,
                         storage_key,created_at) VALUES (?,?,'output',?,?,8,'local',?,?)""",
                         (aid, aid, f"item-{i}.{'mp4' if video else 'png'}", mime, aid, 1000 - i // 7))
            conn.execute("INSERT INTO job_assets(job_id,asset_id,role) VALUES (?,?,'output')", (jid, aid))


async def test_media_pagination_filters_before_cursor_and_counts_cards(tmp_path):
    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        db = app[DB_KEY]
        seed_gallery(db)
        # A second output is still one card.
        db.link_job_asset("job_0000", "ast_0001", "output", idx=1)
        first = await page(client)
        assert first["types"] == {"all": 251, "image": 120, "video": 131, "reference": 0}
        seen = [j["id"] for j in first["items"]]
        assert len(seen) == 48
        await app[JOBS].store_input_bytes("late.png", REAL_PNG, "image/png")
        while first["next"]:
            timestamp, aid = first["next"]
            first = await page(client, before=timestamp, before_id=aid)
            seen.extend(j["id"] for j in first["items"])
        assert len(set(seen)) == len(seen) == 251
        filtered = await page(client, type="video", profile="tiny")
        assert filtered["profile"] == ""
        assert [(p["profile_id"], p["count"]) for p in filtered["profiles"]] == [("moss-image", 131)]
        assert len(filtered["items"]) == 48
        pinned = await page(client, tab="pinned", type="video")
        assert pinned["profiles"][0]["count"] == 65
        search = await page(client, q="item-202")
        assert [j["id"] for j in search["items"]] == ["job_0202"]
        assert (await page(client, type="reference"))["items"][0]["outputs"][0]["filename"] == "late.png"
        assert db.count_jobs() == 251
        by_title = await page(client, q="minimal")
        assert by_title["types"]["image"] == 120
        with db._get_conn() as conn:
            conn.execute("UPDATE assets SET created_at=980 WHERE filename='late.png'")
        cursor, ids = None, []
        while True:
            part = await page(client, **({"before": cursor[0], "before_id": cursor[1]} if cursor else {}))
            ids.extend(i["id"] for i in part["items"])
            cursor = part["next"]
            if cursor is None:
                break
        assert len(set(ids)) == len(ids) == 252
        ref = (await page(client, type="reference"))["items"][0]
        assert ids.index(ref["id"]) >= 120


async def test_upload_actions_shared_files_and_old_database(tmp_path):
    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        jm, db = app[JOBS], app[DB_KEY]
        one = await jm.store_input_bytes("sky.png", REAL_PNG, "image/png")
        two = await jm.store_input_bytes("same.png", REAL_PNG, "image/png")
        other = await jm.store_input_bytes("sky.png", _make_real_png(12, 12), "image/png")
        with db._get_conn() as conn:
            conn.execute("ALTER TABLE assets DROP COLUMN pinned")
        GateDB(db.path).ensure_initialized()
        assert not GateDB(db.path).get_asset(one["id"])["pinned"]
        res = await client.post(one["url"] + "/pin?project_id=default", json={"pinned": True})
        assert res.status == 200
        assert [x["id"] for x in (await page(client, tab="pinned"))["items"]] == [one["id"]]
        assert len((await page(client, q="sky"))["items"]) == 2
        assert (await client.delete(one["url"] + "?project_id=other")).status == 409
        assert (await client.delete(one["url"] + "?project_id=default")).status == 200
        assert (await client.get(one["url"])).status == 404
        assert await jm.read_asset_bytes(two) == REAL_PNG
        assert (jm.thumbs_dir / two["thumb_relpath"]).is_file()
        dest = await vault(client)
        res = await client.post("/_gate/jobs/move", json={"asset_ids": [two["id"]], "target_project_id": dest})
        assert res.status == 200, await res.text()
        assert (await client.get(two["url"])).status == 200
        assert (await client.get(other["url"])).status == 200
        assert not (jm.store.archive_dir / two["storage_key"]).exists()
        assert not (jm.thumbs_dir / two["thumb_relpath"]).exists()
        assert db.get_asset(two["id"])["encrypted"]
        assert db.count_jobs() == 0


@pytest.mark.parametrize("other_status", ["completed", "failed", "queued"])
async def test_move_linked_photo_and_only_protect_actual_dependencies(tmp_path, other_status):
    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        jm, db = app[JOBS], app[DB_KEY]
        asset = await jm.store_input_bytes("raw.png", REAL_PNG, "image/png")
        path = jm.store.archive_dir / asset["storage_key"]
        thumb = jm.thumbs_dir / asset["thumb_relpath"]
        assert path.is_file() and thumb.is_file()
        jobs = [await jm.enqueue_prompt(_sample_prompt(image_name="raw.png"), "tiny") for _ in range(2)]
        a, b = [j["id"] for j in jobs]
        db.update_job_status(a, "completed")
        db.update_job_status(b, other_status)
        pid = await vault(client)
        res = await client.post("/_gate/jobs/move", json={
            "job_ids": [a], "asset_ids": [asset["id"]], "target_project_id": pid,
        })
        assert res.status == 200, await res.text()
        assert (await res.json())["moved"] == 2
        assert not (await page(client, type="reference"))["items"]
        assert not db.list_library_assets(project_id="default")
        target = (await page(client, project_id=pid, type="reference"))["items"]
        assert len(target) == 1 and target[0]["outputs"][0]["encrypted"]
        assert await (await client.get(target[0]["outputs"][0]["url"])).read() == REAL_PNG
        assert (await client.post(f"/_gate/jobs/{a}/retry")).status == 409
        if other_status == "failed":
            assert path.is_file() and (await client.post(f"/_gate/jobs/{b}/retry")).status == 202
            assert await jm.read_asset_bytes(db.get_job(b)["inputs"][0]) == REAL_PNG
        if other_status != "completed":
            assert path.is_file()
            await jm.cancel_job(b)
        assert not path.exists() and not thumb.exists()


async def test_mixed_selection_is_counted_once_and_no_unselected_upload_is_published(tmp_path):
    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        jm, db = app[JOBS], app[DB_KEY]
        dest = db.create_project("Destination", mode="open")["id"]
        original = await jm.store_input_bytes("source.png", REAL_PNG, "image/png")
        work = await jm.enqueue_prompt(_sample_prompt(image_name="source.png"), "tiny")
        db.update_job_status(work["id"], "completed")
        sibling = await jm.enqueue_prompt(_sample_prompt(image_name="source.png"), "tiny")
        db.update_job_status(sibling["id"], "failed")
        response = await client.post("/_gate/jobs/move", json={
            "job_ids": [work["id"]], "asset_ids": [original["id"]], "target_project_id": dest,
        })
        assert (await response.json())["moved"] == 2
        moved = (await page(client, project_id=dest, type="reference"))["items"]
        assert len(moved) == 1
        assert (await page(client, type="reference"))["items"] == []
        assert (await (await client.get("/_gate/jobs/" + sibling["id"])).json())["inputs"] == []
        assert await jm.read_asset_bytes(db.get_job(sibling["id"])["inputs"][0]) == REAL_PNG

        source = await jm.store_input_bytes("separate.png", _make_real_png(24, 24), "image/png")
        text = await jm.enqueue_prompt(_sample_prompt("separate.png"), "tiny")
        assert not text["inputs"]
        item = await jm.enqueue_prompt(_sample_prompt(image_name="separate.png"), "tiny")
        db.update_job_status(item["id"], "completed")
        private = await vault(client)
        res = await client.post("/_gate/jobs/move", json={"job_ids": [item["id"]], "target_project_id": private})
        assert res.status == 200
        assert db.get_asset(source["id"])["project_id"] == private
        res = await client.post("/_gate/jobs/move", json={"job_ids": [item["id"]], "target_project_id": "default"})
        assert res.status == 200
        assert db.get_asset(source["id"])["project_id"] == private
        assert not (await page(client, type="reference"))["items"]


async def test_deleted_upload_retains_only_live_dependencies_and_recovers_cleanup(tmp_path, monkeypatch):
    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        jm, db = app[JOBS], app[DB_KEY]
        src = db.create_project("Source", mode="open")["id"]
        a = await jm.store_input_bytes("shared.png", REAL_PNG, "image/png", project_id=src)
        path = jm.store.archive_dir / a["storage_key"]
        job = await jm.enqueue_prompt(_sample_prompt(image_name="shared.png"), "tiny",
                                      input_asset_ids=[a["id"]], allowed_project_ids={"default", src})
        db.update_job_status(job["id"], "failed")
        assert (await client.delete(a["url"] + "?project_id=" + src)).status == 200
        assert (await client.delete("/_gate/projects/" + src)).status == 409
        assert path.exists() and await jm.read_asset_bytes(db.get_job(job["id"])["inputs"][0]) == REAL_PNG
        await jm.delete_job(job["id"])
        assert not path.exists()
        assert (await client.delete("/_gate/projects/" + src)).status == 200

        # While an upload waits for the actual filename, its bytes already exist.
        a = await jm.store_input_bytes("a.png", REAL_PNG, "image/png")
        async with jm._pending_input("b.png", REAL_PNG, "image/png", "default", None) as pending:
            await jm.delete_upload(a)
            assert path.is_file()
            b = jm._register_input(pending, "b.png")
        if jm._cleanup_task:
            await jm._cleanup_task
        assert await jm.read_asset_bytes(b) == REAL_PNG

        async def busy(*args):
            raise PermissionError("file is busy")

        with monkeypatch.context() as m:
            m.setattr(jm.store, "delete_blob", busy)
            assert (await client.delete(b["url"] + "?project_id=default")).status == 200
            assert (await client.get(b["url"])).status == 404
            assert path.exists()
        await jm.collect_retired_inputs()
        assert not path.exists() and not db.disposable_inputs(True)


async def test_move_failure_during_cleanup_does_not_drop_old_pointer(tmp_path, monkeypatch):
    app, client = _make_gate_client(tmp_path, "http://127.0.0.1:1")
    async with client:
        jm, db = app[JOBS], app[DB_KEY]
        src = await jm.store_input_bytes("original.png", REAL_PNG, "image/png")
        path = jm.store.archive_dir / src["storage_key"]
        target = await vault(client)

        async def busy(*args):
            raise PermissionError("file is busy")

        with monkeypatch.context() as m:
            m.setattr(jm.store, "delete_blob", busy)
            r = await client.post("/_gate/jobs/move", json={"asset_ids": [src["id"]], "target_project_id": target})
            assert r.status == 200
            assert db.get_asset(src["id"])["project_id"] == target
            assert path.exists()
            assert not (await page(client, type="reference"))["items"]
            assert GateDB(db.path).disposable_inputs(True)[0]["storage_key"] == src["storage_key"]
        await jm.collect_retired_inputs()
        assert not path.exists()
        assert await (await client.get(src["url"])).read() == REAL_PNG


async def test_ignored_range_reads_only_enough_for_header():
    from gate.vault import _read_exact_range_bytes

    class WholeResponse:
        consumed = 0

        async def open_output_stream(self, *args, **kwargs):
            async def stream():
                for _ in range(512):
                    self.consumed += 1
                    yield bytes(65536)
            return 200, {}, stream()

    store = WholeResponse()
    assert len(await _read_exact_range_bytes(store, "clip", "", 0, 23)) == 24
    assert store.consumed == 1


async def test_failed_vault_job_retries_with_the_same_protected_input(tmp_path):
    async with FakeComfyBackend() as fake:
        app, client = _make_gate_client(tmp_path, fake.base_url)
        async with client:
            from gate.app import VAULT
            jm, db = app[JOBS], app[DB_KEY]
            pid = await vault(client)
            session = next(iter(app[VAULT]._session_unlocks))[0]
            key = app[VAULT].get_read_dek(session, db.get_project(pid))
            a = await jm.store_input_bytes("private.png", REAL_PNG, "image/png", project_id=pid, dek=key)
            job = await jm.enqueue_prompt(_sample_prompt("ocean", image_name="private.png"), "tiny",
                                          project_id=pid, dek=key, extra_data={"label": "protected"})
            db.update_job_status(job["id"], "failed")
            await jm.delete_upload(a)
            r = await client.post("/_gate/jobs/" + job["id"] + "/retry")
            assert r.status == 202
            response = await r.json()
            assert not response["inputs"] and response["prompt_text"] == "ocean"
            stored = db.get_job(job["id"])
            assert stored["_raw_prompt_json"].startswith("ckit_enc_v1:")
            assert stored["_raw_extra_data_json"].startswith("ckit_enc_v1:")
            view = jm.decrypt_job_for_view(stored, key)
            assert view["prompt"]["10"]["inputs"]["image"] == "private.png"
            assert view["extra_data"] == {"label": "protected"}
            assert await jm.read_asset_bytes(stored["inputs"][0], dek=key) == REAL_PNG


async def test_shared_output_and_manifest_survive_vault_roundtrip(tmp_path, monkeypatch):
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app, client = _make_gate_client(tmp_path, backend.base_url)
        async with client:
            jm, db = app[JOBS], app[DB_KEY]
            target = await vault(client)
            await _force_ready(app, backend.base_url)
            work = db.create_job("original", "tiny", {}, status="completed", created_at=1690000000)
            backend.outputs["render.png"] = REAL_PNG
            await jm._archive_outputs(work, {}, 1690000000, media=[("9", "images", "render.png", "", "output")])
            result = db.get_job(work["id"])["outputs"][0]
            consumer = db.create_job("consumer", "tiny", {}, status="failed")
            db.link_job_asset(consumer["id"], result["id"], "input", node_id="10", field_name="image")
            remove = jm.store.delete_blob

            async def occupied(key, *args):
                if key.endswith("/job.json"):
                    raise PermissionError("busy")
                return await remove(key, *args)

            with monkeypatch.context() as patch:
                patch.setattr(jm.store, "delete_blob", occupied)
                res = await client.post("/_gate/jobs/move", json={"job_ids":[work["id"]], "target_project_id":target})
                assert res.status == 200, await res.text()
            assert db.get_asset(result["id"])["project_id"] == target
            kept = db.get_job(consumer["id"])["inputs"][0]
            assert kept["kind"] == "job_input" and await jm.read_asset_bytes(kept) == REAL_PNG
            assert not db.list_library_assets(project_id="default")
            assert (await client.delete("/_gate/jobs/" + work["id"] + "?project_id=default")).status == 409
            res = await client.post("/_gate/jobs/move", json={"job_ids":[work["id"]], "target_project_id":"default"})
            assert res.status == 200, await res.text()
            manifest, = jm.store.archive_dir.rglob("job.json")
            assert json.loads(manifest.read_text(encoding="utf-8"))["outputs"][0]["id"] == result["id"]
            await jm.delete_job(consumer["id"])
            assert await jm.read_asset_bytes(db.get_asset(result["id"])) == REAL_PNG
            assert not db.disposable_inputs(True)
