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
        "show databases",
        "SHOW DEVICES FROM sensor WHERE device_id = 'd1'",
        "DESC sensor;",
        "describe sensor",
        'DESCRIBE "sensor"',
        "SELECT * FROM sensor WHERE limit = 1",
        "SELECT * FROM sensor ORDER BY limit",
    ]:
        result = engine.query_check(db_name="demo", sql=sql)
        assert result["bad_query"] is False, sql


def test_query_check_strips_comments_and_extra_statements(engine):
    result = engine.query_check(
        db_name="demo",
        sql="-- first\nSELECT time FROM sensor; DROP TABLE sensor",
    )

    assert result["bad_query"] is False
    assert result["filtered_sql"] == "SELECT time FROM sensor"


# 运维/管理类 SHOW 与系统库查询：首版不对普通查询开放。
ADMIN_STATEMENTS = [
    "SHOW CLUSTER",
    "SHOW CLUSTER DETAILS",
    "SHOW QUERIES",
    "SHOW REGIONS",
    "SHOW DATANODES",
    "SHOW CONFIGNODES",
    "SHOW VARIABLES",
    "SHOW USERS",
    "LIST USER",
    "SHOW CURRENT_USER",
    "SHOW CURRENT_SQL_DIALECT",
    "SHOW FUNCTIONS",
    "SHOW PIPES",
    "SHOW TOPICS",
    "SHOW SUBSCRIPTIONS",
    "SHOW CREATE TABLE sensor",
    "SHOW TABLES DETAILS",
    "SHOW TABLES FROM other_db",
    "SHOW DEVICES",
    "DESC other_db.sensor",
    "SELECT * FROM information_schema.queries",
    'SELECT * FROM "information_schema"."configurations"',
    "SELECT * FROM sensor WHERE device_id IN "
    "(SELECT query_id FROM information_schema.current_queries)",
]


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
    ]
    + ADMIN_STATEMENTS,
)
def test_query_check_rejects_non_read_only_or_empty_sql(engine, sql):
    result = engine.query_check(db_name="demo", sql=sql)

    assert result["bad_query"] is True
    assert result["msg"]


@pytest.mark.parametrize("db_name", ["information_schema", "INFORMATION_SCHEMA"])
def test_query_check_rejects_system_database_context(engine, db_name):
    result = engine.query_check(db_name=db_name, sql="SELECT * FROM queries")

    assert result["bad_query"] is True
    assert "系统库" in result["msg"]


@pytest.mark.parametrize("sql", ADMIN_STATEMENTS)
@patch("sql.engines.iotdb.TableSession")
def test_query_rejects_admin_statements(mock_table_session, engine, sql):
    mock_table_session.return_value.execute_query_statement.return_value = FakeDataSet(
        ["value"], []
    )

    result = engine.query(db_name="demo", sql=sql)

    assert result.error
    mock_table_session.assert_not_called()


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


@pytest.mark.parametrize(
    "sql,expected",
    [
        pytest.param(
            "SELECT device_id FROM sensor WHERE device_id IN "
            "(SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
            id="where-in-subquery",
        ),
        pytest.param(
            "SELECT * FROM sensor WHERE EXISTS (SELECT 1 FROM private_db.sensor)",
            ["demo", "private_db"],
            id="exists-subquery",
        ),
        pytest.param(
            "SELECT * FROM sensor s JOIN private_db.sensor p "
            "ON s.device_id = p.device_id",
            ["demo", "private_db"],
            id="join",
        ),
        pytest.param(
            "SELECT * FROM sensor limit, private_db.sensor",
            ["demo", "private_db"],
            id="keyword-alias-comma-join",
        ),
        pytest.param(
            'SELECT * FROM "PRIVATE_DB" . sensor',
            ["demo", "private_db"],
            id="quoted-upper-case",
        ),
        pytest.param(
            "SHOW DEVICES FROM private_db.sensor",
            ["demo", "private_db"],
            id="show-devices",
        ),
        pytest.param(
            "SELECT s.device_id FROM sensor s WHERE s.temperature > 1",
            ["demo"],
            id="table-alias",
        ),
        pytest.param(
            "SELECT demo.sensor.owner_phone FROM demo.sensor",
            ["demo"],
            id="three-part-column-reference",
        ),
        pytest.param("SHOW TABLES", ["demo"], id="show-tables"),
        pytest.param("SHOW DATABASES", None, id="show-databases"),
    ],
)
@patch.object(IoTDBEngine, "query")
def test_query_databases_collects_every_reference(mock_query, engine, sql, expected):
    mock_query.return_value = ResultSet(rows=[("demo",), ("private_db",)])

    assert engine.query_databases("demo", sql) == expected


@patch.object(IoTDBEngine, "query")
def test_query_databases_treats_alias_named_like_database_as_database(
    mock_query, engine
):
    mock_query.return_value = ResultSet(rows=[("demo",), ("private_db",)])

    assert engine.query_databases(
        "demo",
        "SELECT private_db.secret FROM private_db.sensor private_db",
    ) == ["demo", "private_db"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM sensor WHERE device_id IN (SELECT device_id FROM other",
        "SELECT * FROM sensor)",
        "DROP DATABASE demo",
    ],
)
def test_query_databases_rejects_unparseable_sql(engine, sql):
    with pytest.raises(ValueError):
        engine.query_databases("demo", sql)


@pytest.fixture
def masking_rules(db):
    from sql.models import DataMaskingColumns, DataMaskingRules, Instance

    instance = Instance.objects.create(
        instance_name="iotdb_masking_unit",
        type="slave",
        db_type="iotdb",
        host="iotdb-host",
        port=6667,
        user="root",
        password="root",
    )
    DataMaskingRules.objects.create(
        rule_type=1, rule_regex="(.{3})(.*)(.{4})", hide_group=2
    )
    DataMaskingColumns.objects.create(
        rule_type=1,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor",
        column_name="owner_phone",
    )
    return IoTDBEngine(instance=instance)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns",
    [
        pytest.param(
            "SELECT owner_phone, owner_phone FROM sensor",
            ["owner_phone", "owner_phone"],
            id="duplicate-columns",
        ),
        pytest.param(
            "SELECT OWNER_PHONE, owner_phone FROM sensor",
            ["OWNER_PHONE", "owner_phone"],
            id="duplicate-columns-mixed-case",
        ),
        pytest.param(
            'SELECT owner_phone AS p, s.owner_phone "Phone" FROM sensor s',
            ["p", "Phone"],
            id="aliases",
        ),
        pytest.param(
            "SELECT owner_phone minus FROM sensor",
            ["minus"],
            id="alias-named-minus",
        ),
    ],
)
def test_query_masking_masks_every_output_position(masking_rules, sql, columns):
    resultset = ResultSet(column_list=columns, rows=[("13812345678",) * len(columns)])

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert not result.error
    assert result.rows == [("138****5678",) * len(columns)]
    assert result.is_masked is True
    assert result.mask_rule_hit is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,rows",
    [
        (
            "SELECT device_id, temperature FROM sensor WHERE owner_phone = '1' "
            "ORDER BY owner_phone",
            ["device_id", "temperature"],
            [("a", 1)],
        ),
        (
            "SELECT device_id FROM sensor WHERE device_id IN "
            "(SELECT device_id FROM sensor WHERE owner_phone IS NOT NULL)",
            ["device_id"],
            [("a",)],
        ),
        (
            "SELECT date_bin(1h, time) AS t, avg(temperature) FROM sensor GROUP BY 1",
            ["t", "avg"],
            [(1, 2.5)],
        ),
    ],
)
def test_query_masking_reports_no_hit_when_masked_column_not_returned(
    masking_rules, sql, columns, rows
):
    resultset = ResultSet(column_list=columns, rows=rows)

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert not result.error
    assert result.rows == rows
    assert result.is_masked is False
    assert result.mask_rule_hit is False


@pytest.mark.django_db
def test_query_masking_masks_show_devices(masking_rules):
    resultset = ResultSet(
        column_list=["device_id", "owner_phone"],
        rows=[("tagA", "13812345678")],
    )

    result = masking_rules.query_masking(
        db_name="demo", sql="SHOW DEVICES FROM sensor", resultset=resultset
    )

    assert not result.error
    assert result.rows == [("tagA", "138****5678")]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_without_rules_reports_no_hit(masking_rules):
    from sql.models import DataMaskingColumns

    DataMaskingColumns.objects.update(active=False)
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo", sql="SELECT owner_phone FROM sensor", resultset=resultset
    )

    assert not result.error
    assert result.rows == [("13812345678",)]
    assert result.is_masked is False
    assert result.mask_rule_hit is False


