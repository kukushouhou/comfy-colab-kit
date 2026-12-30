"""Integration & unit tests for multi-project asset vaults, streaming AES-256-GCM encryption,
session-isolated unlock, 60-min idle expiry, mid-generation lock with RAM DEK zero-wipe,
and atomic cross-project moves with failure rollback.
"""
from __future__ import annotations

import asyncio
import io
import sqlite3
import uuid
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from gate.app import DB_KEY, JOBS, SESSION, STORE, VAULT, build_app
from gate.config import Settings
from gate.profiles import load_profile
from gate.state import State
from tests.fakes import FakeColab
from tests.test_durable_queue import FakeComfyBackend, _sample_prompt, _wait_for

ROOT = Path(__file__).resolve().parent.parent


def _make_real_png(width: int = 32, height: int = 24, color: tuple[int, int, int] = (40, 160, 220)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


REAL_PNG = _make_real_png()


def _build_ready_gate(tmp_path: Path, backend_url: str, **env_overrides: str):
    state_dir = tmp_path / "state"
    env = {
        "AUTH_DISABLED": "true",
        "STATE_DIR": str(state_dir),
        "ARCHIVE_DIR": str(tmp_path / "archive"),
        "THUMBS_DIR": str(tmp_path / "thumbs"),
        "DEFAULT_PROFILE": "tiny",
        "COLAB_TUNNEL_HOST": backend_url,
        "DB_BACKUP_DEBOUNCE_S": "0.05",
        "QUEUE_MAX_RETRIES": "1",
        "AGENT_TOKEN_FILE": "",
        **env_overrides,
    }
    settings = Settings.from_env(env)
    profiles = {
        "tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny"),
    }
    app = build_app(settings, FakeColab(new_delay=0.01), profiles, run_background=False, run_dispatcher=True)
    app[JOBS].poll_interval_s = 0.03
    return app


async def _force_ready(app, backend_url: str, profile: str = "tiny") -> None:
    sess = app[SESSION]
    if sess.machine.state != State.READY:
        await sess.wake(profile, by="dev@localhost")
        await _wait_for(lambda: sess.machine.state == State.READY)


@pytest.mark.asyncio
async def test_project_crud_and_default_system_invariants(tmp_path: Path) -> None:
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            # 1. Default project is seeded as open & undeletable
            r = await client.get("/_gate/projects")
            assert r.status == 200
            data = await r.json()
            assert data["active_project_id"] == "default"
            projs = data["projects"]
            assert len(projs) == 1
            assert projs[0]["id"] == "default"
            assert projs[0]["name"] == "默认项目"
            assert projs[0]["mode"] == "open"
            assert projs[0]["is_system"] is True
            assert projs[0]["unlocked"] is True

            del_def = await client.delete("/_gate/projects/default")
            assert del_def.status == 400
            assert (await del_def.json())["error"] == "system_project"

            # 2. Validation on passcode / vault secret lengths (4+ for passcode, 6+ for vault)
            short_pc = await client.post("/_gate/projects", json={"name": "PC1", "mode": "passcode", "secret": "123"})
            assert short_pc.status == 400

            min_pc = await client.post("/_gate/projects", json={"name": "PC4", "mode": "passcode", "secret": "1234", "set_active": False})
            assert min_pc.status == 201

            short_vt = await client.post("/_gate/projects", json={"name": "VT1", "mode": "vault", "secret": "12345"})
            assert short_vt.status == 400

            # 3. Create open, passcode, and vault projects; duplicate name rejected
            c_open = await client.post("/_gate/projects", json={"name": "电商主图", "mode": "open"})
            assert c_open.status == 201
            p_open = (await c_open.json())["project"]
            assert p_open["mode"] == "open"
            assert p_open["unlocked"] is True

            dup = await client.post("/_gate/projects", json={"name": "电商主图", "mode": "open"})
            assert dup.status == 400

            c_pc = await client.post(
                "/_gate/projects",
                json={"name": "客户选片", "mode": "passcode", "secret": "pass8888"},
            )
            assert c_pc.status == 201
            p_pc = (await c_pc.json())["project"]
            assert p_pc["mode"] == "passcode"
            assert p_pc["unlocked"] is True

            c_vt = await client.post(
                "/_gate/projects",
                json={"name": "私密离线库", "mode": "vault", "secret": "vault-key-999"},
            )
            assert c_vt.status == 201
            p_vt = (await c_vt.json())["project"]
            assert p_vt["mode"] == "vault"
            assert p_vt["unlocked"] is True


@pytest.mark.asyncio
async def test_vault_zero_plaintext_at_rest_vs_passcode_plaintext_files(tmp_path: Path) -> None:
    secret_prompt = "SECRET_VAULT_UNICORN_9942_DO_NOT_STORE_PLAINTEXT"
    vault_key = "offline-master-key-2026"
    passcode_key = "entry-4321"

    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            await _force_ready(app, backend.base_url)

            # Create and activate offline vault project
            res_vt = await client.post(
                "/_gate/projects",
                json={"name": "离线高密项目", "mode": "vault", "secret": vault_key, "set_active": True},
            )
            assert res_vt.status == 201
            vt_id = (await res_vt.json())["project"]["id"]

            # Upload reference input image into active vault project
            form = aiohttp.FormData()
            form.add_field("image", REAL_PNG, filename="ref_face.png", content_type="image/png")
            form.add_field("overwrite", "true")
            up_r = await client.post("/upload/image", data=form)
            assert up_r.status == 200
            up_name = (await up_r.json())["name"]

            # Submit prompt referencing input image AND carrying extra_data workflow graph
            extra_secret = "EXTRA_WORKFLOW_GRAPH_SECRET_7711"
            pr = await client.post(
                "/prompt",
                json={
                    "prompt": _sample_prompt(text=secret_prompt, image_name=up_name),
                    "extra_data": {"extra_pnginfo": {"workflow": {"notes": extra_secret}}},
                },
            )
            assert pr.status == 200
            job_id = (await pr.json())["job_id"]

            await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "completed")

            # 1. Inspect raw SQLite database bytes & columns: ZERO plaintext prompt/workflow, ZERO plaintext key
            db_path = tmp_path / "state" / "gate.db"
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT project_id, prompt_json, prompt_text, enhanced_prompt, extra_data_json FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                assert row is not None
                assert row[0] == vt_id
                assert row[1].startswith("ckit_enc_v1:")
                assert row[2].startswith("ckit_enc_v1:")
                assert row[4].startswith("ckit_enc_v1:")
                assert secret_prompt not in row[1]
                assert secret_prompt not in row[2]
                assert extra_secret not in row[4]

                proj_row = conn.execute(
                    "SELECT password_hash, vault_envelope FROM projects WHERE id = ?",
                    (vt_id,),
                ).fetchone()
                assert proj_row is not None
                assert proj_row[0] == ""
                assert vault_key not in proj_row[1]

            for db_file in (tmp_path / "state").glob("gate.db*"):
                raw_db_bytes = db_file.read_bytes()
                assert secret_prompt.encode("utf-8") not in raw_db_bytes
                assert extra_secret.encode("utf-8") not in raw_db_bytes
                assert vault_key.encode("utf-8") not in raw_db_bytes

            # 2. Inspect ALL media/manifest files on disk under archive/ and thumbs/: every file is CKITENC1 ciphertext
            # (archive/db/* holds the SQLite backup snapshot & metadata; verify it also contains zero plaintext prompt/key!)
            db_backup_dir = tmp_path / "archive" / "db"
            all_disk_files = [
                p for p in list((tmp_path / "archive").rglob("*")) + list((tmp_path / "thumbs").rglob("*"))
                if p.is_file()
            ]
            media_disk_files = [p for p in all_disk_files if db_backup_dir not in p.parents]
            assert len(media_disk_files) >= 4  # encrypted input + encrypted output + encrypted job.json + encrypted thumb
            for fpath in all_disk_files:
                data = fpath.read_bytes()
                assert secret_prompt.encode("utf-8") not in data
                assert vault_key.encode("utf-8") not in data
                if db_backup_dir in fpath.parents:
                    continue
                if fpath.name == "job.json":
                    import json as _json
                    mj = _json.loads(data.decode("utf-8"))
                    assert mj.get("encrypted") is True
                    assert str(mj.get("ciphertext", "")).startswith("ckit_enc_v1:")
                    assert "prompt_text" not in mj
                    assert "outputs" not in mj
                    continue
                assert fpath.name.endswith((".enc", ".ckitenc")), f"Expected .enc/.ckitenc suffix for {fpath}"
                assert data.startswith(b"CKITENC1"), f"Expected CKITENC1 magic header in {fpath}"
                assert b"\x89PNG" not in data
                assert b"WEBP" not in data

            # 3. Unlocked session reads decrypted prompt, PNG output, and WebP thumbnail from RAM
            before_sync = dict(app[VAULT]._session_unlocks)
            resumed = await client.get(f"/_gate/jobs?project_id={vt_id}&progress_sync=1")
            record = (await resumed.json())["jobs"][0]
            assert record["prompt_text"] == secret_prompt
            detail = await client.get(f"/_gate/jobs/{record['id']}?progress_sync=1")
            assert (await detail.json())["prompt_text"] == secret_prompt
            assert (await client.get(f"/_gate/archive/media?project_id={vt_id}&progress_sync=1")).status == 200
            for kind in ("assets", "thumbs"):
                media = await client.get(f"/_gate/archive/{kind}/{record['outputs'][0]['id']}?progress_sync=1")
                assert media.status == 200 and await media.read()
            assert app[VAULT]._session_unlocks == before_sync
            jobs_r = await client.get(f"/_gate/jobs?project_id={vt_id}")
            assert jobs_r.status == 200
            jobs_list = (await jobs_r.json())["jobs"]
            assert len(jobs_list) == 1
            assert jobs_list[0]["prompt_text"] == secret_prompt
            out_asset = jobs_list[0]["outputs"][0]

            asset_r = await client.get(f"/_gate/archive/assets/{out_asset['id']}")
            assert asset_r.status == 200
            assert "no-store" in asset_r.headers.get("Cache-Control", "")
            assert await asset_r.read() == REAL_PNG

            thumb_r = await client.get(f"/_gate/archive/thumbs/{out_asset['id']}")
            assert thumb_r.status == 200
            assert "no-store" in thumb_r.headers.get("Cache-Control", "")
            thumb_bytes = await thumb_r.read()
            assert thumb_bytes[:4] == b"RIFF" and thumb_bytes[8:12] == b"WEBP"

            # 4. Compare with regular `passcode` project: files on disk stay unencrypted plaintext PNG/WebP
            res_pc = await client.post(
                "/_gate/projects",
                json={"name": "常规密码项目", "mode": "passcode", "secret": passcode_key, "set_active": True},
            )
            assert res_pc.status == 201
            pc_id = (await res_pc.json())["project"]["id"]

            pr_pc = await client.post("/prompt", json={"prompt": _sample_prompt(text="passcode plain cat")})
            assert pr_pc.status == 200
            pc_job_id = (await pr_pc.json())["job_id"]
            await _wait_for(lambda: (app[DB_KEY].get_job(pc_job_id) or {}).get("status") == "completed")

            pc_files = [p for p in (tmp_path / "archive" / "archive" / f"{pc_id}__tiny").rglob("*.png") if p.is_file()]
            assert len(pc_files) == 1
            assert pc_files[0].read_bytes() == REAL_PNG


