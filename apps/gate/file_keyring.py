"""Persistent file-backed keyring backend for headless containers.

`google-colab-cli >= 0.8.0` stores its OAuth credentials exclusively through
`keyring` rather than writing token files to `XDG_CONFIG_HOME`. Headless Linux
containers have no SecretService/D-Bus daemon, so `FileKeyring` persists tokens
atomically with `0600` permissions under `$COLAB_TOKEN_DIR/keyring.json`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

try:
    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError
except ImportError:  # pragma: no cover - local dev environments without keyring installed

    class KeyringBackend:  # type: ignore[no-redef]
        pass

    class PasswordDeleteError(Exception):  # type: ignore[no-redef]
        pass


def resolve_keyring_path(env: dict[str, str] | None = None) -> Path:
    src = os.environ if env is None else env
    explicit = (src.get("COLAB_KEYRING_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    token_dir = (src.get("COLAB_TOKEN_DIR") or src.get("XDG_CONFIG_HOME") or "").strip()
    if token_dir:
        return Path(token_dir) / "keyring.json"
    if os.path.isdir("/data"):
        return Path("/data/colab-cli/keyring.json")
    return Path("./data/colab-cli/keyring.json")


class FileKeyring(KeyringBackend):
    """Atomic JSON file keyring compatible with `/data/colab-cli/keyring.json`."""

    priority = 10.0

    def __init__(self, path: str | Path | None = None) -> None:
        super().__init__()
        self._explicit_path = Path(path) if path is not None else None

    @property
    def file_path(self) -> Path:
        return self._explicit_path or resolve_keyring_path()

    def _load(self) -> dict[str, str]:
        p = self.file_path
        if not p.is_file():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:  # noqa: BLE001
            return {}
        return {}

    def _save(self, data: dict[str, str]) -> None:
        p = self.file_path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, p)

    def get_password(self, service: str, username: str) -> str | None:
        return self._load().get(f"{service}:{username}")

    def set_password(self, service: str, username: str, password: str) -> None:
        data = self._load()
        data[f"{service}:{username}"] = password
        self._save(data)

    def delete_password(self, service: str, username: str) -> None:
        data = self._load()
        key = f"{service}:{username}"
        if key not in data:
            raise PasswordDeleteError("password not found")
        del data[key]
        self._save(data)