def test_query_masking_skips_non_select(engine):
    resultset = ResultSet(column_list=["value"], rows=[(1,)], full_sql="show tables")

    result = engine.query_masking(
        db_name="demo", sql="show tables", resultset=resultset
    )

    assert result is resultset
    assert result.is_masked is False


def test_query_masking_requires_column_list(engine):
    resultset = ResultSet(column_list=[], rows=[("tag_id",)])

    result = engine.query_masking(
        db_name="demo", sql="select tag_id from readings", resultset=resultset
    )

    assert "列名" in result.error
    assert result.is_masked is False


@pytest.mark.django_db
def test_query_masking_reports_bad_rule(masking_rules):
    from sql.models import DataMaskingRules

    DataMaskingRules.objects.filter(rule_type=1).update(rule_regex="(")
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo", sql="SELECT owner_phone FROM sensor", resultset=resultset
    )

    assert result.error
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
        "INSERT INTO demo.sensor VALUES",
        "INSERT INTO demo.sensor (time, x)",
        "INSERT INTO demo.sensor (time, x) VALUES",
        "INSERT INTO demo.sensor VALUES (1, 1) garbage",
        "INSERT INTO demo.sensor SELECT",
        "INSERT INTO demo.sensor SELECT FROM sensor",
        "INSERT INTO demo.sensor TABLE",
        "UPDATE demo.sensor SET x = 1 garbage",
        "UPDATE demo.sensor SET x =",
        "UPDATE demo.sensor SET x = 1 WHERE",
        "UPDATE demo.sensor SET x = 1 WHERE tag =",
        "UPDATE demo.sensor SET x = 1, y = 2 garbage",
        "DELETE FROM demo.sensor WHERE",
        "DELETE DEVICES FROM demo.sensor WHERE",
        "DELETE FROM demo.sensor WHERE tag =",
        "DELETE FROM demo.sensor WHERE tag = 1 garbage",
        "INSERT INTO demo.sensor ()",
        "INSERT INTO demo.sensor (time x) VALUES (1, 1)",
        "INSERT INTO demo.sensor (time,) VALUES (1, 1)",
        "INSERT INTO demo.sensor SELECT * FROM demo.sensor WHERE",
        "INSERT INTO demo.sensor SELECT * FROM demo.sensor WHERE time =",
        "INSERT INTO demo.sensor (time, x) VALUES (1, 1),",
        "INSERT INTO demo.sensor TABLE sensor garbage",
        "INSERT INTO demo.sensor (time, x) (SELECT * FROM sensor) garbage",
        "INSERT INTO demo.sensor (time, x) (SELECT)",
        "INSERT INTO demo.sensor garbage",
        "INSERT INTO demo.sensor",
        "INSERT INTO demo.sensor (time, x) VALUES (1, 1",
        "UPDATE demo.sensor SET x = JOIN",
        "UPDATE demo.sensor SET x = CASE WHEN x > 1 THEN 1",
        "UPDATE demo.sensor SET x = ()",
        "UPDATE demo.sensor SET x = 1 WHERE AND x = 1",
        "UPDATE demo.sensor SET x = 1 WHERE x = [1]",
        "UPDATE demo.sensor SET x = 1 WHERE x = NATURAL",
        "UPDATE demo.sensor SET x = 1 WHERE time > 2020-01-01T00:00",
        "UPDATE demo.sensor SET x = 1 WHERE time > 2020-01-01 T",
        "UPDATE demo.sensor SET x = 1 WHERE time > 2020-01-01 T 00:00",
        "UPDATE demo.sensor SET x = 1 WHERE time > 2020-01-01 00:00",
        "UPDATE demo.sensor SET x = lower(x",
        "UPDATE demo.sensor SET",
        "UPDATE demo.sensor SET x = 1,",
        "UPDATE demo.sensor SET x 1",
        "UPDATE demo.sensor SET x = 1 WHERE x = 1 WHERE y = 2",
        "UPDATE demo.sensor WHERE x = 1",
        "UPDATE demo.sensor SET x = 'unterminated",
        "DELETE FROM demo.sensor garbage",
        "DELETE FROM demo.sensor WHERE x = 1 WHERE y = 2",
        "DELETE FROM demo.sensor WHERE (x = 1",
    ],
)
def test_execute_check_rejects_malformed_dml(sql):
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(db_name="demo", sql=sql)

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    engine.query.assert_not_called()


def test_execute_check_accepts_valid_dml_variants():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            INSERT INTO sensor(time, x) VALUES (1, 1);
            INSERT INTO sensor(time, x) VALUES (1, 1), (2, 2);
            INSERT INTO sensor SELECT * FROM sensor;
            INSERT INTO sensor (SELECT * FROM sensor);
            INSERT INTO sensor (time, x) TABLE sensor;
            UPDATE sensor SET x = x + 1, attr = lower(attr)
                WHERE time > NOW() - 1h30m;
            UPDATE sensor SET attr = CASE WHEN x > 1 THEN 'a' ELSE 'b' END
                WHERE tag IS NOT NULL;
            DELETE FROM sensor;
            DELETE FROM sensor WHERE time > 2020-01-01T00:00:00;
            DELETE DEVICES FROM sensor WHERE tag = 'new';
        """,
    )

    assert result.error_count == 0
    assert [row.errlevel for row in result.rows] == [0] * 10


def test_execute_check_accepts_extended_dml_forms():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            INSERT INTO sensor SELECT DISTINCT x FROM sensor;
            UPDATE sensor SET x = 1 WHERE time > 2020-01-01;
            UPDATE sensor SET x = 1 WHERE time > 2020-01-01 00:00:00;
            UPDATE sensor SET x = 1 WHERE time > 2020-01-01 T 00:00:00;
            UPDATE sensor SET x = 1 WHERE time > 2020-01-01T00:00:00+08:00;
            UPDATE sensor SET x = 1 WHERE time > 2020.01.01;
            UPDATE sensor SET x = 1 WHERE time > NOW() - 1h 30m;
            UPDATE sensor SET x = CASE WHEN (x > 1) THEN 'a' ELSE 'b' END;
            UPDATE sensor SET x = 1 WHERE sensor.x > 0;
            UPDATE sensor SET x = 1 WHERE demo.func(x) > 0;
            UPDATE sensor SET x = 1 WHERE "tag" = 'new';
            UPDATE sensor SET x = 1 WHERE "lower"(tag) = 'new';
        """,
    )

    assert result.error_count == 0
    assert all(row.errlevel == 0 for row in result.rows)