@pytest.mark.asyncio
async def test_multichunk_range_streaming_and_tamper_detection(tmp_path: Path) -> None:
    # 2.35 MiB deterministic payload spanning 3 x 1 MiB encryption chunks
    large_payload = REAL_PNG + bytes((i * 31 + 7) % 251 for i in range(2_450_000))

    async with FakeComfyBackend(output_bytes=large_payload) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            await _force_ready(app, backend.base_url)

            res_vt = await client.post(
                "/_gate/projects",
                json={"name": "大视频离线库", "mode": "vault", "secret": "stream-secret-88", "set_active": True},
            )
            vt_id = (await res_vt.json())["project"]["id"]

            pr = await client.post("/prompt", json={"prompt": _sample_prompt(text="large video test")})
            job_id = (await pr.json())["prompt_id"]
            await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "completed")

            j_detail = await (await client.get(f"/_gate/jobs/{job_id}")).json()
            aid = j_detail["outputs"][0]["id"]

            # Full GET
            r_full = await client.get(f"/_gate/archive/assets/{aid}")
            assert r_full.status == 200
            assert await r_full.read() == large_payload

            # Prefix Range
            r_head = await client.get(f"/_gate/archive/assets/{aid}", headers={"Range": "bytes=0-1023"})
            assert r_head.status == 206
            assert await r_head.read() == large_payload[:1024]

            # Cross-chunk boundary Range (chunk 0 -> chunk 1 across 1,048,576 offset)
            r_cross = await client.get(
                f"/_gate/archive/assets/{aid}",
                headers={"Range": "bytes=1048500-1049100"},
            )
            assert r_cross.status == 206
            assert await r_cross.read() == large_payload[1048500:1049101]

            # Suffix Range (inside final chunk 2)
            r_tail = await client.get(f"/_gate/archive/assets/{aid}", headers={"Range": "bytes=-777"})
            assert r_tail.status == 206
            assert await r_tail.read() == large_payload[-777:]

            # Invalid out-of-bounds Range -> 416
            r_oob = await client.get(
                f"/_gate/archive/assets/{aid}",
                headers={"Range": f"bytes={len(large_payload) + 10}-{len(large_payload) + 50}"},
            )
            assert r_oob.status == 416

            # Tamper with ciphertext on disk -> GCM tag check rejects!
            enc_files = list((tmp_path / "archive" / "archive").rglob("*.png.ckitenc"))
            assert len(enc_files) == 1
            orig_ct = enc_files[0].read_bytes()
            raw_ct = bytearray(orig_ct)
            raw_ct[-5] ^= 0xFF
            enc_files[0].write_bytes(bytes(raw_ct))

            r_corrupt = await client.get(f"/_gate/archive/assets/{aid}", headers={"Range": "bytes=-128"})
            assert r_corrupt.status == 500

            # Truncate trailing chunk(s) while chunk 0 remains valid -> Range spanning chunk 1 must also reject 500!
            from gate.vault import DEFAULT_CHUNK_SIZE, GCM_TAG_SIZE, HEADER_SIZE
            truncated_ct = orig_ct[: HEADER_SIZE + DEFAULT_CHUNK_SIZE + GCM_TAG_SIZE]
            enc_files[0].write_bytes(truncated_ct)
            r_trunc = await client.get(
                f"/_gate/archive/assets/{aid}",
                headers={"Range": "bytes=1048500-1049100"},
            )
            assert r_trunc.status == 500


