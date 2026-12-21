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
        "show databases",
        "SHOW DEVICES FROM sensor WHERE device_id = 'd1'",
        "DESC sensor;",
        "describe sensor",
        'DESCRIBE "sensor"',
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
            "SELECT (SELECT max(secret) FROM private_db.sensor) FROM sensor",
            ["demo", "private_db"],
            id="scalar-subquery",
        ),
        pytest.param(
            "SELECT * FROM (SELECT * FROM private_db.sensor) t",
            ["demo", "private_db"],
            id="derived-table",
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
            "SELECT * FROM HOP(DATA => TABLE(private_db.sensor), "
            "TIMECOL => 'time', SIZE => 1h)",
            ["demo", "private_db"],
            id="table-function",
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
            "SELECT a, b FROM (SELECT owner_phone AS a, owner_phone b FROM sensor) t",
            ["a", "b"],
            id="derived-table-aliases",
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
    "sql,error",
    [
        ("SELECT upper(owner_phone) AS x FROM sensor", "表达式"),
        ("SELECT concat(owner_phone, '') FROM sensor", "表达式"),
        ("SELECT owner_phone || '' AS x FROM sensor", "表达式"),
        ("SELECT substring(owner_phone FROM 1 FOR 11) FROM sensor", "表达式"),
        ("SELECT (SELECT max(owner_phone) FROM sensor) AS x FROM sensor", "表达式"),
        ("SELECT (SELECT owner_phone FROM sensor) AS x FROM sensor", "表达式"),
        ("SELECT x FROM sensor t (time, device_id, x, temperature)", "列别名列表"),
        ("SELECT x FROM sensor limit (time, device_id, x, temperature)", "列别名列表"),
        (
            "SELECT x FROM (SELECT owner_phone FROM sensor) AS t (x)",
            "列别名列表",
        ),
        (
            "SELECT device_id AS x FROM sensor UNION SELECT owner_phone FROM sensor",
            "集合查询",
        ),
    ],
)
def test_query_masking_rejects_untraceable_projection(masking_rules, sql, error):
    resultset = ResultSet(column_list=["x"], rows=[("13812345678",)])

    result = masking_rules.query_masking(db_name="demo", sql=sql, resultset=resultset)

    assert error in result.error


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
        "SELECT device_id FROM sensor WHERE device_id IN "
        "(WITH p AS (SELECT device_id FROM private_db.sensor) "
        "SELECT device_id FROM p)",
        "SN-****01",
        id="cte-in-subquery",
    ),
    pytest.param(
        "SELECT device_id FROM (SELECT device_id FROM private_db.sensor) t",
        RAW_DEVICE_ID,
        id="derived-table",
    ),
    pytest.param(
        "SELECT device_id FROM sensor WHERE EXISTS "
        "(SELECT 1 FROM private_db.sensor)",
        "SN-****01",
        id="exists-subquery",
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
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT upper(owner_phone) AS x FROM sensor",
        "SELECT owner_phone || '' AS x FROM sensor",
        "SELECT x FROM sensor t (time, device_id, x, temperature)",
    ],
)
def test_query_api_rejects_masked_column_in_untraceable_projection(
    iotdb_query_api, sql
):
    client, _ = iotdb_query_api

    response, _ = _post_iotdb_query(
        client,
        sql,
        ["x"],
        [[Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())]],
    )

    body = response.json()
    assert body["status"] == 1
    assert body["msg"].startswith("数据脱敏异常")
    assert body["data"] == {}
    assert RAW_OWNER_PHONE not in response.content.decode()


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
        (
            'SELECT "private_db"."sensor"."secret" FROM sensor',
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
        "SELECT s.* AS (a, b, c, d) FROM sensor s",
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


@pytest.mark.django_db
def test_query_masking_allows_expression_alias_matching_column_name(masking_rules):
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT count(*) AS owner_phone FROM sensor",
        resultset=resultset,
    )

    assert not result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_rejects_scalar_subquery_outputting_masked_column(masking_rules):
    resultset = ResultSet(column_list=["x"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT (SELECT owner_phone FROM sensor) AS x FROM sensor",
        resultset=resultset,
    )

    assert "表达式" in result.error
    assert "owner_phone" in result.error


@pytest.mark.django_db
def test_query_masking_allows_scalar_subquery_without_masked_output(masking_rules):
    resultset = ResultSet(column_list=["n"], rows=[(3,)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT (SELECT count(*) FROM sensor WHERE owner_phone = 'x') AS n FROM sensor",
        resultset=resultset,
    )

    assert not result.error
    assert result.is_masked is False


@pytest.mark.django_db
def test_query_masking_propagates_alias_through_expression_source(masking_rules):
    resultset = ResultSet(column_list=["b"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT a AS b FROM (SELECT owner_phone AS a FROM sensor) t",
        resultset=resultset,
    )

    assert not result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_rejects_expression_over_propagated_alias(masking_rules):
    resultset = ResultSet(column_list=["b"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT upper(a) AS b FROM (SELECT owner_phone AS a FROM sensor) t",
        resultset=resultset,
    )

    assert "表达式" in result.error
    assert "a" in result.error


@pytest.mark.django_db
def test_query_masking_propagates_qualified_column_alias(masking_rules):
    resultset = ResultSet(column_list=["x"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT t.owner_phone AS x FROM (SELECT owner_phone FROM sensor) t",
        resultset=resultset,
    )

    assert not result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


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
@pytest.mark.parametrize(
    "sql,message",
    [
        pytest.param(
            "SELECT owner_phone FROM sensor_a a JOIN sensor_b b "
            "ON a.device_id = b.device_id",
            "脱敏规则不唯一",
            id="different-rules",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_b b JOIN ("
            "SELECT device_id FROM sensor_b) t ON b.device_id = t.device_id",
            "无法确定",
            id="one-side-unmasked",
        ),
    ],
)
def test_query_masking_rejects_ambiguous_source_in_join(
    cross_table_masking_rules, sql, message
):
    resultset = ResultSet(column_list=["owner_phone"], rows=[("13812345678",)])

    result = cross_table_masking_rules.query_masking(
        db_name="demo", sql=sql, resultset=resultset
    )

    assert message in result.error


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
def test_query_masking_derived_table_keeps_source_table_rule(
    cross_table_masking_rules,
):
    resultset = ResultSet(column_list=["phone"], rows=[("13812345678",)])

    result = cross_table_masking_rules.query_masking(
        db_name="demo",
        sql="SELECT phone FROM (SELECT owner_phone AS phone FROM sensor_b) t",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****78",)]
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


def test_query_check_accepts_read_only_with_query(engine):
    result = engine.query_check(
        db_name="demo",
        sql="WITH p AS (SELECT device_id FROM sensor) SELECT device_id FROM p",
    )
    assert result["bad_query"] is False
    result = engine.query_check(
        db_name="demo",
        sql="WITH p AS (SELECT 1 FROM sensor) DELETE FROM sensor",
    )
    assert result["bad_query"] is True


@patch.object(IoTDBEngine, "query")
def test_query_databases_parses_top_level_with(mock_query, engine):
    assert engine.query_databases(
        "demo",
        "WITH p AS (SELECT device_id FROM private_db.sensor) "
        "SELECT device_id FROM p",
    ) == ["demo", "private_db"]
    assert engine.query_databases(
        "demo",
        "WITH p AS (SELECT device_id FROM sensor) SELECT p.device_id FROM p",
    ) == ["demo"]
    mock_query.assert_not_called()


@pytest.mark.django_db
def test_query_masking_masks_top_level_with(masking_rules):
    resultset = ResultSet(column_list=["x"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="WITH p AS (SELECT owner_phone AS x FROM sensor) SELECT x FROM p",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_api_normal_user_with_cross_database_cte(iotdb_normal_query_api):
    sql = (
        "WITH p AS (SELECT device_id FROM private_db.sensor) " "SELECT device_id FROM p"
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
    session.execute_query_statement.assert_not_called()


@pytest.mark.django_db
def test_query_api_normal_user_runs_read_only_with(iotdb_normal_query_api):
    response, session = _post_iotdb_query(
        iotdb_normal_query_api,
        "WITH p AS (SELECT device_id FROM sensor) SELECT device_id FROM p",
        ["device_id"],
        [[Field(TSDataType.STRING, RAW_DEVICE_ID.encode())]],
    )
    body = response.json()
    assert body["status"] == 0, body["msg"]
    assert body["data"]["rows"] == [["SN-****01"]]
    assert RAW_DEVICE_ID not in response.content.decode()
    session.execute_query_statement.assert_called_once()


@pytest.mark.django_db
def test_query_masking_derived_union_resolves_by_output_position(masking_rules):
    resultset = ResultSet(column_list=["x"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT x FROM (SELECT device_id AS x FROM sensor "
        "UNION ALL SELECT owner_phone FROM sensor) t",
        resultset=resultset,
    )

    assert result.error
    assert result.rows == [("13812345678",)]


@pytest.mark.django_db
def test_query_masking_derived_union_masks_when_all_arms_match(masking_rules):
    resultset = ResultSet(column_list=["x"], rows=[("13812345678",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT x FROM (SELECT owner_phone AS x FROM sensor "
        "UNION ALL SELECT owner_phone FROM sensor) t",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("138****5678",)]
    assert result.is_masked is True


@pytest.mark.django_db
def test_query_masking_derived_union_allows_unmasked_columns(masking_rules):
    resultset = ResultSet(column_list=["x"], rows=[("SN-7788990001",)])

    result = masking_rules.query_masking(
        db_name="demo",
        sql="SELECT x FROM (SELECT device_id AS x FROM sensor "
        "UNION ALL SELECT device_id FROM sensor) t",
        resultset=resultset,
    )

    assert not result.error, result.error
    assert result.rows == [("SN-7788990001",)]
    assert result.is_masked is False


@pytest.mark.django_db
def test_query_api_rejects_derived_union_second_arm_masked(iotdb_query_api):
    client, _ = iotdb_query_api
    phone = Field(TSDataType.STRING, RAW_OWNER_PHONE.encode())

    response, _ = _post_iotdb_query(
        client,
        "SELECT x FROM (SELECT device_id AS x FROM sensor "
        "UNION ALL SELECT owner_phone FROM sensor) t",
        ["x"],
        [[phone]],
    )

    body = response.json()
    assert body["status"] == 1
    assert body["msg"].startswith("数据脱敏异常")
    assert body["data"] == {}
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
    "sql,expected",
    [
        pytest.param(
            "SELECT s.device_id FROM sensor s JOIN sensor t "
            "ON s.device_id IN (SELECT device_id FROM private_db.sensor)",
            ["demo", "private_db"],
            id="join-on-subquery",
        ),
        pytest.param(
            "SELECT s.device_id FROM sensor s JOIN sensor t ON (s.device_id = t.device_id)",
            ["demo"],
            id="join-on-parenthesized",
        ),
        pytest.param(
            "SELECT device_id FROM sensor JOIN sensor_b USING (device_id)",
            ["demo"],
            id="join-using",
        ),
        pytest.param(
            "SELECT * FROM TABLE(HOP(DATA => TABLE(private_db.sensor), "
            "TIMECOL => 'time', SIZE => 1h)) AS h",
            ["demo", "private_db"],
            id="table-keyword-relation",
        ),
        pytest.param(
            "SELECT * FROM (sensor s JOIN private_db.sensor p "
            "ON s.device_id = p.device_id)",
            ["demo", "private_db"],
            id="parenthesized-relation",
        ),
        pytest.param(
            "SELECT x.device_id FROM (sensor) x",
            ["demo"],
            id="parenthesized-relation-alias",
        ),
        pytest.param(
            "SELECT * FROM HOP(DATA => (SELECT * FROM private_db.sensor), "
            "TIMECOL => 'time', SIZE => 1h)",
            ["demo", "private_db"],
            id="table-function-subquery-arg",
        ),
        pytest.param(
            "SELECT * FROM HOP(DATA => TABLE(SELECT * FROM private_db.sensor), "
            "TIMECOL => 'time', SIZE => 1h)",
            ["demo", "private_db"],
            id="table-function-table-query-arg",
        ),
        pytest.param(
            "SELECT * FROM HOP(DATA => private_db.sensor, TIMECOL => 'time', "
            "SIZE => 1h)",
            ["demo", "private_db"],
            id="table-function-bare-table-arg",
        ),
        pytest.param(
            "SELECT * FROM f(g(private_db.sensor), (1 + 2), , h())",
            ["demo", "private_db"],
            id="table-function-nested-args",
        ),
        pytest.param(
            "SELECT * FROM HOP(DATA => TABLE(sensor) PARTITION BY device_id, "
            "SIZE => (SELECT 1 FROM private_db.sensor))",
            ["demo", "private_db"],
            id="table-function-scalar-subquery-arg",
        ),
        pytest.param(
            "SELECT * FROM sensor LIMIT ALL",
            ["demo"],
            id="limit-all",
        ),
        pytest.param(
            "SELECT * FROM sensor FILL (PREVIOUS)",
            ["demo"],
            id="fill",
        ),
        pytest.param(
            "SELECT * FROM sensor MATCH_RECOGNIZE (PARTITION BY device_id "
            "ORDER BY time MEASURES A.temperature AS t PATTERN (A) "
            "DEFINE A AS A.temperature > (SELECT 1 FROM private_db.sensor)) AS m",
            ["demo", "private_db"],
            id="match-recognize-subquery",
        ),
        pytest.param(
            "SELECT * FROM sensor MATCH_RECOGNIZE (PARTITION BY device_id "
            "ORDER BY time MEASURES A.temperature AS t PATTERN (A B+) "
            "DEFINE B AS private_db.sensor.x > 1) AS m",
            ["demo", "private_db"],
            id="match-recognize-database-qualifier",
        ),
        pytest.param(
            "SELECT m.t FROM sensor MATCH_RECOGNIZE (PARTITION BY device_id "
            "ORDER BY time MEASURES A.temperature AS t PATTERN (A) "
            "DEFINE A AS A.temperature > 0) AS m",
            ["demo"],
            id="match-recognize-output-alias",
        ),
        pytest.param(
            "WITH RECURSIVE p (a) AS MATERIALIZED (SELECT device_id FROM private_db.sensor), "
            "q AS (SELECT a FROM p) SELECT a FROM q",
            ["demo", "private_db"],
            id="with-recursive-materialized",
        ),
        pytest.param(
            "SELECT device_id FROM sensor ORDER BY (SELECT 1 FROM private_db.sensor)",
            ["demo", "private_db"],
            id="order-by-subquery",
        ),
        pytest.param(
            "SELECT * FROM sensor WHERE device_id IN ((SELECT device_id FROM private_db.sensor))",
            ["demo", "private_db"],
            id="nested-parenthesized-subquery",
        ),
        pytest.param(
            ";SELECT 1 FROM sensor",
            ["demo"],
            id="leading-semicolon",
        ),
    ],
)
@patch.object(IoTDBEngine, "query")
def test_query_databases_covers_relation_shapes(mock_query, engine, sql, expected):
    assert engine.query_databases("demo", sql) == expected
    mock_query.assert_not_called()


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "a""b" FROM sensor',
        "SELECT X'0a' AS b FROM sensor",
    ],
)
def test_query_check_accepts_escaped_literals(engine, sql):
    assert engine.query_check(db_name="demo", sql=sql)["bad_query"] is False


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT X'0a AS b FROM sensor",
        "WITH p AS (SELECT 1 FROM sensor",
        "WITH p AS (SELECT 1 FROM sensor)",
        "WITH p AS (SELECT 1 FROM sensor) VALUES 1",
        "WITH p AS (SELECT 1 FROM sensor) (SELECT 1 FROM p)x",
    ],
)
def test_query_check_rejects_invalid_with_or_literal(engine, sql):
    result = engine.query_check(db_name="demo", sql=sql)
    if sql.endswith("(SELECT 1 FROM p)x"):
        assert result["bad_query"] is False
    else:
        assert result["bad_query"] is True


def test_filter_sql_returns_original_for_rejected_sql(engine):
    assert engine.filter_sql("DROP TABLE sensor ", 10) == "DROP TABLE sensor"


@pytest.fixture
def wildcard_masking_rules(cross_table_masking_rules):
    from sql.models import DataMaskingColumns

    instance = cross_table_masking_rules.instance
    DataMaskingColumns.objects.create(
        rule_type=1,
        active=True,
        instance=instance,
        table_schema="*",
        table_name="*",
        column_name="secret",
    )
    for rule_type in (1, 6):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=instance,
            table_schema="*",
            table_name="*",
            column_name="token",
        )
    for rule_type in (1, 6):
        DataMaskingColumns.objects.create(
            rule_type=rule_type,
            active=True,
            instance=instance,
            table_schema="demo",
            table_name="sensor_c",
            column_name="owner_phone",
        )
    return cross_table_masking_rules


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,row,expected",
    [
        pytest.param(
            "SELECT secret FROM any_table",
            ["secret"],
            ("13812345678",),
            ("138****5678",),
            id="instance-wide-rule",
        ),
        pytest.param(
            "SELECT demo.sensor_a.owner_phone FROM demo.sensor_a",
            ["owner_phone"],
            ("13812345678",),
            ("138****5678",),
            id="three-part-reference",
        ),
        pytest.param(
            "SELECT owner_phone FROM (SELECT * FROM sensor_a) t",
            ["owner_phone"],
            ("13812345678",),
            ("138****5678",),
            id="derived-wildcard",
        ),
        pytest.param(
            "SELECT a.* FROM sensor_a a JOIN sensor_b b ON a.device_id = b.device_id",
            ["owner_phone"],
            ("13812345678",),
            ("138****5678",),
            id="qualified-wildcard",
        ),
        pytest.param(
            "SELECT count(*) AS owner_phone FROM sensor_a",
            ["owner_phone"],
            ("13812345678",),
            ("138****5678",),
            id="expression-alias-uses-source-rule",
        ),
        pytest.param(
            "SELECT x FROM (SELECT count(*) AS x FROM sensor_a) t",
            ["x"],
            (3,),
            (3,),
            id="derived-expression",
        ),
        pytest.param(
            "SELECT x FROM (SELECT count(*) AS x FROM sensor_a "
            "UNION ALL SELECT count(*) FROM sensor_b) t",
            ["x"],
            (3,),
            (3,),
            id="derived-union-expression",
        ),
        pytest.param(
            "SELECT temperature FROM HOP(DATA => TABLE(sensor_a), "
            "TIMECOL => 'time', SIZE => 1h)",
            ["temperature"],
            (21.5,),
            (21.5,),
            id="table-function-unmasked-column",
        ),
        pytest.param(
            "SELECT *, 1 AS one FROM plain_table",
            ["temperature", "one"],
            (21.5, 1),
            (21.5, 1),
            id="mixed-wildcard-without-masked-columns",
        ),
    ],
)
def test_query_masking_covers_source_resolution(
    wildcard_masking_rules, sql, columns, row, expected
):
    resultset = ResultSet(column_list=columns, rows=[row])

    result = wildcard_masking_rules.query_masking(
        db_name="demo", sql=sql, resultset=resultset
    )

    assert not result.error, result.error
    assert result.rows == [expected]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sql,columns,message",
    [
        pytest.param(
            "SELECT token FROM any_table", ["token"], "配置冲突", id="wildcard-conflict"
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_c",
            ["owner_phone"],
            "配置冲突",
            id="exact-conflict",
        ),
        pytest.param(
            "SELECT owner_phone FROM HOP(DATA => TABLE(sensor_a), "
            "TIMECOL => 'time', SIZE => 1h)",
            ["owner_phone"],
            "无法确定",
            id="table-function-masked-column",
        ),
        pytest.param(
            "WITH p AS (TABLE sensor_a) SELECT owner_phone FROM p",
            ["owner_phone"],
            "无法确定",
            id="cte-without-select",
        ),
        pytest.param(
            "SELECT owner_phone FROM (SELECT * FROM sensor_a "
            "UNION ALL SELECT * FROM sensor_a) t",
            ["owner_phone"],
            "集合查询",
            id="derived-union-wildcard",
        ),
        pytest.param("SELECT owner_phone", ["owner_phone"], "无法确定", id="no-from"),
        pytest.param(
            "SELECT (SELECT owner_phone) AS x FROM sensor_a",
            ["x"],
            "owner_phone",
            id="scalar-subquery-outer-column",
        ),
        pytest.param(
            "SELECT (SELECT a.owner_phone FROM sensor_b b) AS x FROM sensor_a a",
            ["x"],
            "owner_phone",
            id="correlated-qualified-column",
        ),
        pytest.param(
            "SELECT zz.owner_phone FROM sensor_a a",
            ["owner_phone"],
            "无法确定",
            id="unknown-qualifier",
        ),
        pytest.param(
            "SELECT upper(a.owner_phone) AS x FROM sensor_a a",
            ["x"],
            "表达式",
            id="qualified-column-in-expression",
        ),
        pytest.param(
            "SELECT upper(zz.owner_phone) AS x FROM sensor_a a",
            ["x"],
            "无法确定",
            id="unknown-qualifier-in-expression",
        ),
        pytest.param(
            "SELECT (SELECT (SELECT owner_phone FROM sensor_a) FROM sensor_b) AS x "
            "FROM sensor_a",
            ["x"],
            "owner_phone",
            id="nested-scalar-subquery",
        ),
        pytest.param(
            "SELECT (SELECT * FROM sensor_a) AS x FROM sensor_a",
            ["x"],
            "*",
            id="scalar-subquery-wildcard",
        ),
        pytest.param(
            "SELECT * FROM sensor_a a JOIN sensor_b b ON a.device_id = b.device_id",
            ["owner_phone"],
            "不唯一",
            id="join-wildcard-different-rules",
        ),
        pytest.param(
            "SELECT *, owner_phone AS p FROM sensor_a",
            ["owner_phone", "p"],
            "通配符",
            id="mixed-wildcard-column",
        ),
        pytest.param(
            "SELECT *, count(*) AS owner_phone FROM sensor_a",
            ["temperature", "owner_phone"],
            "通配符",
            id="mixed-wildcard-expression",
        ),
        pytest.param(
            "SELECT owner_phone, device_id FROM sensor_a",
            ["owner_phone"],
            "列数",
            id="column-count-mismatch",
        ),
        pytest.param(
            "SELECT count(*) AS owner_phone FROM sensor_a a "
            "JOIN sensor_b b ON a.device_id = b.device_id",
            ["owner_phone"],
            "不唯一",
            id="expression-alias-ambiguous",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_a MATCH_RECOGNIZE (PARTITION BY device_id "
            "ORDER BY time MEASURES A.owner_phone AS owner_phone PATTERN (A B) "
            "DEFINE A AS true)",
            ["owner_phone"],
            "MATCH_RECOGNIZE",
            id="match-recognize",
        ),
        pytest.param(
            "SELECT owner_phone FROM sensor_a UNION SELECT owner_phone FROM sensor_b",
            ["owner_phone"],
            "集合查询",
            id="set-query-masked-column",
        ),
        pytest.param(
            "SELECT * FROM sensor_a UNION ALL SELECT * FROM sensor_a",
            ["owner_phone"],
            "集合查询",
            id="set-query-wildcard",
        ),
        pytest.param(
            "SELECT upper(owner_phone) FROM sensor_a "
            "UNION ALL SELECT device_id FROM sensor_a",
            ["upper"],
            "表达式",
            id="set-query-expression",
        ),
        pytest.param(
            "SELECT s.* AS (a) FROM sensor_a s UNION ALL SELECT device_id FROM sensor_a",
            ["a"],
            "通配符",
            id="set-query-invalid-wildcard",
        ),
    ],
)
def test_query_masking_rejects_unresolvable_sources(
    wildcard_masking_rules, sql, columns, message
):
    resultset = ResultSet(
        column_list=columns, rows=[tuple("13812345678" for _ in columns)]
    )

    result = wildcard_masking_rules.query_masking(
        db_name="demo", sql=sql, resultset=resultset
    )

    assert message in result.error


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
