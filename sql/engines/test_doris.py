from pytest_mock import MockFixture
from unittest.mock import Mock
import pytest

from sql.engines.doris import DorisEngine
from sql.engines.models import ResultSet


def test_doris_replication_status_preserves_connection(mocker: MockFixture):
    engine = DorisEngine.__new__(DorisEngine)
    connection = Mock()
    engine.conn = connection
    mock_query = mocker.patch.object(engine, "query")
    mock_close = mocker.patch.object(engine, "close")

    assert engine.seconds_behind_master is None

    assert engine.conn is connection
    mock_query.assert_not_called()
    mock_close.assert_not_called()
    connection.close.assert_not_called()


def test_doris_query_keeps_selected_database(mocker: MockFixture):
    # Follow query.py: select the database, read replication lag, then query.
    engine = DorisEngine.__new__(DorisEngine)
    engine.conn = None
    engine.host = "localhost"
    engine.port = 9030
    engine.user = "reader"
    engine.password = "password"
    engine.instance = Mock(charset="utf8mb4")
    connection = Mock()
    connection.get_server_info.return_value = "5.7.99"
    cursor = connection.cursor.return_value
    cursor.description = [("count(1)", 8)]
    cursor.fetchall.return_value = ((42,),)
    cursor.execute.return_value = 1
    connect = mocker.patch("sql.engines.mysql.MySQLdb.connect", return_value=connection)

    engine.get_connection(db_name="test_db")
    assert engine.seconds_behind_master is None
    result = engine.query(db_name="test_db", sql="select count(1) from test_table")

    assert result.error is None
    assert result.rows == ((42,),)
    connect.assert_called_once()
    assert connect.call_args.kwargs["db"] == "test_db"
    assert cursor.execute.call_args_list == [
        mocker.call("set session max_execution_time=0;"),
        mocker.call("select count(1) from test_table", None),
    ]


@pytest.mark.parametrize(
    "version_string, expected",
    [
        ("tencent-cdw-doris-3.0.9-f635ac3-2604131", (3, 0, 9)),
        ("doris-2.1.11-rc01-97b77e6cda", (2, 1, 11)),
        ("doris-10.20.30-beta", (10, 20, 30)),
        ("3.0.9", (3, 0, 9)),
        ("doris-3.0.9+build123", (3, 0, 9)),
    ],
)
@pytest.mark.parametrize("columns", [["Version", "Status"], None])
def test_doris_cloud_version_no_db(mocker, version_string, expected, columns):
    # Only exercise metadata parsing; bypass configuration and connection setup.
    engine = object.__new__(DorisEngine)
    query = mocker.patch.object(
        engine,
        "query",
        return_value=ResultSet(rows=[(version_string, "Yes")], column_list=columns),
    )

    assert engine.server_version == expected
    query.assert_called_once_with(sql="show frontends")


@pytest.mark.parametrize(
    "version_string",
    ["", "Yes", "doris-cdw", "doris-3.0", "doris-3.x.9", "doris-3.0.9oops"],
)
def test_doris_invalid_version_no_db(mocker, version_string):
    engine = object.__new__(DorisEngine)
    mocker.patch.object(
        engine,
        "query",
        return_value=ResultSet(rows=[(version_string,)], column_list=["Version"]),
    )

    with pytest.raises(ValueError, match="Unexpected version format"):
        _ = engine.server_version


def test_doris_empty_frontends_no_db(mocker):
    engine = object.__new__(DorisEngine)
    mocker.patch.object(engine, "query", return_value=ResultSet(rows=[]))

    with pytest.raises(ValueError, match="No frontend information returned"):
        _ = engine.server_version


