"""Runs the Node behavior tests for the /muffin-converter planner.

The quick-bread calculation lives in src/assets/muffin-converter.js and is
tested with Node's built-in runner (tests/js/), so pytest is the Python gate
that runs it.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_quick_bread_muffin_converter_js_behavior() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; muffin-converter JS tests did not run")

    result = subprocess.run(
        [node, "--test", "tests/js/muffin-converter.test.cjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
