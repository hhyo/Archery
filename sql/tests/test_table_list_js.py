"""Run the query page's table list tests under Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ROOT / "sql" / "tests" / "js" / "table_list_scenarios.js"
TABLE_LIST = ROOT / "common" / "static" / "sqlquery" / "table_list.js"


def test_table_list_is_present():
    # `static/` is gitignored; without this file the query page does not work.
    assert TABLE_LIST.is_file()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_table_list_scenarios():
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
    assert len(results) >= 7
