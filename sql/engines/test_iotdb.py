# -*- coding: UTF-8 -*-
"""IoTDB 引擎单元测试（Table 模型查询、脱敏与 SQL 上线）。"""

from types import SimpleNamespace
from unittest.mock import Mock, call, patch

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


def make_audit_engine(
    databases=("information_schema", "demo"),
    tables=None,
    critical_ddl_regex="",
):
    engine = IoTDBEngine(instance=make_mock_instance())
    engine.config = Mock()
    engine.config.get.return_value = critical_ddl_regex
    tables = tables or {}

    def fake_query(db_name=None, sql="", **kwargs):
        if sql == "SHOW DATABASES":
            return ResultSet(rows=[(database,) for database in databases])
        if sql == "SHOW TABLES":
            return ResultSet(rows=[(table,) for table in tables.get(db_name, [])])
        raise AssertionError(f"unexpected metadata query: {db_name}, {sql}")

    engine.query = Mock(side_effect=fake_query)
    return engine


def make_workflow(sql, db_name="demo"):
    return SimpleNamespace(
        db_name=db_name,
        sqlworkflowcontent=SimpleNamespace(sql_content=sql),
    )


@pytest.fixture
def engine():
    return IoTDBEngine(instance=make_mock_instance())


def test_engine_base_info(engine):
    assert engine.name == "IoTDB"
    assert engine.info == "Apache IoTDB engine (Table model)"
    assert engine.test_query == "SHOW DATABASES"


def test_engine_is_registered(engine):
    assert engine_map.get("iotdb") is IoTDBEngine
    assert engine.auto_backup is False


def test_workflow_engine_map_includes_iotdb():
    assert get_workflow_engine_map().get("iotdb") is IoTDBEngine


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


def test_execute_check_empty_sql():
    engine = make_audit_engine()

    result = engine.execute_check(db_name="demo", sql="-- comment only\n;")

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    assert "SQL内容不能为空" in result.rows[0].errormessage
    engine.query.assert_not_called()


def test_execute_check_tracks_new_database_and_table():
    engine = make_audit_engine(databases=("information_schema",))

    result = engine.execute_check(
        db_name="demo",
        sql="""
            CREATE DATABASE new_db;
            CREATE TABLE new_db.sensor (x INT32 FIELD);
            INSERT INTO new_db.sensor(time, x) VALUES (1, 1);
        """,
    )

    assert result.error_count == 0
    assert result.syntax_type == 1
    assert [row.errlevel for row in result.rows] == [0, 0, 0]
    assert engine.query.call_count == 1


def test_execute_check_respects_existing_objects_and_if_not_exists():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            CREATE DATABASE demo;
            CREATE DATABASE IF NOT EXISTS demo WITH (TTL = 1000);
            CREATE TABLE sensor (x INT32 FIELD);
            CREATE TABLE IF NOT EXISTS demo.sensor (x INT32 FIELD);
        """,
    )

    assert [row.errlevel for row in result.rows] == [2, 0, 2, 0]
    assert result.error_count == 2
    assert "已存在" in result.rows[0].errormessage
    assert "已存在" in result.rows[2].errormessage
    assert result.syntax_type == 1


def test_execute_check_accepts_if_exists_for_missing_objects():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            DROP TABLE IF EXISTS demo.missing;
            DROP DATABASE IF EXISTS missing;
            ALTER TABLE IF EXISTS demo.missing ADD COLUMN x INT32 FIELD;
        """,
    )

    assert [row.errlevel for row in result.rows] == [0, 0, 0]
    assert result.error_count == 0


def test_execute_check_rejects_create_table_in_missing_database():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": []},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="CREATE TABLE missing.sensor (x INT32 FIELD);",
    )

    assert result.error_count == 1
    assert result.rows[0].stagestatus == "对象不存在"
    assert "数据库 missing 不存在" in result.rows[0].errormessage


def test_execute_check_rejects_table_if_exists_when_database_missing():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            DROP TABLE IF EXISTS missing.sensor;
            ALTER TABLE IF EXISTS missing.sensor ADD COLUMN x INT32 FIELD;
        """,
    )

    assert result.error_count == 2
    assert all(row.errlevel == 2 for row in result.rows)
    assert all("数据库 missing 不存在" in row.errormessage for row in result.rows)


def test_execute_check_rejects_missing_table_for_dml():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            INSERT INTO demo.missing(time, x) VALUES (1, 1);
            UPDATE demo.missing SET attr='x' WHERE tag='new';
            DELETE FROM demo.missing WHERE time=1;
            DELETE DEVICES FROM demo.missing WHERE tag='new';
        """,
    )

    assert result.error_count == 4
    assert result.syntax_type == 2
    assert all(row.errlevel == 2 for row in result.rows)
    assert all("表 demo.missing 不存在" in row.errormessage for row in result.rows)


