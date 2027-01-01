"""Regression tests for mobile/portrait/landscape popovers, cascade menus and modals."""
from pathlib import Path
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def test_mobile_popovers_layout_and_interactions():
    result = subprocess.run(
        [shutil.which("node") or "node", "tests/mobile_popovers.cjs"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "MOBILE_POPOVERS_OK" in result.stdout
