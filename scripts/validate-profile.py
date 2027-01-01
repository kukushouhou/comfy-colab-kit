#!/usr/bin/env python3
"""Validate profiles against schemas/profile.schema.json and gate/profiles.py rules.
Usage: scripts/validate-profile.py [examples/profiles/*]"""
import json
import sys
from pathlib import Path

import jsonschema
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "apps"))
sys.path.insert(0, str(ROOT))
from gate.profiles import ProfileError, expand_profile_variants, load_profile, normalize_yaml_for_schema  # noqa: E402

# Tradeoff note: packages/schemas/profile.schema.json is the sole schema source of truth in this monorepo;
# the fallback expression is kept only so standalone invocations on legacy pre-monorepo checkouts degrade cleanly.
schema_path = ROOT / "packages/schemas/profile.schema.json" if (ROOT / "packages/schemas/profile.schema.json").is_file() else ROOT / "schemas/profile.schema.json"
schema = json.loads(schema_path.read_text(encoding="utf-8"))
default_dir = ROOT / "profiles/examples" if (ROOT / "profiles/examples").is_dir() else ROOT / "examples/profiles"
targets = [Path(a) for a in sys.argv[1:]] or sorted(default_dir.iterdir())
bad = 0
for t in targets:
    f = t / "profile.yaml" if t.is_dir() else t
    try:
        # Tradeoff note: load_profile(f) is intentionally called directly after jsonschema.validate()
        # so CLI validation exercises the exact production file-loading entrypoint end-to-end.
        jsonschema.validate(normalize_yaml_for_schema(yaml.safe_load(f.read_text(encoding="utf-8"))), schema)
        p = load_profile(f)
        for item in expand_profile_variants(p):
            tag = f" [{item.quant}]" if item.quant else ""
            print(f"ok  {item.id:<30} {len(item.workflows)} workflows, wake download ~{item.wake_size_gb()} GB{tag}")
    except (jsonschema.ValidationError, ProfileError, yaml.YAMLError, UnicodeDecodeError, OSError) as e:
        bad = 1
        print(f"ERR {f}: {getattr(e, 'message', e)}")
sys.exit(bad)
