from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from sql.archiver import archive


@pytest.mark.parametrize(
    "mode,error_at",
    [("dest", None), ("file", None), ("purge", None), ("dest", 0), ("dest", 1)],
)
def test_archive_closes_metadata_connections(tmp_path, settings, mode, error_at):
    settings.BASE_DIR = tmp_path
    events = []
    instances = [
        SimpleNamespace(
            host="localhost",
            port=13319,
            user="test",
            password="test-password",
            instance_name=name,
        )
        for name in ("source", "target")
    ]
    config = SimpleNamespace(
        src_instance=instances[0],
        src_db_name="source_db",
        src_table_name="events",
        dest_instance=instances[1],
        dest_db_name="target_db",
        dest_table_name="events_copy",
        condition="id < 100",
        no_delete=True,
        sleep=1,
        mode=mode,
    )
    error = RuntimeError("charset lookup failed")
    # The engine's endpoint and credentials may differ after SSH/proxy setup.
    engines = [
        SimpleNamespace(
            host=host,
            port=port,
            user="metadata",
            password="metadata-password",
            instance=SimpleNamespace(charset=charset),
        )
        for host, port, charset in (
            ("localhost", 13319, ""),
            ("127.0.0.1", 13320, "latin1"),
        )
    ]
    connections = [MagicMock(), MagicMock()]
    for i, conn in enumerate(connections):
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = (
            ("latin1_swedish_ci", "utf8mb4") if i == 0 else (None, "utf8mb4")
        )
        if i == error_at:
            cur.execute.side_effect = error
        conn.close.side_effect = lambda idx=i: events.append(("close", idx))

    with (
        patch("sql.archiver.ArchiveConfig") as configs,
        patch("sql.archiver.ArchiveLog") as logs,
        patch("sql.archiver.connection", SimpleNamespace(connection=None)),
        patch("sql.archiver.get_engine", side_effect=engines) as get_engine,
        patch("sql.archiver.pymysql.connect", side_effect=connections) as connect,
        patch("sql.archiver.PtArchiver") as archiver,
    ):
        # No real archive subprocess or metadata database writes.
        configs.objects.get.return_value = config
        worker = archiver.return_value
        worker.check_args.return_value = {"status": 0}
        worker.generate_args2cmd.return_value = []
        worker.execute_cmd.side_effect = lambda _: (
            events.append(("archive", None))
            or SimpleNamespace(stdout=StringIO(""), stderr=StringIO(""))
        )

        if error_at is not None:
            with pytest.raises(RuntimeError) as exc:
                archive(1)
            assert exc.value is error
            worker.execute_cmd.assert_not_called()
            logs.objects.create.assert_not_called()
        else:
            archive(1)
            source_args = worker.check_args.call_args.args[0]
            assert source_args["source"].endswith("A=latin1")
            if mode == "dest":
                assert source_args["dest"].endswith("A=utf8mb4")
            elif mode == "file":
                assert "file" in source_args
            else:
                assert source_args["purge"] is True

    used = 2 if mode == "dest" and error_at != 0 else 1
    assert get_engine.call_count == used
    expected = [("close", i) for i in range(used)]
    if error_at is None:
        expected.append(("archive", None))
    assert events == expected
    assert connect.call_count == used
    assert [call.kwargs for call in connect.call_args_list] == [
        {
            "host": engine.host,
            "port": engine.port,
            "user": engine.user,
            "password": engine.password,
            "charset": engine.instance.charset or "utf8mb4",
        }
        for engine in engines[:used]
    ]
    for conn in connections[:used]:
        conn.close.assert_called_once_with()
