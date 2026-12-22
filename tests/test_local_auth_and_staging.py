import asyncio
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gate.app import DB_KEY, JOBS, SESSION, STORE, build_app
from gate.config import Settings
from gate.profiles import load_profile
from gate.state import State
from tests.fakes import FakeColab

ROOT = Path(__file__).resolve().parent.parent


def _tiny_profiles():
    return {
        "tiny": load_profile(ROOT / "tests/fixtures/profiles/tiny"),
        "minimax-h3-image": load_profile(ROOT / "profiles/examples/minimax-h3-image"),
    }


async def test_local_auth_setup_login_bruteforce_password_rotation_and_agent_token(tmp_path):
    s = Settings.from_env({
        "AUTH_MODE": "local",
        "STATE_DIR": str(tmp_path / "state"),
        "DEFAULT_PROFILE": "tiny",
    })
    assert s.auth_mode == "local"
    assert not s.auth_disabled

    app = build_app(s, FakeColab(), _tiny_profiles(), run_background=False, run_dispatcher=False)
    c1 = TestClient(TestServer(app))
    await c1.start_server()
    c2 = TestClient(c1.server)
    try:
        # 1. Uninitialized status -> GET / redirects 302 to /login, API returns 401 setup_required
        r_html = await c1.get("/", headers={"Accept": "text/html"}, allow_redirects=False)
        assert r_html.status == 302
        assert r_html.headers["Location"] == "/login"

        r_api = await c1.get("/_gate/status")
        assert r_api.status == 401
        assert (await r_api.json())["error"] == "setup_required"

        st_auth = await (await c1.get("/_gate/auth/status")).json()
        assert st_auth == {"auth_mode": "local", "installed": False}

        # 2. Setup administrator account (validation + one-shot permanence)
        r_short = await c1.post("/_gate/auth/setup", json={"username": "admin", "password": "123"})
        assert r_short.status == 400

        r_setup = await c1.post("/_gate/auth/setup", json={"username": "admin", "password": "Password123!"})
        assert r_setup.status == 200
        assert (await r_setup.json())["username"] == "admin"
        assert "kit_session" in c1.session.cookie_jar.filter_cookies(c1.make_url("/"))

        # Second setup attempt must permanently return 403 already_installed
        r_setup2 = await c2.post("/_gate/auth/setup", json={"username": "hacker", "password": "Password999!"})
        assert r_setup2.status == 403
        assert (await r_setup2.json())["error"] == "already_installed"

        # 3. Authenticated access & agent token creation in local mode
        r_st = await c1.get("/_gate/status")
        assert r_st.status == 200
        st_body = await r_st.json()
        assert st_body["you"]["email"] == "admin"
        assert st_body["you"]["owner"] is True
        assert st_body["you"]["auth_mode"] == "local"

        r_tok = await c1.post("/api/agent-tokens", json={"name": "test-cli", "force": True})
        assert r_tok.status == 200
        bearer_tok = (await r_tok.json())["token"]

        # 4. Device 2 login + password rotation invalidates Device 2 while keeping Device 1 & Bearer token alive
        r_login2 = await c2.post("/_gate/auth/login", json={"username": "admin", "password": "Password123!"})
        assert r_login2.status == 200
        assert (await c2.get("/_gate/status")).status == 200

        r_pw = await c1.post("/_gate/auth/password", json={
            "old_password": "Password123!",
            "new_password": "NewPassword456!",
        })
        assert r_pw.status == 200

        # Device 1 stays logged in, Device 2 is immediately kicked out (401 login_required)
        assert (await c1.get("/_gate/status")).status == 200
        r_c2_after = await c2.get("/_gate/status")
        assert r_c2_after.status == 401
        assert (await r_c2_after.json())["error"] == "login_required"

        # Agent Bearer token still works without cookie
        r_agent = await c2.get("/_gate/status", headers={"Authorization": f"Bearer {bearer_tok}"})
        assert r_agent.status == 200

        # 5. Logout & 5-attempt brute-force lock
        await c1.post("/_gate/auth/logout")
        assert (await c1.get("/_gate/status")).status == 401

        for attempt in range(4):
            rf = await c2.post("/_gate/auth/login", json={"username": "admin", "password": "WrongPassword!"})
            assert rf.status == 401
        rf5 = await c2.post("/_gate/auth/login", json={"username": "admin", "password": "WrongPassword!"})
        assert rf5.status == 429
        assert (await rf5.json())["error"] == "too_many_attempts"

        # Locked IP is rejected even with right password until limiter window expires
        rf_locked = await c2.post("/_gate/auth/login", json={"username": "admin", "password": "NewPassword456!"})
        assert rf_locked.status == 429
    finally:
        await c2.close()
        await c1.close()


