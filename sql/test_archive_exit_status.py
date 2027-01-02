import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sql.archiver import archive


@pytest.mark.parametrize("mode", ["dest", "file", "purge"])
@pytest.mark.parametrize(
    "exit_code,stdout,success",
    [
        (0, "SELECT 0\nINSERT 0\nDELETE 0\n", True),
        (7, "", False),
        (7, "SELECT 2\nINSERT 2\nDELETE 2\n", False),
    ],
)
def test_archive_uses_child_exit_status(
    tmp_path, settings, mode, exit_code, stdout, success
):
    settings.BASE_DIR = tmp_path
    instance = SimpleNamespace(
        host="127.0.0.1",
        port=3306,
        user="test",
        password="test-password",
        instance_name="test",
    )
    config = SimpleNamespace(
        src_instance=instance,
        src_db_name="demo",
        src_table_name="events",
        dest_instance=instance,
        dest_db_name="demo",
        dest_table_name="archive_events",
        condition="id < 100",
        no_delete=False,
        sleep=1,
        mode=mode,
    )
    table = SimpleNamespace(options={"charset": SimpleNamespace(value="utf8mb4")})
    database = SimpleNamespace(tables={"events": table, "archive_events": table})
    # Run only a short Python child; no archive command or database writes.
    cmd = [
        sys.executable,
        "-c",
        f"import sys; sys.stdout.write({stdout!r}); sys.exit({exit_code})",
    ]
    with (
        subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as child,
        patch("sql.archiver.ArchiveConfig") as configs,
        patch("sql.archiver.ArchiveLog") as logs,
        patch("sql.archiver.connection", SimpleNamespace(connection=None)),
        patch("sql.archiver.get_engine") as engine,
        patch("sql.archiver.PtArchiver") as pt,
    ):
        configs.objects.get.return_value = config
        engine.return_value.schema_object.databases = {"demo": database}
        pt.return_value.check_args.return_value = {"status": 0}
        pt.return_value.generate_args2cmd.return_value = ["pt-archiver"]
        pt.return_value.execute_cmd.return_value = child

        if success:
            archive(1)
        else:
            with pytest.raises(Exception, match=f"退出码：{exit_code}"):
                archive(1)

        pt.return_value.execute_cmd.assert_called_once()
        logs.objects.create.assert_called_once()
        recorded = logs.objects.create.call_args.kwargs
        assert recorded["success"] is success
        assert recorded["select_cnt"] == (2 if "SELECT 2" in stdout else 0)
        if success:
            assert recorded["error_info"] == ""
        else:
            assert f"退出码：{exit_code}" in recorded["error_info"]
