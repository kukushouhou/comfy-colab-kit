"""Container bootstrap entrypoint for NAS / single-YAML deployments.

Supports two execution modes seamlessly:
1. Default non-root (`USER gate`, uid 10001): ensures writable subdirectories
   and materializes any `INIT_*` secret env vars before starting `gate.app`.
2. Root bootstrap (`user: "0:0"` on Synology / NAS bind mounts): initializes
   `/data` subdirectories and `0600` secret files, fixes ownership to
   `10001:10001`, drops root privileges, and starts `gate.app`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import MutableMapping

DEFAULT_UID = 10001
DEFAULT_GID = 10001


def _resolve_data_root(env: MutableMapping[str, str]) -> Path:
    explicit = (env.get("DATA_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    state_dir = (env.get("STATE_DIR") or "").strip()
    if state_dir:
        return Path(state_dir).resolve().parent
    if os.path.isdir("/data"):
        return Path("/data")
    return Path("./data")


def _write_secret_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    if not hasattr(os, "chown") or not root.exists():
        return
    try:
        os.chown(root, uid, gid)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            target = os.path.join(dirpath, name)
            try:
                os.chown(target, uid, gid, follow_symlinks=False)
            except OSError:
                pass


def bootstrap_env(env: MutableMapping[str, str] | None = None, *, drop_privs: bool = True) -> Path:
    """Prepare `/data` directories, materialize `INIT_*` secrets, and optionally drop root."""
    target_env = os.environ if env is None else env
    data_root = _resolve_data_root(target_env)

    for sub in ("state", "colab-cli", "home", "secrets", "archive", "thumbs"):
        try:
            (data_root / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    if target_env.get("PYTHON_KEYRING_BACKEND") == "file_keyring.FileKeyring":
        target_env["PYTHON_KEYRING_BACKEND"] = "gate.file_keyring.FileKeyring"
    target_env.setdefault("PYTHON_KEYRING_BACKEND", "gate.file_keyring.FileKeyring")

    secrets_dir = data_root / "secrets"

    tunnel_tok = target_env.pop("INIT_CF_TUNNEL_TOKEN", "").strip()
    if tunnel_tok:
        dst = Path(target_env.get("CF_TUNNEL_TOKEN_FILE") or (secrets_dir / "colab_tunnel_token"))
        _write_secret_file(dst, tunnel_tok + "\n")
        target_env["CF_TUNNEL_TOKEN_FILE"] = str(dst)

    cf_id = target_env.pop("INIT_CF_SERVICE_ID", "").strip()
    cf_sec = target_env.pop("INIT_CF_SERVICE_SECRET", "").strip()
    if cf_id and cf_sec:
        dst = Path(target_env.get("CF_SERVICE_TOKEN_FILE") or (secrets_dir / "cf_service.json"))
        _write_secret_file(dst, json.dumps({"client_id": cf_id, "client_secret": cf_sec}) + "\n")
        target_env["CF_SERVICE_TOKEN_FILE"] = str(dst)

    hf_tok = target_env.pop("INIT_HF_TOKEN", "").strip()
    if hf_tok:
        dst = Path(target_env.get("HF_TOKEN_FILE") or (secrets_dir / "hf_token"))
        _write_secret_file(dst, hf_tok + "\n")
        target_env["HF_TOKEN_FILE"] = str(dst)

    agent_tok = target_env.pop("INIT_AGENT_TOKEN", "").strip()
    if agent_tok:
        dst = Path(target_env.get("AGENT_TOKEN_FILE") or (secrets_dir / "agent_token"))
        _write_secret_file(dst, agent_tok + "\n")
        target_env["AGENT_TOKEN_FILE"] = str(dst)

    if drop_privs and hasattr(os, "getuid") and os.getuid() == 0:
        uid = int(target_env.get("GATE_UID") or DEFAULT_UID)
        gid = int(target_env.get("GATE_GID") or DEFAULT_GID)
        _chown_tree(data_root, uid, gid)
        os.setgid(gid)
        os.setuid(uid)

    return data_root


def main() -> None:
    bootstrap_env()
    if len(sys.argv) > 1:
        os.execvp(sys.argv[1], sys.argv[1:])
    from .app import main as app_main

    app_main()


if __name__ == "__main__":
    main()