def test_execute_check_accepts_ddl_dml_and_comments():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            ALTER TABLE sensor ADD COLUMN IF NOT EXISTS attr STRING ATTRIBUTE;
            ALTER TABLE sensor DROP COLUMN IF EXISTS old_attr;
            ALTER TABLE sensor SET PROPERTIES TTL = 1000;
            ALTER DATABASE demo SET PROPERTIES TTL = 1000;
            ALTER DATABASE IF EXISTS missing SET PROPERTIES TTL = 1000;
            COMMENT ON TABLE sensor IS 'sensor table';
            COMMENT ON COLUMN sensor.attr IS null;
            COMMENT ON COLUMN demo.sensor.x IS 'field x';
            INSERT INTO sensor(time, x) VALUES (1, 1);
            INSERT INTO sensor SELECT * FROM sensor;
            INSERT INTO sensor (time, x) TABLE sensor;
            INSERT INTO sensor (SELECT * FROM sensor);
            UPDATE sensor SET attr='a' WHERE tag='new';
            DELETE FROM sensor WHERE time=1;
            DELETE DEVICES FROM sensor WHERE tag='new';
        """,
    )

    assert result.error_count == 0
    assert result.syntax_type == 1
    assert len(result.rows) == 15
    assert all(row.errlevel == 0 for row in result.rows)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE demo.new_sensor (x INT32 FIELD) junk;",
        "CREATE TABLE demo.new_sensor (x INT32 FIELD) COMMENT 'ok' junk;",
        "CREATE TABLE demo.new_sensor (x INT32 FIELD) WITH (TTL = 1000) junk;",
        "CREATE TABLE demo.new_sensor (x INT32 FIELD,);",
        "CREATE DATABASE new_db WITH (TTL);",
        "CREATE DATABASE new_db WITH (TTL = 1000) junk;",
        "CREATE DATABASE new_db WITH (TTL = 1000,);",
        "ALTER DATABASE demo SET PROPERTIES garbage;",
        "ALTER DATABASE demo SET PROPERTIES TTL = 1000 junk;",
        "ALTER TABLE demo.sensor SET PROPERTIES garbage;",
        "ALTER TABLE demo.sensor SET PROPERTIES TTL = 1000 junk;",
        "ALTER TABLE demo.sensor ADD COLUMN x INT32 FIELD junk;",
        "ALTER TABLE demo.sensor ADD COLUMN x TAG junk;",
        "COMMENT ON TABLE demo.sensor IS 'ok' junk;",
        "COMMENT ON COLUMN demo.sensor.x IS 'ok' junk;",
    ],
)
def test_execute_check_rejects_malformed_ddl_tails(sql):
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(db_name="demo", sql=sql)

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    assert "语法不正确" in result.rows[0].errormessage
    engine.query.assert_not_called()


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE demo.new_sensor (x UNKNOWN_TYPE);",
        "ALTER TABLE demo.sensor ADD COLUMN x FIELD;",
    ],
)
def test_execute_check_rejects_invalid_column_definitions(sql):
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(db_name="demo", sql=sql)

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    assert "语法不正确" in result.rows[0].errormessage
    engine.query.assert_not_called()


def test_execute_check_accepts_detailed_ddl_options_and_column_definitions():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            CREATE TABLE demo.new_table (
                time TIMESTAMP TIME,
                tag_id STRING TAG COMMENT 'tag, one',
                attr STRING ATTRIBUTE,
                flag ATTRIBUTE,
                value INT32 FIELD,
                reading DOUBLE FIELD COMMENT 'value'
            ) DEFAULT CHARSET utf8 COMMENT 'table comment'
              WITH (TTL = 1000, need_last_cache = false);
            ALTER TABLE demo.sensor
                ADD COLUMN IF NOT EXISTS tag2 TAG COMMENT 'tag2';
            ALTER TABLE demo.sensor
                ADD COLUMN IF NOT EXISTS attr2 STRING ATTRIBUTE CHARSET utf8;
            ALTER TABLE demo.sensor
                SET PROPERTIES TTL = 1000, need_last_cache = false;
            ALTER DATABASE demo
                SET PROPERTIES TTL = 1000, need_last_cache = false;
            CREATE DATABASE IF NOT EXISTS demo
                WITH (TTL = 1000, need_last_cache = false);
        """,
    )

    assert result.error_count == 0
    assert len(result.rows) == 6
    assert all(row.errlevel == 0 for row in result.rows)