def test_doris_server_info(db_instance, mocker: MockFixture):
    mock_query = mocker.patch.object(DorisEngine, "query")

    # Mock realistic "show frontends" output with 19 columns
    # Include column_list to enable column name lookup
    column_names = [
        "Name",
        "IP",
        "EditLogPort",
        "HttpPort",
        "QueryPort",
        "RpcPort",
        "ArrowFlightSqlPort",
        "Role",
        "IsMaster",
        "ClusterId",
        "Join",
        "Alive",
        "ReplayedJournalId",
        "LastStartTime",
        "LastHeartbeat",
        "IsHelper",
        "ErrMsg",
        "Version",
        "Status",
    ]

    mock_row = [
        "fe_id",  # 0: Name
        "192.168.1.100",  # 1: IP
        "9010",  # 2: EditLogPort
        "8030",  # 3: HttpPort
        "9030",  # 4: QueryPort
        "9020",  # 5: RpcPort
        "-1",  # 6: ArrowFlightSqlPort
        "FOLLOWER",  # 7: Role
        "true",  # 8: IsMaster
        "1234567890",  # 9: ClusterId
        "true",  # 10: Join
        "true",  # 11: Alive
        "8210343",  # 12: ReplayedJournalId
        "2026-01-15 03:20:09",  # 13: LastStartTime
        "2026-02-24 07:13:44",  # 14: LastHeartbeat
        "true",  # 15: IsHelper
        "",  # 16: ErrMsg
        "doris-2.1.0-rc01-97b77e6cda",  # 17: Version (column name: "Version")
        "Yes",  # 18: Status
    ]

    mock_query.return_value = ResultSet(
        full_sql="show frontends",
        rows=[mock_row],
        column_list=column_names,  # Add column names for robust lookup
    )
    db_instance.db_type = "doris"
    engine = DorisEngine(instance=db_instance)
    version = engine.server_version
    assert version == (2, 1, 0)


def test_forbidden_db(db_instance, mocker: MockFixture):
    db_instance.db_type = "doris"
    mock_query = mocker.patch.object(DorisEngine, "query")
    mock_query.return_value = ResultSet(
        full_sql="show databases", rows=[["__internal_schema"]]
    )

    engine = DorisEngine(instance=db_instance)
    all_db = engine.get_all_databases()
    assert all_db.rows == []


# Tests without database dependency (using Mock directly)


def test_doris_version_parsing_no_db(mocker: MockFixture):
    """Test version parsing without database dependency"""
    # Create mock instance without database
    mock_instance = Mock()
    mock_instance.instance_name = "test_instance"
    mock_instance.host = "localhost"
    mock_instance.port = 9030
    mock_instance.db_name = "test"
    mock_instance.db_type = "doris"
    mock_instance.mode = ""
    mock_instance.tunnel = None
    # Mock get_username_password to return tuple
    mock_instance.get_username_password.return_value = ("root", "password")

    # Create engine
    engine = DorisEngine(instance=mock_instance)

    # Mock the query method
    column_names = [
        "Name",
        "IP",
        "EditLogPort",
        "HttpPort",
        "QueryPort",
        "RpcPort",
        "ArrowFlightSqlPort",
        "Role",
        "IsMaster",
        "ClusterId",
        "Join",
        "Alive",
        "ReplayedJournalId",
        "LastStartTime",
        "LastHeartbeat",
        "IsHelper",
        "ErrMsg",
        "Version",
        "Status",
    ]

    mock_row = [
        "fe_id",
        "192.168.1.100",
        "9010",
        "8030",
        "9030",
        "9020",
        "-1",
        "FOLLOWER",
        "true",
        "1234567890",
        "true",
        "true",
        "8210343",
        "2026-01-15 03:20:09",
        "2026-02-24 07:13:44",
        "true",
        "",
        "doris-2.1.11-rc01-97b77e6cda",
        "Yes",
    ]

    mock_query = mocker.patch.object(engine, "query")
    mock_query.return_value = ResultSet(
        full_sql="show frontends", rows=[mock_row], column_list=column_names
    )

    version = engine.server_version
    assert version == (2, 1, 11)


def test_doris_version_fallback_no_db(mocker: MockFixture):
    """Test fallback to index -2 without database dependency"""
    mock_instance = Mock()
    mock_instance.instance_name = "test_instance"
    mock_instance.host = "localhost"
    mock_instance.port = 9030
    mock_instance.db_name = "test"
    mock_instance.db_type = "doris"
    mock_instance.mode = ""
    mock_instance.tunnel = None
    mock_instance.get_username_password.return_value = ("root", "password")

    engine = DorisEngine(instance=mock_instance)

    # Test without column_list
    mock_row = [""] * 17 + ["doris-3.0.1-stable", "Yes"]

    mock_query = mocker.patch.object(engine, "query")
    mock_query.return_value = ResultSet(
        full_sql="show frontends", rows=[mock_row], column_list=None
    )

    version = engine.server_version
    assert version == (3, 0, 1)