@pytest.mark.parametrize(
    "sql",
    [
        "DROP DATABASE information_schema",
        "DROP DATABASE __internal",
        "DROP DATABASE IF EXISTS information_schema",
        "CREATE DATABASE information_schema",
        "CREATE TABLE information_schema.leak (time TIMESTAMP TIME, value TEXT FIELD)",
        "ALTER DATABASE __internal SET PROPERTIES TTL = 1",
        "INSERT INTO demo.sensor SELECT * FROM information_schema.queries",
        "DROP TABLE __internal.sensor",
    ],
)
def test_execute_check_rejects_system_database_references(sql):
    engine = make_audit_engine(
        databases=("information_schema", "__internal", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(db_name="demo", sql=sql)

    assert result.error_count == 1
    assert result.rows[0].errlevel == 2
    assert "系统库" in result.rows[0].errormessage
    engine.query.assert_not_called()


def test_execute_check_rejects_system_database_context():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": ["sensor"]},
    )

    result = engine.execute_check(
        db_name="information_schema",
        sql="DROP TABLE demo.sensor",
    )

    assert result.error_count == 1
    assert "系统库" in result.rows[0].errormessage
    engine.query.assert_not_called()


def test_execute_check_allows_system_database_like_names():
    engine = make_audit_engine(
        databases=("information_schema", "demo"),
        tables={"demo": []},
    )

    result = engine.execute_check(
        db_name="demo",
        sql="""
            CREATE DATABASE information_schema_demo;
            CREATE TABLE demo.information_schema (x INT32 FIELD);
        """,
    )

    assert result.error_count == 0
    assert [row.errlevel for row in result.rows] == [0, 0]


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


@patch("sql.engines.iotdb.TableSession")
def test_execute_rejects_system_database_references(mock_table_session, engine):
    session = Mock()
    mock_table_session.return_value = session

    result = engine.execute(
        db_name="demo",
        sql=(
            "INSERT INTO demo.sensor(time, x) "
            "SELECT time, x FROM information_schema.queries"
        ),
    )

    assert result.error
    assert "系统库" in result.error
    session.execute_non_query_statement.assert_not_called()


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


# ---------------------------------------------------------------------------
# 非管理员查询用户：资源组 + query_submit 权限 + 库级查询权限，
# 确认正常查表、查设备不受影响，管理类命令不开放。
# ---------------------------------------------------------------------------


@pytest.fixture
def iotdb_normal_query_api(iotdb_query_api, normal_user):
    from datetime import date, timedelta

    from django.contrib.auth.models import Permission
    from rest_framework.test import APIClient

    from sql.models import Instance, QueryPrivileges, ResourceGroup

    instance = Instance.objects.get(instance_name="iotdb_masking_ins")
    group = ResourceGroup.objects.create(group_name="iotdb_query_group")
    instance.resource_group.add(group)
    normal_user.resource_group.add(group)
    normal_user.user_permissions.add(Permission.objects.get(codename="query_submit"))
    QueryPrivileges.objects.create(
        user_name=normal_user.username,
        user_display=normal_user.display,
        instance=instance,
        db_name="demo",
        table_name="",
        valid_date=date.today() + timedelta(days=1),
        limit_num=100,
        priv_type=1,
    )
    assert not normal_user.is_superuser
    assert not normal_user.has_perm("sql.query_all_instances")
    client = APIClient()
    client.force_authenticate(user=normal_user)
    return client


@pytest.mark.django_db
@pytest.mark.parametrize("sql,columns,rows,expected_row", MASKING_QUERY_CASES)
def test_query_api_normal_user_queries_table_and_devices(
    iotdb_normal_query_api, sql, columns, rows, expected_row
):
    response, session = _post_iotdb_query(iotdb_normal_query_api, sql, columns, rows)

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [expected_row]
    assert body["data"]["is_masked"] is True
    assert RAW_DEVICE_ID not in response.content.decode()
    assert RAW_OWNER_PHONE not in response.content.decode()
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,rows",
    [
        (
            "SHOW TABLES",
            ["TableName", "TTL(ms)"],
            [[Field(TSDataType.STRING, b"sensor"), Field(TSDataType.STRING, b"INF")]],
        ),
        (
            "DESC sensor",
            ["ColumnName", "DataType", "Category"],
            [
                [
                    Field(TSDataType.STRING, b"device_id"),
                    Field(TSDataType.STRING, b"STRING"),
                    Field(TSDataType.STRING, b"TAG"),
                ]
            ],
        ),
    ],
    ids=["show-tables", "desc"],
)
def test_query_api_normal_user_reads_metadata(
    iotdb_normal_query_api, sql, columns, rows
):
    response, session = _post_iotdb_query(iotdb_normal_query_api, sql, columns, rows)

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["column_list"] == columns
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize("sql", ADMIN_STATEMENTS)
def test_query_api_normal_user_cannot_run_admin_statements(iotdb_normal_query_api, sql):
    response, session = _post_iotdb_query(iotdb_normal_query_api, sql, ["value"], [])

    body = response.json()
    assert body["status"] == 1
    assert body["msg"]
    assert body["data"] == {}
    session.execute_query_statement.assert_not_called()


def _grant_database(user, db_name):
    from datetime import date, timedelta

    from sql.models import Instance, QueryPrivileges

    QueryPrivileges.objects.create(
        user_name=user.username,
        user_display=user.display,
        instance=Instance.objects.get(instance_name="iotdb_masking_ins"),
        db_name=db_name,
        table_name="",
        valid_date=date.today() + timedelta(days=1),
        limit_num=50,
        priv_type=1,
    )


CROSS_DATABASE_QUERIES = [
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN "
        "(SELECT device_id FROM private_db.sensor)",
        "SN-****01",
        id="where-in-subquery",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE EXISTS "
        "(SELECT 1 FROM private_db.sensor)",
        "SN-****01",
        id="exists-subquery",
    ),
    pytest.param(
        "SELECT s.device_id FROM sensor s JOIN private_db.sensor p "
        "ON s.device_id = p.device_id",
        "SN-****01",
        id="join",
    ),
    pytest.param(
        "SELECT s.device_id FROM sensor s, private_db.sensor p",
        "SN-****01",
        id="comma-join",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize("sql,expected", CROSS_DATABASE_QUERIES)
def test_query_api_normal_user_cannot_read_unauthorized_database_in_subquery(
    iotdb_normal_query_api, sql, expected
):
    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        sql,
        ["device_id"],
        [[Field(TSDataType.STRING, RAW_DEVICE_ID.encode())]],
    )

    body = response.json()
    assert body["status"] == 2
    assert "private_db" in body["msg"]
    assert body["data"] == {}
    session.execute_query_statement.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("sql,expected", CROSS_DATABASE_QUERIES)
def test_query_api_normal_user_reads_cross_database_when_both_granted(
    iotdb_normal_query_api, normal_user, sql, expected
):
    _grant_database(normal_user, "private_db")

    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        sql,
        ["device_id"],
        [[Field(TSDataType.STRING, RAW_DEVICE_ID.encode())]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    # 脱敏规则按源表生效：只有 demo.sensor 的 device_id 配置了脱敏。
    assert body["data"]["rows"] == [[expected]]
    session.execute_query_statement.assert_called_once()
    # 两个库中较小的行数限制生效。
    assert session.execute_query_statement.call_args[0][0].endswith("LIMIT 50")


@pytest.mark.django_db
def test_query_api_rejects_backslash_escape_cross_database_bypass(
    iotdb_normal_query_api,
):
    sql = (
        "SELECT device_id FROM sensor WHERE device_id = '"
        + chr(92)
        + "' OR device_id IN (SELECT device_id FROM private_db.sensor) "
        "OR device_id = 'x' -- '"
    )
    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        sql,
        ["device_id"],
        [[Field(TSDataType.STRING, RAW_DEVICE_ID.encode())]],
    )

    body = response.json()
    assert body["status"] == 2
    assert "private_db" in body["msg"]
    assert body["data"] == {}
    session.execute_query_statement.assert_not_called()


@pytest.mark.django_db
def test_query_api_normal_user_cannot_show_all_databases(iotdb_normal_query_api):
    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        "SHOW DATABASES",
        ["Database"],
        [[Field(TSDataType.STRING, b"private_db")]],
    )

    body = response.json()
    assert body["status"] == 2
    assert body["data"] == {}
    assert "private_db" not in response.content.decode()
    session.execute_query_statement.assert_not_called()


