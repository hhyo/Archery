from types import SimpleNamespace
from unittest.mock import Mock

import psycopg2
import pytest

from sql.engines.pgsql import PgSQLEngine


@pytest.mark.parametrize("path", ["query", "workflow"])
@pytest.mark.parametrize("failure", ["connect", "execute", "rollback"])
def test_pgsql_reports_original_error(monkeypatch, path, failure):
    engine = PgSQLEngine()
    conn = Mock()
    connect = Mock(return_value=conn)
    monkeypatch.setattr(engine, "get_connection", connect)
    if failure == "connect":
        original = "test database connection refused"
        connect.side_effect = psycopg2.OperationalError(original)
    else:
        original = "test statement failed"
        conn.cursor.return_value.execute.side_effect = psycopg2.ProgrammingError(
            original
        )
        if failure == "rollback":
            conn.rollback.side_effect = psycopg2.OperationalError(
                "test rollback failed"
            )

    if path == "query":
        result = engine.query(db_name="test", sql="select 1")
    else:
        workflow = SimpleNamespace(
            db_name="test", sqlworkflowcontent=SimpleNamespace(sql_content="select 1")
        )
        result = engine.execute_workflow(workflow)
        assert result.rows[0].errlevel == 2

    assert result.error == original
    conn.commit.assert_not_called()
    if failure == "connect":
        conn.rollback.assert_not_called()
    else:
        conn.rollback.assert_called_once_with()
