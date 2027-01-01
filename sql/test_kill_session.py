import json

import pytest

from sql.engines.doris import DorisEngine
from sql.engines.models import ResultSet
from sql.engines.mysql import MysqlEngine

# js的安全整数最大为2**53-1，最后一个是TiDB的会话id
THREAD_IDS = [42, 2**53 - 1, 2**53, 7389251041232126013]


@pytest.fixture
def admin(client, super_user):
    client.force_login(super_user)
    return client


@pytest.fixture
def fake_query(mocker):
    """模拟会话列表，以及按id查询仍在运行的会话"""

    def query(db_name=None, sql="", parameters=None, **kwargs):
        if "concat('kill" in sql:
            running = [i for i in THREAD_IDS if i in parameters]
            return ResultSet(rows=[(f"kill {i};",) for i in running])
        return ResultSet(column_list=["id"], rows=[(i,) for i in THREAD_IDS])

    return mocker.patch.object(MysqlEngine, "query", side_effect=query)


@pytest.mark.parametrize(
    "db_type, engine", [("mysql", MysqlEngine), ("doris", DorisEngine)]
)
def test_kill_session_with_big_thread_id(
    admin, db_instance, fake_query, mocker, db_type, engine
):
    db_instance.db_type = db_type
    db_instance.save()
    execute = mocker.patch.object(engine, "execute", return_value=ResultSet())

    data = {"instance_name": db_instance.instance_name, "command_type": "All"}
    rows = admin.post("/db_diagnostic/process/", data).json()["rows"]
    ids = [row["id"] for row in rows]
    assert ids == [42, 2**53 - 1, "9007199254740992", "7389251041232126013"]

    data["ThreadIDs"] = json.dumps(ids)
    kill_sql = "".join(f"kill {i};" for i in THREAD_IDS)
    r = admin.post("/db_diagnostic/create_kill_session/", data)
    assert r.json() == {"status": 0, "msg": "ok", "data": kill_sql}
    assert fake_query.call_args.kwargs["parameters"] == tuple(THREAD_IDS)

    r = admin.post("/db_diagnostic/kill_session/", data)
    assert r.json() == {"status": 0, "msg": "ok", "data": []}
    execute.assert_called_once_with("information_schema", kill_sql)


@pytest.mark.parametrize(
    "thread_id",
    [
        "0000000000000042",
        "9007199254740991",
        "07389251041232126013",
        "-7389251041232126013",
        "7389251041232126013\n",
        "738925104123212601３",
        "1" * 5000,
        None,
    ],
)
def test_kill_session_rejects_invalid_thread_id(
    admin, db_instance, fake_query, mocker, thread_id
):
    execute = mocker.patch.object(MysqlEngine, "execute")
    data = {
        "instance_name": db_instance.instance_name,
        "ThreadIDs": json.dumps([thread_id]),
    }
    r = admin.post("/db_diagnostic/create_kill_session/", data)
    assert r.json() == {"status": 0, "msg": "ok", "data": None}
    r = admin.post("/db_diagnostic/kill_session/", data)
    assert r.json() == {"status": 0, "msg": "ok", "data": []}
    fake_query.assert_not_called()
    execute.assert_not_called()