def test_doris_version_formats_no_db(mocker: MockFixture):
    """Test different version formats without database dependency"""
    test_cases = [
        ("doris-2.1.11-rc01-97b77e6cda", (2, 1, 11)),
        ("doris-1.2.3", (1, 2, 3)),
        ("doris-10.20.30-beta", (10, 20, 30)),
    ]

    for version_string, expected in test_cases:
        mock_instance = Mock()
        mock_instance.instance_name = "test_instance"
        mock_instance.host = "localhost"
        mock_instance.port = 9030
        mock_instance.db_name = "test"
        mock_instance.db_type = "doris"
        mock_instance.mode = ""
        mock_instance.tunnel = None
        mock_instance.get_username_password.return_value = ("root", "password")

        engine = DorisEngine(instance=mock_instance)

        column_names = [""] * 17 + ["Version", "Status"]
        mock_row = [""] * 17 + [version_string, "Yes"]

        mock_query = mocker.patch.object(engine, "query")
        mock_query.return_value = ResultSet(
            full_sql="show frontends", rows=[mock_row], column_list=column_names
        )

        version = engine.server_version
        assert (
            version == expected
        ), f"Expected {expected}, got {version} for '{version_string}'"


def test_doris_original_bug_fixed_no_db(mocker: MockFixture):
    """Verify the original bug is fixed (accessing column -1 with 'Yes' value)"""
    mock_instance = Mock()
    mock_instance.instance_name = "test_instance"
    mock_instance.host = "localhost"
    mock_instance.port = 9030
    mock_instance.db_name = "test"
    mock_instance.db_type = "doris"
    mock_instance.mode = ""
    mock_instance.tunnel = None
    mock_instance.get_username_password.return_value = ("root", "password")

    engine = DorisEngine(instance=mock_instance)

    # Simulate production scenario with 19 columns
    # Column -1 is "Yes" (Status), Column -2 is version string
    column_names = [
        "Name",
        "IP",
        "EditLogPort",
        "HttpPort",
        "QueryPort",
        "RpcPort",
        "ArrowFlightSqlPort",
        "Role",
        "IsMaster",
        "ClusterId",
        "Join",
        "Alive",
        "ReplayedJournalId",
        "LastStartTime",
        "LastHeartbeat",
        "IsHelper",
        "ErrMsg",
        "Version",
        "Status",
    ]

    mock_row = [
        "fe_id",
        "192.168.1.100",
        "9010",
        "8030",
        "9030",
        "9020",
        "-1",
        "FOLLOWER",
        "true",
        "1234567890",
        "true",
        "true",
        "8210343",
        "2026-01-15 03:20:09",
        "2026-02-24 07:13:44",
        "true",
        "",
        "doris-2.1.11-rc01-97b77e6cda",
        "Yes",
    ]

    # Verify the bug would have occurred with old code
    assert mock_row[-1] == "Yes", "Last column should be 'Yes'"
    assert "doris-" in mock_row[-2], "Second-to-last column should be version"

    mock_query = mocker.patch.object(engine, "query")
    mock_query.return_value = ResultSet(
        full_sql="show frontends", rows=[mock_row], column_list=column_names
    )

    # Should not raise ValueError anymore
    version = engine.server_version
    assert version == (2, 1, 11)


def test_doris_version_column_reordering_no_db(mocker: MockFixture):
    """Test robustness when columns are reordered"""
    mock_instance = Mock()
    mock_instance.instance_name = "test_instance"
    mock_instance.host = "localhost"
    mock_instance.port = 9030
    mock_instance.db_name = "test"
    mock_instance.db_type = "doris"
    mock_instance.mode = ""
    mock_instance.tunnel = None
    mock_instance.get_username_password.return_value = ("root", "password")

    engine = DorisEngine(instance=mock_instance)

    # Simulate column reordering: Version moved to different position
    column_names = ["Name", "IP", "Version", "Status", "Other1", "Other2"]
    mock_row = ["fe_id", "192.168.1.100", "doris-2.5.0", "Yes", "foo", "bar"]

    mock_query = mocker.patch.object(engine, "query")
    mock_query.return_value = ResultSet(
        full_sql="show frontends", rows=[mock_row], column_list=column_names
    )

    # Should still work because we search by column name, not position
    version = engine.server_version
    assert version == (2, 5, 0)