async def test_zero_upload_archive_stage_input_and_output_rehydration(tmp_path):
    uploaded_to_backend: list[tuple[str, bytes]] = []

    async def fake_upload_image(request: web.Request) -> web.Response:
        reader = await request.multipart()
        fname = ""
        raw = b""
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "image":
                fname = part.filename or ""
                raw = await part.read()
        uploaded_to_backend.append((fname, raw))
        return web.json_response({"name": fname, "subfolder": "", "type": "input"})

    backend_app = web.Application()
    backend_app.router.add_post("/upload/image", fake_upload_image)
    backend_srv = TestServer(backend_app)
    await backend_srv.start_server()

    try:
        s = Settings.from_env({
            "AUTH_DISABLED": "true",
            "STATE_DIR": str(tmp_path / "state"),
            "COLAB_TUNNEL_HOST": f"http://127.0.0.1:{backend_srv.port}",
            "DEFAULT_PROFILE": "minimax-h3-image",
        })
        app = build_app(s, FakeColab(), _tiny_profiles(), run_background=False, run_dispatcher=False)
        c = TestClient(TestServer(app))
        await c.start_server()
        try:
            # Store a synthetic generated output PNG directly in ArchiveStore + GateDB
            png_bytes = b"\x89PNG\r\n\x1a\nfake_highres_4mp_output_payload"
            store = app[STORE]
            db = app[DB_KEY]

            async def _one_chunk():
                yield png_bytes

            blob = await store.put_output_stream(
                "minimax-h3-image", "2026-12", "job_test_1", "ComfyUI_00001_.png", _one_chunk(), len(png_bytes), "image/png"
            )
            out_asset = db.add_output_asset(
                sha256=blob.sha256,
                filename="ComfyUI_00001_.png",
                mime="image/png",
                size_bytes=len(png_bytes),
                storage_backend=blob.storage_backend,
                storage_key=blob.storage_key,
                remote_id=blob.remote_id,
            )

            # Asset library endpoint lists the archived output
            lib_res = await (await c.get("/_gate/archive/library")).json()
            assert any(a["id"] == out_asset["id"] for a in lib_res["assets"])

            # Put session in READY state and call stage_input with 0 image bytes from client
            app[SESSION].machine.to(State.ALLOCATING)
            app[SESSION].machine.to(State.INSTALLING)
            app[SESSION].machine.to(State.READY)

            st_resp = await c.post(f"/_gate/archive/assets/{out_asset['id']}/stage_input")
            assert st_resp.status == 200
            st_json = await st_resp.json()
            staged_name = st_json["name"]
            assert staged_name.startswith(f"ref_{blob.sha256[:10]}_")

            # Wait briefly for background server-to-VM staging task to complete
            for _ in range(50):
                if uploaded_to_backend:
                    break
                await asyncio.sleep(0.02)
            assert len(uploaded_to_backend) == 1
            assert uploaded_to_backend[0] == (staged_name, png_bytes)

            # Simulate VM restart clearing _vm_uploaded_files, then verify _rehydrate_inputs re-uploads output asset!
            jm = app[JOBS]
            jm._vm_uploaded_files.clear()
            uploaded_to_backend.clear()

            prompt_graph = {"45": {"class_type": "LoadImage", "inputs": {"image": staged_name}}}
            job = await jm.enqueue_prompt(prompt_graph, profile_id="minimax-h3-image", workflow_id="h3-edit")
            assert len(job["inputs"]) == 1
            assert job["inputs"][0]["id"] == out_asset["id"]

            ok, retryable, err_msg = await jm._rehydrate_inputs(job, prompt_graph)
            assert ok is True, err_msg
            assert len(uploaded_to_backend) == 1
            assert uploaded_to_backend[0] == (staged_name, png_bytes)
        finally:
            await c.close()
    finally:
        await backend_srv.close()
