import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_app_synthesises_the_four_stacks(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CDK_")}
    subprocess.run(
        [sys.executable, "app.py"],
        cwd=ROOT,
        env={**env, "CDK_OUTDIR": str(tmp_path)},
        check=True,
        timeout=120,
    )

    manifest = json.loads((tmp_path / "manifest.json").read_text())
    stacks = {
        name for name, a in manifest["artifacts"].items() if a["type"] == "aws:cloudformation:stack"
    }
    assert stacks == {"ReServed-Network", "ReServed-Data", "ReServed-Api", "ReServed-Worker"}