@pytest.mark.asyncio
async def test_session_isolation_and_60min_idle_expiry_blocks_plaintext_fallback(tmp_path: Path) -> None:
    fake_clock = [10_000.0]

    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        app[VAULT]._now = lambda now=None: fake_clock[0] if now is None else float(now)
        server = TestServer(app)
        await server.start_server()
        try:
            await _force_ready(app, backend.base_url)
            async with (
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_a,
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_b,
            ):
                base = f"http://127.0.0.1:{server.port}"

                # Browser A creates vault project & generates 1 image
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "A的私密库", "mode": "vault", "secret": "browser-a-key", "set_active": True},
                ) as r:
                    assert r.status == 201
                    vt_id = (await r.json())["project"]["id"]

                async with sess_a.post(
                    f"{base}/prompt",
                    json={"prompt": _sample_prompt(text="private to session A")},
                ) as r:
                    assert r.status == 200
                    job_id = (await r.json())["prompt_id"]

                await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "completed")
                async with sess_a.get(f"{base}/_gate/jobs/{job_id}") as r:
                    aid = (await r.json())["outputs"][0]["id"]

                # While Browser A holds GPU on private project `vt_id`, Browser B is completely gated (423)
                async with sess_b.get(f"{base}/_gate/projects") as r:
                    assert r.status == 423
                    assert (await r.json())["error"] == "private_task_locked"

                # Browser A switches active project back to `default` (releasing instance-level GPU gate),
                # then verify Browser B still has zero access to `vt_id`'s archived contents or counts!
                async with sess_a.post(f"{base}/_gate/projects/active", json={"project_id": "default"}) as r:
                    assert r.status == 200

                # Browser B cannot see unlocked state, counts (including active_jobs), jobs, library assets, or raw bytes
                async with sess_b.get(f"{base}/_gate/projects") as r:
                    assert r.status == 200
                    b_projs = (await r.json())["projects"]
                    vt_b = next(p for p in b_projs if p["id"] == vt_id)
                    assert vt_b["unlocked"] is False
                    assert vt_b["total_jobs"] == 0
                    assert vt_b["active_jobs"] == 0

                for locked_url in (
                    f"{base}/_gate/jobs?project_id={vt_id}",
                    f"{base}/_gate/jobs/{job_id}",
                    f"{base}/_gate/archive/assets/{aid}",
                    f"{base}/_gate/archive/thumbs/{aid}",
                    f"{base}/_gate/archive/profiles?project_id={vt_id}",
                    f"{base}/_gate/storage/status?project_id={vt_id}",
                ):
                    async with sess_b.get(locked_url) as r:
                        assert r.status == 423, f"Expected 423 for {locked_url}, got {r.status}"

                # Unscoped list_jobs & archive/library for Browser B must exclude locked project items
                async with sess_b.get(f"{base}/_gate/jobs") as r:
                    assert (await r.json())["jobs"] == []
                async with sess_b.get(f"{base}/_gate/archive/library") as r:
                    assert (await r.json())["assets"] == []

                # Switch Browser A back to `vt_id` before testing 60-min idle expiry on `kit_active_project=vt_id`
                async with sess_a.post(f"{base}/_gate/projects/active", json={"project_id": vt_id}) as r:
                    assert r.status == 200

                # Advance clock by 61 minutes (idle > 3600s) with zero active jobs -> Browser A auto-locks!
                fake_clock[0] += 3660.0

                # Browser A still holds kit_active_project=vt_id cookie: POST /prompt and POST /upload/image
                # MUST refuse with 423 instead of silently saving into plaintext default project!
                async with sess_a.post(
                    f"{base}/prompt",
                    json={"prompt": _sample_prompt(text="must not leak to default")},
                ) as r:
                    assert r.status == 423

                form = aiohttp.FormData()
                form.add_field("image", REAL_PNG, filename="late.png", content_type="image/png")
                async with sess_a.post(f"{base}/upload/image", data=form) as r:
                    assert r.status == 423

                assert app[DB_KEY].count_jobs(project_id="default") == 0
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_stop_with_lock_projects_locks_every_unlocked_encrypted_project(tmp_path: Path) -> None:
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            await _force_ready(app, backend.base_url)

            # Nothing encrypted yet: asking to lock is harmless and locks nothing.
            r = await client.post("/_gate/stop", json={"lock_projects": True})
            assert r.status == 200
            assert (await r.json())["locked_project_ids"] == []
            await _wait_for(lambda: app[SESSION].machine.state == State.SLEEPING)

            await _force_ready(app, backend.base_url)
            pc = await client.post(
                "/_gate/projects",
                json={"name": "关机锁定口令", "mode": "passcode", "secret": "pc-1234", "set_active": False},
            )
            pc_id = (await pc.json())["project"]["id"]
            vt = await client.post(
                "/_gate/projects",
                json={"name": "关机锁定密钥", "mode": "vault", "secret": "vt-123456", "set_active": True},
            )
            vt_id = (await vt.json())["project"]["id"]
            op = await client.post("/_gate/projects", json={"name": "关机锁定开放", "mode": "open"})
            op_id = (await op.json())["project"]["id"]

            # Plain stop keeps the projects unlocked (unchanged behaviour).
            r = await client.post("/_gate/stop", json={})
            assert r.status == 200
            assert (await r.json())["locked_project_ids"] == []
            await _wait_for(lambda: app[SESSION].machine.state == State.SLEEPING)
            listed = {p["id"]: p for p in (await (await client.get("/_gate/projects")).json())["projects"]}
            assert listed[pc_id]["unlocked"] is True and listed[vt_id]["unlocked"] is True

            # Stop & lock: both encrypted projects locked, DEK wiped, active project back to default.
            await _force_ready(app, backend.base_url)
            await client.post("/_gate/projects/active", json={"project_id": vt_id})
            dek_buf = app[VAULT]._vault_deks[vt_id]
            r = await client.post("/_gate/stop", json={"lock_projects": True})
            assert r.status == 200
            body = await r.json()
            assert sorted(body["locked_project_ids"]) == sorted([pc_id, vt_id])
            assert r.cookies.get("kit_active_project").value == "default"
            await _wait_for(lambda: app[SESSION].machine.state == State.SLEEPING)
            assert bytes(dek_buf) == b"\x00" * 32
            assert vt_id not in app[VAULT]._vault_deks
            data = await (await client.get("/_gate/projects")).json()
            listed = {p["id"]: p for p in data["projects"]}
            assert listed[pc_id]["unlocked"] is False
            assert listed[vt_id]["unlocked"] is False
            assert listed[op_id]["unlocked"] is True
            assert data["active_project_id"] == "default"
            assert (await client.get(f"/_gate/jobs?project_id={vt_id}")).status == 423


@pytest.mark.asyncio
async def test_stop_with_lock_keeps_projects_locked_when_release_fails(tmp_path: Path) -> None:
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            await _force_ready(app, backend.base_url)
            pc = await client.post(
                "/_gate/projects",
                json={"name": "释放失败仍锁定", "mode": "passcode", "secret": "pc-5678", "set_active": True},
            )
            pc_id = (await pc.json())["project"]["id"]

            async def _boom(reason: str) -> None:
                raise RuntimeError("simulated colab stop failure")

            app[SESSION].stop = _boom  # type: ignore[method-assign]
            r = await client.post("/_gate/stop", json={"lock_projects": True})
            assert r.status >= 500
            listed = {p["id"]: p for p in (await (await client.get("/_gate/projects")).json())["projects"]}
            assert listed[pc_id]["unlocked"] is False


@pytest.mark.asyncio
async def test_mid_generation_lock_keeps_write_only_dek_then_zeros_ram(tmp_path: Path) -> None:
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        backend.hold_event = asyncio.Event()
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            await _force_ready(app, backend.base_url)

            res_vt = await client.post(
                "/_gate/projects",
                json={"name": "中途锁定测试", "mode": "vault", "secret": "mid-gen-secret", "set_active": True},
            )
            vt_id = (await res_vt.json())["project"]["id"]

            # Submit job while backend is held in-flight
            pr = await client.post(
                "/prompt",
                json={"prompt": _sample_prompt(text="in-flight secret generation")},
            )
            assert pr.status == 200
            job_id = (await pr.json())["prompt_id"]
            await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "running")

            # Capture reference to live in-memory DEK bytearray before locking
            vault_mgr = app[VAULT]
            dek_buf = vault_mgr._vault_deks[vt_id]
            assert any(b != 0 for b in dek_buf)
            assert len(vault_mgr._inflight_jobs[vt_id]) == 1

            # User clicks Lock mid-generation!
            lock_r = await client.post(f"/_gate/projects/{vt_id}/lock", json={})
            assert lock_r.status == 200
            lock_data = await lock_r.json()
            assert lock_data["locked"] is True
            assert lock_data["active_project_id"] == "default"
            assert lock_data["key_wiped"] is False
            assert lock_data["inflight_archiving_jobs"] == 1

            # Read access is revoked immediately (423), while write-only DEK buffer stays alive for archival
            read_r = await client.get(f"/_gate/jobs?project_id={vt_id}")
            assert read_r.status == 423
            assert any(b != 0 for b in dek_buf)

            # Release ComfyUI generation so job finishes archiving into encrypted vault
            backend.hold_event.set()
            await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "completed")

            # Immediately upon completion, the DEK bytearray MUST be zero-filled in RAM!
            assert bytes(dek_buf) == b"\x00" * 32
            assert vt_id not in vault_mgr._vault_deks

            # Unlocking again decrypts the finished job and its encrypted output cleanly
            un_r = await client.post(
                f"/_gate/projects/{vt_id}/unlock",
                json={"secret": "mid-gen-secret", "set_active": True},
            )
            assert un_r.status == 200
            j_after = await (await client.get(f"/_gate/jobs/{job_id}")).json()
            assert j_after["prompt_text"] == "in-flight secret generation"
            out_id = j_after["outputs"][0]["id"]
            out_r = await client.get(f"/_gate/archive/assets/{out_id}")
            assert out_r.status == 200
            assert await out_r.read() == REAL_PNG


