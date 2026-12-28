"""Run the installed Studio and Comfy bridge against the real profile summaries, offline."""
import json
from pathlib import Path
import shutil
import subprocess

from gate.profiles import load_profile


ROOT = Path(__file__).resolve().parents[1]


def test_hunyuan_studio_workflow_switches_and_native_edits():
    profile = load_profile(ROOT / "profiles/examples/hunyuan-video")
    summaries = [p.summary() for p in [profile, *profile.variants]]
    result = subprocess.run(
        [shutil.which("node") or "node", "tests/hunyuan_studio.cjs"],
        cwd=ROOT, input=json.dumps(summaries), text=True, capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "HY15_STUDIO_OK" in result.stdout
