# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Ivan Pinatti
"""Run the pin-only composite action's own script, as a runner would.

The script is read out of `pin-only/action.yml` and run with bash, with the
environment a runner gives a composite step, so what is tested is the text
that ships rather than a copy of it.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = "examples/rsync-crypt.yml"


def _script() -> str:
    action = yaml.safe_load((ROOT / "pin-only" / "action.yml").read_text())
    (step,) = action["runs"]["steps"]
    return step["run"]


def _run(tmp_path: Path, diff: str) -> tuple[subprocess.CompletedProcess, str]:
    output = tmp_path / "github-output"
    output.touch()
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_ACTION_PATH": str(ROOT / "pin-only"),
        "GITHUB_OUTPUT": str(output),
        "PIN_ONLY_DIFF": str(FIXTURES / diff),
        "PIN_ONLY_CONFIG": CONFIG,
        "PIN_ONLY_REPO_ROOT": str(ROOT),
        "PIN_ONLY_ALLOWED_PATHS": "",
        "PIN_ONLY_GRAMMARS": "",
        "PIN_ONLY_IMAGE_AGE": "false",
    }
    # S603, S607: bash runs this repository's own action script, with
    # inputs from this test.
    result = subprocess.run(
        ["bash", "-c", _script()],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text()


def _verdict(diff: str) -> str:
    # S603: this interpreter and this repository's library.
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "src" / "pin_only.py"),
            "--config",
            str(ROOT / CONFIG),
            "--repo-root",
            str(ROOT),
        ],
        input=(FIXTURES / diff).read_text(),
        capture_output=True,
        text=True,
        check=False,
    ).stdout


@pytest.mark.parametrize(
    ("diff", "status", "verdict"),
    [("rev-bump.diff", 0, "pin-only"), ("outside-allowlist.diff", 1, "refused")],
    ids=["accepted", "refused"],
)
def test_composite_verdict_brackets_full_output(tmp_path, diff, status, verdict):
    result, outputs = _run(tmp_path, diff)

    # The whole verdict is logged, between a stop and its matching resume,
    # with a token the diff cannot know.
    full = _verdict(diff)
    match = re.fullmatch(
        r"::stop-commands::([0-9a-f]{32})\n(.*)::\1::\n", result.stdout, re.DOTALL
    )
    assert match, result.stdout
    assert match.group(2) == full
    assert full.strip()

    assert result.returncode == status, result.stderr
    first = full.splitlines()[0][:140]
    assert outputs == f"verdict={verdict}\nsummary={first}\n"


def test_composite_tokens_differ_between_runs(tmp_path):
    first, _ = _run(tmp_path, "rev-bump.diff")
    second, _ = _run(tmp_path, "rev-bump.diff")

    assert first.stdout.splitlines()[0] != second.stdout.splitlines()[0]
