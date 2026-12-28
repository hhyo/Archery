# -*- coding: UTF-8 -*-
"""Unit tests for the clickhouse-connect based ClickHouse engine."""

from unittest.mock import Mock, patch
from datetime import datetime
import os
from zoneinfo import ZoneInfo

import pytest

from sql.engines.clickhouse import (
    ClickHouseEngine,
    EXECUTE_SEND_RECEIVE_TIMEOUT,
    _alter_has_mutation,
    _apply_schema_timezones,
    _extract_raw_explain_result,
    _format_error,
    _has_top_clause,
    _is_explain_insert,
    _is_format_insert,
    _is_readonly_settings_error,
    _is_unlocalized_datetime_column,
    _normalize_table_name,
    _parse_insert_table,
    _split_statements,
)
from sql.engines.models import ResultSet, ReviewSet


@pytest.fixture
def mock_instance():
    ins = Mock()
    ins.instance_name = "ch_ins"
    ins.host = "some_host"
    ins.port = 9000
    ins.db_name = "test_db"
    ins.db_type = "clickhouse"
    ins.mode = ""
    ins.tunnel = None
    ins.is_ssl = False
    ins.verify_ssl = True
    ins.ca_cert = ""
    ins.client_cert = ""
    ins.client_key = ""
    ins.get_username_password.return_value = ("ins_user", "some_str")
    return ins


@pytest.fixture
def engine(mock_instance):
    yield ClickHouseEngine(instance=mock_instance)


def _query_result(rows=None, columns=()):
    result = Mock()
    result.column_names = tuple(columns)
    result.result_set = rows or []
    return result


def test_engine_base_info(engine):
    assert engine.name == "ClickHouse"
    assert engine.info == "ClickHouse engine"
    assert engine.test_query == "SELECT 1"
    assert engine.auto_backup is False


def test_escape_string(engine):
    assert engine.escape_string("a'b\\c") == "a\\'b\\\\c"


@pytest.mark.parametrize(
    "value,expected",
    [
        # Control characters are backslash-escaped like clickhouse_driver did.
        ("a\nb", "a\\nb"),
        ("a\tb", "a\\tb"),
        ("a\rb", "a\\rb"),
        ("a\0b", "a\\0b"),
        ("a\bb", "a\\bb"),
        ("a\fb", "a\\fb"),
        ("a\x07b", "a\\ab"),
        ("a\x0bb", "a\\vb"),
        # Backticks are NOT escaped: escape_string is also used to build
        # single-quoted literals where a backtick is an ordinary character.
        ("a`b", "a`b"),
    ],
)
def test_escape_string_control_chars(engine, value, expected):
    assert engine.escape_string(value) == expected


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_get_connection_uses_instance_port(mock_get_client, mock_instance):
    mock_instance.port = 18123
    engine = ClickHouseEngine(instance=mock_instance)
    engine.get_connection(db_name="my_db")
    kwargs = mock_get_client.call_args.kwargs
    assert kwargs["host"] == "some_host"
    assert kwargs["port"] == 18123
    assert kwargs["username"] == "ins_user"
    assert kwargs["password"] == "some_str"
    assert kwargs["database"] == "my_db"
    assert kwargs["show_clickhouse_errors"] == "scrub"


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_get_connection_uses_first_host(mock_get_client, mock_instance):
    mock_instance.host = "host1,host2"
    engine = ClickHouseEngine(instance=mock_instance)
    engine.get_connection()
    assert mock_get_client.call_args.kwargs["host"] == "host1"
    assert "database" not in mock_get_client.call_args.kwargs


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
@patch("sql.engines.SSHConnection")
def test_get_connection_uses_ssh_tunnel_local_port(
    mock_ssh, mock_get_client, mock_instance
):
    mock_instance.tunnel = Mock()
    mock_instance.port = 8443
    mock_ssh.return_value.get_ssh.return_value = ("127.0.0.1", 54321)
    engine = ClickHouseEngine(instance=mock_instance)
    engine.get_connection()
    kwargs = mock_get_client.call_args.kwargs
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 54321
    # Tunnel forwards to the instance port (8443 here), not the native 9000.
    assert mock_ssh.call_args.args[1] == 8443


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_get_connection_https_uses_instance_ssl_fields(mock_get_client, mock_instance):
    mock_instance.port = 8443
    mock_instance.is_ssl = True
    mock_instance.verify_ssl = False
    mock_instance.ca_cert = "CA-PEM"
    mock_instance.client_cert = "CLIENT-CERT-PEM"
    mock_instance.client_key = "CLIENT-KEY-PEM"
    engine = ClickHouseEngine(instance=mock_instance)
    engine.get_connection()
    kwargs = mock_get_client.call_args.kwargs
    assert kwargs["port"] == 8443
    assert kwargs["secure"] is True
    assert kwargs["verify"] is False
    # verify=False ignores ca_cert, client cert/key are passed as temp files.
    assert "ca_cert" not in kwargs
    assert kwargs["client_cert"].endswith(".pem")
    assert kwargs["client_cert_key"].endswith(".pem")
    # A client cert must keep password (Basic) auth: tls_mode="strict".
    assert kwargs["tls_mode"] == "strict"
    paths = [kwargs["client_cert"], kwargs["client_cert_key"]]
    engine.close()
    assert all(not os.path.exists(path) for path in paths)


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_get_connection_cleans_temp_pems_when_client_init_fails(
    mock_get_client, mock_instance
):
    mock_instance.is_ssl = True
    mock_instance.verify_ssl = True
    mock_instance.client_cert = "CLIENT-CERT-PEM"
    mock_instance.client_key = "CLIENT-KEY-PEM"
    engine = ClickHouseEngine(instance=mock_instance)
    written_paths = []

    def fail_get_client(**kwargs):
        written_paths.extend(engine._temp_cert_files)
        raise Exception("TLS handshake failed")

    mock_get_client.side_effect = fail_get_client
    with pytest.raises(Exception):
        engine.get_connection()
    # The temporary PEM files written by _ssl_connect_kwargs() (including the
    # decrypted private key) must not survive a failed connection attempt.
    assert written_paths, "expected PEM files to be written before the failure"
    assert all(not os.path.exists(path) for path in written_paths)
    assert engine._temp_cert_files == []
    assert engine.conn is None


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_get_connection_reuse(mock_get_client, engine):
    engine.conn = Mock()
    assert engine.get_connection() is engine.conn
    mock_get_client.assert_not_called()


