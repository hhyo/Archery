"""Run the MQ query controller event-sequence tests under Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ROOT / "sql" / "tests" / "js" / "mq_query_scenarios.js"
CONTROLLER = ROOT / "common" / "static" / "sqlquery" / "mq_query.js"


def test_mq_query_controller_is_present():
    # `static/` is gitignored; a missing controller breaks every query on the page.
    assert CONTROLLER.is_file()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_mq_query_controller_scenarios():
    proc = subprocess.run(
        ["node", str(SCENARIOS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.stdout, proc.stderr
    results = json.loads(proc.stdout)
    failed = [f"{r['name']}\n{r['error']}" for r in results if not r["ok"]]
    assert not failed, "\n\n".join(failed)
    assert len(results) >= 21