@pytest.mark.asyncio
async def test_cross_project_move_reencrypts_and_rolls_back_on_failure(tmp_path: Path, monkeypatch) -> None:
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        async with TestClient(TestServer(app)) as client:
            await _force_ready(app, backend.base_url)

            # 1. Generate plaintext job in `default`
            pr = await client.post("/prompt", json={"prompt": _sample_prompt(text="movable cat artwork")})
            job_id = (await pr.json())["job_id"]
            await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "completed")

            orig_plain_files = list((tmp_path / "archive" / "archive" / "tiny").rglob("*.png"))
            assert len(orig_plain_files) == 1
            orig_plain_path = orig_plain_files[0]
            assert orig_plain_path.read_bytes() == REAL_PNG

            # 2. Create target `vault` project (keep default active or both unlocked)
            res_vt = await client.post(
                "/_gate/projects",
                json={"name": "归档保险箱", "mode": "vault", "secret": "move-vault-777", "set_active": False},
            )
            vt_id = (await res_vt.json())["project"]["id"]

            # 3. Failure rollback test: simulate DB failure halfway through single-transaction Phase 3
            orig_commit_fn = app[DB_KEY].commit_jobs_move_transaction

            def _boom(*args, **kwargs):
                raise sqlite3.OperationalError("simulated disk I/O error during commit")

            monkeypatch.setattr(app[DB_KEY], "commit_jobs_move_transaction", _boom)
            skey_for_move = next(iter(app[VAULT]._session_unlocks.keys()))[0]
            with pytest.raises(sqlite3.OperationalError):
                await app[JOBS].move_jobs_to_project(
                    [job_id],
                    vt_id,
                    session_key=skey_for_move,
                )
            monkeypatch.setattr(app[DB_KEY], "commit_jobs_move_transaction", orig_commit_fn)

            # Verify rollback cleaned up partial target ciphertext and left source plaintext 100% intact
            assert orig_plain_path.exists()
            assert orig_plain_path.read_bytes() == REAL_PNG
            assert [p for p in (tmp_path / "archive" / "archive" / f"{vt_id}__tiny").rglob("*") if p.is_file()] == []
            still_default = app[DB_KEY].get_job(job_id)
            assert still_default is not None and still_default["project_id"] == "default"
            assert still_default["prompt_text"] == "movable cat artwork"

            # 4. Now perform real HTTP move `default (open) -> vault`
            mv1 = await client.post(
                "/_gate/jobs/move",
                json={"job_ids": [job_id], "target_project_id": vt_id},
            )
            assert mv1.status == 200
            assert (await mv1.json())["moved"] == 1

            # Old plaintext PNG is gone; new ciphertext .png.ckitenc exists and has zero PNG header
            assert not orig_plain_path.exists()
            vt_enc_files = list((tmp_path / "archive" / "archive" / f"{vt_id}__tiny").rglob("*.png.ckitenc"))
            assert len(vt_enc_files) == 1
            assert vt_enc_files[0].read_bytes().startswith(b"CKITENC1")
            assert b"\x89PNG" not in vt_enc_files[0].read_bytes()
            raw_moved = app[DB_KEY].get_job(job_id)
            assert raw_moved is not None and raw_moved["project_id"] == vt_id
            assert raw_moved["prompt_text"].startswith("ckit_enc_v1:")

            # Unlocked read from vault succeeds
            j_vt = await (await client.get(f"/_gate/jobs/{job_id}")).json()
            assert j_vt["prompt_text"] == "movable cat artwork"
            aid = j_vt["outputs"][0]["id"]
            assert await (await client.get(f"/_gate/archive/assets/{aid}")).read() == REAL_PNG

            # 5. Move back `vault -> default (open)`: decrypts back to plaintext & deletes .enc!
            mv2 = await client.post(
                "/_gate/jobs/move",
                json={"job_ids": [job_id], "target_project_id": "default"},
            )
            assert mv2.status == 200
            assert not vt_enc_files[0].exists()
            restored_plain = list((tmp_path / "archive" / "archive" / "tiny").rglob("*.png"))
            assert len(restored_plain) == 1
            assert restored_plain[0].read_bytes() == REAL_PNG
            raw_back = app[DB_KEY].get_job(job_id)
            assert raw_back is not None and raw_back["project_id"] == "default"
            assert raw_back["prompt_text"] == "movable cat artwork"