@pytest.mark.django_db
def test_query_api_user_with_all_database_privilege_can_show_databases(
    iotdb_normal_query_api, normal_user
):
    _grant_database(normal_user, "*")

    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        "SHOW DATABASES",
        ["Database"],
        [[Field(TSDataType.STRING, b"private_db")]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["private_db"]]
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
def test_query_api_masks_every_duplicate_column(iotdb_query_api):
    client, _ = iotdb_query_api
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, _ = _post_iotdb_query(
        client,
        "SELECT owner_phone, OWNER_PHONE, owner_phone AS p FROM sensor",
        ["owner_phone", "OWNER_PHONE", "p"],
        [[phone, phone, phone]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["138****5678"] * 3]
    assert body["data"]["is_masked"] is True
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
def test_query_api_rejects_lateral_alias_leak(iotdb_query_api):
    client, _ = iotdb_query_api
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, session = _post_iotdb_query(
        client,
        "SELECT owner_phone AS p, p FROM sensor",
        ["p", "p"],
        [[phone, phone]],
    )

    body = response.json()
    assert body["status"] == 1
    assert body["msg"].startswith("数据脱敏异常")
    assert body["data"] == {}
    assert RAW_OWNER_PHONE not in response.content.decode()
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
def test_query_api_marks_unmasked_result_and_query_log(iotdb_query_api):
    from sql.models import QueryLog

    client, _ = iotdb_query_api

    response, _ = _post_iotdb_query(
        client,
        "SELECT temperature FROM sensor",
        ["temperature"],
        [[Field(TSDataType.DOUBLE, 21.5)]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["is_masked"] is False
    assert body["data"]["mask_rule_hit"] is False
    log = QueryLog.objects.get(instance_name="iotdb_masking_ins")
    assert log.masking is False
    assert log.hit_rule is False


@pytest.mark.django_db
def test_query_api_marks_masked_result_and_query_log(iotdb_query_api):
    from sql.models import QueryLog

    client, _ = iotdb_query_api

    response, _ = _post_iotdb_query(
        client,
        "SELECT owner_phone FROM sensor",
        ["owner_phone"],
        [[Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["is_masked"] is True
    assert body["data"]["mask_rule_hit"] is True
    log = QueryLog.objects.get(instance_name="iotdb_masking_ins")
    assert log.masking is True
    assert log.hit_rule is True


BACKSLASH = "\\"
MASK_ESCAPE_BYPASS = (
    f"SELECT '{BACKSLASH}' AS a, upper(owner_phone) AS b, "
    f"'{BACKSLASH}' AS c FROM sensor -- '"
)
XDB_ESCAPE_BYPASS = (
    f"SELECT device_id FROM sensor WHERE device_id = '{BACKSLASH}' OR device_id IN "
    f"(SELECT device_id FROM private_db.sensor) OR device_id = 'x' -- '"
)


@pytest.mark.parametrize(
    "sql,expected",
    [
        (XDB_ESCAPE_BYPASS, ["demo", "private_db"]),
        (
            "SELECT device_id FROM sensor WHERE device_id = 'it''s' OR device_id IN "
            "(SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
        ),
        (
            "SELECT demo.sensor.owner_phone FROM sensor WHERE device_id IN "
            "(SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
        ),
        (
            "SELECT device_id FROM sensor WHERE device_id IN "
            "(SELECT device_id FROM private_db.sensor /* ' */)",
            ["demo", "private_db"],
        ),
        (
            "SELECT device_id FROM sensor -- '\n WHERE device_id IN "
            "(SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
        ),
        (
            "SELECT device_id FROM sensor WHERE device_id = U&'\\0061' AND device_id IN "
            "(SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
        ),
        (
            "SELECT device_id FROM sensor WHERE device_id = X'0a' AND device_id IN "
            "(SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
        ),
    ],
)
@patch.object(IoTDBEngine, "query")
def test_query_databases_lexes_like_iotdb(mock_query, engine, sql, expected):
    mock_query.return_value = ResultSet(rows=[("demo",), ("private_db",)])

    assert engine.query_databases("demo", sql) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM sensor WHERE device_id = 'unclosed",
        'SELECT "unclosed FROM sensor',
        "SELECT * FROM sensor /* unclosed",
        "SELECT `owner_phone` FROM sensor",
        f"SELECT {BACKSLASH} FROM sensor",
        "SELECT * FROM sensor WHERE x = 'a' # comment",
    ],
)
def test_query_databases_rejects_malformed_or_unsupported_syntax(engine, sql):
    with pytest.raises(ValueError):
        engine.query_databases("demo", sql)


@pytest.mark.django_db
def test_query_masking_rejects_backslash_escaped_bypass(masking_rules):
    resultset = ResultSet(
        column_list=["a", "b", "c"], rows=[("\\", "13812345678", "x")]
    )

    result = masking_rules.query_masking(
        db_name="demo", sql=MASK_ESCAPE_BYPASS, resultset=resultset
    )

    assert "表达式" in result.error


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "/* lead */ SELECT owner_phone FROM sensor",
        "-- lead\nSELECT owner_phone FROM sensor",
        "SELECT owner_phone FROM sensor /* tail */",
    ],
)
def test_query_masking_handles_comments(masking_rules, sql):
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert not result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * AS x FROM sensor",
        "SELECT count(t.*) FROM sensor t",
    ],
)
def test_query_masking_rejects_wildcard_with_rename(masking_rules, sql):
    resultset = ResultSet(column_list=["a"], rows=[("13812345678",)])

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert "通配符" in result.error


