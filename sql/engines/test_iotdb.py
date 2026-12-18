# -*- coding: UTF-8 -*-
"""IoTDB 引擎单元测试（Table 模型只读查询）。"""

from unittest.mock import Mock, patch

import pytest
from iotdb.table_session import TableSessionConfig
from iotdb.utils.Field import Field
from iotdb.utils.IoTDBConstants import TSDataType
from iotdb.utils.RowRecord import RowRecord

from sql.engines import engine_map, get_workflow_engine_map
from sql.engines.iotdb import IoTDBEngine
from sql.engines.models import ResultSet
from sql_api.renderers import SimpleJSONRenderer


class FakeDataSet:
    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows
        self.index = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.closed = True

    def get_column_names(self):
        return self.columns

    def has_next(self):
        return self.index < len(self.rows)

    def next(self):
        row = self.rows[self.index]
        self.index += 1
        return row


def make_mock_instance(host="iotdb-host", port=6667):
    ins = Mock()
    ins.instance_name = "iotdb_ins"
    ins.host = host
    ins.port = port
    ins.db_name = "test_db"
    ins.db_type = "iotdb"
    ins.mode = ""
    ins.tunnel = None
    ins.get_username_password.return_value = ("root", "root")
    return ins


def make_row(fields):
    return RowRecord(0, fields)


@pytest.fixture
def engine():
    return IoTDBEngine(instance=make_mock_instance())


def test_engine_base_info(engine):
    assert engine.name == "IoTDB"
    assert engine.info == "Apache IoTDB engine (Table model, read-only)"
    assert engine.test_query == "SHOW DATABASES"
    assert engine.read_only is True


def test_engine_is_registered(engine):
    assert engine_map.get("iotdb") is IoTDBEngine
    assert engine.auto_backup is False


def test_workflow_engine_map_excludes_read_only_engine():
    assert "iotdb" in engine_map
    assert "iotdb" not in get_workflow_engine_map()


@patch("sql.engines.iotdb.TableSession")
def test_get_connection_without_database(mock_table_session, engine):
    engine.get_connection()

    config = mock_table_session.call_args.args[0]
    assert isinstance(config, TableSessionConfig)
    assert config.node_urls == ["iotdb-host:6667"]
    assert config.username == "root"
    assert config.password == "root"
    assert config.database is None
    assert config.fetch_size == 5000
    assert config.connection_timeout_in_ms == 10000
    mock_table_session.assert_called_once_with(config)
    assert engine.conn is mock_table_session.return_value


@patch("sql.engines.iotdb.TableSession")
def test_get_connection_with_database(mock_table_session, engine):
    engine.get_connection(db_name="demo")

    config = mock_table_session.call_args.args[0]
    assert config.database == "demo"
    assert engine.conn is mock_table_session.return_value


@patch("sql.engines.iotdb.TableSession")
def test_get_connection_reuses_same_database(mock_table_session, engine):
    engine.conn = Mock()
    engine._connected_db_name = None

    assert engine.get_connection() is engine.conn
    mock_table_session.assert_not_called()


@patch("sql.engines.iotdb.TableSession")
def test_get_connection_switches_database(mock_table_session, engine):
    old_conn = Mock()
    engine.conn = old_conn
    engine._connected_db_name = "one"

    engine.get_connection(db_name="two")

    old_conn.close.assert_called_once()
    config = mock_table_session.call_args.args[0]
    assert config.database == "two"
    assert engine.conn is not old_conn


@patch("sql.engines.iotdb.TableSession")
def test_get_connection_quotes_ipv6_host(mock_table_session, engine):
    engine.host = "2001:db8::1"

    engine.get_connection()

    config = mock_table_session.call_args.args[0]
    assert config.node_urls == ["[2001:db8::1]:6667"]


@patch("sql.engines.iotdb.TableSession")
def test_close_clears_connection_even_when_close_fails(mock_table_session, engine):
    conn = Mock()
    conn.close.side_effect = RuntimeError("close failed")
    engine.conn = conn
    engine._connected_db_name = "demo"

    engine.close()

    conn.close.assert_called_once()
    assert engine.conn is None
    assert engine._connected_db_name is None


def test_query_check_accepts_read_only_statements(engine):
    for sql in [
        "select * from sensor",
        "/* query */ SHOW TABLES;",
        "DESC sensor;",
        "describe sensor",
    ]:
        result = engine.query_check(db_name="demo", sql=sql)
        assert result["bad_query"] is False


def test_query_check_strips_comments_and_extra_statements(engine):
    result = engine.query_check(
        db_name="demo",
        sql="-- first\nSELECT time FROM sensor; DROP TABLE sensor",
    )

    assert result["bad_query"] is False
    assert result["filtered_sql"] == "SELECT time FROM sensor"