def test_close(engine):
    mock_conn = Mock()
    engine.conn = mock_conn
    engine.close()
    mock_conn.close.assert_called_once()
    assert engine.conn is None


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_success_and_limit_pushdown(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.return_value = _query_result([("v1", "v2")], columns=("k1", "k2"))

    rs = engine.query(
        sql="select id, name from t where id > 1",
        limit_num=10,
        max_execution_time=60000,
    )
    assert isinstance(rs, ResultSet)
    assert rs.column_list == ["k1", "k2"]
    assert rs.rows == [("v1", "v2")]
    assert rs.affected_rows == 1
    args, kwargs = mock_client.query.call_args
    assert args[0] == "select id, name from t where id > 1 limit 10"
    assert kwargs["settings"] == {"max_execution_time": 60}
    mock_client.close.assert_called_once()


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_slices_rows_when_client_returns_more(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.return_value = _query_result(
        [("a",), ("b",), ("c",)], columns=("c",)
    )
    rs = engine.query(sql="show tables", limit_num=2)
    assert rs.rows == [("a",), ("b",)]
    assert rs.affected_rows == 2


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_error(mock_get_client, engine):
    mock_get_client.return_value.query.side_effect = Exception("boom\nStack trace:xxx")
    rs = engine.query(sql="bad sql")
    assert rs.error == "boom"
    assert "Stack trace" not in rs.error


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("select 'FORMAT' as x, ';' as y;", "select 'FORMAT' as x, ';' as y"),
        ("select 1 FORMAT JSON", "select 1"),
        ("select 1 FORMAT JSONColumns", "select 1"),
        ("select 1 FORMAT JSONColumnsWithMetadata", "select 1"),
        ("select 1 format TabSeparatedWithNamesAndTypes", "select 1"),
        ("select 1 FORMAT PrettyCompactMonoBlock", "select 1"),
        # JSONEachRow aliases are recognized as a FORMAT clause too.
        ("select 1 FORMAT NDJSON", "select 1"),
        ("select 1 FORMAT JSONLines", "select 1"),
        ("select 1 -- FORMAT JSON", "select 1 -- FORMAT JSON"),
        # `format` is an identifier here and DESC is a sort keyword, not an
        # output format: the clause must not be stripped.
        (
            "select 1 AS format ORDER BY format DESC",
            "select 1 AS format ORDER BY format DESC",
        ),
        (
            "select 1 AS format ORDER BY format DESC;",
            "select 1 AS format ORDER BY format DESC",
        ),
        ("select format from t", "select format from t"),
        # `format` as a SELECT-list expression with an implicit alias that
        # happens to match an output format name is NOT a FORMAT clause.
        ("select format JSON", "select format JSON"),
        ("select a, format JSON", "select a, format JSON"),
        (
            "WITH 1 AS format SELECT format JSON",
            "WITH 1 AS format SELECT format JSON",
        ),
        # FORMAT ... SETTINGS ... : only FORMAT is dropped, SETTINGS is kept.
        (
            "select 1 format CSV settings output_format_csv_crlf_end_of_line = 1",
            "select 1 settings output_format_csv_crlf_end_of_line = 1",
        ),
        # SETTINGS ... FORMAT ... : FORMAT is recognized at the tail of the
        # SETTINGS suffix instead of being consumed by it.
        (
            "select 1 settings max_threads = 1 format JSON",
            "select 1 settings max_threads = 1",
        ),
    ],
)
@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_format_clause_detection(mock_get_client, engine, sql, expected):
    mock_client = mock_get_client.return_value
    mock_client.query.return_value = _query_result([], columns=())
    engine.query(sql=sql)
    assert mock_client.query.call_args_list[0].args[0] == expected


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_execute_multiple_statements_keep_same_client(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    result = engine.execute(
        db_name="db",
        sql="set max_threads = 1; select 1;",
        max_execution_time=1500,
    )
    assert result.error is None
    assert mock_get_client.call_count == 1
    assert [call.args[0] for call in mock_client.command.call_args_list] == [
        "set max_threads = 1",
        "select 1",
    ]
    assert mock_client.command.call_args.kwargs["settings"] == {"max_execution_time": 2}
    mock_client.close.assert_called_once()


@pytest.mark.parametrize(
    "sql,expected",
    [
        # A trailing semicolon in raw FORMAT payload is data, not a terminator.
        ("INSERT INTO t FORMAT CSV\nabc;", ["INSERT INTO t FORMAT CSV\nabc;"]),
        (
            "INSERT INTO t (s) FORMAT CSV\nabc;",
            ["INSERT INTO t (s) FORMAT CSV\nabc;"],
        ),
        ("INSERT INTO t FORMAT TSV\na\tb;", ["INSERT INTO t FORMAT TSV\na\tb;"]),
        (
            "INSERT INTO t SETTINGS a=1 FORMAT CSV\nabc;",
            ["INSERT INTO t SETTINGS a=1 FORMAT CSV\nabc;"],
        ),
        # VALUES / SELECT / WITH inserts still strip their terminator.
        ("INSERT INTO t VALUES (1, 2);", ["INSERT INTO t VALUES (1, 2)"]),
        ("INSERT INTO t (a) VALUES (1);", ["INSERT INTO t (a) VALUES (1)"]),
        (
            "INSERT INTO t SELECT * FROM src;",
            ["INSERT INTO t SELECT * FROM src"],
        ),
    ],
)
def test_split_statements_preserves_format_payload_semicolon(sql, expected):
    assert _split_statements(sql) == expected


def test_is_format_insert_detects_only_raw_format_payloads():
    assert _is_format_insert("INSERT INTO t FORMAT CSV\nabc;") is True
    assert _is_format_insert("INSERT INTO t (s) FORMAT JSONEachRow\n{};") is True
    assert _is_format_insert("INSERT INTO t VALUES (1)") is False
    assert _is_format_insert("INSERT INTO t SELECT * FROM s") is False
    assert _is_format_insert("SELECT 1 FORMAT JSON") is False


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_execute_workflow_reuses_client(mock_get_client, engine):
    wf = Mock()
    wf.db_name = "db"
    wf.sqlworkflowcontent = Mock()
    wf.sqlworkflowcontent.sql_content = (
        "insert into t values(1); insert into t values(2);"
    )
    result = engine.execute_workflow(wf)
    assert isinstance(result, ReviewSet)
    assert len(result.rows) == 2
    assert all(row.errlevel == 0 for row in result.rows)
    assert mock_get_client.call_count == 1
    assert mock_get_client.return_value.command.call_count == 2


@patch.object(ClickHouseEngine, "get_connection")
def test_explain_check_uses_command_not_query(mock_get_connection, engine):
    engine._server_version = (23, 8, 1)
    conn = mock_get_connection.return_value

    result = engine.explain_check(
        None, db_name="db", line=1, statement="insert into t values(1)"
    )

    assert result.errlevel == 0
    assert result.stagestatus == "Audit completed"
    # Must not go through query(): clickhouse-connect misclassifies EXPLAIN AST
    # INSERT ... as an INSERT and skips FORMAT Native, corrupting the parse.
    conn.query.assert_not_called()
    conn.command.assert_called_once_with(
        "explain ast insert into t values(1)", settings=None
    )
    assert engine.conn is None


@patch.object(ClickHouseEngine, "get_connection")
def test_explain_check_reports_command_error(mock_get_connection, engine):
    engine._server_version = (23, 8, 1)
    mock_get_connection.return_value.command.side_effect = Exception(
        "Code: 62. Syntax error\nStack trace: ..."
    )

    result = engine.explain_check(
        None, db_name="db", line=1, statement="alter table t add column x"
    )

    assert result.errlevel == 2
    assert result.stagestatus == "驳回未通过检查SQL"
    assert result.errormessage == "explain语法检查错误：Code: 62. Syntax error"


@patch.object(ClickHouseEngine, "get_connection")
def test_query_check_explain_uses_command(mock_get_connection, engine):
    engine._server_version = (23, 8, 1)
    conn = mock_get_connection.return_value

    result = engine.query_check(db_name="db", sql="select id from t")

    assert result["bad_query"] is False
    conn.query.assert_not_called()
    conn.command.assert_called_once_with("explain select id from t", settings=None)

    conn.command.reset_mock()
    conn.command.side_effect = Exception("Code: 47. Missing columns\nStack trace")
    result = engine.query_check(db_name="db", sql="select id from t")
    assert result["bad_query"] is True
    assert result["msg"] == "Code: 47. Missing columns"


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_execute_workflow_fail_stop(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.command.side_effect = [None, Exception("failed")]
    wf = Mock()
    wf.db_name = "db"
    wf.sqlworkflowcontent = Mock()
    wf.sqlworkflowcontent.sql_content = (
        "insert into t values(1); insert into t values(2); insert into t values(3);"
    )
    result = engine.execute_workflow(wf)
    assert len(result.rows) == 3
    assert result.rows[0].errlevel == 0
    assert result.rows[1].errlevel == 2
    assert result.error == "failed"
    assert result.rows[2].stagestatus == "Audit completed"


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_explain_insert_uses_raw_query(mock_get_client, engine):
    # EXPLAIN of an INSERT returns a TabSeparated AST dump on servers that do
    # not honor FORMAT Native for it, so it is fetched via raw_query() and
    # unescaped into the single ``explain`` column.
    mock_client = mock_get_client.return_value
    mock_client.raw_query.return_value = (
        b"Expression ((Projection + Before ORDER BY))\\nReadFromTable"
    )

    rs = engine.query(sql="EXPLAIN AST INSERT INTO db.t SELECT 1")

    mock_client.query.assert_not_called()
    mock_client.raw_query.assert_called_once()
    assert (
        mock_client.raw_query.call_args.args[0]
        == "EXPLAIN AST INSERT INTO db.t SELECT 1"
    )
    # The wire format is forced so an account with default_format=JSON (or any
    # non-TabSeparated default) still returns headerless TSV for the decoder.
    assert mock_client.raw_query.call_args.kwargs["fmt"] == "TabSeparated"
    assert rs.error is None
    assert rs.column_list == ["explain"]
    assert rs.rows == [
        ("Expression ((Projection + Before ORDER BY))\nReadFromTable",),
    ]
    mock_client.close.assert_called_once()


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_explain_select_still_uses_query(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.return_value = _query_result([("plan",)], columns=("explain",))

    rs = engine.query(sql="EXPLAIN SELECT 1")

    mock_client.query.assert_called_once()
    mock_client.raw_query.assert_not_called()
    assert rs.rows == [("plan",)]


@patch.object(ClickHouseEngine, "query")
def test_server_version(mock_query, engine):
    mock_query.return_value = ResultSet(rows=[("ClickHouse 21.8.3.44",)])
    assert engine.server_version == (21, 8, 3)


@patch.object(ClickHouseEngine, "query")
def test_server_version_query_error_raises(mock_query, engine):
    result = ResultSet()
    result.error = "Code: 516. Authentication failed"
    mock_query.return_value = result

    with pytest.raises(RuntimeError, match="Authentication failed"):
        _ = engine.server_version
    assert engine._server_version is None


@patch.object(ClickHouseEngine, "query")
def test_server_version_empty_rows_raises(mock_query, engine):
    mock_query.return_value = ResultSet(rows=[])
    with pytest.raises(RuntimeError):
        _ = engine.server_version
    assert engine._server_version is None


@patch.object(ClickHouseEngine, "query")
def test_execute_check_propagates_server_version_failure(mock_query, engine):
    result = ResultSet()
    result.error = "connection refused"
    mock_query.return_value = result
    engine.config = Mock()
    engine.config.get.return_value = ""

    with pytest.raises(RuntimeError, match="connection refused"):
        engine.execute_check(
            db_name="db",
            sql="CREATE TABLE t (id Int32) ENGINE = MergeTree ORDER BY id;",
        )


@patch.object(ClickHouseEngine, "query")
def test_get_table_engine(mock_query, engine):
    mock_query.return_value = ResultSet(rows=[("MergeTree",)])
    assert engine.get_table_engine("db.tb") == {"status": 1, "engine": "MergeTree"}
    mock_query.return_value = ResultSet(rows=[])
    assert engine.get_table_engine("db.tb") == {"status": 0, "engine": "None"}


@pytest.mark.parametrize(
    "sql,limit_num,expected",
    [
        ("select user from usertable;", 100, "select user from usertable limit 100;"),
        ("select user from usertable", 100, "select user from usertable limit 100;"),
        (
            "select user from usertable limit 10",
            1,
            "select user from usertable limit 1;",
        ),
        (
            "select user from usertable limit 10",
            100,
            "select user from usertable limit 10;",
        ),
        (
            "select user from usertable limit 10 offset 100",
            1,
            "select user from usertable limit 1 offset 100;",
        ),
        (
            "select user from usertable limit 10, 100",
            1,
            "select user from usertable limit 10,1;",
        ),
        (
            "SELECT USER FROM usertable LIMIT 10, 100",
            1,
            "SELECT USER FROM usertable limit 10,1;",
        ),
        ("show create table usertable;", 1, "show create table usertable;"),
        ("select 1; -- comment", 100, "select 1 limit 100; -- comment"),
        ("select 1 -- comment", 100, "select 1 limit 100; -- comment"),
        ("select ';' as x;", 100, "select ';' as x limit 100;"),
        ("select 1;;", 100, "select 1 limit 100;"),
        ("select 'limit 10' as x", 100, "select 'limit 10' as x limit 100;"),
        # LIMIT must be placed before trailing SETTINGS / FORMAT clauses.
        (
            "with 1 as x select x settings max_threads = 1",
            100,
            "with 1 as x select x limit 100 settings max_threads = 1;",
        ),
        (
            "select 1 settings max_threads = 1, wait_for_async_insert = 1",
            100,
            "select 1 limit 100 settings max_threads = 1, wait_for_async_insert = 1;",
        ),
        (
            "with 1 as x select x limit 5 settings max_threads = 1",
            100,
            "with 1 as x select x limit 5 settings max_threads = 1;",
        ),
        ("select settings from t", 100, "select settings from t limit 100;"),
        ("select 1 format JSON", 100, "select 1 limit 100 format JSON;"),
        # JSONColumns (and its WithMetadata variant) must also be recognized as
        # a FORMAT suffix so LIMIT is placed before it, not after.
        (
            "with 1 as x select x format JSONColumns",
            100,
            "with 1 as x select x limit 100 format JSONColumns;",
        ),
        (
            "with 1 as x select x format JSONColumnsWithMetadata",
            100,
            "with 1 as x select x limit 100 format JSONColumnsWithMetadata;",
        ),
        # FORMAT ... SETTINGS ... ordering: LIMIT still precedes both clauses.
        (
            "with 1 as x select x format CSV settings "
            "output_format_csv_crlf_end_of_line = 1",
            100,
            "with 1 as x select x limit 100 format CSV settings "
            "output_format_csv_crlf_end_of_line = 1;",
        ),
        (
            "with 1 as x select x limit 5 format CSV settings "
            "output_format_csv_crlf_end_of_line = 1",
            2,
            "with 1 as x select x limit 2 format CSV settings "
            "output_format_csv_crlf_end_of_line = 1;",
        ),
        (
            "select 1 settings max_threads = 1 format JSON",
            100,
            "select 1 limit 100 settings max_threads = 1 format JSON;",
        ),
    ],
)
def test_filter_sql(engine, sql, limit_num, expected):
    assert engine.filter_sql(sql=sql, limit_num=limit_num) == expected


@patch.object(ClickHouseEngine, "query")
def test_data_dictionary_helpers(mock_query, engine):
    mock_query.return_value = ResultSet(
        column_list=["name", "comment"],
        rows=[("t1", "c1"), ("t2", "")],
    )
    grouped = engine.get_group_tables_by_db("db")
    assert grouped["t"] == [["t1", "c1"], ["t2", ""]]


@pytest.mark.parametrize(
    "sql,expected",
    [
        (
            "INSERT INTO `aibet`.`track_event_detail` (`id`, `module_name`) "
            "VALUES (1, 'x')",
            "aibet.track_event_detail",
        ),
        ("insert into tb_test(name) values('nick');", "tb_test"),
        ("insert into db.t select * from s", "db.t"),
        ("insert into `tb` format Values", "tb"),
        ("insert into t (a, b) with x as (select 1) select * from x", "t"),
        ('insert into "db"."t" values(1)', "db.t"),
        ("insert into t values(1)", "t"),
        (
            "insert into db.t settings async_insert = 1, wait_for_async_insert = 1 "
            "values (1)",
            "db.t",
        ),
        (
            "INSERT INTO `aibet`.`t` (`id`) SETTINGS max_threads = 2 VALUES (1)",
            "aibet.t",
        ),
        ("insert into t settings a = 1", None),
        ("insert into t foo", None),
        ("insert into t", None),
        ("select 1", None),
        # Column lists are scanned quote-aware, so a ')' inside a quoted
        # identifier does not truncate the list.
        ('INSERT INTO db.t ("price (USD)") VALUES (1)', "db.t"),
        ("INSERT INTO t (`weird ) col`, b) VALUES (1)", "t"),
        (
            'INSERT INTO `db`.`t` ("price (USD)", b) SETTINGS async_insert = 1 '
            "VALUES (1, 2)",
            "db.t",
        ),
        ('INSERT INTO db.t ("price (USD)" VALUES (1)', None),
        # Escaped quotes (including backslash-escaped backticks) inside quoted
        # column identifiers must not close the identifier early.
        (
            "INSERT INTO db.t (`a\\`b`) VALUES (1)",
            "db.t",
        ),
        (
            'INSERT INTO db.t ("a\\"b", c) SETTINGS async_insert = 1 VALUES (1, 2)',
            "db.t",
        ),
    ],
)
def test_parse_insert_table(sql, expected):
    assert _parse_insert_table(sql) == expected


@pytest.mark.parametrize(
    "raw_name,db_name,expected",
    [
        # A single quoted identifier whose name contains a literal dot is a
        # table name, not a database-qualified reference: it still gets the
        # db_name prefix.
        ("`events.v2`", "analytics", "analytics.events.v2"),
        ('"events.v2"', "analytics", "analytics.events.v2"),
        # Two segments are a real database.table pair: no prefix added.
        ("`aibet`.`track_event_detail`", "analytics", "aibet.track_event_detail"),
        ("aibet.track_event_detail", "analytics", "aibet.track_event_detail"),
        # A plain unqualified name is prefixed.
        ("track_event_detail", "analytics", "analytics.track_event_detail"),
        # Without a db_name the name is returned unchanged.
        ("`events.v2`", None, "events.v2"),
        # Doubled backticks inside a quoted identifier collapse to one.
        ("`a``b`", "db", "db.a`b"),
    ],
)
def test_normalize_table_name(raw_name, db_name, expected):
    assert _normalize_table_name(raw_name, db_name) == expected


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT TOP 10 * FROM t", True),
        ("WITH 1 AS x SELECT TOP 3 number FROM numbers(10)", True),
        ("SELECT TOP 3 WITH TIES number FROM numbers(10)", True),
        # An optional DISTINCT [ON (...)] modifier sits between SELECT and TOP.
        ("WITH 1 AS x SELECT DISTINCT TOP 3 number FROM numbers(10)", True),
        ("SELECT DISTINCT TOP 10 * FROM t", True),
        ("SELECT DISTINCT ON (a, b) TOP 3 a, b FROM t", True),
        # ``top`` as an identifier is not a TOP clause.
        ("SELECT top FROM t", False),
        ("SELECT DISTINCT top FROM t", False),
        # TOP inside a subquery does not bound the outer SELECT.
        ("SELECT number FROM (SELECT TOP 5 number FROM numbers(10))", False),
        # TOP in an earlier set-operation arm does not bound the final arm.
        (
            "SELECT TOP 1 number FROM numbers(1) UNION ALL SELECT number FROM numbers(1000000000)",
            False,
        ),
        # TOP on the final arm does bound the result.
        (
            "SELECT number FROM numbers(1000000000) UNION ALL SELECT TOP 3 number FROM numbers(10)",
            True,
        ),
        ("SELECT 1 EXCEPT SELECT TOP 2 number FROM numbers(10)", True),
        # ``* EXCEPT (col)`` is a column transformer, not a set operation, so
        # it must not reset the final-arm scan and hide the TOP clause.
        ("WITH 1 AS x SELECT TOP 3 * EXCEPT (b) FROM db.t", True),
        ("SELECT TOP 3 * EXCEPT (a, b) FROM t", True),
        # A projection EXCEPT before a genuine set operation still leaves the
        # final arm unbounded.
        (
            "SELECT * EXCEPT (b) FROM t UNION ALL SELECT number FROM numbers(10)",
            False,
        ),
    ],
)
def test_has_top_clause(sql, expected):
    assert _has_top_clause(sql) == expected


def test_execute_check_insert_with_settings_clause(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = (
        "INSERT INTO db.t SETTINGS async_insert = 1, wait_for_async_insert = 1 "
        "VALUES (1);"
    )
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine:
        result = engine.execute_check(db_name="db", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("db.t")


def test_execute_check_insert_with_quoted_identifiers(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = (
        "INSERT INTO `aibet`.`track_event_detail` (`id`, `module_name`) "
        "VALUES (1, 'x');"
    )
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine:
        result = engine.execute_check(db_name="aibet", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("aibet.track_event_detail")


def test_execute_check_insert_unqualified_table_uses_db_name(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine:
        result = engine.execute_check(
            db_name="aibet", sql="INSERT INTO `track_event_detail` (`id`) VALUES (1);"
        )

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("aibet.track_event_detail")


def test_execute_check_insert_missing_table(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    with patch.object(engine, "get_table_engine", return_value={"status": 0}):
        result = engine.execute_check(
            db_name="aibet",
            sql="INSERT INTO `aibet`.`missing` (`id`) VALUES (1);",
        )

    assert result.rows[0].errlevel == 2
    assert result.rows[0].errormessage == "表 aibet.missing 不存在！"


def test_execute_check_insert_invalid_syntax(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    with patch.object(engine, "get_table_engine") as mock_get_table_engine:
        result = engine.execute_check(
            db_name="aibet",
            sql="INSERT INTO `aibet`.`t` (`id`) SELECT_ME (1);",
        )

    assert result.rows[0].errlevel == 2
    assert result.rows[0].errormessage == "INSERT语法不正确！"
    mock_get_table_engine.assert_not_called()


def test_execute_check_alter_quoted_table(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = (
        "ALTER TABLE `track_event_detail` UPDATE `event_name` = 'login_failed' "
        "WHERE `event_id` = 'abc'"
    )
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine, patch.object(
        engine, "_execute_single_command", return_value=ResultSet()
    ) as mock_command:
        result = engine.execute_check(db_name="aibet", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("aibet.track_event_detail")
    mock_command.assert_called_once()


def test_execute_check_alter_qualified_quoted_table_delete(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `aibet`.`track_event_detail` DELETE WHERE `id` = 1"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine, patch.object(
        engine, "_execute_single_command", return_value=ResultSet()
    ):
        result = engine.execute_check(db_name="other_db", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("aibet.track_event_detail")


def test_execute_check_alter_quoted_distributed_rejects_update(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `track_event_detail` UPDATE `event_name` = 'x' WHERE `id` = 1"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "Distributed"}
    ), patch.object(engine, "_execute_single_command") as mock_command:
        result = engine.execute_check(db_name="aibet", sql=sql)

    assert result.rows[0].errlevel == 2
    assert "DELETE与UPDATE仅支持*MergeTree引擎表" in result.rows[0].errormessage
    mock_command.assert_not_called()


def test_execute_check_alter_on_cluster_distributed_rejects_update(engine):
    # ON CLUSTER must not bypass the MergeTree-only mutation restriction.
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = (
        "ALTER TABLE `track_event_detail` ON CLUSTER `c1` "
        "UPDATE `event_name` = 'x' WHERE `id` = 1"
    )
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "Distributed"}
    ), patch.object(engine, "_execute_single_command") as mock_command:
        result = engine.execute_check(db_name="aibet", sql=sql)

    assert result.rows[0].errlevel == 2
    assert "DELETE与UPDATE仅支持*MergeTree引擎表" in result.rows[0].errormessage
    mock_command.assert_not_called()


def test_execute_check_alter_on_cluster_mergetree_passes(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `track_event_detail` ON CLUSTER `c1` DELETE WHERE `id` = 1"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine, patch.object(
        engine, "_execute_single_command", return_value=ResultSet()
    ) as mock_command:
        result = engine.execute_check(db_name="aibet", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("aibet.track_event_detail")
    mock_command.assert_called_once()


def test_execute_check_truncate_quoted_table(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ) as mock_get_table_engine, patch.object(
        engine, "_execute_single_command", return_value=ResultSet()
    ):
        result = engine.execute_check(
            db_name="aibet", sql="TRUNCATE TABLE `aibet`.`track_event_detail`"
        )

    assert result.rows[0].errlevel == 0
    mock_get_table_engine.assert_called_once_with("aibet.track_event_detail")


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_retries_without_timeout_setting_for_readonly_profile(
    mock_get_client, engine
):
    from urllib3.util import Timeout

    mock_client = mock_get_client.return_value
    mock_client.timeout = Timeout(connect=10, read=None)
    mock_client.query.side_effect = [
        Exception(
            "Code: 164. DB::Exception: Cannot modify 'max_execution_time' "
            "setting in readonly mode. (READONLY)"
        ),
        _query_result([("v1",)], columns=("k1",)),
    ]

    rs = engine.query(sql="select 1", max_execution_time=60000)

    assert rs.error is None
    assert rs.rows == [("v1",)]
    assert mock_client.query.call_count == 2
    assert mock_client.query.call_args_list[0].kwargs["settings"] == {
        "max_execution_time": 60
    }
    assert mock_client.query.call_args_list[1].kwargs["settings"] is None
    # client-side read timeout must still bound the retried query
    assert mock_client.timeout.read_timeout == 70


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_retries_on_client_side_readonly_setting(mock_get_client, engine):
    # clickhouse-connect raises ``Setting max_execution_time is readonly`` as a
    # client-side ProgrammingError before sending the statement, so dropping the
    # setting and retrying is safe (nothing was executed yet).
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = [
        Exception("Setting max_execution_time is readonly"),
        _query_result([("v1",)], columns=("k1",)),
    ]

    rs = engine.query(sql="select 1", max_execution_time=60000)

    assert rs.error is None
    assert rs.rows == [("v1",)]
    assert mock_client.query.call_count == 2
    assert mock_client.query.call_args_list[1].kwargs["settings"] is None


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_execute_retries_without_timeout_setting_for_readonly_profile(
    mock_get_client, engine
):
    mock_client = mock_get_client.return_value
    mock_client.command.side_effect = [
        Exception(
            "Code: 164. DB::Exception: Cannot modify 'max_execution_time' "
            "setting in readonly mode. (READONLY)"
        ),
        None,
    ]

    result = engine.execute(
        db_name="db", sql="insert into t values(1)", max_execution_time=5000
    )

    assert result.error is None
    assert mock_client.command.call_count == 2
    assert mock_client.command.call_args_list[0].kwargs["settings"] == {
        "max_execution_time": 5
    }
    assert mock_client.command.call_args_list[1].kwargs["settings"] is None


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_does_not_retry_unrelated_errors(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = Exception("Code: 62. Syntax error")

    rs = engine.query(sql="select 1", max_execution_time=60000)

    assert "Syntax error" in rs.error
    assert mock_client.query.call_count == 1


def _clickhouse_error(code=None, name=None, message=""):
    """Build an exception mirroring clickhouse-connect's DatabaseError."""
    error = Exception(message)
    error.code = code
    error.name = name
    return error


def test_is_readonly_settings_error_recognizes_codes_and_names():
    assert _is_readonly_settings_error(_clickhouse_error(code=164, name="READONLY"))
    assert _is_readonly_settings_error(
        _clickhouse_error(code=452, name="SETTING_CONSTRAINT_VIOLATION")
    )
    # Message-only fallback for transports exposing neither code nor name.
    assert _is_readonly_settings_error(
        Exception(
            "Code: 164. DB::Exception: Cannot modify 'max_execution_time' "
            "setting in readonly mode. (READONLY)"
        )
    )
    # clickhouse-connect raises this client-side (ProgrammingError) before the
    # statement is sent; it has no code/name and no "in readonly mode".
    assert _is_readonly_settings_error(
        Exception("Setting max_execution_time is readonly")
    )


def test_is_readonly_settings_error_rejects_unrelated_errors():
    # throwIf(..., 'max_execution_time') mentions the setting name but is a
    # user exception (code 395), not a read-only settings rejection; retrying
    # would duplicate an already-committed mutation.
    assert not _is_readonly_settings_error(
        _clickhouse_error(code=395, name="FUNCTION_THROW_IF_VALUE_IS_NON_ZERO")
    )
    assert not _is_readonly_settings_error(
        Exception("throwIf: max_execution_time exceeded")
    )
    assert not _is_readonly_settings_error(Exception("Code: 62. Syntax error"))
    # A server throwIf whose own message literally mirrors the client-side text
    # is still a server error (code 395) and must not trigger a retry. The
    # anchored client message pattern does not match the "Code: 395 ..." prefix.
    assert not _is_readonly_settings_error(
        _clickhouse_error(
            code=395,
            name="FUNCTION_THROW_IF_VALUE_IS_NON_ZERO",
            message="Code: 395. DB::Exception: Setting max_execution_time is readonly",
        )
    )


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_does_not_retry_throwif_mentioning_timeout(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = Exception(
        "Code: 395. DB::Exception: throwIf: max_execution_time exceeded"
    )

    rs = engine.query(sql="select 1", max_execution_time=60000)

    assert "max_execution_time" in rs.error
    assert mock_client.query.call_count == 1


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_retries_on_settings_constraint_violation(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    error = _clickhouse_error(
        code=452,
        name="SETTING_CONSTRAINT_VIOLATION",
        message="Code: 452. DB::Exception: Setting max_execution_time should not be changed",
    )
    mock_client.query.side_effect = [
        error,
        _query_result([("v1",)], columns=("k1",)),
    ]

    rs = engine.query(sql="select 1", max_execution_time=60000)

    assert rs.error is None
    assert rs.rows == [("v1",)]
    assert mock_client.query.call_count == 2
    assert mock_client.query.call_args_list[1].kwargs["settings"] is None


def _describe_result(columns):
    return _query_result(
        [(name, type_name) for name, type_name in columns], columns=("name", "type")
    )


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_empty_result_fills_column_names_from_describe(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = [
        _query_result([], columns=()),
        _describe_result([("id", "UInt64"), ("name", "String")]),
    ]

    rs = engine.query(db_name="db", sql="select id, name from t where 0")

    assert rs.error is None
    assert rs.column_list == ["id", "name"]
    assert rs.rows == []
    assert rs.affected_rows == 0
    assert mock_client.query.call_args_list[0].args[0] == (
        "select id, name from t where 0"
    )
    assert mock_client.query.call_args_list[1].args[0] == (
        "DESCRIBE (\nselect id, name from t where 0\n)"
    )


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_describe_failure_keeps_empty_columns(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = [
        _query_result([], columns=()),
        Exception("Code: 62. Syntax error"),
    ]

    rs = engine.query(sql="select id from t where 0")

    assert rs.error is None
    assert rs.column_list == []
    assert rs.rows == []


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_old_server_restores_datetime_column_timezone(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    # Server without client_protocol_version support strips the timezone from
    # Native type names; clickhouse-connect decodes the column as naive UTC.
    mock_client.protocol_version = 0
    first_result = _query_result([(datetime(2024, 1, 1, 19, 4, 5),)], columns=("ts",))
    first_result.column_types = (Mock(base_type="DateTime", tzinfo=None),)
    mock_client.query.side_effect = [
        first_result,
        _describe_result([("ts", "DateTime('Asia/Shanghai')")]),
    ]

    rs = engine.query(sql="select ts from t")

    assert rs.error is None
    value = rs.rows[0][0]
    expected = datetime(2024, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert value == expected
    assert value.utcoffset().total_seconds() == 8 * 3600
    # ExtendJSONEncoderFTime (used by the query API) renders datetime with
    # isoformat(" "), keeping the timezone offset marker.
    assert value.isoformat(" ") == "2024-01-02 03:04:05+08:00"


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_old_server_keeps_bare_datetime_naive(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.protocol_version = 0
    first_result = _query_result([(datetime(2024, 1, 1, 19, 4, 5),)], columns=("ts",))
    first_result.column_types = (Mock(base_type="DateTime", tzinfo=None),)
    mock_client.query.side_effect = [
        first_result,
        _describe_result([("ts", "DateTime")]),
    ]

    rs = engine.query(sql="select ts from t")

    assert rs.rows[0][0] == datetime(2024, 1, 1, 19, 4, 5)
    assert rs.rows[0][0].tzinfo is None


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_modern_server_skips_describe_for_bare_datetime(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.protocol_version = 54401
    first_result = _query_result([(datetime(2024, 1, 1, 19, 4, 5),)], columns=("ts",))
    first_result.column_types = (Mock(base_type="DateTime", tzinfo=None),)
    mock_client.query.return_value = first_result

    rs = engine.query(sql="select ts from t")

    assert rs.rows == [(datetime(2024, 1, 1, 19, 4, 5),)]
    assert mock_client.query.call_count == 1


@pytest.mark.parametrize(
    "column_type,expected",
    [
        (Mock(base_type="DateTime", tzinfo=None), True),
        (Mock(base_type="DateTime", tzinfo=ZoneInfo("UTC")), False),
        (Mock(base_type="DateTime64", tzinfo=None), True),
        (Mock(base_type="String"), False),
        # Nested DateTime inside a container must also be detected.
        (
            Mock(
                base_type="Array", element_type=Mock(base_type="DateTime", tzinfo=None)
            ),
            True,
        ),
        (
            Mock(
                base_type="Array",
                element_type=Mock(base_type="DateTime", tzinfo=ZoneInfo("UTC")),
            ),
            False,
        ),
        (
            Mock(
                base_type="Tuple",
                element_types=[
                    Mock(base_type="String"),
                    Mock(base_type="DateTime", tzinfo=None),
                ],
            ),
            True,
        ),
        (
            Mock(base_type="Map", value_type=Mock(base_type="DateTime", tzinfo=None)),
            True,
        ),
        (Mock(base_type="Array", element_type=Mock(base_type="String")), False),
    ],
)
def test_is_unlocalized_datetime_column_recurses(column_type, expected):
    assert _is_unlocalized_datetime_column(column_type) is expected


def test_apply_schema_timezones_recurses_into_containers():
    naive = datetime(2024, 1, 1, 19, 4, 5)
    rows = [
        ([naive, naive], {"ts": naive}, (naive, "x")),
    ]
    schema = [
        ("arr", "Array(DateTime('Asia/Shanghai'))"),
        ("m", "Map(String, DateTime('Asia/Shanghai'))"),
        ("t", "Tuple(DateTime('Asia/Shanghai'), String)"),
    ]

    converted = _apply_schema_timezones(rows, schema)

    expected_dt = datetime(2024, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert converted[0][0] == [expected_dt, expected_dt]
    assert converted[0][1] == {"ts": expected_dt}
    assert converted[0][2] == (expected_dt, "x")
    assert converted[0][2][0].utcoffset().total_seconds() == 8 * 3600


def test_apply_schema_timezones_heterogeneous_tuple_timezones():
    # Each Tuple member keeps its own timezone instead of sharing the first.
    utc_noon = datetime(2024, 1, 1, 12, 0, 0)
    rows = [((utc_noon, utc_noon),)]
    schema = [
        ("t", "Tuple(DateTime('Asia/Shanghai'), DateTime('America/New_York'))"),
    ]

    converted = _apply_schema_timezones(rows, schema)

    first, second = converted[0][0]
    assert first == datetime(2024, 1, 1, 20, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert second == datetime(2024, 1, 1, 7, 0, 0, tzinfo=ZoneInfo("America/New_York"))


def test_apply_schema_timezones_falls_back_to_first_timezone():
    # An unparsable timezone (get_from_name raises) degrades to the legacy
    # single-timezone behavior instead of crashing the query.
    utc_noon = datetime(2024, 1, 1, 12, 0, 0)
    rows = [((utc_noon, utc_noon),)]
    schema = [
        ("t", "Tuple(DateTime('Asia/Shanghai'), DateTime('Foo/Bar'))"),
    ]

    converted = _apply_schema_timezones(rows, schema)

    first, second = converted[0][0]
    assert first == datetime(2024, 1, 1, 20, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    # Degraded: the invalid second timezone falls back to the first match.
    assert second == datetime(2024, 1, 1, 20, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_apply_schema_timezones_named_tuple_dictionaries():
    # Named Tuples decode to dicts keyed by element name; each member keeps its
    # own timezone instead of being returned unchanged.
    utc_noon = datetime(2024, 1, 1, 12, 0, 0)
    rows = [({"ts": utc_noon, "ny": utc_noon},)]
    schema = [
        (
            "t",
            "Tuple(ts DateTime('Asia/Shanghai'), ny DateTime('America/New_York'))",
        ),
    ]

    converted = _apply_schema_timezones(rows, schema)

    assert converted[0][0] == {
        "ts": datetime(2024, 1, 1, 20, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        "ny": datetime(2024, 1, 1, 7, 0, 0, tzinfo=ZoneInfo("America/New_York")),
    }


def test_apply_schema_timezones_map_keys():
    # A Map(DateTime, ...) key is a DateTime too, so it must be repaired
    # alongside the value instead of left as the naive UTC decode.
    utc_key = datetime(2024, 1, 1, 19, 4, 5)
    utc_val = datetime(2024, 1, 1, 19, 4, 5)
    rows = [({utc_key: utc_val},)]
    schema = [
        ("m", "Map(DateTime('Asia/Shanghai'), DateTime('America/New_York'))"),
    ]

    converted = _apply_schema_timezones(rows, schema)

    expected_key = datetime(2024, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    expected_val = datetime(2024, 1, 1, 14, 4, 5, tzinfo=ZoneInfo("America/New_York"))
    assert converted[0][0] == {expected_key: expected_val}


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_old_server_restores_nested_datetime_timezone(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.protocol_version = 0
    naive = datetime(2024, 1, 1, 19, 4, 5)
    first_result = _query_result([([naive],)], columns=("arr",))
    first_result.column_types = (
        Mock(base_type="Array", element_type=Mock(base_type="DateTime", tzinfo=None)),
    )
    mock_client.query.side_effect = [
        first_result,
        _describe_result([("arr", "Array(DateTime('Asia/Shanghai'))")]),
    ]

    rs = engine.query(sql="select [toDateTime('2024-01-02 03:04:05', 'Asia/Shanghai')]")

    assert rs.error is None
    value = rs.rows[0][0][0]
    expected = datetime(2024, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert value == expected
    assert value.utcoffset().total_seconds() == 8 * 3600
    # The DESCRIBE probe was triggered by the nested DateTime detection.
    assert mock_client.query.call_count == 2


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_passes_fixedstring_string_format(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.return_value = _query_result([("abc",)], columns=("code",))

    engine.query(sql="select code from t")

    assert mock_client.query.call_args.kwargs["query_formats"] == {
        "FixedString": "string"
    }


@pytest.mark.parametrize(
    "sql,expected",
    [
        (
            "with 1 as x select x limit 5 with ties",
            "with 1 as x select x limit 5 with ties;",
        ),
        (
            "select * from t limit 5 with ties",
            "select * from t limit 5 with ties;",
        ),
        ("with 1 as x select x limit 1+1", "with 1 as x select x limit 1+1;"),
        # LIMIT n BY expr caps rows per key, not globally, so a global cap is
        # still appended; a global LIMIT already present is preserved.
        ("select * from t limit 5 by id", "select * from t limit 5 by id limit 100;"),
        (
            "select * from t limit 5 by id limit 10",
            "select * from t limit 5 by id limit 10;",
        ),
        # ``LIMIT n OFFSET m BY expr``: the OFFSET is the per-group offset of
        # LIMIT BY, not a global cap, so a global LIMIT is still appended.
        (
            "select number from numbers(1000000000) limit 1 offset 0 by number",
            "select number from numbers(1000000000) limit 1 offset 0 by number limit 100;",
        ),
        # A BY expression followed by a global OFFSET bounds the whole result,
        # so no second LIMIT is appended.
        (
            "select * from t limit 1 by a offset 2",
            "select * from t limit 1 by a offset 2;",
        ),
        # A BY grouping key named like a keyword (``settings``) is still a
        # LIMIT BY expression, not a trailing clause, so the global cap applies.
        (
            "select settings from t limit 1 by settings",
            "select settings from t limit 1 by settings limit 100;",
        ),
        ("select limit from t", "select limit from t limit 100;"),
        ("select a as limit from t", "select a as limit from t limit 100;"),
        (
            "select count(*) from t where x = 'limit 5'",
            "select count(*) from t where x = 'limit 5' limit 100;",
        ),
        # SQL-standard FETCH FIRST/NEXT ... ROWS already bounds the result, so
        # no second LIMIT is appended (which would be a syntax error).
        (
            "with 1 as x select number from numbers(10) order by number "
            "fetch first 3 rows only",
            "with 1 as x select number from numbers(10) order by number "
            "fetch first 3 rows only;",
        ),
        (
            "select * from t order by a fetch next 5 rows only",
            "select * from t order by a fetch next 5 rows only;",
        ),
        (
            "select * from t order by a fetch first 3 rows with ties",
            "select * from t order by a fetch first 3 rows with ties;",
        ),
        (
            "select * from t order by a offset 1 row fetch first 3 rows only",
            "select * from t order by a offset 1 row fetch first 3 rows only;",
        ),
        # ClickHouse SELECT TOP n (SQL Server style) already bounds the result
        # and cannot be combined with LIMIT, so no second LIMIT is appended.
        (
            "WITH 1 AS x SELECT TOP 3 number FROM numbers(10)",
            "WITH 1 AS x SELECT TOP 3 number FROM numbers(10);",
        ),
        ("SELECT TOP 10 * FROM t", "SELECT TOP 10 * FROM t;"),
        (
            "SELECT TOP 3 WITH TIES number FROM numbers(10) ORDER BY number",
            "SELECT TOP 3 WITH TIES number FROM numbers(10) ORDER BY number;",
        ),
        # TOP on the final set-operation arm already bounds the whole result.
        (
            "SELECT number FROM numbers(1000000000) UNION ALL SELECT TOP 3 number FROM numbers(10)",
            "SELECT number FROM numbers(1000000000) UNION ALL SELECT TOP 3 number FROM numbers(10);",
        ),
        # TOP combined with a standalone OFFSET is still bounded by TOP, so no
        # LIMIT is inserted ahead of the OFFSET (TOP and LIMIT are mutually
        # exclusive in ClickHouse).
        (
            "WITH 1 AS x SELECT TOP 3 number FROM numbers(10) ORDER BY number OFFSET 1",
            "WITH 1 AS x SELECT TOP 3 number FROM numbers(10) ORDER BY number OFFSET 1;",
        ),
    ],
)
def test_filter_sql_does_not_append_limit_to_existing_variants(engine, sql, expected):
    assert engine.filter_sql(sql=sql, limit_num=100) == expected


@pytest.mark.parametrize(
    "sql,expected",
    [
        (
            "select number from numbers(1000000000) offset 10",
            "select number from numbers(1000000000) limit 100 offset 10;",
        ),
        (
            "with 1 as x select x offset 10",
            "with 1 as x select x limit 100 offset 10;",
        ),
        ("select * from t offset 10", "select * from t limit 100 offset 10;"),
        ("SELECT * FROM t OFFSET 10", "SELECT * FROM t limit 100 OFFSET 10;"),
        # A standalone OFFSET followed by SETTINGS still gets a LIMIT before the
        # OFFSET (LIMIT precedes both clauses).
        (
            "select * from t offset 10 settings max_threads = 1",
            "select * from t limit 100 offset 10 settings max_threads = 1;",
        ),
    ],
)
def test_filter_sql_inserts_limit_before_standalone_offset(engine, sql, expected):
    assert engine.filter_sql(sql=sql, limit_num=100) == expected


@pytest.mark.parametrize(
    "sql,expected",
    [
        # A LIMIT in an earlier set-operation arm does not bound the final arm.
        (
            "select number from numbers(1) limit 1 union all select number from numbers(1000000000)",
            "select number from numbers(1) limit 1 union all select number from numbers(1000000000) limit 100;",
        ),
        ("select 1 union all select 2", "select 1 union all select 2 limit 100;"),
        (
            "select 1 limit 5 union all select 2",
            "select 1 limit 5 union all select 2 limit 100;",
        ),
        # A LIMIT on the final arm already bounds the whole result.
        (
            "select number from numbers(1000000000) union all select number from numbers(10) limit 10",
            "select number from numbers(1000000000) union all select number from numbers(10) limit 10;",
        ),
        # A SETTINGS clause before the set-operation boundary is not the
        # trailing clause; the union arms continue after it, so the final arm
        # must still receive the cap.
        (
            "select number from numbers(1) settings max_threads = 1 union all select number from numbers(1000000000)",
            "select number from numbers(1) settings max_threads = 1 union all select number from numbers(1000000000) limit 100;",
        ),
        # A genuine trailing SETTINGS (after the whole union) is peeled off and
        # re-attached after the LIMIT.
        (
            "select 1 union all select 2 settings max_threads = 1",
            "select 1 union all select 2 limit 100 settings max_threads = 1;",
        ),
        # TOP in an earlier set-operation arm does not bound the final arm, so
        # the final arm still receives the cap.
        (
            "SELECT TOP 1 number FROM numbers(1) UNION ALL SELECT number FROM numbers(1000000000)",
            "SELECT TOP 1 number FROM numbers(1) UNION ALL SELECT number FROM numbers(1000000000) limit 100;",
        ),
        (
            "select top 5 number from numbers(10) union all select number from numbers(1000000000)",
            "select top 5 number from numbers(10) union all select number from numbers(1000000000) limit 100;",
        ),
    ],
)
def test_filter_sql_caps_unbounded_union_arm(engine, sql, expected):
    assert engine.filter_sql(sql=sql, limit_num=100) == expected


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_execute_sets_long_read_timeout(mock_get_client, engine):
    from urllib3.util import Timeout

    mock_client = mock_get_client.return_value
    mock_client.timeout = Timeout(connect=10, read=300)

    result = engine.execute(db_name="db", sql="insert into t select * from s")

    assert result.error is None
    assert mock_client.timeout.read_timeout == EXECUTE_SEND_RECEIVE_TIMEOUT


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_execute_workflow_uses_long_read_timeout(mock_get_client, engine):
    from urllib3.util import Timeout

    mock_client = mock_get_client.return_value
    mock_client.timeout = Timeout(connect=10, read=300)
    wf = Mock()
    wf.db_name = "db"
    wf.sqlworkflowcontent = Mock()
    wf.sqlworkflowcontent.sql_content = "insert into t select * from s;"

    result = engine.execute_workflow(wf)

    assert len(result.rows) == 1
    assert result.rows[0].errlevel == 0
    assert mock_client.timeout.read_timeout == EXECUTE_SEND_RECEIVE_TIMEOUT


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_error_strips_request_url(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = Exception(
        "Received ClickHouse exception, code: 62, server response: Code: 62. "
        "DB::Exception: Syntax error (for url http://10.0.0.8:8123)"
    )

    rs = engine.query(sql="bad sql")

    assert rs.error is not None
    assert "Syntax error" in rs.error
    assert "for url" not in rs.error
    assert "10.0.0.8" not in rs.error


def test_format_error_strips_request_url():
    error = Exception(
        "Code: 62. Syntax error (for url http://host:8123)\nStack trace: x"
    )
    assert _format_error(error) == "Code: 62. Syntax error"


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
@patch("sql.engines.SSHConnection")
def test_get_connection_https_tunnel_sets_server_host_name(
    mock_ssh, mock_get_client, mock_instance
):
    mock_instance.tunnel = Mock()
    mock_instance.host = "ch1,ch2"
    mock_instance.port = 8443
    mock_instance.is_ssl = True
    mock_ssh.return_value.get_ssh.return_value = ("127.0.0.1", 55555)
    engine = ClickHouseEngine(instance=mock_instance)
    engine.get_connection()
    kwargs = mock_get_client.call_args.kwargs
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 55555
    assert kwargs["secure"] is True
    assert kwargs["server_host_name"] == "ch1"
    assert mock_ssh.call_args.args[1] == 8443


# --- EXPLAIN-INSERT routing, TabSeparated unescaping, transport error causes ---


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("EXPLAIN AST INSERT INTO t SELECT 1", True),
        ("EXPLAIN SYNTAX INSERT INTO t SELECT 1", True),
        ("explain ast insert into t values(1)", True),
        ("EXPLAIN PLAN INSERT INTO t SELECT 1", True),
        ("EXPLAIN SELECT 1", False),
        ("SELECT 'INSERT INTO t'", False),
        ("EXPLAIN SELECT insert_col, into_col FROM t", False),
        ("EXPLAIN SELECT 1 /* INSERT INTO t */", False),
        # An ``insert`` alias/column must not trigger the raw path; only the
        # explained statement's leading keyword (after EXPLAIN modifiers) counts.
        ("EXPLAIN ESTIMATE SELECT id AS insert FROM db.t", False),
        ("EXPLAIN SELECT id AS insert FROM db.t", False),
        # Multi-word EXPLAIN modifiers still reach the INSERT subject.
        ("EXPLAIN QUERY TREE INSERT INTO t SELECT 1", True),
        ("EXPLAIN TABLE OVERRIDE INSERT INTO t SELECT 1", True),
        ("EXPLAIN PIPELINE INSERT INTO t SELECT 1", True),
        # EXPLAIN settings (name = value[, ...]) sit between the modifier
        # keywords and the explained statement and must be skipped.
        ("EXPLAIN PLAN header = 1 INSERT INTO t SELECT 1", True),
        ("EXPLAIN PLAN header = 1, description = 1 INSERT INTO t SELECT 1", True),
        ("EXPLAIN AST header = 1 INSERT INTO t SELECT 1", True),
    ],
)
def test_is_explain_insert(sql, expected):
    assert _is_explain_insert(sql) is expected


def test_extract_raw_explain_result_unescapes_tab_separated():
    # TabSeparated escapes: \t (tab), \n (newline), \0 (NUL), \\ (backslash).
    raw = b"Expression (a\\tb)\\nReadFromTable" + b"\\0" + b"end\nsecond line"
    column_list, rows = _extract_raw_explain_result(raw)
    assert column_list == ["explain"]
    assert rows == [
        ("Expression (a\tb)\nReadFromTable\x00end",),
        ("second line",),
    ]


def test_extract_raw_explain_result_str_input():
    column_list, rows = _extract_raw_explain_result("plain text\nrow2")
    assert column_list == ["explain"]
    assert rows == [("plain text",), ("row2",)]


def test_extract_raw_explain_result_unescapes_single_quotes():
    # Some servers escape single quotes in raw EXPLAIN output (e.g. \'x\');
    # the bare quote should be restored so EXPLAIN SYNTAX INSERT ... SELECT 'x'
    # renders as 'x' rather than \'x\'.
    column_list, rows = _extract_raw_explain_result(b"Insert \\'x\\' into t")
    assert column_list == ["explain"]
    assert rows == [("Insert 'x' into t",)]


def _transport_error(cause_name):
    error = Exception("Error executing HTTP request")
    error.__cause__ = type(cause_name, (Exception,), {})("boom")
    return error


def test_format_error_read_timeout_is_unknown_result():
    message = _format_error(_transport_error("ReadTimeoutError"))
    assert "结果未知" in message
    assert "重试" in message


def test_format_error_ssl_error_hides_host():
    message = _format_error(_transport_error("SSLError"))
    assert "证书" in message
    assert "http" not in message


def test_format_error_connection_refused():
    assert "无法连接数据库" in _format_error(_transport_error("NewConnectionError"))
    assert "无法连接数据库" in _format_error(_transport_error("NameResolutionError"))


def test_format_error_connection_reset_is_unknown_result():
    # A reset while reading the response may mean the write already committed,
    # so it must be reported as an unknown outcome, not "cannot reach database".
    message = _format_error(_transport_error("ConnectionResetError"))
    assert "结果未知" in message
    assert "无法连接数据库" not in message


def test_format_error_remote_disconnected_is_unknown_result():
    # A proxy or peer closing the connection mid-response has the same ambiguous
    # commit state as a reset, so it must also read as "结果未知".
    message = _format_error(_transport_error("RemoteDisconnected"))
    assert "结果未知" in message
    assert "无法连接数据库" not in message


def test_format_error_connect_timeout():
    assert "连接超时" in _format_error(_transport_error("ConnectTimeoutError"))


def test_format_error_plain_message_passthrough():
    assert (
        _format_error(Exception("Code: 62. Syntax error")) == "Code: 62. Syntax error"
    )


# --- ON CLUSTER with a single-quoted cluster name ---


def test_execute_check_alter_on_cluster_single_quoted_distributed_rejects_update(
    engine,
):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = (
        "ALTER TABLE `track_event_detail` ON CLUSTER 'c1' "
        "UPDATE `event_name` = 'x' WHERE `id` = 1"
    )
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "Distributed"}
    ), patch.object(engine, "_execute_single_command") as mock_command:
        result = engine.execute_check(db_name="aibet", sql=sql)

    assert result.rows[0].errlevel == 2
    assert "DELETE与UPDATE仅支持*MergeTree引擎表" in result.rows[0].errormessage
    mock_command.assert_not_called()


# --- every ALTER action must be mutation-checked, not only the first ---


@pytest.mark.parametrize(
    "sql_tail, expected",
    [
        ("ADD COLUMN x UInt8, DELETE WHERE id = 1", True),
        ("UPDATE x = 1 WHERE id = 1", True),
        ("ON CLUSTER c DELETE WHERE id = 1", True),
        ("ON CLUSTER c UPDATE x = 1 WHERE id = 1", True),
        ("ON CLUSTER 'my-cluster' DELETE WHERE id = 1", True),
        ("ADD COLUMN x UInt8", False),
        ("MODIFY COLUMN x UInt8 DEFAULT 0, ADD INDEX i x TYPE minmax", False),
        ("ADD COLUMN `update` UInt8", False),
        ("ADD COLUMN x String DEFAULT 'DELETE'", False),
        ("DROP COLUMN x, MODIFY COLUMN y String, DROP INDEX i", False),
        ("MODIFY COLUMN x DEFAULT (SELECT max(id) FROM t), DELETE WHERE id = 1", True),
        # Array/map literals: the comma inside ``[...]`` / ``{...}`` must not
        # be treated as an action separator, so a column reference named
        # ``update``/``delete`` stays a reference, not a mutation action.
        ("ADD COLUMN xs Array(UInt8) DEFAULT[id, update]", False),
        ("ADD COLUMN xs Array(UInt8) DEFAULT [id, delete]", False),
        (
            "MODIFY COLUMN m Map(String, UInt8) DEFAULT {'a': 1, 'update': 2}",
            False,
        ),
        ("ADD COLUMN xs Array(UInt8) DEFAULT [id, update], DELETE WHERE id = 1", True),
    ],
)
def test_alter_has_mutation(sql_tail, expected):
    assert _alter_has_mutation(sql_tail) is expected


def test_execute_check_alter_multi_action_distributed_rejects_delete(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `t` ADD COLUMN `x` UInt8, DELETE WHERE `id` = 1"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "Distributed"}
    ), patch.object(engine, "_execute_single_command") as mock_command:
        result = engine.execute_check(db_name="db", sql=sql)

    assert result.rows[0].errlevel == 2
    assert "DELETE与UPDATE仅支持*MergeTree引擎表" in result.rows[0].errormessage
    mock_command.assert_not_called()


def test_execute_check_alter_multi_action_distributed_rejects_update(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `t` ADD COLUMN `x` UInt8, UPDATE `y` = 1 WHERE `id` = 1"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "Distributed"}
    ), patch.object(engine, "_execute_single_command") as mock_command:
        result = engine.execute_check(db_name="db", sql=sql)

    assert result.rows[0].errlevel == 2
    assert "DELETE与UPDATE仅支持*MergeTree引擎表" in result.rows[0].errormessage
    mock_command.assert_not_called()


def test_execute_check_alter_multi_action_mergetree_passes(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `t` ADD COLUMN `x` UInt8, DELETE WHERE `id` = 1"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "MergeTree"}
    ), patch.object(
        engine, "_execute_single_command", return_value=ResultSet()
    ) as mock_command:
        result = engine.execute_check(db_name="db", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_command.assert_called_once()


def test_execute_check_alter_multi_action_without_mutation_passes(engine):
    engine.config = Mock()
    engine.config.get.return_value = ""
    engine._server_version = (23, 8, 1)
    sql = "ALTER TABLE `t` ADD COLUMN `x` UInt8, DROP COLUMN `y`"
    with patch.object(
        engine, "get_table_engine", return_value={"status": 1, "engine": "Distributed"}
    ), patch.object(
        engine, "_execute_single_command", return_value=ResultSet()
    ) as mock_command:
        result = engine.execute_check(db_name="db", sql=sql)

    assert result.rows[0].errlevel == 0
    mock_command.assert_called_once()


# --- DESCRIBE probe must keep schema-affecting SETTINGS ---


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_describe_preserves_schema_settings(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = [
        _query_result([], columns=()),
        _describe_result([("id", "UInt64"), ("alias_col", "String")]),
    ]

    rs = engine.query(
        db_name="db",
        sql="select * from t where 0 settings asterisk_include_alias_columns=1",
    )

    assert rs.error is None
    assert rs.column_list == ["id", "alias_col"]
    assert mock_client.query.call_args_list[1].args[0] == (
        "DESCRIBE (\nselect * from t where 0 settings asterisk_include_alias_columns=1\n)"
    )


@patch("sql.engines.clickhouse.clickhouse_connect.get_client")
def test_query_describe_drops_format_but_keeps_settings(mock_get_client, engine):
    mock_client = mock_get_client.return_value
    mock_client.query.side_effect = [
        _query_result([], columns=()),
        _describe_result([("id", "UInt64")]),
    ]

    rs = engine.query(
        db_name="db",
        sql="select * from t where 0 format CSV settings max_threads=1",
    )

    assert rs.error is None
    assert rs.column_list == ["id"]
    assert mock_client.query.call_args_list[1].args[0] == (
        "DESCRIBE (\nselect * from t where 0 settings max_threads=1\n)"
    )