def test_execute_check_accepts_quoted_table_name_with_dot():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["my.sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            ALTER TABLE demo."my.sensor" ADD COLUMN x INT32 FIELD;
            CREATE TABLE IF NOT EXISTS demo."my.sensor" (x INT32 FIELD);
        """,
    )

    assert result.error_count == 0
    assert [row.errlevel for row in result.rows] == [0, 0]


def test_execute_check_tracks_drop_and_recreate():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            DROP TABLE demo.sensor;
            CREATE TABLE demo.sensor (x INT32 FIELD);
            INSERT INTO demo.sensor(time, x) VALUES (1, 1);
            DROP DATABASE demo;
            CREATE DATABASE demo;
            CREATE TABLE demo.sensor (x INT32 FIELD);
        """,
    )

    assert result.error_count == 0
    assert all(row.errlevel == 0 for row in result.rows)


def test_execute_check_rejects_query_and_unsupported_statements():
    engine = make_audit_engine()

    result = engine.execute_check(
        db_name="demo",
        sql="""
            SELECT * FROM sensor;
            SHOW TABLES;
            CREATE VIEW v AS SELECT 1;
            USE demo;
        """,
    )

    assert result.error_count == 4
    assert result.syntax_type == 1
    assert "查询语句" in result.rows[0].errormessage
    assert "查询语句" in result.rows[1].errormessage
    assert "仅支持 IoTDB" in result.rows[2].errormessage
    assert "仅支持 IoTDB" in result.rows[3].errormessage
    engine.query.assert_not_called()


def test_execute_check_rejects_unsupported_alter_table_action():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="ALTER TABLE sensor RENAME TO other;",
    )

    assert result.error_count == 1
    assert "不支持的 ALTER TABLE 语法" in result.rows[0].errormessage
    engine.query.assert_not_called()