@pytest.mark.parametrize(
    "sql",
    [
        "insert into sensor values(1, 2)",
        "update sensor set temperature = 1",
        "delete from sensor where time < 1",
        "create table sensor (time timestamp time, value double field)",
        "drop table sensor",
        "explain select * from sensor",
        "use demo",
        "",
        "-- only a comment\n",
    ],
)
def test_query_check_rejects_non_read_only_or_empty_sql(engine, sql):
    result = engine.query_check(db_name="demo", sql=sql)

    assert result["bad_query"] is True
    assert result["msg"]


def test_query_check_marks_select_star(engine):
    result = engine.query_check(db_name="demo", sql="select * from sensor")

    assert result["has_star"] is True
    assert "*" in result["msg"]


@pytest.mark.parametrize(
    "sql, limit_num, expected",
    [
        ("select * from sensor", 100, "select * from sensor LIMIT 100;"),
        ("select * from sensor limit 200", 100, "select * from sensor limit 100;"),
        ("select * from sensor limit 20", 100, "select * from sensor limit 20;"),
        (
            "select * from sensor limit 200 offset 10",
            100,
            "select * from sensor limit 100 offset 10;",
        ),
        (
            "select * from sensor offset 10 limit 200",
            100,
            "select * from sensor offset 10 limit 100;",
        ),
        (
            "select * from sensor limit all offset 10",
            100,
            "select * from sensor limit 100 offset 10;",
        ),
        (
            "select * from sensor offset 10 limit all",
            100,
            "select * from sensor offset 10 limit 100;",
        ),
        ("select * from sensor LIMIT ALL", 100, "select * from sensor LIMIT 100;"),
        ("show tables", 100, "show tables;"),
        ("select * from sensor", 0, "select * from sensor;"),
        ("select * from sensor -- note", 100, "select * from sensor LIMIT 100;"),
    ],
)
def test_filter_sql(engine, sql, limit_num, expected):
    assert engine.filter_sql(sql=sql, limit_num=limit_num) == expected


def test_query_maps_table_rows_and_time_values(engine):
    dataset = FakeDataSet(
        ["time", "device", "temperature", "count", "missing", "enabled", "payload"],
        [
            make_row(
                [
                    Field(
                        TSDataType.TIMESTAMP,
                        1700000000123,
                        timezone="Asia/Shanghai",
                        precision="ms",
                    ),
                    Field(TSDataType.STRING, b"device-1"),
                    Field(TSDataType.DOUBLE, 21.5),
                    Field(TSDataType.INT64, 3),
                    Field(TSDataType.INT32),
                    Field(TSDataType.BOOLEAN, True),
                    Field(TSDataType.BLOB, b"\x01\x02"),
                ]
            )
        ],
    )
    session = Mock()
    session.execute_query_statement.return_value = dataset
    engine.conn = session
    engine._connected_db_name = "demo"

    result = engine.query(
        db_name="demo",
        sql="SELECT * FROM sensor",
        limit_num=10,
        max_execution_time=1200,
    )

    assert result.error is None
    assert result.column_list == [
        "time",
        "device",
        "temperature",
        "count",
        "missing",
        "enabled",
        "payload",
    ]
    assert result.rows == [
        (
            "2023-11-15T06:13:20.123+08:00",
            "device-1",
            21.5,
            3,
            None,
            True,
            "0x0102",
        )
    ]
    assert result.affected_rows == 1
    session.execute_query_statement.assert_called_once_with(
        "SELECT * FROM sensor", timeout_in_ms=1200
    )
    assert dataset.closed is True
    session.close.assert_called_once()
    assert engine.conn is None


def test_query_timestamp_precision_survives_api_renderer(engine):
    dataset = FakeDataSet(
        ["time", "value"],
        [
            make_row(
                [
                    Field(
                        TSDataType.TIMESTAMP,
                        1700000000123,
                        timezone="Asia/Shanghai",
                        precision="ms",
                    ),
                    Field(TSDataType.INT32, 1),
                ]
            ),
            make_row(
                [
                    Field(
                        TSDataType.TIMESTAMP,
                        1700000000124,
                        timezone="Asia/Shanghai",
                        precision="ms",
                    ),
                    Field(TSDataType.INT32, 2),
                ]
            ),
        ],
    )
    session = Mock()
    session.execute_query_statement.return_value = dataset
    engine.conn = session
    engine._connected_db_name = "demo"

    result = engine.query(
        db_name="demo",
        sql="SELECT time, value FROM readings ORDER BY time",
        limit_num=10,
    )

    payload = {
        "status": 0,
        "msg": "ok",
        "data": {"column_list": result.column_list, "rows": result.rows},
    }
    rendered = SimpleJSONRenderer().render(payload, renderer_context={}).decode()

    assert "2023-11-15T06:13:20.123+08:00" in rendered
    assert "2023-11-15T06:13:20.124+08:00" in rendered