@pytest.mark.asyncio
async def test_proxy_view_history_isolation_shared_input_delete_and_sleeping_dek_wipe(tmp_path: Path) -> None:
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        server = TestServer(app)
        await server.start_server()
        try:
            await _force_ready(app, backend.base_url)
            base = f"http://127.0.0.1:{server.port}"
            async with (
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_a,
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_b,
            ):
                # 1. Upload a shared input image into `default`
                form = aiohttp.FormData()
                form.add_field("image", REAL_PNG, filename="shared_default_ref.png", content_type="image/png")
                async with sess_a.post(f"{base}/upload/image", data=form) as r:
                    assert r.status == 200
                    shared_up = await r.json()
                    shared_name = shared_up["name"]

                # 2. Create `vault` project in sess_a and run a job referencing `default`'s input
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "代理隔离与删除测试", "mode": "vault", "secret": "iso-del-999", "set_active": True},
                ) as r:
                    assert r.status == 201
                    vt_id = (await r.json())["project"]["id"]

                async with sess_a.post(
                    f"{base}/prompt",
                    json={"prompt": _sample_prompt(text="vault job using default input", image_name=shared_name)},
                ) as r:
                    assert r.status == 200
                    job_data = await r.json()
                    job_id = job_data["job_id"]
                    prompt_id = job_data["prompt_id"]

                await _wait_for(lambda: (app[DB_KEY].get_job(job_id) or {}).get("status") == "completed")
                async with sess_a.get(f"{base}/_gate/jobs/{job_id}") as r:
                    j_full = await r.json()
                    out_fn = j_full["outputs"][0]["filename"]
                    shared_inp_id = j_full["inputs"][0]["id"]

                # 3. While sess_a holds GPU on `vt_id`, sess_b is completely blocked (423) on `/history` & `/view`;
                #    after sess_a switches back to `default`, sess_b STILL cannot read `vt_id`'s `/history` item or `/view`!
                async with sess_b.get(f"{base}/history") as r:
                    assert r.status == 423
                async with sess_b.get(f"{base}/view?filename={out_fn}") as r:
                    assert r.status == 423
                async with sess_b.head(f"{base}/view?filename={out_fn}") as r:
                    assert r.status == 423

                async with sess_a.post(f"{base}/_gate/projects/active", json={"project_id": "default"}) as r:
                    assert r.status == 200

                async with sess_b.get(f"{base}/history") as r:
                    assert r.status == 200
                    h_all = await r.json()
                    assert prompt_id not in h_all

                async with sess_b.get(f"{base}/view?filename={out_fn}") as r:
                    assert r.status == 423
                async with sess_b.head(f"{base}/view?filename={out_fn}") as r:
                    assert r.status == 423

                # 4. Delete `vt_id` project -> `default`'s shared input asset & bytes remain 100% intact!
                async with sess_a.delete(f"{base}/_gate/projects/{vt_id}") as r:
                    assert r.status == 200
                assert app[DB_KEY].get_asset(shared_inp_id) is not None
                async with sess_a.get(f"{base}/_gate/archive/assets/{shared_inp_id}") as r:
                    assert r.status == 200
                    assert await r.read() == REAL_PNG

                # 5. Stop GPU (`SLEEPING`), create another `vault` project, enqueue offline job, then lock:
                # Since GPU is sleeping (no in-flight archiving job), locking MUST wipe DEK in RAM immediately!
                async with sess_a.post(f"{base}/_gate/stop", json={}) as r:
                    assert r.status == 200
                await _wait_for(lambda: app[SESSION].machine.state == State.SLEEPING)

                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "休眠排队锁定库", "mode": "vault", "secret": "sleep-lock-888", "set_active": True},
                ) as r:
                    assert r.status == 201
                    vt2_id = (await r.json())["project"]["id"]

                dek_buf2 = app[VAULT]._vault_deks[vt2_id]
                async with sess_a.post(
                    f"{base}/_gate/jobs",
                    json={"prompt": _sample_prompt(text="queued while sleeping"), "profile": "tiny"},
                ) as r:
                    assert r.status == 202

                async with sess_a.post(f"{base}/_gate/projects/{vt2_id}/lock", json={}) as r:
                    assert r.status == 200
                    lk2 = await r.json()
                    assert lk2["key_wiped"] is True
                assert bytes(dek_buf2) == b"\x00" * 32
                assert vt2_id not in app[VAULT]._vault_deks

                # 6. Mid-generation lock + immediate GPU stop race: DEK MUST be zero-wiped when _execute_job exits!
                await _force_ready(app, backend.base_url)
                backend.hold_event = asyncio.Event()
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "中途关机擦除库", "mode": "vault", "secret": "stop-race-999", "set_active": True},
                ) as r:
                    assert r.status == 201
                    vt3_id = (await r.json())["project"]["id"]

                async with sess_a.post(
                    f"{base}/prompt",
                    json={"prompt": _sample_prompt(text="running when GPU stops")},
                ) as r:
                    assert r.status == 200
                    race_jid = (await r.json())["job_id"]
                await _wait_for(lambda: (app[DB_KEY].get_job(race_jid) or {}).get("status") == "running")

                dek_buf3 = app[VAULT]._vault_deks[vt3_id]
                async with sess_a.post(f"{base}/_gate/projects/{vt3_id}/lock", json={}) as r:
                    assert r.status == 200
                    assert (await r.json())["key_wiped"] is False

                async with sess_a.post(f"{base}/_gate/stop", json={}) as r:
                    assert r.status == 200
                backend.hold_event.set()
                await _wait_for(lambda: app[JOBS]._active_job_id is None)
                assert bytes(dek_buf3) == b"\x00" * 32
                assert vt3_id not in app[VAULT]._vault_deks

                # 7. Move rollback between non-vault projects MUST preserve pre-existing content-addressed input blob!
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "开放项目二", "mode": "open", "set_active": False},
                ) as r:
                    assert r.status == 201
                    open2_id = (await r.json())["project"]["id"]
                j_with_shared_inp = await app[JOBS].enqueue_prompt(
                    _sample_prompt(text="uses shared default input", image_name=shared_name),
                    profile_id="tiny",
                    project_id="default",
                    input_asset_ids=[shared_inp_id],
                )
                app[DB_KEY].update_job_status(j_with_shared_inp["id"], "completed")
                orig_commit = app[DB_KEY].commit_jobs_move_transaction

                def _fail_commit(**_kw):
                    raise sqlite3.OperationalError("simulated move commit failure")

                app[DB_KEY].commit_jobs_move_transaction = _fail_commit  # type: ignore[method-assign]
                try:
                    with pytest.raises(sqlite3.OperationalError):
                        await app[JOBS].move_jobs_to_project(
                            [j_with_shared_inp["id"]], open2_id, session_key="test-skey"
                        )
                finally:
                    app[DB_KEY].commit_jobs_move_transaction = orig_commit  # type: ignore[method-assign]

                async with sess_a.get(f"{base}/_gate/archive/assets/{shared_inp_id}") as r:
                    assert r.status == 200
                    assert await r.read() == REAL_PNG
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_background_batch_move_direct_thumb_reuse_stop_partial_and_vault_rekey(
    tmp_path: Path, monkeypatch
) -> None:
    import gate.queue as queue_mod

    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        backend.process_delay = 0.005
        app = _build_ready_gate(tmp_path, backend.base_url)
        server = TestServer(app)
        await server.start_server()
        try:
            await _force_ready(app, backend.base_url)
            base = f"http://127.0.0.1:{server.port}"
            async with (
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_a,
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_b,
            ):
                # 1. Generate 8 completed artworks in `default` (each has plaintext PNG + .webp thumbnail)
                job_ids: list[str] = []
                for idx in range(8):
                    async with sess_a.post(
                        f"{base}/prompt",
                        json={"prompt": _sample_prompt(text=f"batch artwork #{idx}")},
                    ) as r:
                        assert r.status == 200
                        job_ids.append((await r.json())["job_id"])
                for jid in job_ids:
                    await _wait_for(lambda j=jid: (app[DB_KEY].get_job(j) or {}).get("status") == "completed")

                # Create two independent high-security vault projects
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "高安全库一", "mode": "vault", "secret": "vault-one-111", "set_active": False},
                ) as r:
                    assert r.status == 201
                    v1_id = (await r.json())["project"]["id"]

                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "高安全库二", "mode": "vault", "secret": "vault-two-222", "set_active": False},
                ) as r:
                    assert r.status == 201
                    v2_id = (await r.json())["project"]["id"]

                # 2. Forbid `save_thumbnail` re-decoding during move: existing .webp thumbnails MUST be reused directly!
                orig_save_thumb = queue_mod.save_thumbnail

                def _forbid_redecode(*_a, **_kw):
                    raise AssertionError("Batch move must reuse existing thumbnail bytes instead of re-decoding!")

                monkeypatch.setattr(queue_mod, "save_thumbnail", _forbid_redecode)

                # Move all 8 items in background: `default (open) -> v1 (vault)`
                async with sess_a.post(
                    f"{base}/_gate/jobs/move",
                    json={"job_ids": job_ids, "target_project_id": v1_id, "background": True},
                ) as r:
                    assert r.status in (200, 202)
                    mv_start = await r.json()
                    assert mv_start["background"] is True

                # Unauthorized sess_b MUST NOT see sess_a's move task details
                async with sess_b.get(f"{base}/_gate/jobs/move/status") as r:
                    assert r.status == 200
                    assert (await r.json())["task"] is None

                await _wait_for(
                    lambda: (app[JOBS]._move_state or {}).get("status") == "completed"
                )
                assert app[DB_KEY].count_jobs(project_id="default") == 0
                assert app[DB_KEY].count_jobs(project_id=v1_id) == 8

                # Move `v1 (vault) -> v2 (vault)` (streaming decrypt with key 1 + re-encrypt with key 2)
                async with sess_a.post(
                    f"{base}/_gate/jobs/move",
                    json={"job_ids": job_ids, "target_project_id": v2_id, "background": True},
                ) as r:
                    assert r.status in (200, 202)
                await _wait_for(
                    lambda: (app[JOBS]._move_state or {}).get("status") == "completed"
                )
                assert app[DB_KEY].count_jobs(project_id=v1_id) == 0
                assert app[DB_KEY].count_jobs(project_id=v2_id) == 8

                # Move `v2 (vault) -> default (open)` (streaming decrypt back to plaintext PNG + .webp)
                async with sess_a.post(
                    f"{base}/_gate/jobs/move",
                    json={"job_ids": job_ids, "target_project_id": "default", "background": True},
                ) as r:
                    assert r.status in (200, 202)
                await _wait_for(
                    lambda: (app[JOBS]._move_state or {}).get("status") == "completed"
                )
                assert app[DB_KEY].count_jobs(project_id="default") == 8
                j0 = await (await sess_a.get(f"{base}/_gate/jobs/{job_ids[0]}")).json()
                assert j0["prompt_text"] == "batch artwork #0"
                out0_id = j0["outputs"][0]["id"]
                assert await (await sess_a.get(f"{base}/_gate/archive/assets/{out0_id}")).read() == REAL_PNG
                t_bytes = await (await sess_a.get(f"{base}/_gate/archive/thumbs/{out0_id}")).read()
                assert t_bytes[:4] == b"RIFF" and t_bytes[8:12] == b"WEBP"

                # 3. Partial failure resilience: delete 1 underlying output file, move 4 items -> 3 moved, 1 recorded in failures
                victim_job = app[DB_KEY].get_job(job_ids[1])
                assert victim_job is not None
                victim_skey = victim_job["outputs"][0]["storage_key"]
                await app[STORE].delete_blob(victim_skey)

                async with sess_a.post(
                    f"{base}/_gate/jobs/move",
                    json={"job_ids": job_ids[:4], "target_project_id": v1_id, "background": True},
                ) as r:
                    assert r.status in (200, 202)
                await _wait_for(
                    lambda: (app[JOBS]._move_state or {}).get("status") == "partial"
                )
                async with sess_a.get(f"{base}/_gate/jobs/move/status") as r:
                    st_partial = (await r.json())["task"]
                    assert st_partial["moved"] == 3
                    assert st_partial["failed"] == 1
                    assert st_partial["failures"][0]["job_id"] == job_ids[1]
                    assert "缺失" in st_partial["failures"][0]["reason"]
                assert (app[DB_KEY].get_job(job_ids[1]) or {})["project_id"] == "default"

                # 4. Mid-batch Lock + Cancel (`停止`): remaining 4 valid items (`job_ids[4:]`), pause after 2nd item
                orig_single = app[JOBS]._move_single_job_atomic
                moved_so_far = 0
                pause_gate = asyncio.Event()
                paused_at_two = asyncio.Event()

                async def _paced_single(*a, **kw):
                    nonlocal moved_so_far
                    res_ok = await orig_single(*a, **kw)
                    moved_so_far += 1
                    if moved_so_far == 2:
                        paused_at_two.set()
                        await pause_gate.wait()
                    return res_ok

                monkeypatch.setattr(app[JOBS], "_move_single_job_atomic", _paced_single)
                dek_buf_v2 = app[VAULT]._vault_deks[v2_id]

                async with sess_a.post(
                    f"{base}/_gate/jobs/move",
                    json={"job_ids": job_ids[4:], "target_project_id": v2_id, "background": True},
                ) as r:
                    assert r.status == 202
                await asyncio.wait_for(paused_at_two.wait(), timeout=5.0)

                # Lock v2 mid-move -> read access immediately 423, DEK kept in custody until move stops
                async with sess_a.post(f"{base}/_gate/projects/{v2_id}/lock", json={}) as r:
                    assert r.status == 200
                    assert (await r.json())["key_wiped"] is False
                async with sess_a.get(f"{base}/_gate/jobs?project_id={v2_id}") as r:
                    assert r.status == 423

                # Concurrent retry or delete on a job queued in the active batch move MUST return 409!
                async with sess_a.post(f"{base}/_gate/jobs/{job_ids[6]}/retry", json={}) as r:
                    assert r.status == 409
                async with sess_a.delete(f"{base}/_gate/jobs/{job_ids[6]}") as r:
                    assert r.status == 409

                # Click Stop (`POST /_gate/jobs/move/cancel`) & release gate
                async with sess_a.post(f"{base}/_gate/jobs/move/cancel", json={}) as r:
                    assert r.status == 200
                    assert (await r.json())["task"]["cancel_requested"] is True
                pause_gate.set()

                await _wait_for(
                    lambda: (app[JOBS]._move_state or {}).get("status") == "stopped"
                )
                assert app[DB_KEY].count_jobs(project_id=v2_id) == 2
                assert app[DB_KEY].count_jobs(project_id="default") == 3  # 1 broken + 2 unmoved
                # Immediately after stopped, v2's DEK bytearray MUST be zero-wiped in RAM!
                assert bytes(dek_buf_v2) == b"\x00" * 32
                assert v2_id not in app[VAULT]._vault_deks

                # 5. Multi-slot duplicate input asset_id on a single job MUST deduplicate cleanly without orphan rows/files!
                monkeypatch.setattr(app[JOBS], "_move_single_job_atomic", orig_single)
                monkeypatch.setattr(queue_mod, "save_thumbnail", orig_save_thumb)
                inp_ast = await app[JOBS].store_input_bytes("dual_slot.png", REAL_PNG, mime="image/png", project_id="default")
                monkeypatch.setattr(queue_mod, "save_thumbnail", _forbid_redecode)
                dual_job = app[DB_KEY].create_job(
                    client_prompt_id=str(uuid.uuid4()),
                    profile_id="tiny",
                    prompt_json=_sample_prompt(text="dual slot same input", image_name="dual_slot.png"),
                    project_id="default",
                    status="completed",
                )
                app[DB_KEY].link_job_asset(dual_job["id"], inp_ast["id"], "input", node_id="10", field_name="image", idx=0)
                app[DB_KEY].link_job_asset(dual_job["id"], inp_ast["id"], "input", node_id="11", field_name="mask", idx=1)

                with sqlite3.connect(tmp_path / "state" / "gate.db") as conn:
                    before_assets_cnt = conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
                async with sess_a.post(
                    f"{base}/_gate/jobs/move",
                    json={"job_ids": [dual_job["id"]], "target_project_id": v1_id, "background": False},
                ) as r:
                    assert r.status == 200
                    assert (await r.json())["moved"] == 1
                with sqlite3.connect(tmp_path / "state" / "gate.db") as conn:
                    after_assets_cnt = conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
                assert after_assets_cnt == before_assets_cnt
                enc_inp_files = list((tmp_path / "archive" / "inputs").rglob("*.enc"))
                assert len(enc_inp_files) == 1
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_private_gpu_task_gate_blocks_other_browsers_ws_and_masks_locked_counts(tmp_path: Path) -> None:
    import json as _json
    import re as _re

    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        server = TestServer(app)
        await server.start_server()
        try:
            await _force_ready(app, backend.base_url)
            app[SESSION].active_accelerator = "L4"
            app[SESSION].publish_runtime_log("comfyui", "sensitive runtime stdout line")
            base = f"http://127.0.0.1:{server.port}"
            async with (
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_a,
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_b,
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess_c,
            ):
                # 1. While Browser A is on `default` (open), Browser B enters freely (`private_task_gate` is None)
                async with sess_b.get(f"{base}/_gate/status") as r:
                    assert r.status == 200
                    assert (await r.json())["private_task_gate"] is None

                # Open a live WebSocket from Browser B before Browser A switches to private project
                ws_b = await sess_b.ws_connect(f"{base}/ws")
                assert (await ws_b.receive_json(timeout=3))["type"] == "status"
                assert not ws_b.closed

                # 2. Browser A creates & activates a private project while holding the GPU
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "私密持卡工作区", "mode": "vault", "secret": "gpu-gate-key-888", "set_active": True},
                ) as r:
                    assert r.status == 201
                    priv_id = (await r.json())["project"]["id"]

                # Browser B's already-open WebSocket MUST be closed immediately by the server!
                msg = await asyncio.wait_for(ws_b.receive(), timeout=3.0)
                assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED)
                await _wait_for(lambda: ws_b.closed)

                # 3. Browser B's `/_gate/status` and `/` shell HTML expose ONLY the lock gate (zero logs, zero project list)
                async with sess_b.get(f"{base}/_gate/status") as r:
                    assert r.status == 200
                    st_b = await r.json()
                    gate_b = st_b["private_task_gate"]
                    assert gate_b is not None and gate_b["locked"] is True
                    assert gate_b["project_id"] == priv_id
                    assert gate_b["project_name"] == "私密持卡工作区"
                    assert gate_b["project_mode"] == "vault"
                    assert gate_b["accelerator"] == "L4"
                    assert st_b["queue"] == {}
                    assert st_b["profile"] is None
                    assert st_b["queue_busy"] is False
                    assert st_b["can_stop"] is False
                    assert st_b["you"]["can_stop"] is False
                    assert st_b["you"]["can_wake"] is False

                async with sess_b.get(f"{base}/") as r:
                    assert r.status == 200
                    html_b = await r.text()
                    m = _re.search(r"window\.__INIT__\s*=\s*(\{.*?\});</script>", html_b, _re.S)
                    assert m is not None
                    init_obj = _json.loads(m.group(1))
                    assert init_obj["status"]["private_task_gate"]["locked"] is True
                    assert init_obj["logs"] == []
                    assert init_obj["total_logs"] == 0
                    assert init_obj["projects"]["projects"] == []
                    assert init_obj["profiles"]["profiles"] == []

                # 4. Browser B is strictly 423-blocked across ALL workspace, proxy, logs, and embed endpoints
                for blocked_get in (
                    f"{base}/?embed=1",
                    f"{base}/_gate/projects",
                    f"{base}/_gate/jobs",
                    f"{base}/_gate/jobs?progress_sync=1",
                    f"{base}/_gate/archive/library",
                    f"{base}/_gate/profiles",
                    f"{base}/history",
                    f"{base}/queue",
                    f"{base}/view?filename=any.png",
                ):
                    async with sess_b.get(blocked_get) as r:
                        assert r.status == 423, f"Expected 423 on {blocked_get}, got {r.status}"
                        assert (await r.json())["error"] == "private_task_locked"

                for blocked_post in (
                    f"{base}/_gate/logs/pull",
                    f"{base}/prompt",
                    f"{base}/_gate/stop",
                ):
                    async with sess_b.post(blocked_post, json={}) as r:
                        assert r.status == 423, f"Expected 423 on {blocked_post}, got {r.status}"

                # New WebSocket attempt from Browser B is rejected with HTTP 423 before upgrade
                with pytest.raises(aiohttp.WSServerHandshakeError) as ws_exc:
                    await sess_b.ws_connect(f"{base}/ws")
                assert ws_exc.value.status == 423

                # 5. Browser B wrong key -> 401; right key (`set_active=True`) -> 200 & enters private workspace!
                async with sess_b.post(
                    f"{base}/_gate/projects/{priv_id}/unlock",
                    json={"secret": "wrong-key", "set_active": True},
                ) as r:
                    assert r.status == 401

                async with sess_b.post(
                    f"{base}/_gate/projects/{priv_id}/unlock",
                    json={"secret": "gpu-gate-key-888", "set_active": True},
                ) as r:
                    assert r.status == 200
                    assert (await r.json())["active_project_id"] == priv_id

                async with sess_b.get(f"{base}/_gate/status") as r:
                    assert (await r.json())["private_task_gate"] is None
                async with sess_b.get(f"{base}/_gate/projects") as r:
                    assert r.status == 200

                # Meanwhile 3rd Browser C (`sess_c`) is STILL gated!
                async with sess_c.get(f"{base}/_gate/jobs") as r:
                    assert r.status == 423

                # 6. Insert a queued/interrupted job in `priv_id`, then switch both A and B back to `default`:
                #    - Browser C is immediately un-gated on `default`;
                #    - Locked `priv_id` reports `active_jobs == 0`, `total_jobs == 0`, `completed_jobs == 0`, `pinned_jobs == 0`!
                app[DB_KEY].create_job(
                    client_prompt_id=str(uuid.uuid4()),
                    profile_id="tiny",
                    prompt_json=_sample_prompt(text="interrupted secret job"),
                    project_id=priv_id,
                    status="interrupted",
                )
                for s_unlocked in (sess_a, sess_b):
                    async with s_unlocked.post(f"{base}/_gate/projects/active", json={"project_id": "default"}) as r:
                        assert r.status == 200

                async with sess_c.get(f"{base}/_gate/status") as r:
                    assert (await r.json())["private_task_gate"] is None
                async with sess_c.get(f"{base}/_gate/projects") as r:
                    assert r.status == 200
                    c_projs = (await r.json())["projects"]
                    priv_c = next(p for p in c_projs if p["id"] == priv_id)
                    assert priv_c["unlocked"] is False
                    assert priv_c["total_jobs"] == 0
                    assert priv_c["completed_jobs"] == 0
                    assert priv_c["active_jobs"] == 0
                    assert priv_c["pinned_jobs"] == 0

                # 7. Re-activate `priv_id` on sess_a, stop GPU, re-wake GPU on `default` via sess_c, then submit `/prompt`
                #    from sess_a (whose cookie is still `priv_id`) -> gate MUST immediately re-engage for `priv_id`!
                async with sess_a.post(f"{base}/_gate/projects/active", json={"project_id": priv_id}) as r:
                    assert r.status == 200
                async with sess_a.post(f"{base}/_gate/stop", json={}) as r:
                    assert r.status == 200
                await _wait_for(lambda: app[SESSION].machine.state == State.SLEEPING)

                async with sess_c.post(f"{base}/_gate/wake", json={"profile": "tiny"}) as r:
                    assert r.status in (200, 202)
                await _wait_for(lambda: app[SESSION].machine.state == State.READY)
                # Before sess_a acts, sess_c woke on `default`, so sess_c is NOT gated
                async with sess_c.get(f"{base}/_gate/status") as r:
                    assert (await r.json())["private_task_gate"] is None

                # Now sess_a submits a prompt in its still-active unlocked `priv_id` -> gate immediately re-engages!
                async with sess_a.post(f"{base}/prompt", json={"prompt": _sample_prompt(text="rebound private job")}) as r:
                    assert r.status == 200
                async with sess_c.get(f"{base}/_gate/status") as r:
                    re_gate = (await r.json())["private_task_gate"]
                    assert re_gate is not None and re_gate["locked"] is True and re_gate["project_id"] == priv_id
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_same_name_decoy_vaults_folding_dispatch_mutex_and_isolation(tmp_path: Path) -> None:
    """Same-name high-security vaults: unlimited count, distinct passphrases, single folded UI entry,
    password-based unlock dispatch, cross-session & in-flight mutual exclusion, unified rate limit,
    and isolated deletion.
    """
    async with FakeComfyBackend(output_bytes=REAL_PNG) as backend:
        app = _build_ready_gate(tmp_path, backend.base_url)
        await _force_ready(app, backend.base_url)
        server = TestServer(app)
        await server.start_server()
        try:
            base = str(server.make_url("/")).rstrip("/")
            jar_a = aiohttp.CookieJar(unsafe=True)
            jar_b = aiohttp.CookieJar(unsafe=True)
            async with (
                aiohttp.ClientSession(cookie_jar=jar_a) as sess_a,
                aiohttp.ClientSession(cookie_jar=jar_b) as sess_b,
            ):
                # 1. Create an open project & a passcode project; neither may share names with vault
                async with sess_a.post(f"{base}/_gate/projects", json={"name": "普通库", "mode": "open"}) as r:
                    assert r.status == 201
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "普通库", "mode": "vault", "secret": "vault-open-dup"},
                ) as r:
                    assert r.status == 400
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "密码库", "mode": "passcode", "secret": "1234", "set_active": False},
                ) as r:
                    assert r.status == 201
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "密码库", "mode": "vault", "secret": "vault-pc-dup"},
                ) as r:
                    assert r.status == 400

                # 2. Create primary vault "隐蔽库" (auto-unlocked and active in sess_a)
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "隐蔽库", "mode": "vault", "secret": "real-strong-key-999", "set_active": True},
                ) as r:
                    assert r.status == 201
                    v1_data = await r.json()
                    v1_id = v1_data["project"]["id"]
                    assert v1_data["project"]["unlocked"] is True
                    assert v1_data["active_project_id"] == v1_id

                # Cannot create open/passcode with same name as existing vault
                async with sess_a.post(f"{base}/_gate/projects", json={"name": "隐蔽库", "mode": "open"}) as r:
                    assert r.status == 400
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "隐蔽库", "mode": "passcode", "secret": "1234"},
                ) as r:
                    assert r.status == 400

                # Same name + same password must be rejected with generic duplicate-name error
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "隐蔽库", "mode": "vault", "secret": "real-strong-key-999"},
                ) as r:
                    assert r.status == 400
                    assert "同名" in (await r.json())["message"]

                # Submit a real job inside Vault 1 so we can verify data isolation later
                async with sess_a.post(
                    f"{base}/_gate/jobs",
                    json={"profile": "tiny", "prompt": _sample_prompt(text="vault1 secret prompt"), "project_id": v1_id},
                ) as r:
                    assert r.status in (200, 201, 202)
                    j1_resp = await r.json()
                    j1_id = j1_resp.get("id") or j1_resp.get("job_id")
                    assert j1_id
                await _wait_for(lambda: app[DB_KEY].get_job(j1_id)["status"] == "completed")

                # 3. Create decoy Vault 2 and 3rd Vault 3 with same name while Vault 1 is STILL unlocked:
                #    Creation succeeds, newly created siblings remain locked, Vault 1 stays active untouched!
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "隐蔽库", "mode": "vault", "secret": "decoy-123456", "set_active": True},
                ) as r:
                    assert r.status == 201
                    v2_data = await r.json()
                    v2_id = v2_data["project"]["id"]
                    assert v2_id != v1_id
                    assert v2_data["project"]["unlocked"] is False
                    assert v2_data["active_project_id"] == v1_id

                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "隐蔽库", "mode": "vault", "secret": "third-vault-777", "set_active": True},
                ) as r:
                    assert r.status == 201
                    v3_data = await r.json()
                    v3_id = v3_data["project"]["id"]
                    assert v3_id not in (v1_id, v2_id)
                    assert v3_data["project"]["unlocked"] is False
                    assert v3_data["active_project_id"] == v1_id

                # 4. List folding: sess_a sees ONLY 1 entry for "隐蔽库" (the unlocked v1)
                async with sess_a.get(f"{base}/_gate/projects?media=1") as r:
                    assert r.status == 200
                    projs_a = (await r.json())["projects"]
                    hidden_a = [p for p in projs_a if p["name"] == "隐蔽库"]
                    assert len(hidden_a) == 1
                    assert hidden_a[0]["id"] == v1_id
                    assert hidden_a[0]["unlocked"] is True
                    assert hidden_a[0]["completed_jobs"] == 1

                # 5. Cross-session mutex: sess_b cannot unlock v2 while v1 is active in sess_a!
                #    First switch sess_a active to default (keeping v1 unlocked) so GPU gate is off
                #    and sess_b can see the folded locked entry.
                async with sess_a.post(f"{base}/_gate/projects/active", json={"project_id": "default"}) as r:
                    assert r.status == 200
                async with sess_b.get(f"{base}/_gate/projects") as r:
                    assert r.status == 200
                    projs_b = (await r.json())["projects"]
                    hidden_b = [p for p in projs_b if p["name"] == "隐蔽库"]
                    assert len(hidden_b) == 1
                    folded_id = hidden_b[0]["id"]
                    assert hidden_b[0]["unlocked"] is False
                    assert hidden_b[0]["completed_jobs"] == 0

                # sess_b tries Vault 2's valid password while Vault 1 is unlocked in sess_a -> generic wrong-key 401
                async with sess_b.post(
                    f"{base}/_gate/projects/{folded_id}/unlock",
                    json={"secret": "decoy-123456", "set_active": True},
                ) as r:
                    assert r.status == 401
                    msg_b = (await r.json())["message"]
                    assert "密钥错误" in msg_b

                # 6. In-flight job mutex: lock v1 while it still has an in-flight job -> v2 STILL blocked
                app[VAULT].register_inflight_job(v1_id, "synthetic-inflight-1")
                async with sess_a.post(f"{base}/_gate/projects/{v1_id}/lock") as r:
                    assert r.status == 200
                    assert (await r.json())["key_wiped"] is False

                async with sess_b.post(
                    f"{base}/_gate/projects/{folded_id}/unlock",
                    json={"secret": "decoy-123456", "set_active": True},
                ) as r:
                    assert r.status == 401
                    assert "密钥错误" in (await r.json())["message"]

                # Release in-flight job -> v1 DEK is wiped -> now sess_b can unlock v2 via the folded entry!
                assert app[VAULT].release_inflight_job(v1_id, "synthetic-inflight-1") is True
                async with sess_b.post(
                    f"{base}/_gate/projects/{folded_id}/unlock",
                    json={"secret": "decoy-123456", "set_active": True},
                ) as r:
                    assert r.status == 200
                    u2 = await r.json()
                    assert u2["project"]["id"] == v2_id
                    assert u2["project"]["unlocked"] is True
                    assert u2["active_project_id"] == v2_id

                # Vault 2 has 0 jobs and cannot see Vault 1's job
                async with sess_b.get(f"{base}/_gate/jobs?project_id={v2_id}") as r:
                    assert r.status == 200
                    assert len((await r.json())["jobs"]) == 0
                async with sess_b.get(f"{base}/_gate/projects") as r:
                    hidden_b2 = [p for p in (await r.json())["projects"] if p["name"] == "隐蔽库"]
                    assert len(hidden_b2) == 1
                    assert hidden_b2[0]["id"] == v2_id
                    assert hidden_b2[0]["unlocked"] is True

                # 7. Delete decoy Vault 2 while unlocked -> Vault 1 & Vault 3 remain intact, list still shows 1 locked entry!
                async with sess_b.delete(f"{base}/_gate/projects/{v2_id}") as r:
                    assert r.status == 200
                    assert (await r.json())["deleted"] is True

                async with sess_b.get(f"{base}/_gate/projects") as r:
                    hidden_after_del = [p for p in (await r.json())["projects"] if p["name"] == "隐蔽库"]
                    assert len(hidden_after_del) == 1
                    assert hidden_after_del[0]["unlocked"] is False
                    rem_folded_id = hidden_after_del[0]["id"]

                # Unlock Vault 3 via password 3
                async with sess_b.post(
                    f"{base}/_gate/projects/{rem_folded_id}/unlock",
                    json={"secret": "third-vault-777", "set_active": True},
                ) as r:
                    assert r.status == 200
                    assert (await r.json())["project"]["id"] == v3_id
                async with sess_b.post(f"{base}/_gate/projects/{v3_id}/lock") as r:
                    assert r.status == 200

                # Unlock Vault 1 via password 1 -> original job is completely intact!
                async with sess_a.post(
                    f"{base}/_gate/projects/{rem_folded_id}/unlock",
                    json={"secret": "real-strong-key-999", "set_active": True},
                ) as r:
                    assert r.status == 200
                    assert (await r.json())["project"]["id"] == v1_id
                async with sess_a.get(f"{base}/_gate/jobs?project_id={v1_id}") as r:
                    assert r.status == 200
                    jobs_v1 = (await r.json())["jobs"]
                    assert len(jobs_v1) == 1
                    assert jobs_v1[0]["id"] == j1_id

                # Rename another vault into an occupied name must still be rejected,
                # while updating color with own unchanged name must succeed without leaking siblings.
                async with sess_a.patch(
                    f"{base}/_gate/projects/{v1_id}",
                    json={"name": "隐蔽库", "color": "#EF4444"},
                ) as r:
                    assert r.status == 200
                    assert (await r.json())["project"]["color"] == "#EF4444"
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "其他加密库", "mode": "vault", "secret": "other-vault-key", "set_active": False},
                ) as r:
                    assert r.status == 201
                    other_id = (await r.json())["project"]["id"]
                async with sess_a.patch(
                    f"{base}/_gate/projects/{other_id}",
                    json={"name": "隐蔽库"},
                ) as r:
                    assert r.status == 400

                # 8. Unified anti-brute-force rate limit across the same-name group
                async with sess_a.post(f"{base}/_gate/projects/{v1_id}/lock") as r:
                    assert r.status == 200
                for attempt in range(5):
                    async with sess_a.post(
                        f"{base}/_gate/projects/{rem_folded_id}/unlock",
                        json={"secret": f"wrong-pass-{attempt}", "set_active": True},
                    ) as r:
                        assert r.status == (429 if attempt == 4 else 401)
                # Even valid password 1 is now rate-limited (429)
                async with sess_a.post(
                    f"{base}/_gate/projects/{rem_folded_id}/unlock",
                    json={"secret": "real-strong-key-999", "set_active": True},
                ) as r:
                    assert r.status == 429

                # 9. Unicode case-folding consistency ("Café" vs "CAFÉ") & creation rate-limit anti-oracle
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "Café", "mode": "vault", "secret": "cafe-real-111", "set_active": True},
                ) as r:
                    assert r.status == 201
                    cafe1_id = (await r.json())["project"]["id"]
                async with sess_a.post(
                    f"{base}/_gate/projects",
                    json={"name": "CAFÉ", "mode": "vault", "secret": "cafe-decoy-222", "set_active": True},
                ) as r:
                    assert r.status == 201
                    cafe2_data = await r.json()
                    cafe2_id = cafe2_data["project"]["id"]
                    assert cafe2_data["project"]["unlocked"] is False
                # Only 1 folded entry for Café/CAFÉ
                async with sess_a.get(f"{base}/_gate/projects") as r:
                    cafe_entries = [p for p in (await r.json())["projects"] if p["name"].lower() == "café"]
                    assert len(cafe_entries) == 1
                    assert cafe_entries[0]["id"] == cafe1_id
                # Lock Café 1 and unlock Café 2 using Café 1's folded ID
                async with sess_a.post(f"{base}/_gate/projects/{cafe1_id}/lock") as r:
                    assert r.status == 200
                async with sess_a.post(
                    f"{base}/_gate/projects/{cafe1_id}/unlock",
                    json={"secret": "cafe-decoy-222", "set_active": True},
                ) as r:
                    assert r.status == 200
                    assert (await r.json())["project"]["id"] == cafe2_id

                # Creation password collision shares rate limiter (Creation 2 + 4 collisions = 5 probes -> 429)
                for attempt in range(4):
                    async with sess_a.post(
                        f"{base}/_gate/projects",
                        json={"name": "CAFÉ", "mode": "vault", "secret": "cafe-real-111"},
                    ) as r:
                        assert r.status == (429 if attempt == 3 else 400)

                # 10. Concurrent same-name vault creation must never enable both simultaneously
                async with sess_a.post(f"{base}/_gate/projects/{cafe2_id}/lock") as r:
                    assert r.status == 200
                async def _create_concurrent(secret: str):
                    async with sess_b.post(
                        f"{base}/_gate/projects",
                        json={"name": "并发库", "mode": "vault", "secret": secret, "set_active": True},
                    ) as r:
                        return r.status, await r.json()

                (st1, d1), (st2, d2) = await asyncio.gather(
                    _create_concurrent("concurrent-key-aaa"),
                    _create_concurrent("concurrent-key-bbb"),
                )
                assert st1 == 201 and st2 == 201
                assert (d1["project"]["unlocked"] is True) ^ (d2["project"]["unlocked"] is True)

                # Concurrent identical passphrase creation must allow only 1
                (st3, _), (st4, _) = await asyncio.gather(
                    _create_concurrent("same-race-key-999"),
                    _create_concurrent("same-race-key-999"),
                )
                assert sorted([st3, st4]) == [201, 400]
        finally:
            await server.close()