def test_execute_check_honors_critical_ddl_regex():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
        critical_ddl_regex=r"^drop\s+table",
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            DROP TABLE sensor;
            ALTER TABLE sensor ADD COLUMN x INT32 FIELD;
        """,
    )

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    assert result.rows[0].stagestatus == "驳回高危SQL"
    assert "禁止提交匹配" in result.rows[0].errormessage
    assert result.rows[1].errlevel == 0


def test_execute_check_rejects_invalid_critical_ddl_regex():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        critical_ddl_regex="[",
    )

    result = engine.execute_check(
        db_name="demo",
        sql="DROP TABLE sensor;",
    )

    assert result.error_count == 1
    assert "critical_ddl_regex配置不合法" in result.rows[0].errormessage
    engine.query.assert_not_called()


@patch("sql.engines.iotdb.TableSession")
def test_execute_runs_statements_through_non_query_api(mock_table_session, engine):
    session = Mock()
    mock_table_session.return_value = session

    result = engine.execute(
        db_name="demo",
        sql="""
            -- cleanup
            DROP TABLE sensor;
            INSERT INTO sensor(time, x) VALUES (1, 1);
        """,
    )

    assert result.error is None
    assert [
        statement.args[0]
        for statement in session.execute_non_query_statement.call_args_list
    ] == [
        "DROP TABLE sensor",
        "INSERT INTO sensor(time, x) VALUES (1, 1)",
    ]
    session.close.assert_called_once()


@patch("sql.engines.iotdb.TableSession")
def test_execute_reports_driver_error_and_closes(mock_table_session, engine):
    session = Mock()
    session.execute_non_query_statement.side_effect = RuntimeError("boom")
    mock_table_session.return_value = session

    result = engine.execute(db_name="demo", sql="DROP TABLE sensor;")

    assert result.error == "boom"
    session.close.assert_called_once()


@patch.object(IoTDBEngine, "execute")
def test_execute_workflow_runs_all_statements(mock_execute, engine):
    mock_execute.side_effect = [
        ResultSet(affected_rows=1),
        ResultSet(affected_rows=2),
    ]
    workflow = make_workflow("""
            DROP TABLE sensor;
            INSERT INTO sensor(time, x) VALUES (1, 1);
        """)

    result = engine.execute_workflow(workflow)

    assert result.error is None
    assert [row.stagestatus for row in result.rows] == [
        "Execute Successfully",
        "Execute Successfully",
    ]
    assert [row.affected_rows for row in result.rows] == [1, 2]
    mock_execute.assert_has_calls(
        [
            call(db_name="demo", sql="DROP TABLE sensor"),
            call(
                db_name="demo",
                sql="INSERT INTO sensor(time, x) VALUES (1, 1)",
            ),
        ]
    )


@patch.object(IoTDBEngine, "execute")
def test_execute_workflow_stops_after_failed_statement(mock_execute, engine):
    succeeded = ResultSet(affected_rows=2)
    failed = ResultSet()
    failed.error = "execute failed"
    mock_execute.side_effect = [succeeded, failed]
    workflow = make_workflow("""
            INSERT INTO sensor(time, x) VALUES (1, 1);
            INSERT INTO missing(time, x) VALUES (1, 1);
            INSERT INTO sensor(time, x) VALUES (2, 2);
        """)

    result = engine.execute_workflow(workflow)

    assert result.error == "execute failed"
    assert mock_execute.call_count == 2
    assert [row.stagestatus for row in result.rows] == [
        "Execute Successfully",
        "Execute Failed",
        "Not Executed",
    ]
    assert result.rows[0].affected_rows == 2
    assert "execute failed" in result.rows[1].errormessage
    assert "已执行的语句不会自动回滚" in result.rows[1].errormessage
    assert result.rows[2].errormessage == "前序语句失败, 未执行"


# ---------------------------------------------------------------------------
# 查询页接口 /api/v1/sqlquery/execute/ 的脱敏端到端用例：真实脱敏规则 + IoTDB 引擎，
# 仅把 TableSession 换成返回合成 TAG/ATTRIBUTE 数据的替身。
# ---------------------------------------------------------------------------

SQLQUERY_EXECUTE_URL = "/api/v1/sqlquery/execute/"
RAW_DEVICE_ID = "SN-7788990001"
RAW_OWNER_PHONE = "13812345678"


@pytest.fixture
def iotdb_query_api(db, super_user):
    from rest_framework.test import APIClient

    from common.config import SysConfig
    from sql.models import DataMaskingColumns, DataMaskingRules, Instance

    instance = Instance.objects.create(
        instance_name="iotdb_masking_ins",
        type="slave",
        db_type="iotdb",
        host="iotdb-host",
        port=6667,
        user="root",
        password="root",
    )
    phone_rule = DataMaskingRules.objects.create(
        rule_type=1, rule_regex="(.{3})(.*)(.{4})", hide_group=2
    )
    DataMaskingRules.objects.create(
        rule_type=6, rule_regex="(.{3})(.*)(.{2})", hide_group=2
    )
    for rule_type, column_name in ((6, "device_id"), (1, "owner_phone")):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=instance,
            table_schema="demo",
            table_name="sensor",
            column_name=column_name,
        )
    config = SysConfig()
    config.set("data_masking", True)
    config.set("query_check", True)
    client = APIClient()
    client.force_authenticate(user=super_user)
    yield client, phone_rule
    config.set("data_masking", False)
    config.set("query_check", False)


def _post_iotdb_query(client, sql, columns, rows):
    session = Mock()
    session.execute_query_statement.side_effect = lambda *args, **kwargs: FakeDataSet(
        columns, [make_row(row) for row in rows]
    )
    with patch("sql.engines.iotdb.TableSession", return_value=session):
        response = client.post(
            SQLQUERY_EXECUTE_URL,
            {
                "instance_name": "iotdb_masking_ins",
                "db_name": "demo",
                "sql_content": sql,
                "limit_num": 100,
            },
            format="json",
        )
    assert response.status_code == 200
    return response, session


def _tag_attribute_fields():
    return [
        Field(TSDataType.STRING, RAW_DEVICE_ID.encode()),
        Field(TSDataType.STRING, RAW_OWNER_PHONE.encode()),
    ]


MASKING_QUERY_CASES = [
    pytest.param(
        "SELECT device_id, owner_phone, temperature FROM sensor",
        ["device_id", "owner_phone", "temperature"],
        [_tag_attribute_fields() + [Field(TSDataType.DOUBLE, 21.5)]],
        ["SN-****01", "138****5678", 21.5],
        id="select",
    ),
    pytest.param(
        "SHOW DEVICES FROM sensor",
        ["device_id", "owner_phone"],
        [_tag_attribute_fields()],
        ["SN-****01", "138****5678"],
        id="show-devices",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize("sql,columns,rows,expected_row", MASKING_QUERY_CASES)
def test_query_api_masks_tag_and_attribute_values(
    iotdb_query_api, sql, columns, rows, expected_row
):
    client, _ = iotdb_query_api

    response, session = _post_iotdb_query(client, sql, columns, rows)

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["column_list"] == columns
    assert body["data"]["rows"] == [expected_row]
    assert body["data"]["is_masked"] is True
    assert RAW_DEVICE_ID not in response.content.decode()
    assert RAW_OWNER_PHONE not in response.content.decode()
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize("sql,columns,rows,expected_row", MASKING_QUERY_CASES)
def test_query_api_rejects_result_when_masking_rule_fails(
    iotdb_query_api, sql, columns, rows, expected_row
):
    client, phone_rule = iotdb_query_api
    phone_rule.rule_regex = "("
    phone_rule.save()

    response, _ = _post_iotdb_query(client, sql, columns, rows)

    body = response.json()
    assert body["status"] == 1
    assert body["msg"].startswith("数据脱敏异常")
    assert body["data"] == {}
    assert RAW_DEVICE_ID not in response.content.decode()
    assert RAW_OWNER_PHONE not in response.content.decode()