def test_query_blob_preserves_all_bytes(engine):
    dataset = FakeDataSet(
        ["payload"],
        [
            make_row([Field(TSDataType.BLOB, b"\x00\x01")]),
            make_row([Field(TSDataType.BLOB, b"\x01")]),
            make_row([Field(TSDataType.BLOB, b"")]),
            make_row([Field(TSDataType.BLOB)]),
        ],
    )
    session = Mock()
    session.execute_query_statement.return_value = dataset
    engine.conn = session
    engine._connected_db_name = "demo"

    result = engine.query(
        db_name="demo",
        sql="SELECT payload FROM readings",
        limit_num=10,
        close_conn=False,
    )

    assert result.rows == [("0x0001",), ("0x01",), ("0x",), (None,)]


def test_query_respects_row_limit_even_with_limit_all(engine):
    dataset = FakeDataSet(
        ["value"],
        [
            make_row([Field(TSDataType.INT32, 1)]),
            make_row([Field(TSDataType.INT32, 2)]),
            make_row([Field(TSDataType.INT32, 3)]),
        ],
    )
    session = Mock()
    session.execute_query_statement.return_value = dataset
    engine.conn = session
    engine._connected_db_name = "demo"

    result = engine.query(
        db_name="demo",
        sql="SELECT value FROM sensor LIMIT ALL",
        limit_num=2,
        close_conn=False,
    )

    assert result.rows == [(1,), (2,)]
    assert result.affected_rows == 2
    session.execute_query_statement.assert_called_once_with(
        "SELECT value FROM sensor LIMIT ALL", timeout_in_ms=0
    )
    session.close.assert_not_called()


def test_query_executes_only_first_statement(engine):
    dataset = FakeDataSet(["value"], [make_row([Field(TSDataType.INT32, 1)])])
    session = Mock()
    session.execute_query_statement.return_value = dataset
    engine.conn = session
    engine._connected_db_name = "demo"

    result = engine.query(
        db_name="demo",
        sql="SELECT value FROM sensor; DROP TABLE sensor",
        limit_num=5,
        close_conn=False,
    )

    assert result.error is None
    session.execute_query_statement.assert_called_once_with(
        "SELECT value FROM sensor", timeout_in_ms=0
    )


@patch("sql.engines.iotdb.TableSession")
def test_query_rejects_write_statement(mock_table_session, engine):
    result = engine.query(db_name="demo", sql="DELETE FROM sensor")

    assert "只读" in result.error
    mock_table_session.assert_not_called()


@patch("sql.engines.iotdb.TableSession")
def test_query_reports_connection_error(mock_table_session, engine):
    mock_table_session.side_effect = RuntimeError("connect failed")

    result = engine.query(db_name="demo", sql="SELECT * FROM sensor")

    assert "connect failed" in result.error


def test_query_reports_driver_error_and_closes(engine):
    session = Mock()
    session.execute_query_statement.side_effect = RuntimeError("boom")
    engine.conn = session
    engine._connected_db_name = "demo"

    result = engine.query(db_name="demo", sql="SELECT * FROM sensor")

    assert "boom" in result.error
    session.close.assert_called_once()
    assert engine.conn is None


@patch("sql.engines.iotdb.simple_column_mask")
def test_query_masking_uses_existing_column_mask(mock_simple_column_mask, engine):
    resultset = ResultSet(
        column_list=["tag_id"],
        rows=[("13812345678",)],
        full_sql="select tag_id from readings",
    )
    mock_simple_column_mask.return_value = resultset

    result = engine.query_masking(
        db_name="demo", sql="select tag_id from readings", resultset=resultset
    )

    mock_simple_column_mask.assert_called_once_with(engine.instance, resultset)
    assert result is resultset
    assert result.is_masked is True


@patch("sql.engines.iotdb.simple_column_mask")
def test_query_masking_masks_show_devices(mock_simple_column_mask, engine):
    resultset = ResultSet(
        column_list=["tag_id", "attr"],
        rows=[("tagA", "attrA")],
        full_sql="SHOW DEVICES FROM readings",
    )
    mock_simple_column_mask.return_value = resultset

    result = engine.query_masking(
        db_name="demo",
        sql="SHOW DEVICES FROM readings",
        resultset=resultset,
    )

    mock_simple_column_mask.assert_called_once_with(engine.instance, resultset)
    assert result is resultset
    assert result.is_masked is True


