"""Drive the real H3 Studio and overlay with an offline ComfyUI stand-in."""

import json
from pathlib import Path
import shutil
import subprocess

from gate.profiles import load_profile


ROOT = Path(__file__).resolve().parents[1]


def test_h3_studio_controls_and_native_bridge():
    summaries = [
        load_profile(ROOT / "profiles/examples" / f"minimax-h3-{kind}").summary()
        for kind in ("video", "image")
    ]
    result = subprocess.run(
        [shutil.which("node") or "node", "tests/h3_studio.cjs"], cwd=ROOT, input=json.dumps(summaries),
        text=True, capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "H3_STUDIO_OK" in result.stdout
