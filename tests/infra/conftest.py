import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from aws_cdk.assertions import Template

ROOT = Path(__file__).resolve().parents[2]


def synth(outdir: Path, context: dict | None = None, **run_options) -> dict[str, Template]:
    """Synthesise the real app and load every stack's template."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CDK_")}
    if context:
        env["CDK_CONTEXT_JSON"] = json.dumps(context)
    subprocess.run(
        [sys.executable, "app.py"],
        cwd=ROOT,
        env={**env, "CDK_OUTDIR": str(outdir)},
        check=True,
        timeout=120,
        text=True,
        **run_options,
    )
    return {
        path.name.removesuffix(".template.json"): Template.from_json(json.loads(path.read_text()))
        for path in outdir.glob("*.template.json")
    }


@pytest.fixture(scope="session")
def templates(tmp_path_factory) -> dict[str, Template]:
    """The sandbox shape the README deploys: with the smoke-test client."""
    return synth(tmp_path_factory.mktemp("cdk.out"), {"smokeTestClient": True})


@pytest.fixture(scope="session")
def templates_without_smoke_client(tmp_path_factory) -> dict[str, Template]:
    """The default shape: no context."""
    return synth(tmp_path_factory.mktemp("cdk.out"))