@patch("sql.engines.iotdb.simple_column_mask")
def test_query_masking_skips_non_select(mock_simple_column_mask, engine):
    resultset = ResultSet(column_list=["value"], rows=[(1,)], full_sql="show tables")

    result = engine.query_masking(
        db_name="demo", sql="show tables", resultset=resultset
    )

    mock_simple_column_mask.assert_not_called()
    assert result is resultset
    assert result.is_masked is False


@patch("sql.engines.iotdb.simple_column_mask")
def test_query_masking_requires_column_list(mock_simple_column_mask, engine):
    resultset = ResultSet(
        column_list=[],
        rows=[("tag_id",)],
        full_sql="select tag_id from readings",
    )

    result = engine.query_masking(
        db_name="demo", sql="select tag_id from readings", resultset=resultset
    )

    mock_simple_column_mask.assert_not_called()
    assert "列名" in result.error
    assert result.is_masked is False


@patch("sql.engines.iotdb.simple_column_mask")
def test_query_masking_reports_helper_error(mock_simple_column_mask, engine):
    resultset = ResultSet(
        column_list=["tag_id"],
        rows=[("13812345678",)],
        full_sql="select tag_id from readings",
    )
    resultset.error = "bad masking rule"
    mock_simple_column_mask.return_value = resultset

    result = engine.query_masking(
        db_name="demo", sql="select tag_id from readings", resultset=resultset
    )

    assert result.error == "bad masking rule"
    assert result.is_masked is False


@patch("sql.engines.iotdb.simple_column_mask")
def test_query_masking_wraps_unexpected_error(mock_simple_column_mask, engine):
    resultset = ResultSet(
        column_list=["tag_id"],
        rows=[("13812345678",)],
        full_sql="select tag_id from readings",
    )
    mock_simple_column_mask.side_effect = RuntimeError("mask failed")

    result = engine.query_masking(
        db_name="demo", sql="select tag_id from readings", resultset=resultset
    )

    assert "mask failed" in result.error
    assert result.is_masked is False


@patch.object(IoTDBEngine, "query")
def test_get_all_databases_filters_system_databases(mock_query, engine):
    mock_query.return_value = ResultSet(
        rows=[
            ("information_schema",),
            ("__internal",),
            ("b",),
            ("a",),
        ]
    )

    result = engine.get_all_databases()

    assert result.rows == ["a", "b"]
    mock_query.assert_called_once_with(sql="SHOW DATABASES")


@patch.object(IoTDBEngine, "query")
def test_get_all_tables_sorts_table_names(mock_query, engine):
    mock_query.return_value = ResultSet(rows=[("t2",), ("t1",)])

    result = engine.get_all_tables("demo")

    assert result.rows == ["t1", "t2"]
    mock_query.assert_called_once_with(db_name="demo", sql="SHOW TABLES")


@patch.object(IoTDBEngine, "query")
def test_get_all_columns_by_tb_quotes_identifiers(mock_query, engine):
    mock_query.return_value = ResultSet(rows=[("time", "TIMESTAMP"), ("tag", "STRING")])

    result = engine.get_all_columns_by_tb("demo", 'sensor"x')

    assert result.rows == ["time", "tag"]
    mock_query.assert_called_once_with(db_name="demo", sql='DESCRIBE "sensor""x"')


@patch.object(IoTDBEngine, "query")
def test_describe_table_returns_columns(mock_query, engine):
    expected = ResultSet(
        rows=[("time", "TIMESTAMP", "TIME"), ("temperature", "DOUBLE", "FIELD")],
        column_list=["ColumnName", "DataType", "Category"],
    )
    mock_query.return_value = expected

    result = engine.describe_table("demo", "sensor")

    assert result is expected
    mock_query.assert_called_once_with(db_name="demo", sql='DESCRIBE "sensor"')


def test_execute_check_rejects_workflow(engine):
    result = engine.execute_check(db_name="demo", sql="CREATE TABLE sensor")

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    assert "只读" in result.rows[0].errormessage


def test_execute_rejects_writes(engine):
    result = engine.execute(db_name="demo", sql="DROP TABLE sensor")

    assert "只读" in result.error


def test_execute_workflow_rejects_execution(engine):
    workflow = Mock()
    workflow.sqlworkflowcontent.sql_content = "DROP TABLE sensor"

    result = engine.execute_workflow(workflow)

    assert result.full_sql == "DROP TABLE sensor"
    assert "只读" in result.error