@pytest.mark.django_db
def test_query_masking_allows_expression_without_masked_column(masking_rules):
    resultset = ResultSet(column_list=["n", "avg"], rows=[(3, 21.5)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT count(*) AS n, avg(temperature) FROM sensor",
        resultset=resultset,
    )

    assert not result.error
    assert result.rows == [(3, 21.5)]
    assert result.is_masked is False
    assert result.mask_rule_hit is False


@patch.object(IoTDBEngine, "query")
def test_query_databases_resolves_table_alias_instead_of_database(mock_query, engine):
    assert engine.query_databases(
        "demo", "SELECT private_db.device_id FROM sensor AS private_db"
    ) == ["demo"]
    assert engine.query_databases(
        "demo", 'SELECT "private_db".device_id FROM sensor "private_db"'
    ) == ["demo"]
    mock_query.assert_not_called()


@pytest.mark.django_db
def test_query_api_allows_table_alias_with_database_name(iotdb_normal_query_api):
    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        "SELECT private_db.device_id FROM sensor AS private_db",
        ["device_id"],
        [[Field(TSDataType.STRING, RAW_DEVICE_ID.encode())]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["SN-****01"]]
    assert "无private_db" not in response.content.decode()
    session.execute_query_statement.assert_called_once()
    assert session.execute_query_statement.call_args[0][0].startswith(
        "SELECT private_db.device_id FROM sensor AS private_db"
    )


@pytest.fixture
def cross_table_masking_rules(db):
    from sql.models import DataMaskingColumns, DataMaskingRules, Instance

    instance = Instance.objects.create(
        instance_name="iotdb_cross_table_masking",
        type="slave",
        db_type="iotdb",
        host="iotdb-host",
        port=6667,
        user="root",
        password="root",
    )
    DataMaskingRules.objects.create(
        rule_type=1, rule_regex="(.{3})(.*)(.{4})", hide_group=2
    )
    DataMaskingRules.objects.create(
        rule_type=6, rule_regex="(.{3})(.*)(.{2})", hide_group=2
    )
    for schema, table, rule_type in (
        ("demo", "sensor_a", 1),
        ("demo", "sensor_b", 6),
        ("private_db", "sensor", 6),
    ):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=instance,
            table_schema=schema,
            table_name=table,
            column_name="owner_phone",
        )
    DataMaskingColumns.objects.create(
        rule_type=1,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor_b",
        column_name="device_id",
    )
    return IoTDBEngine(instance=instance)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,column,value,expected",
    [
        pytest.param(
            "SELECT owner_phone FROM sensor_a",
            "owner_phone",
            "13812345678",
            "138****5678",
            id="table-a",
        ),
        pytest.param(
            "SELECT b.owner_phone FROM sensor_b b",
            "owner_phone",
            "13812345678",
            "138****78",
            id="table-b-alias",
        ),
        pytest.param(
            "SELECT owner_phone FROM private_db.sensor",
            "owner_phone",
            "13812345678",
            "138****78",
            id="other-database-same-table-name",
        ),
        pytest.param(
            'SELECT "private_db".device_id FROM sensor_b AS "private_db"',
            "device_id",
            "SN-7788990001",
            "SN-****0001",
            id="alias-named-like-database",
        ),
    ],
)
def test_query_masking_resolves_rules_by_source_table(
    cross_table_masking_rules, sql, column, value, expected
):
    resultset = ResultSet(column_list=[column], rows=[(value,)])

    result = cross_table_masking_rules.query_masking(
        db_name="demo", sql=sql, resultset=resultset
    )

    assert not result.error, result.error
    assert result.rows == [(expected,)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_masks_each_join_column_with_its_table_rule(
    cross_table_masking_rules,
):
    resultset = ResultSet(
        column_list=["owner_phone", "owner_phone"],
        rows=[("13812345678", "13812345678")],
    )

    result = cross_table_masking_rules.query_masking(
        db_name="demo",
        sql="SELECT a.owner_phone, b.owner_phone FROM sensor_a a "
        "JOIN sensor_b b ON a.device_id = b.device_id",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678", "138****78")]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_show_devices_uses_source_table_rule(
    cross_table_masking_rules,
):
    resultset = ResultSet(
        column_list=["device_id", "owner_phone"], rows=[("a", "13812345678")]
    )

    result = cross_table_masking_rules.query_masking(
        db_name="demo",
        sql="SHOW DEVICES FROM sensor_b",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("a", "138****78")]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_wildcard_uses_each_source_table_rule(
    cross_table_masking_rules,
):
    resultset = ResultSet(
        column_list=["device_id", "owner_phone", "temperature"],
        rows=[("SN-7788990001", "13812345678", 21.5)],
    )

    result = cross_table_masking_rules.query_masking(
        db_name="demo",
        sql="SELECT * FROM sensor_a",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("SN-7788990001", "138****5678", 21.5)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_api_masks_join_columns_with_different_table_rules(iotdb_query_api):
    from sql.models import DataMaskingColumns, Instance

    client, _ = iotdb_query_api
    instance = Instance.objects.get(instance_name="iotdb_masking_ins")
    DataMaskingColumns.objects.create(
        rule_type=1,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor_a",
        column_name="owner_phone",
    )
    DataMaskingColumns.objects.create(
        rule_type=6,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor_b",
        column_name="owner_phone",
    )
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, _ = _post_iotdb_query(
        client,
        "SELECT a.owner_phone, b.owner_phone FROM sensor_a a "
        "JOIN sensor_b b ON a.device_id = b.device_id",
        ["owner_phone", "owner_phone"],
        [[phone, phone]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["138****5678", "138****78"]]
    assert body["data"]["is_masked"] is True
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
def test_query_api_show_devices_uses_source_table_rules(iotdb_query_api):
    from sql.models import DataMaskingColumns, Instance

    client, _ = iotdb_query_api
    instance = Instance.objects.get(instance_name="iotdb_masking_ins")
    DataMaskingColumns.objects.create(
        rule_type=6,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor_b",
        column_name="owner_phone",
    )

    response, _ = _post_iotdb_query(
        client,
        "SHOW DEVICES FROM sensor_b",
        ["device_id", "owner_phone"],
        [
            [
                Field(TSDataType.STRING, b"tagA"),
                Field(TSDataType.STRING, RAW_OWNER_PHONE.encode()),
            ]
        ],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["tagA", "138****78"]]
    assert body["data"]["is_masked"] is True
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
def test_query_api_rejects_unqualified_column_across_tables(iotdb_query_api):
    from sql.models import DataMaskingColumns, Instance

    client, _ = iotdb_query_api
    instance = Instance.objects.get(instance_name="iotdb_masking_ins")
    DataMaskingColumns.objects.create(
        rule_type=6,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor_b",
        column_name="owner_phone",
    )
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, _ = _post_iotdb_query(
        client,
        "SELECT owner_phone FROM sensor_a a JOIN sensor_b b "
        "ON a.device_id = b.device_id",
        ["owner_phone"],
        [[phone]],
    )

    body = response.json()
    assert body["status"] == 1
    assert body["msg"].startswith("数据脱敏异常")
    assert body["data"] == {}
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
def test_query_masking_uses_source_rule_when_alias_matches_other_column(
    masking_rules,
):
    from sql.models import DataMaskingColumns, DataMaskingRules

    DataMaskingRules.objects.get_or_create(
        rule_type=6,
        defaults={"rule_regex": "(.{3})(.*)(.{2})", "hide_group": 2},
    )
    DataMaskingColumns.objects.create(
        rule_type=6,
        active=True,
        instance=masking_rules.instance,
        table_schema="demo",
        table_name="sensor",
        column_name="device_id",
    )
    resultset = ResultSet(column_list=["device_id"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT owner_phone AS device_id FROM sensor",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True

    resultset = ResultSet(column_list=["owner_phone"], rows=[("SN-7788990001",)])
    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT device_id AS owner_phone FROM sensor",
        resultset=resultset,
    )
    assert not result.error, result.error
    assert result.rows == [("SN-****01",)]
    assert result.is_masked is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT owner_phone AS p, p FROM sensor",
        "SELECT owner_phone AS p, upper(p) FROM sensor",
        "SELECT owner_phone AS p, p AS q FROM sensor",
    ],
)
def test_query_masking_rejects_lateral_alias_of_masked_column(masking_rules, sql):
    resultset = ResultSet(
        column_list=["p", "_col1"], rows=[("13812345678", "13812345678")]
    )

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert "前序别名" in result.error


@pytest.mark.django_db
def test_query_masking_allows_lateral_alias_of_public_column(masking_rules):
    resultset = ResultSet(column_list=["t", "x"], rows=[(21.5, 22.5)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT temperature AS t, t + 1 AS x FROM sensor",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [(21.5, 22.5)]
    assert result.is_masked is False


@pytest.mark.django_db
def test_query_masking_allows_same_name_alias_with_later_column_reference(
    masking_rules,
):
    resultset = ResultSet(
        column_list=["owner_phone", "owner_phone"],
        rows=[("13812345678", "13812345678")],
    )

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT owner_phone AS owner_phone, owner_phone FROM sensor",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678", "138****5678")]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_keeps_table_scoped_contact_rules_distinct(masking_rules):
    from sql.models import DataMaskingColumns, DataMaskingRules

    DataMaskingRules.objects.create(
        rule_type=99,
        rule_regex=r"^(.+)@(.+)$",
        hide_group=1,
    )
    DataMaskingColumns.objects.create(
        rule_type=99,
        active=True,
        instance=masking_rules.instance,
        table_schema="demo",
        table_name="other_table",
        column_name="contact",
    )
    DataMaskingColumns.objects.create(
        rule_type=1,
        active=True,
        instance=masking_rules.instance,
        table_schema="demo",
        table_name="sensor",
        column_name="contact",
    )
    resultset = ResultSet(column_list=["contact"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT contact FROM sensor",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_builtin_rule_100_masks_by_value_length(masking_rules):
    from sql.models import DataMaskingColumns, DataMaskingRules

    DataMaskingRules.objects.create(
        rule_type=100,
        rule_regex=r"^([\s\S]{0,}?)([\s\S]{0,}?)([\s\S]{0,}?)$",
        hide_group=2,
    )
    DataMaskingColumns.objects.create(
        rule_type=100,
        active=True,
        instance=masking_rules.instance,
        table_schema="demo",
        table_name="sensor",
        column_name="remark",
    )
    resultset = ResultSet(column_list=["remark"], rows=[("13812345678",), ("abcdef",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT remark FROM sensor",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",), ("ab**ef",)]
    assert result.is_masked is True
    assert "13812345678" not in str(result.rows)


@pytest.mark.django_db
def test_query_api_builtin_rule_100_never_returns_raw_value(iotdb_query_api):
    from sql.models import DataMaskingColumns, DataMaskingRules, Instance

    client, _ = iotdb_query_api
    instance = Instance.objects.get(instance_name="iotdb_masking_ins")
    DataMaskingRules.objects.create(
        rule_type=100,
        rule_regex=r"^([\s\S]{0,}?)([\s\S]{0,}?)([\s\S]{0,}?)$",
        hide_group=2,
    )
    DataMaskingColumns.objects.create(
        rule_type=100,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor",
        column_name="remark",
    )

    response, _ = _post_iotdb_query(
        client,
        "SELECT remark FROM sensor",
        ["remark"],
        [[Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["138****5678"]]
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
def test_query_api_source_rule_wins_when_alias_matches_other_masked_column(
    iotdb_query_api,
):
    client, _ = iotdb_query_api
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, _ = _post_iotdb_query(
        client,
        "SELECT owner_phone AS device_id FROM sensor",
        ["device_id"],
        [[phone]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["138****5678"]]
    assert body["data"]["is_masked"] is True
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "data_type,value,expected",
    [
        (TSDataType.INT64, 123456789, "123***789"),
        (TSDataType.INT32, 123456, "12**56"),
        (TSDataType.DOUBLE, 12345678.5, "123****8.5"),
    ],
)
def test_query_api_builtin_rule_100_masks_numeric_values(
    iotdb_query_api, data_type, value, expected
):
    from sql.models import DataMaskingColumns, DataMaskingRules, Instance, QueryLog

    client, _ = iotdb_query_api
    instance = Instance.objects.get(instance_name="iotdb_masking_ins")
    DataMaskingRules.objects.create(
        rule_type=100,
        rule_regex=r"^([\s\S]{0,}?)([\s\S]{0,}?)([\s\S]{0,}?)$",
        hide_group=2,
    )
    DataMaskingColumns.objects.create(
        rule_type=100,
        active=True,
        instance=instance,
        table_schema="demo",
        table_name="sensor",
        column_name="reading",
    )

    response, _ = _post_iotdb_query(
        client,
        "SELECT reading FROM sensor",
        ["reading"],
        [[Field(data_type, value)]],
    )

    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [[expected]]
    assert str(value) not in response.content.decode()
    log = QueryLog.objects.get(instance_name="iotdb_masking_ins")
    assert log.masking is True


@pytest.mark.django_db
def test_query_masking_explicit_alias_hides_table_name_in_join(
    cross_table_masking_rules,
):
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = cross_table_masking_rules.query_masking(
        db_name="demo",
        sql="SELECT sensor_b.owner_phone FROM sensor_a AS sensor_b "
        "JOIN sensor_b AS b ON sensor_b.device_id = b.device_id",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_alias_named_like_database_in_join(cross_table_masking_rules):
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = cross_table_masking_rules.query_masking(
        db_name="demo",
        sql="SELECT private_db.owner_phone FROM sensor_a AS private_db "
        "JOIN private_db.sensor AS p ON private_db.device_id = p.device_id",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "a""b" FROM sensor',
        "SELECT X'0a' AS b FROM sensor",
    ],
)
def test_query_check_accepts_escaped_literals(engine, sql):
    assert engine.query_check(db_name="demo", sql=sql)["bad_query"] is False


def test_filter_sql_returns_original_for_rejected_sql(engine):
    assert engine.filter_sql("DROP TABLE sensor ", 10) == "DROP TABLE sensor"


@pytest.mark.django_db
def test_query_masking_show_devices_without_current_database(
    cross_table_masking_rules,
):
    resultset = ResultSet(
        column_list=["device_id", "owner_phone"], rows=[("a", "13812345678")]
    )

    result = cross_table_masking_rules.query_masking(
        db_name=None, sql="SHOW DEVICES FROM sensor_b", resultset=resultset
    )

    assert "无法确定" in result.error


@pytest.mark.django_db
def test_query_masking_skips_unparseable_sql(masking_rules):
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo", sql="DROP TABLE sensor", resultset=resultset
    )

    assert result is resultset
    assert result.rows == [("13812345678",)]


def test_query_masking_returns_empty_resultset(engine):
    assert engine.query_masking(db_name="demo", sql="SELECT 1", resultset=None) is None


@pytest.mark.django_db
def test_query_priv_check_rejects_unparseable_iotdb_sql(
    iotdb_normal_query_api, normal_user
):
    from sql.models import Instance
    from sql.query_privileges import query_priv_check

    instance = Instance.objects.get(instance_name="iotdb_masking_ins")

    result = query_priv_check(
        normal_user, instance, "demo", "SELECT * FROM sensor WHERE x = 'unclosed", 100
    )

    assert result["status"] == 1
    assert "无法校验查询语句权限" in result["msg"]


# 首版只开放能确定库权限和脱敏来源的写法：以下历史绕过和复杂结构都必须在入口拒绝。
UNSUPPORTED_QUERIES = [
    pytest.param(
        "WITH p AS (SELECT device_id FROM private_db.sensor) SELECT device_id FROM p",
        id="cte",
    ),
    pytest.param(
        "WITH private_db AS (TABLE private_db.sensor) SELECT device_id FROM private_db",
        id="table-cte-named-like-database",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN "
        "(WITH p AS (SELECT device_id FROM private_db.sensor) SELECT device_id FROM p)",
        id="nested-cte",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN (TABLE private_db.sensor)",
        id="table-query",
    ),
    pytest.param("SELECT * FROM (VALUES 1) t", id="values"),
    pytest.param(
        "SELECT * FROM (SELECT secret FROM private_db.sensor) t", id="derived-table"
    ),
    pytest.param(
        "SELECT g.x FROM (sensor p CROSS JOIN "
        "(SELECT owner_phone AS x FROM sensor) t) g",
        id="grouped-join",
    ),
    pytest.param("SELECT * FROM (sensor)", id="parenthesized-relation"),
    pytest.param(
        "SELECT * FROM HOP(DATA => TABLE(private_db.sensor), "
        "TIMECOL => 'time', SIZE => 1h)",
        id="table-function",
    ),
    pytest.param(
        "SELECT x FROM HOP(DATA => (SELECT owner_phone AS x FROM sensor), "
        "TIMECOL => 'time', SIZE => 1h)",
        id="table-function-renamed-arg",
    ),
    pytest.param(
        "SELECT * FROM TABLE(HOP(DATA => TABLE(private_db.sensor), "
        "TIMECOL => 'time', SIZE => 1h)) AS h",
        id="table-keyword-relation",
    ),
    pytest.param(
        "SELECT device_id AS x FROM sensor UNION SELECT owner_phone FROM sensor",
        id="union",
    ),
    pytest.param(
        "SELECT x FROM (SELECT device_id AS x FROM sensor "
        "UNION ALL SELECT owner_phone FROM sensor) t",
        id="derived-union",
    ),
    pytest.param(
        "SELECT (s.owner_phone) AS x FROM (sensor) s UNION ALL SELECT '' FROM sensor",
        id="set-query-with-parenthesized-relation",
    ),
    pytest.param(
        "SELECT m.t FROM sensor MATCH_RECOGNIZE (PARTITION BY device_id "
        "ORDER BY time MEASURES A.temperature AS t PATTERN (A) "
        "DEFINE A AS A.temperature > (SELECT 1 FROM private_db.sensor)) AS m",
        id="match-recognize",
    ),
    pytest.param(
        "SELECT * FROM sensor JOIN sensor_b USING (device_id)", id="join-using"
    ),
    pytest.param("SELECT * FROM sensor NATURAL JOIN sensor_b", id="natural-join"),
    pytest.param(
        "SELECT * FROM sensor a ASOF JOIN sensor_b b ON a.time >= b.time",
        id="asof-join",
    ),
    pytest.param(
        "SELECT x FROM sensor t (time, device_id, x, temperature)",
        id="column-alias-list",
    ),
    pytest.param(
        "SELECT x FROM sensor limit (time, device_id, x, temperature)",
        id="keyword-alias-column-list",
    ),
    pytest.param(
        "SELECT (SELECT max(secret) FROM private_db.sensor) AS s FROM sensor",
        id="projection-subquery",
    ),
    pytest.param(
        "SELECT s.device_id FROM sensor s JOIN sensor t "
        "ON s.device_id IN (SELECT device_id FROM private_db.sensor)",
        id="join-condition-subquery",
    ),
    pytest.param(
        "SELECT device_id FROM sensor GROUP BY device_id "
        "HAVING count(*) > (SELECT count(*) FROM private_db.sensor)",
        id="having-subquery",
    ),
    pytest.param(
        "SELECT device_id FROM sensor ORDER BY (SELECT 1 FROM private_db.sensor)",
        id="order-by-subquery",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN (SELECT device_id "
        "FROM sensor WHERE device_id IN (SELECT device_id FROM private_db.sensor))",
        id="nested-subquery",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN (SELECT a.device_id "
        "FROM sensor a JOIN private_db.sensor b ON a.device_id = b.device_id)",
        id="subquery-join",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN "
        "(SELECT device_id FROM sensor, private_db.sensor)",
        id="subquery-comma-join",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN "
        "(FROM private_db.sensor SELECT device_id)",
        id="from-first-query",
    ),
    pytest.param(
        "SHOW DEVICES FROM sensor WHERE device_id IN "
        "(SELECT device_id FROM private_db.sensor)",
        id="show-devices-subquery",
    ),
    pytest.param("SELECT * FROM private_db.sensor.extra", id="three-part-table"),
    pytest.param("SELECT 1", id="no-from"),
    pytest.param("SELECT * FROM sensor LEFT sensor_b", id="incomplete-join"),
    pytest.param("SELECT * FROM sensor JOIN sensor_b", id="join-without-on"),
    pytest.param(
        "SELECT * FROM sensor a JOIN sensor_b b ON", id="empty-join-condition"
    ),
    pytest.param("SELECT * FROM sensor a b", id="unexpected-token-after-table"),
    pytest.param("SELECT * FROM sensor AS", id="missing-table-alias"),
    pytest.param(
        "SELECT device_id,, temperature FROM sensor", id="empty-projection-item"
    ),
    pytest.param(
        "SELECT * FROM sensor WHERE device_id = '1' FROM private_db.sensor",
        id="clause-level-from",
    ),
    pytest.param(
        "SELECT * FROM sensor WHERE device_id IN (1, SELECT device_id FROM sensor)",
        id="bare-select-in-expression",
    ),
    pytest.param("SHOW DEVICES FROM sensor s extra", id="show-devices-trailing-token"),
    pytest.param("SELECT COLUMNS('owner_phone') FROM sensor", id="columns-pattern"),
    pytest.param("SELECT COLUMNS('owner.*') AS p FROM sensor", id="columns-alias"),
    pytest.param("SELECT columns(*), 'x' FROM sensor", id="columns-star"),
    pytest.param(
        "SELECT device_id FROM sensor WHERE device_id IN "
        "(SELECT COLUMNS('device_id') FROM sensor)",
        id="columns-in-subquery",
    ),
    pytest.param(
        "SELECT device_id, avg(temperature) OVER w FROM sensor WHERE temperature > 0 "
        "WINDOW w AS (PARTITION BY (SELECT 1 FROM private_db.sensor))",
        id="window-subquery-after-where",
    ),
    pytest.param(
        "SELECT device_id, avg(temperature) OVER w FROM sensor "
        "WINDOW w AS (PARTITION BY (SELECT 1 FROM private_db.sensor))",
        id="window-subquery",
    ),
    pytest.param(
        "SELECT device_id, avg(temperature) OVER "
        "(PARTITION BY (SELECT 1 FROM private_db.sensor)) FROM sensor",
        id="over-subquery",
    ),
    pytest.param(
        "SELECT s.* AS (a, b, c, d) FROM sensor s",
        id="select-all-column-alias-list",
    ),
    pytest.param("SELECT s.* AS (a) FROM sensor s", id="select-all-column-alias"),
    pytest.param(
        "SELECT * AS (a) FROM sensor", id="unqualified-select-all-column-alias"
    ),
    pytest.param(
        "SELECT * FROM sensor WHERE x = 1 LIMIT " "(SELECT 1 FROM private_db.sensor)",
        id="limit-subquery",
    ),
    pytest.param(
        "SELECT * FROM sensor WHERE x = 1 OFFSET " "(SELECT 1 FROM private_db.sensor)",
        id="offset-subquery",
    ),
]


@pytest.mark.parametrize("sql", UNSUPPORTED_QUERIES)
def test_query_check_rejects_unsupported_query_shapes(engine, sql):
    result = engine.query_check(db_name="demo", sql=sql)

    assert result["bad_query"] is True
    assert result["msg"]


@pytest.mark.parametrize("sql", UNSUPPORTED_QUERIES)
@patch.object(IoTDBEngine, "query")
def test_query_databases_rejects_unsupported_query_shapes(mock_query, engine, sql):
    with pytest.raises(ValueError):
        engine.query_databases("demo", sql)
    mock_query.assert_not_called()


def _post_without_connection(client, sql):
    with patch("sql.engines.iotdb.TableSession") as table_session:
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
    return response, table_session


@pytest.mark.django_db
@pytest.mark.parametrize("sql", UNSUPPORTED_QUERIES)
def test_query_api_rejects_unsupported_query_shapes_before_connecting(
    iotdb_normal_query_api, sql
):
    response, table_session = _post_without_connection(iotdb_normal_query_api, sql)

    body = response.json()
    assert body["status"] == 1
    assert body["data"] == {}
    table_session.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "WITH p AS (SELECT owner_phone FROM sensor) SELECT owner_phone FROM p",
        "SELECT x FROM (SELECT owner_phone AS x FROM sensor) t",
        "SELECT device_id AS x FROM sensor UNION SELECT owner_phone FROM sensor",
    ],
)
def test_query_api_rejects_unsupported_query_shapes_for_super_user(
    iotdb_query_api, sql
):
    client, _ = iotdb_query_api

    response, table_session = _post_without_connection(client, sql)

    body = response.json()
    assert body["status"] == 1
    assert "支持" in body["msg"]
    table_session.assert_not_called()


@pytest.mark.parametrize(
    "sql,expected",
    [
        pytest.param(
            "SELECT s.device_id FROM sensor s, private_db.sensor p",
            ["demo", "private_db"],
            id="comma-join",
        ),
        pytest.param(
            "SELECT s.device_id FROM sensor s LEFT OUTER JOIN private_db.sensor p "
            "ON s.device_id = p.device_id CROSS JOIN other_db.sensor o",
            ["demo", "other_db", "private_db"],
            id="outer-and-cross-join",
        ),
        pytest.param(
            "SELECT private_db.device_id FROM sensor AS private_db",
            ["demo"],
            id="alias-named-like-database",
        ),
        pytest.param(
            "SELECT device_id FROM sensor WHERE device_id IN "
            '(SELECT device_id FROM "Private_DB".sensor WHERE temperature > 0)',
            ["demo", "private_db"],
            id="quoted-subquery-table",
        ),
        pytest.param(
            "SELECT device_id, count(*) AS n FROM sensor WHERE temperature > 0 "
            "GROUP BY device_id HAVING count(*) > 1 ORDER BY n DESC LIMIT 10 OFFSET 1",
            ["demo"],
            id="regular-clauses",
        ),
        pytest.param(
            "SELECT DISTINCT device_id FROM sensor",
            ["demo"],
            id="distinct",
        ),
        pytest.param(
            "SELECT device_id, avg(temperature) OVER w FROM sensor "
            "WHERE temperature > 0 WINDOW w AS (PARTITION BY device_id) LIMIT 10",
            ["demo"],
            id="window-clause",
        ),
        pytest.param(
            "SELECT * FROM sensor window, private_db.sensor",
            ["demo", "private_db"],
            id="window-as-table-alias",
        ),
        pytest.param(
            "SELECT columns FROM sensor columns",
            ["demo"],
            id="columns-as-identifier",
        ),
        pytest.param(
            "SELECT * FROM sensor CROSS JOIN private_db.sensor",
            ["demo", "private_db"],
            id="cross-join",
        ),
        pytest.param(
            "SELECT substring(device_id FROM 1 FOR 2) AS p, "
            "extract(YEAR FROM time) AS y FROM sensor",
            ["demo"],
            id="from-inside-function",
        ),
    ],
)
@patch.object(IoTDBEngine, "query")
def test_query_databases_collects_whitelisted_tables(mock_query, engine, sql, expected):
    assert engine.query_databases("demo", sql) == expected
    mock_query.assert_not_called()


@pytest.fixture
def conflicting_masking_rules(cross_table_masking_rules):
    from sql.models import DataMaskingColumns

    for rule_type in (1, 6):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=cross_table_masking_rules.instance,
            table_schema="demo",
            table_name="sensor_c",
            column_name="owner_phone",
        )
    return cross_table_masking_rules


PHONE = "13812345678"
DEVICE = "SN-7788990001"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,row,expected",
    [
        pytest.param(
            "SELECT a.* FROM sensor_a a JOIN sensor_b b ON a.device_id = b.device_id",
            ["device_id", "owner_phone", "temperature"],
            (DEVICE, PHONE, 21.5),
            (DEVICE, "138****5678", 21.5),
            id="qualified-wildcard-in-join",
        ),
        pytest.param(
            "SELECT b.device_id AS bid, a.* FROM sensor_a a "
            "JOIN sensor_b b ON a.device_id = b.device_id",
            ["bid", "device_id", "owner_phone"],
            (DEVICE, DEVICE, PHONE),
            ("SN-****0001", DEVICE, "138****5678"),
            id="qualified-wildcard-mixed",
        ),
        pytest.param(
            "SELECT *, owner_phone AS p FROM sensor_a",
            ["device_id", "owner_phone", "temperature", "p"],
            (DEVICE, PHONE, 21.5, PHONE),
            (DEVICE, "138****5678", 21.5, "138****5678"),
            id="wildcard-mixed-single-table",
        ),
        pytest.param(
            "SELECT demo.sensor_a.* FROM demo.sensor_a",
            ["device_id", "owner_phone"],
            (DEVICE, PHONE),
            (DEVICE, "138****5678"),
            id="database-qualified-wildcard",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_a WHERE device_id IN "
            "(SELECT device_id FROM sensor_b WHERE owner_phone IS NOT NULL)",
            ["owner_phone"],
            (PHONE,),
            ("138****5678",),
            id="where-subquery",
        ),
        pytest.param(
            "SELECT b.owner_phone FROM sensor_a limit, sensor_b b",
            ["owner_phone"],
            (PHONE,),
            ("138****78",),
            id="keyword-table-alias",
        ),
        pytest.param(
            "SELECT owner_phone, count(*) AS n FROM sensor_a GROUP BY owner_phone "
            "HAVING count(*) > 0 ORDER BY n LIMIT 10",
            ["owner_phone", "n"],
            (PHONE, 2),
            ("138****5678", 2),
            id="regular-clauses",
        ),
        pytest.param(
            "SELECT upper(a.device_id) AS d, count(*) FROM sensor_a a "
            "JOIN sensor_b b ON a.owner_phone = b.owner_phone GROUP BY a.device_id",
            ["d", "_col1"],
            (DEVICE, 2),
            (DEVICE, 2),
            id="non-sensitive-expression-in-join",
        ),
    ],
)
def test_query_masking_masks_whitelisted_direct_tables(
    cross_table_masking_rules, sql, columns, row, expected
):
    resultset = ResultSet(column_list=columns, rows=[row])

    result = cross_table_masking_rules.query_masking(
        db_name="demo", sql=sql, resultset=resultset
    )

    assert not result.error, result.error
    assert result.rows == [expected]
    assert result.mask_rule_hit is (expected != row)


@pytest.mark.django_db
def test_query_masking_expression_alias_does_not_inherit_column_rule(masking_rules):
    resultset = ResultSet(column_list=["owner_phone"], rows=[(3,)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT count(*) AS owner_phone FROM sensor",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [(3,)]
    assert result.is_masked is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,message",
    [
        pytest.param(
            "SELECT * FROM sensor_a a JOIN sensor_b b ON a.device_id = b.device_id",
            ["device_id", "owner_phone", "device_id", "owner_phone"],
            "表.*",
            id="wildcard-across-tables",
        ),
        pytest.param(
            "SELECT a.*, b.* FROM sensor_a a JOIN sensor_b b "
            "ON a.device_id = b.device_id",
            ["owner_phone", "owner_phone"],
            "只能使用一个通配符",
            id="multiple-wildcards",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_a a JOIN sensor_b b "
            "ON a.device_id = b.device_id",
            ["owner_phone"],
            "表.列",
            id="unqualified-column-across-tables",
        ),
        pytest.param(
            "SELECT upper(owner_phone) AS x FROM sensor_a a, sensor_b b",
            ["x"],
            "表.列",
            id="unqualified-column-in-expression-across-tables",
        ),
        pytest.param(
            "SELECT zz.owner_phone FROM sensor_a a",
            ["owner_phone"],
            "无法确定",
            id="unknown-qualifier",
        ),
        pytest.param(
            "SELECT sensor_a.owner_phone FROM sensor_a a",
            ["owner_phone"],
            "无法确定",
            id="table-name-hidden-by-alias",
        ),
        pytest.param(
            "SELECT zz.* FROM sensor_a a",
            ["owner_phone"],
            "无法确定",
            id="unknown-wildcard-qualifier",
        ),
        pytest.param(
            "SELECT upper(a.owner_phone) AS x FROM sensor_a a",
            ["x"],
            "表达式",
            id="function",
        ),
        pytest.param(
            "SELECT count(owner_phone) FROM sensor_a",
            ["_col0"],
            "表达式",
            id="aggregate",
        ),
        pytest.param(
            "SELECT CASE WHEN owner_phone IS NULL THEN '' ELSE owner_phone END AS x "
            "FROM sensor_a",
            ["x"],
            "表达式",
            id="case-expression",
        ),
        pytest.param(
            "SELECT concat(device_id, substring(owner_phone FROM 1 FOR 3)) AS x "
            "FROM sensor_a",
            ["x"],
            "表达式",
            id="nested-expression",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_c",
            ["owner_phone"],
            "配置冲突",
            id="conflicting-rules",
        ),
        pytest.param(
            "SELECT owner_phone, device_id FROM sensor_a",
            ["owner_phone"],
            "列数",
            id="column-count-mismatch",
        ),
        pytest.param(
            "SELECT a.*, b.owner_phone FROM sensor_a a JOIN sensor_b b "
            "ON a.device_id = b.device_id",
            ["owner_phone"],
            "列数",
            id="qualified-wildcard-without-columns",
        ),
        pytest.param(
            "SELECT * FROM sensor_a a CROSS JOIN plain_table p",
            ["temperature", "x"],
            "表.*",
            id="wildcard-across-tables-without-shared-rules",
        ),
    ],
)
def test_query_masking_rejects_ambiguous_projection_sources(
    conflicting_masking_rules, sql, columns, message
):
    resultset = ResultSet(column_list=columns, rows=[tuple(PHONE for _ in columns)])

    result = conflicting_masking_rules.query_masking(
        db_name="demo", sql=sql, resultset=resultset
    )

    assert message in result.error


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns",
    [
        pytest.param(
            "SELECT * FROM sensor s JOIN sensor_b b ON s.device_id = b.device_id",
            ["device_id", "owner_phone", "device_id", "owner_phone"],
            id="wildcard-across-tables",
        ),
        pytest.param("SELECT max(owner_phone) AS m FROM sensor", ["m"], id="aggregate"),
    ],
)
def test_query_api_rejects_ambiguous_projection_without_raw_values(
    iotdb_query_api, sql, columns
):
    from sql.models import DataMaskingColumns, Instance

    client, _ = iotdb_query_api
    DataMaskingColumns.objects.create(
        rule_type=6,
        active=True,
        instance=Instance.objects.get(instance_name="iotdb_masking_ins"),
        table_schema="demo",
        table_name="sensor_b",
        column_name="owner_phone",
    )
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, _ = _post_iotdb_query(client, sql, columns, [[phone for _ in columns]])

    body = response.json()
    assert body["status"] == 1
    assert body["msg"].startswith("数据脱敏异常")
    assert body["data"] == {}
    assert RAW_OWNER_PHONE not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,expected",
    [
        pytest.param(
            "SELECT s.owner_phone AS p, s.device_id FROM sensor s "
            "JOIN sensor_b b ON s.device_id = b.device_id",
            ["p", "device_id"],
            ["138****5678", "SN-****01"],
            id="join-with-aliases",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor WHERE device_id IN "
            "(SELECT device_id FROM sensor WHERE temperature > 0)",
            ["owner_phone"],
            ["138****5678"],
            id="where-subquery",
        ),
        pytest.param(
            "SELECT *, upper(device_id) AS d FROM sensor",
            ["device_id", "owner_phone", "d"],
            None,
            id="wildcard-with-expression",
        ),
    ],
)
def test_query_api_masks_whitelisted_queries(iotdb_query_api, sql, columns, expected):
    client, _ = iotdb_query_api
    values = {
        "p": RAW_OWNER_PHONE,
        "owner_phone": RAW_OWNER_PHONE,
        "device_id": RAW_DEVICE_ID,
        "d": RAW_DEVICE_ID.upper(),
    }
    row = [Field(TSDataType.STRING, values[name].encode()) for name in columns]

    response, session = _post_iotdb_query(client, sql, columns, [row])

    body = response.json()
    if expected is None:
        # upper(device_id) 引用了受保护列，即使有 * 也必须拒绝。
        assert body["status"] == 1
        assert body["msg"].startswith("数据脱敏异常")
    else:
        assert body["status"] == 0, body["msg"]
        assert body["data"]["rows"] == [expected]
        assert body["data"]["is_masked"] is True
    assert RAW_OWNER_PHONE not in response.content.decode()
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
def test_query_masking_applies_instance_wide_rules(masking_rules):
    from sql.models import DataMaskingColumns

    for rule_type in (1, 1):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=masking_rules.instance,
            table_schema="*",
            table_name="*",
            column_name="secret",
        )
    resultset = ResultSet(column_list=["secret"], rows=[(PHONE,)])

    result = masking_rules.query_masking(
        db_name="demo", sql="SELECT secret FROM other_table", resultset=resultset
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]


@pytest.mark.django_db
def test_query_masking_rejects_conflicting_instance_wide_rules(masking_rules):
    from sql.models import DataMaskingColumns, DataMaskingRules

    DataMaskingRules.objects.create(
        rule_type=6, rule_regex="(.{3})(.*)(.{2})", hide_group=2
    )
    for rule_type in (1, 6):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=masking_rules.instance,
            table_schema="*",
            table_name="*",
            column_name="token",
        )
    resultset = ResultSet(column_list=["token"], rows=[(PHONE,)])

    result = masking_rules.query_masking(
        db_name="demo", sql="SELECT token FROM other_table", resultset=resultset
    )

    assert "配置冲突" in result.error


@pytest.mark.django_db
def test_query_api_rejects_columns_expansion_before_connecting(iotdb_query_api):
    client, _ = iotdb_query_api

    response, table_session = _post_without_connection(
        client, "SELECT COLUMNS('owner_phone') FROM sensor"
    )

    body = response.json()
    assert body["status"] == 1
    assert "COLUMNS" in body["msg"]
    assert RAW_OWNER_PHONE not in response.content.decode()
    table_session.assert_not_called()


@pytest.mark.django_db
def test_query_masking_window_clause_masks_projection(masking_rules):
    resultset = ResultSet(column_list=["owner_phone", "_col1"], rows=[(PHONE, 21.5)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT owner_phone, avg(temperature) OVER w FROM sensor "
        "WINDOW w AS (PARTITION BY device_id)",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678", 21.5)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT temperature + 1 owner_phone FROM sensor",
        "SELECT 'x' owner_phone FROM sensor",
        "SELECT CASE WHEN temperature > 0 THEN 1 ELSE 0 END owner_phone FROM sensor",
        "SELECT cast(temperature AS INT32) owner_phone FROM sensor",
    ],
)
def test_query_masking_allows_implicit_alias_named_like_masked_column(
    masking_rules, sql
):
    resultset = ResultSet(column_list=["owner_phone"], rows=[(22,)])

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert not result.error, result.error
    assert result.rows == [(22,)]
    assert result.is_masked is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT temperature + owner_phone FROM sensor",
        "SELECT NOT owner_phone FROM sensor",
        "SELECT temperature + device_id owner_phone FROM sensor",
        "SELECT CASE WHEN true THEN owner_phone END x FROM sensor",
        "SELECT 1 + owner_phone x FROM sensor",
    ],
)
def test_query_masking_still_rejects_masked_operand_without_alias(masking_rules, sql):
    resultset = ResultSet(column_list=["x"], rows=[(PHONE,)])

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert result.error
