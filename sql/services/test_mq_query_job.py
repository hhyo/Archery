# -*- coding: UTF-8 -*-
import threading
import time

import pytest
from django.contrib.auth.models import Permission
from django.core.cache import cache

from sql.engines.models import ResultSet
from sql.models import Instance, InstanceTag, QueryLog
from sql.services import mq_query_job as svc


@pytest.fixture
def can_read_tag(db):
    tag = InstanceTag.objects.create(
        tag_code="can_read", tag_name="支持查询", active=True
    )
    yield tag
    tag.delete()


@pytest.fixture
def mqtt_instance(db, can_read_tag):
    ins = Instance.objects.create(
        instance_name="mqtt_ins",
        type="slave",
        db_type="mqtt",
        host="127.0.0.1",
        port=1883,
        user="",
        password="",
    )
    ins.instance_tag.add(can_read_tag)
    yield ins
    ins.delete()


@pytest.fixture
def rabbitmq_instance(db, can_read_tag):
    ins = Instance.objects.create(
        instance_name="rabbitmq_ins",
        type="slave",
        db_type="rabbitmq",
        host="127.0.0.1",
        port=5672,
        user="guest",
        password="guest",
    )
    ins.instance_tag.add(can_read_tag)
    yield ins
    ins.delete()


@pytest.fixture
def query_user(normal_user):
    perm = Permission.objects.get(codename="query_all_instances")
    normal_user.user_permissions.add(perm)
    normal_user.user_permissions.add(Permission.objects.get(codename="query_submit"))
    return normal_user


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.mark.django_db
def test_create_mq_job_requires_db_priv(monkeypatch, normal_user, mqtt_instance):
    from django.contrib.auth.models import Permission

    from sql.models import ResourceGroup

    perm = Permission.objects.get(codename="query_submit")
    normal_user.user_permissions.add(perm)
    # 用户可读实例（资源组），但无任何库查询权限
    group = ResourceGroup.objects.create(group_name="mq_priv_group")
    normal_user.resource_group.add(group)
    mqtt_instance.resource_group.add(group)
    monkeypatch.setattr(
        "sql.services.mq_query_job.query_priv_check",
        lambda *a, **k: {
            "status": 2,
            "msg": "你无db的查询权限！请先到查询权限管理进行申请",
            "data": {},
        },
    )
    with pytest.raises(PermissionError):
        svc.create_mq_query_job(
            user=normal_user,
            instance_id=mqtt_instance.id,
            db_name="vhost1",
            sql_line="sub -t t",
        )


@pytest.mark.django_db
def test_create_rejects_non_mq_instance(db_instance, query_user, can_read_tag):
    db_instance.instance_tag.add(can_read_tag)
    with pytest.raises(ValueError, match="仅 MQTT 支持异步查询任务"):
        svc.create_mq_query_job(query_user, db_instance.id, "db", "sub -t t")


@pytest.mark.django_db
def test_create_rejects_non_async_actions(mqtt_instance, rabbitmq_instance, query_user):
    with pytest.raises(ValueError, match="仅 sub"):
        svc.create_mq_query_job(
            query_user, mqtt_instance.id, "default", "pub -t t -m hi"
        )
    with pytest.raises(ValueError, match="仅 MQTT"):
        svc.create_mq_query_job(query_user, rabbitmq_instance.id, "/", "help")


@pytest.mark.django_db
def test_create_validates_query_command(mqtt_instance, rabbitmq_instance, query_user):
    with pytest.raises(ValueError, match="sub requires topic"):
        svc.create_mq_query_job(query_user, mqtt_instance.id, "default", "sub")
    with pytest.raises(ValueError, match="count 必须为正整数"):
        svc.create_mq_query_job(
            query_user, mqtt_instance.id, "default", "sub -t t -C 0"
        )
    with pytest.raises(ValueError, match="仅 MQTT"):
        svc.create_mq_query_job(
            query_user, rabbitmq_instance.id, "/", "list queues name=q"
        )


@pytest.mark.django_db
def test_enqueue_passes_timeout_to_async_task(monkeypatch, settings):
    """Non-sync enqueue must pass per-task django-q timeout = wait + 60."""
    settings.Q_CLUSTER = {**dict(settings.Q_CLUSTER), "sync": False}
    captured = {}

    def fake_async_task(func, job_id, *args, **kwargs):
        captured["func"] = func
        captured["job_id"] = job_id
        captured["timeout"] = kwargs.get("timeout")

    monkeypatch.setattr(svc, "async_task", fake_async_task)
    svc._enqueue_mq_query_job("abc", timeout_sec=120)
    assert captured["func"] == "sql.services.mq_query_job.run_mq_query_job"
    assert captured["job_id"] == "abc"
    assert captured["timeout"] == 180  # 120 + 60 buffer


@pytest.mark.django_db
def test_create_writes_pending_job_and_queues_task(
    mqtt_instance, query_user, monkeypatch, settings
):
    settings.Q_CLUSTER = {**dict(settings.Q_CLUSTER), "sync": False}
    queued = []

    def fake_async_task(func_path, job_id, *args, **kwargs):
        queued.append((func_path, job_id, kwargs.get("timeout")))

    monkeypatch.setattr(svc, "async_task", fake_async_task)

    result = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo/topic -C 5"
    )
    assert "job_id" in result
    job_id = result["job_id"]
    job = cache.get(svc.job_cache_key(job_id))
    assert job is not None
    assert job["status"] == "pending"
    assert job["user_id"] == query_user.id
    assert job["instance_id"] == mqtt_instance.id
    assert job["sql_line"] == "sub -t demo/topic -C 5"
    assert job["timeout_sec"] == 60
    assert job["cancel"] is False
    assert job["row_count"] == 0
    assert "rows" not in job
    assert queued == [("sql.services.mq_query_job.run_mq_query_job", job_id, 120)]


@pytest.mark.django_db
def test_sync_mode_create_returns_before_job_finishes(
    mqtt_instance, query_user, monkeypatch, settings
):
    """Q_CLUSTER sync must not block create — UI needs job_id to poll partial rows."""
    started = threading.Event()
    release = threading.Event()

    def blocking_run(job_id):
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(svc, "run_mq_query_job", blocking_run)
    settings.Q_CLUSTER = {**dict(settings.Q_CLUSTER), "sync": True}

    t0 = time.monotonic()
    result = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )
    assert time.monotonic() - t0 < 1.0
    assert result["job_id"]
    assert started.wait(2.0)
    assert cache.get(svc.job_cache_key(result["job_id"]))["status"] == "pending"
    release.set()


@pytest.mark.django_db
def test_on_message_sets_column_list_while_partial(
    mqtt_instance, query_user, monkeypatch
):
    """Frontend only renders rows when column_list is set; must be present on partial."""
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 2"
    )["job_id"]
    mid = {}

    def fake_run_subscribe(
        self,
        topic,
        qos,
        max_msgs,
        timeout_sec,
        cancel_check=None,
        on_message=None,
        **kwargs,
    ):
        row = ["demo", "hello", 0, False]
        if on_message:
            on_message(row)
            snapshot = cache.get(svc.job_cache_key(job_id))
            mid["status"] = snapshot["status"]
            mid["column_list"] = list(snapshot.get("column_list") or [])
            mid["payload_has_rows"] = "rows" in snapshot
            mid["rows"] = list(
                svc.get_mq_query_job(query_user, job_id).get("rows") or []
            )
        result = ResultSet(
            full_sql=kwargs.get("full_sql", ""),
            column_list=["topic", "payload", "qos", "retain"],
        )
        result.rows = [row]
        result.affected_rows = 1
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)
    assert mid["status"] == "partial"
    assert mid["column_list"] == ["topic", "payload", "qos", "retain"]
    assert mid["payload_has_rows"] is False
    assert mid["rows"] == [["demo", "hello", 0, False]]
    assert cache.get(svc.job_row_key(job_id, 0)) == ["demo", "hello", 0, False]


@pytest.mark.django_db
def test_timeout_sec_uses_sysconfig_default_and_clamp(
    mqtt_instance, query_user, monkeypatch, setup_sys_config
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)

    setup_sys_config.set("mq_query_timeout_default", "120")
    setup_sys_config.set("mq_query_timeout_max", "200")
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t t"
    )["job_id"]
    assert cache.get(svc.job_cache_key(job_id))["timeout_sec"] == 120

    setup_sys_config.set("mq_query_timeout_default", "9999")
    setup_sys_config.set("mq_query_timeout_max", "100")
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t t2"
    )["job_id"]
    assert cache.get(svc.job_cache_key(job_id))["timeout_sec"] == 100

    setup_sys_config.set("mq_query_timeout_default", "0")
    setup_sys_config.set("mq_query_timeout_max", "3600")
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t t3"
    )["job_id"]
    assert cache.get(svc.job_cache_key(job_id))["timeout_sec"] == 1


@pytest.mark.django_db
def test_stop_during_subscribe_keeps_rows_and_audit_count(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 5"
    )["job_id"]
    observed = {}

    def fake_run_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        kwargs["on_message"](["demo", "payload-1", 0, False])
        observed["before_stop"] = kwargs["cancel_check"]()
        cancelled = svc.cancel_mq_query_job(query_user, job_id)
        observed["status_on_cancel"] = cancelled["status"]
        observed["after_stop"] = kwargs["cancel_check"]()
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.rows = [["demo", "payload-1", 0, False]]
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)

    assert observed == {
        "before_stop": False,
        "status_on_cancel": "partial",
        "after_stop": True,
    }
    job = svc.get_mq_query_job(query_user, job_id)
    assert job["status"] == "cancelled"
    assert job["rows"] == [["demo", "payload-1", 0, False]]
    assert QueryLog.objects.count() == 1
    assert QueryLog.objects.get().effect_row == 1


@pytest.mark.django_db
def test_run_mq_query_job_marks_done(mqtt_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 2"
    )["job_id"]

    def fake_run_subscribe(
        self,
        topic,
        qos,
        max_msgs,
        timeout_sec,
        cancel_check=None,
        on_message=None,
        **kwargs,
    ):
        assert topic == "demo"
        assert max_msgs == 2
        assert timeout_sec == 60
        rows = [
            ["demo", "a", 0, False],
            ["demo", "b", 0, False],
        ]
        for row in rows:
            if on_message:
                on_message(row)
        result = ResultSet(
            full_sql=kwargs.get("full_sql", ""),
            column_list=["topic", "payload", "qos", "retain"],
        )
        result.rows = rows
        result.affected_rows = 2
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)
    job = svc.get_mq_query_job(query_user, job_id)
    assert job["status"] == "done"
    assert len(job["rows"]) == 2
    assert job["column_list"] == ["topic", "payload", "qos", "retain"]


@pytest.mark.django_db
def test_get_rejects_other_user(
    mqtt_instance, query_user, django_user_model, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )["job_id"]
    other = django_user_model.objects.create(username="other_user", is_active=True)
    with pytest.raises(PermissionError):
        svc.get_mq_query_job(other, job_id)
    with pytest.raises(PermissionError):
        svc.cancel_mq_query_job(other, job_id)


@pytest.mark.django_db
def test_cancel_key_survives_stale_job_overwrite(
    mqtt_instance, query_user, monkeypatch
):
    """Dedicated cancel key keeps cancel_check true even if job payload loses cancel."""
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )["job_id"]
    svc.cancel_mq_query_job(query_user, job_id)

    # Simulate a racing on_message that overwrote cancel=False onto the job dict.
    key = svc.job_cache_key(job_id)
    stale = cache.get(key)
    stale["cancel"] = False
    stale["status"] = "partial"
    stale["rows"] = [["demo", "x", 0, False]]
    cache.set(key, stale, svc.JOB_CACHE_TTL)

    assert cache.get(svc.cancel_cache_key(job_id)) is True
    assert svc._is_cancelled(job_id) is True


@pytest.mark.django_db
def test_cancel_with_a_stale_pending_read_does_not_close_a_started_job(
    mqtt_instance, query_user, monkeypatch
):
    """The cancel view may read `pending` just before the worker starts. It must
    not then close the running job, or rows arriving meanwhile miss the audit."""
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )["job_id"]
    stale = dict(cache.get(svc.job_cache_key(job_id)))
    _, ttl = svc._resolve_timeout_sec()
    svc._update_job(job_id, lambda current: current.update(status="running"), ttl)
    monkeypatch.setattr(svc, "_load_job", lambda _job_id: dict(stale))

    svc.cancel_mq_query_job(query_user, job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "running"
    assert cache.get(svc.cancel_cache_key(job_id)) is True


@pytest.mark.django_db
def test_cancel_check_does_not_reload_job_rows(mqtt_instance, query_user, monkeypatch):
    """The engines poll cancel_check every 50 ms while waiting; it must read
    only the cancel key, not the job payload with all accumulated rows."""
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 2"
    )["job_id"]
    key = svc.job_cache_key(job_id)
    real_cache = svc.cache
    reads = {"job": 0}

    class CountingCache:
        def get(self, k, *args, **kwargs):
            if k == key:
                reads["job"] += 1
            return real_cache.get(k, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(real_cache, name)

    observed = {}

    def fake_run_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        kwargs["on_message"](["demo", "a", 0, False])
        before = reads["job"]
        for _ in range(20):
            assert kwargs["cancel_check"]() is False
        observed["job_reads_while_waiting"] = reads["job"] - before
        real_cache.set(svc.cancel_cache_key(job_id), True, svc.JOB_CACHE_TTL)
        observed["cancelled"] = kwargs["cancel_check"]()
        result = ResultSet(full_sql=kwargs.get("full_sql", ""))
        result.column_list = svc.MQTT_COLUMN_LIST
        result.rows = [["demo", "a", 0, False]]
        return result

    monkeypatch.setattr(svc, "cache", CountingCache())
    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)

    assert observed == {"job_reads_while_waiting": 0, "cancelled": True}
    assert real_cache.get(key)["status"] == "cancelled"


# --- mq_query_timeout_max is clamped to the 3600s hard cap ---


@pytest.mark.django_db
def test_timeout_max_clamped_to_hard_cap(
    mqtt_instance, query_user, monkeypatch, setup_sys_config
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    setup_sys_config.set("mq_query_timeout_default", "86400")
    setup_sys_config.set("mq_query_timeout_max", "86400")
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t t"
    )["job_id"]
    assert cache.get(svc.job_cache_key(job_id))["timeout_sec"] == 3600


# --- worker clamps fetched count to the privilege limit ---


@pytest.mark.django_db
def test_priv_limit_clamps_worker_count(mqtt_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    monkeypatch.setattr(
        "sql.services.mq_query_job.query_priv_check",
        lambda *a, **k: {"status": 0, "msg": "ok", "data": {"limit_num": 3}},
    )
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t t -C 10"
    )["job_id"]
    assert cache.get(svc.job_cache_key(job_id))["limit_num"] == 3

    captured = {}

    def fake_run_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        captured["max_msgs"] = max_msgs
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.rows = []
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)
    assert captured["max_msgs"] == 3  # clamped from 10 to the privilege limit


@pytest.mark.django_db
def test_create_passes_requested_count_to_priv_check(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    captured = {}

    def fake_priv_check(user, instance, db_name, sql, limit_num):
        captured["limit_num_arg"] = limit_num
        return {"status": 0, "msg": "ok", "data": {"limit_num": 0}}

    monkeypatch.setattr("sql.services.mq_query_job.query_priv_check", fake_priv_check)
    svc.create_mq_query_job(query_user, mqtt_instance.id, "default", "sub -t t -C 7")
    assert captured["limit_num_arg"] == 7


# --- engine error must not wipe incremental cached rows ---


@pytest.mark.django_db
def test_failed_engine_preserves_cached_partial_rows(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 3"
    )["job_id"]
    key = svc.job_cache_key(job_id)

    def fake_run_subscribe(
        self,
        topic,
        qos,
        max_msgs,
        timeout_sec,
        cancel_check=None,
        on_message=None,
        **kwargs,
    ):
        if on_message:
            on_message(["demo", "partial-body", 0, False])
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.error = "connection lost"
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)
    final = svc.get_mq_query_job(query_user, job_id)
    assert cache.get(key)["status"] == "failed"
    assert final["rows"] == [["demo", "partial-body", 0, False]]
    assert QueryLog.objects.latest("id").effect_row == 1


# --- privilege check uses the engine's effective db/vhost ---


@pytest.mark.django_db
def test_db_name_normalized_before_priv_check(mqtt_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    captured = {}

    def fake_priv_check(user, instance, db_name, sql, limit_num):
        captured["db_name"] = db_name
        return {"status": 0, "msg": "ok", "data": {"limit_num": 0}}

    monkeypatch.setattr("sql.services.mq_query_job.query_priv_check", fake_priv_check)

    # omitted db_name -> "default"
    svc.create_mq_query_job(query_user, mqtt_instance.id, "", "sub -t t")
    assert captured["db_name"] == "default"


# --- completed async MQ reads are written to QueryLog ---


@pytest.mark.django_db
def test_async_job_writes_query_log(mqtt_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 1"
    )["job_id"]

    def fake_run_subscribe(
        self,
        topic,
        qos,
        max_msgs,
        timeout_sec,
        cancel_check=None,
        on_message=None,
        **kwargs,
    ):
        if on_message:
            on_message(["demo", "hi", 0, False])
        result = ResultSet(
            full_sql="", column_list=["topic", "payload", "qos", "retain"]
        )
        result.rows = [["demo", "hi", 0, False]]
        result.affected_rows = 1
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    before = QueryLog.objects.count()
    svc.run_mq_query_job(job_id)
    assert QueryLog.objects.count() == before + 1
    log = QueryLog.objects.latest("id")
    assert log.sqllog == "sub -t demo -C 1"
    assert log.instance_name == "mqtt_ins"
    assert log.effect_row == 1
    assert log.username == query_user.username
    job = cache.get(svc.job_cache_key(job_id))
    assert job["audit_logged"] is True
    assert job["audit_error"] == ""


def _one_message_subscribe(during_wait=None):
    def fake_run_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        if during_wait:
            during_wait()
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.rows = [["demo", "hi", 0, False]]
        result.affected_rows = 1
        return result

    return fake_run_subscribe


@pytest.mark.django_db(transaction=True)
def test_audit_written_after_metadata_connection_dies_during_wait(
    mqtt_instance, query_user, monkeypatch
):
    """The server drops the idle metadata connection (MySQL wait_timeout) while
    the worker waits on the broker; the audit record must still be written."""
    from django.db import connection, connections

    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 1"
    )["job_id"]

    def kill_metadata_connection():
        # Tests run with CONN_MAX_AGE=0, under which close_old_connections()
        # would discard any connection; treat it as not yet expired, as with
        # the CONN_MAX_AGE=50 used in production.
        connection.close_at = None
        thread_id = connection.connection.thread_id()
        killer = connections.create_connection("default")
        try:
            with killer.cursor() as cursor:
                cursor.execute(f"KILL {thread_id}")
        finally:
            killer.close()
        assert not connection.is_usable()

    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe",
        _one_message_subscribe(during_wait=kill_metadata_connection),
    )
    svc.run_mq_query_job(job_id)

    job = cache.get(svc.job_cache_key(job_id))
    assert job["status"] == "done"
    assert job["audit_logged"] is True
    assert job["audit_error"] == ""
    assert QueryLog.objects.filter(
        sqllog="sub -t demo -C 1", instance_name="mqtt_ins", effect_row=1
    ).exists()


@pytest.mark.django_db
def test_unpersisted_audit_blocks_the_subscribe(mqtt_instance, query_user, monkeypatch):
    from django.db import OperationalError

    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 1"
    )["job_id"]
    called = {"subscribe": False}

    def fake_run_subscribe(self, *args, **kwargs):
        called["subscribe"] = True
        return _one_message_subscribe()(self, *args, **kwargs)

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)

    def audit_store_down(**kwargs):
        raise OperationalError(2006, "MySQL server has gone away")

    monkeypatch.setattr(QueryLog.objects, "create", audit_store_down)
    svc.run_mq_query_job(job_id)

    job = svc.get_mq_query_job(query_user, job_id)
    assert called["subscribe"] is False
    assert job["status"] == "failed"
    assert job["rows"] == []
    assert job["audit_logged"] is False
    assert job["audit_error"] == svc.AUDIT_NOT_PERSISTED_MSG


@pytest.mark.django_db
def test_failed_audit_row_count_update_is_surfaced(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 1"
    )["job_id"]
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _one_message_subscribe()
    )
    monkeypatch.setattr(svc, "_update_query_log", lambda *a, **k: False)
    svc.run_mq_query_job(job_id)

    job = svc.get_mq_query_job(query_user, job_id)
    assert job["status"] == "done"
    assert job["rows"] == [["demo", "hi", 0, False]]
    assert job["audit_logged"] is True
    assert job["audit_error"] == svc.AUDIT_NOT_UPDATED_MSG
    assert QueryLog.objects.count() == 1


@pytest.mark.django_db
def test_failed_query_reports_audit_state_once(mqtt_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo -C 1"
    )["job_id"]

    def broker_down(self, *args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", broker_down)
    before = QueryLog.objects.count()
    svc.run_mq_query_job(job_id)

    job = cache.get(svc.job_cache_key(job_id))
    assert job["status"] == "failed"
    assert job["audit_logged"] is True
    assert QueryLog.objects.count() == before + 1
    assert QueryLog.objects.latest("id").effect_row == 0


# --- cancellation requested before the worker starts is honored ---


@pytest.mark.django_db
def test_pre_start_cancellation_skips_engine(mqtt_instance, query_user, monkeypatch):
    """A job cancelled before the worker picks it up must finalize as cancelled
    without opening a broker connection / subscribing."""
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )["job_id"]

    # User cancels before the worker runs.
    svc.cancel_mq_query_job(query_user, job_id)

    called = {"run_subscribe": False}

    def fake_run_subscribe(self, *args, **kwargs):
        called["run_subscribe"] = True
        result = ResultSet(
            full_sql="", column_list=["topic", "payload", "qos", "retain"]
        )
        result.rows = [["demo", "x", 0, False]]
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)

    assert called["run_subscribe"] is False
    assert cache.get(svc.job_cache_key(job_id))["status"] == "cancelled"


# --- passwords written into a command must not reach QueryLog ---


@pytest.mark.django_db
def test_query_log_redacts_mqtt_password(mqtt_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "mqttx -P hunter2 sub -t demo -C 1"
    )["job_id"]

    def fake_run_subscribe(
        self,
        topic,
        qos,
        max_msgs,
        timeout_sec,
        cancel_check=None,
        on_message=None,
        **kwargs,
    ):
        result = ResultSet(
            full_sql="", column_list=["topic", "payload", "qos", "retain"]
        )
        result.rows = [["demo", "hi", 0, False]]
        result.affected_rows = 1
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)

    log = QueryLog.objects.latest("id")
    assert "hunter2" not in log.sqllog
    assert "***" in log.sqllog


@pytest.mark.django_db
def test_create_rejects_shared_mqtt_subscription(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    for line in (
        "sub -t '$share/orders-workers/orders/#'",
        "sub -t '$queue/orders/#'",
    ):
        with pytest.raises(ValueError, match="共享订阅"):
            svc.create_mq_query_job(query_user, mqtt_instance.id, "default", line)


# --- RabbitMQ has no async query: message retrieval is not a query (ADR 0002) ---


@pytest.mark.django_db
def test_create_rejects_rabbitmq_instance(rabbitmq_instance, query_user, monkeypatch):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    for line in ("get queue=q", "list queues name=q", "help"):
        with pytest.raises(ValueError, match="仅 MQTT 支持异步查询任务"):
            svc.create_mq_query_job(query_user, rabbitmq_instance.id, "/", line)


# --- pending job cache TTL must cover django-q queue delay ---


@pytest.mark.django_db
def test_ttl_covers_queue_delay(setup_sys_config, settings):
    settings.Q_CLUSTER = {**dict(settings.Q_CLUSTER), "workers": 4, "queue_limit": 50}
    setup_sys_config.set("mq_query_timeout_default", "3600")
    setup_sys_config.set("mq_query_timeout_max", "3600")
    _, ttl = svc._resolve_timeout_sec()
    # The entry must outlive ~ceil(50/4)=13 queued max-duration jobs plus the
    # job's own run and a polling buffer, not just a single job run.
    assert ttl >= 13 * (3600 + 60) + 3600 + 600


# --- privilege is re-checked when the worker starts the job ---


@pytest.mark.django_db
def test_run_rechecks_privilege_and_fails_if_revoked(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )["job_id"]
    # Privilege expires / is revoked before the worker picks the job up.
    monkeypatch.setattr(
        "sql.services.mq_query_job.query_priv_check",
        lambda *a, **k: {"status": 2, "msg": "你无该数据库的查询权限", "data": {}},
    )
    called = {"run_subscribe": False}

    def fake_run_subscribe(self, *args, **kwargs):
        called["run_subscribe"] = True
        result = ResultSet(
            full_sql="", column_list=["topic", "payload", "qos", "retain"]
        )
        result.rows = []
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)

    assert called["run_subscribe"] is False
    assert cache.get(svc.job_cache_key(job_id))["status"] == "failed"


# --- a duplicate (re-queued) delivery must not execute twice ---


@pytest.mark.django_db
def test_run_is_idempotent_under_duplicate_delivery(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    job_id = svc.create_mq_query_job(
        query_user, mqtt_instance.id, "default", "sub -t demo"
    )["job_id"]
    calls = {"n": 0}

    def fake_run_subscribe(self, *args, **kwargs):
        calls["n"] += 1
        result = ResultSet(
            full_sql="", column_list=["topic", "payload", "qos", "retain"]
        )
        result.rows = []
        result.affected_rows = 0
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)  # first delivery: acquires the lock, runs
    svc.run_mq_query_job(job_id)  # duplicate delivery: lock held, bails out
    assert calls["n"] == 1


def _subscribe_returning(rows, error=""):
    def fake_run_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        for row in rows:
            kwargs["on_message"](row)
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.rows = [] if error else list(rows)
        result.error = error
        return result

    return fake_run_subscribe


def _queued_job(user, instance, monkeypatch, line="sub -t demo -C 5"):
    monkeypatch.setattr(svc, "_enqueue_mq_query_job", lambda *a, **k: None)
    return svc.create_mq_query_job(user, instance.id, "default", line)["job_id"]


def _simulate_dead_worker(job_id, rows):
    """Leave the job as a worker that died mid-subscribe would: running,
    audit row created, some rows stored, and no owner lock."""
    log = QueryLog.objects.create(
        username="u",
        db_name="default",
        instance_name="mqtt_ins",
        sqllog="sub -t demo",
        effect_row=0,
        cost_time="0",
    )
    _, ttl = svc._resolve_timeout_sec()
    key = svc.job_cache_key(job_id)
    job = cache.get(key)
    job.update(
        status="partial",
        row_count=len(rows),
        column_list=svc.MQTT_COLUMN_LIST,
        audit_log_id=log.id,
        started_at=time.time(),
    )
    cache.set(key, job, ttl)
    for index, row in enumerate(rows):
        cache.set(svc.job_row_key(job_id, index), row, ttl)
    return log


def _fail_if_subscribed(self, *args, **kwargs):
    raise AssertionError("must not subscribe")


ROWS = [["demo", "a", 0, False], ["demo", "b", 0, False]]


@pytest.mark.django_db
def test_lock_is_short_lived_and_released_after_the_run(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    lock_timeouts = []
    real_add = cache.add

    def spy_add(key, value, timeout=None):
        if key == svc.job_lock_key(job_id):
            lock_timeouts.append(timeout)
        return real_add(key, value, timeout)

    monkeypatch.setattr(cache, "add", spy_add)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _subscribe_returning(ROWS)
    )
    svc.run_mq_query_job(job_id)

    assert lock_timeouts == [svc.JOB_LOCK_SEC]
    assert cache.get(svc.job_lock_key(job_id)) is None
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )
    svc.run_mq_query_job(job_id)
    assert cache.get(svc.job_cache_key(job_id))["status"] == "done"
    assert QueryLog.objects.count() == 1


@pytest.mark.django_db
def test_redelivery_while_owner_alive_leaves_the_job_running(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    _simulate_dead_worker(job_id, ROWS[:1])
    cache.set(svc.job_lock_key(job_id), "live-owner", svc.JOB_LOCK_SEC)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "partial"
    assert svc.get_mq_query_job(query_user, job_id)["status"] == "partial"
    assert cache.get(svc.cancel_cache_key(job_id)) is None


@pytest.mark.django_db
def test_dead_worker_is_closed_by_the_next_poll(mqtt_instance, query_user, monkeypatch):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    log = _simulate_dead_worker(job_id, ROWS)

    job = svc.get_mq_query_job(query_user, job_id)

    assert job["status"] == "failed"
    assert job["error"] == svc.ABANDONED_JOB_MSG
    assert job["rows"] == ROWS
    assert job["audit_logged"] is True
    log.refresh_from_db()
    assert log.effect_row == 2
    # A worker that is in fact alive but lost its lock must stop subscribing.
    assert cache.get(svc.cancel_cache_key(job_id)) is True
    assert svc.get_mq_query_job(query_user, job_id)["status"] == "failed"
    assert QueryLog.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "stop_requested,expected", [(False, "failed"), (True, "cancelled")]
)
def test_dead_worker_is_closed_by_redelivery_without_resubscribing(
    mqtt_instance, query_user, monkeypatch, stop_requested, expected
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    log = _simulate_dead_worker(job_id, ROWS)
    if stop_requested:
        svc.cancel_mq_query_job(query_user, job_id)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    job = svc.get_mq_query_job(query_user, job_id)
    assert job["status"] == expected
    assert job["rows"] == ROWS
    # A first worker that is alive but lost its lock must stop subscribing.
    assert cache.get(svc.cancel_cache_key(job_id)) is True
    log.refresh_from_db()
    assert log.effect_row == 2
    assert QueryLog.objects.count() == 1


@pytest.mark.django_db
def test_cancel_pending_job_finishes_without_a_worker(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)

    assert svc.cancel_mq_query_job(query_user, job_id)["status"] == "cancelled"

    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )
    svc.run_mq_query_job(job_id)
    assert svc.get_mq_query_job(query_user, job_id)["status"] == "cancelled"
    assert QueryLog.objects.count() == 0


@pytest.mark.django_db
def test_cancel_after_the_worker_takes_the_lock_prevents_the_subscribe(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    real_heartbeat = svc._start_lock_heartbeat

    def cancel_then_heartbeat(job_id_, token):
        svc.cancel_mq_query_job(query_user, job_id_)
        return real_heartbeat(job_id_, token)

    monkeypatch.setattr(svc, "_start_lock_heartbeat", cancel_then_heartbeat)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "cancelled"
    assert QueryLog.objects.count() == 0


@pytest.mark.django_db
def test_job_closed_while_the_audit_is_written_does_not_subscribe(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    real_create = svc._create_query_log

    def create_then_close(job, instance):
        log_id = real_create(job, instance)
        _, ttl = svc._resolve_timeout_sec()
        svc._finish(job_id, ttl, "failed", error=svc.ABANDONED_JOB_MSG)
        return log_id

    monkeypatch.setattr(svc, "_create_query_log", create_then_close)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "failed"
    assert QueryLog.objects.count() == 0


@pytest.mark.django_db
def test_stop_while_the_audit_is_written_does_not_subscribe(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    real_create = svc._create_query_log

    def create_then_stop(job, instance):
        log_id = real_create(job, instance)
        svc.cancel_mq_query_job(query_user, job_id)
        return log_id

    monkeypatch.setattr(svc, "_create_query_log", create_then_stop)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "cancelled"
    assert QueryLog.objects.count() == 0


@pytest.mark.django_db
def test_queued_job_nobody_polls_any_more_does_not_subscribe(
    mqtt_instance, query_user, monkeypatch
):
    """The page closed while its create request was in flight, so it never
    learned the job id and could not cancel it."""
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    cache.delete(svc.job_watch_key(job_id))
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "cancelled"
    assert QueryLog.objects.count() == 0


@pytest.mark.django_db
def test_subscription_stops_once_nobody_polls(mqtt_instance, query_user, monkeypatch):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    observed = {}

    def fake_run_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        kwargs["on_message"](ROWS[0])
        svc.get_mq_query_job(query_user, job_id)
        observed["while_polled"] = kwargs["cancel_check"]()
        cache.delete(svc.job_watch_key(job_id))
        observed["after_polls_stop"] = kwargs["cancel_check"]()
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.rows = [ROWS[0]]
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", fake_run_subscribe)
    svc.run_mq_query_job(job_id)

    assert observed == {"while_polled": False, "after_polls_stop": True}
    assert cache.get(svc.job_cache_key(job_id))["status"] == "cancelled"
    assert QueryLog.objects.get().effect_row == 1


@pytest.mark.django_db
def test_terminal_status_is_final(mqtt_instance, query_user, monkeypatch):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _subscribe_returning(ROWS)
    )
    svc.run_mq_query_job(job_id)
    _, ttl = svc._resolve_timeout_sec()

    svc._finish(job_id, ttl, "failed", error="late", stop_worker=True)
    svc._append_row(job_id, ["demo", "late", 0, False], ttl)
    svc._update_job(job_id, lambda current: current.update(status="running"), ttl)
    svc.cancel_mq_query_job(query_user, job_id)

    job = svc.get_mq_query_job(query_user, job_id)
    assert job["status"] == "done"
    assert job["error"] == ""
    assert job["rows"] == ROWS


@pytest.mark.django_db
def test_poll_cursor_returns_only_new_rows(mqtt_instance, query_user, monkeypatch):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    rows = ROWS + [["demo", "c", 0, False]]
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _subscribe_returning(rows)
    )
    svc.run_mq_query_job(job_id)

    def page(since):
        job = svc.get_mq_query_job(query_user, job_id, since=since)
        return job["row_offset"], job["row_count"], job["rows"]

    assert page(0) == (0, 3, rows)
    assert page(2) == (2, 3, rows[2:])
    assert page(3) == (3, 3, [])
    assert page(99) == (3, 3, [])
    assert page(-5) == (0, 3, rows)


def _raise_broker_down(self, *args, **kwargs):
    raise ConnectionError("broker down")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "subscribe,expected_status,expected_rows",
    [
        (_subscribe_returning(ROWS), "done", 2),
        (_subscribe_returning(ROWS[:1], error="connection lost"), "failed", 1),
        (_raise_broker_down, "failed", 0),
    ],
    ids=["done", "engine-error", "engine-exception"],
)
def test_exactly_one_query_log_per_subscribed_job(
    mqtt_instance, query_user, monkeypatch, subscribe, expected_status, expected_rows
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", subscribe)

    svc.run_mq_query_job(job_id)
    svc.run_mq_query_job(job_id)
    svc.get_mq_query_job(query_user, job_id)

    job = svc.get_mq_query_job(query_user, job_id)
    assert job["status"] == expected_status
    assert len(job["rows"]) == expected_rows
    assert QueryLog.objects.count() == 1
    assert QueryLog.objects.get().effect_row == expected_rows
    assert job["audit_logged"] is True


@pytest.mark.django_db
def test_poll_does_not_close_a_job_whose_worker_keeps_the_lock(
    mqtt_instance, query_user, monkeypatch
):
    monkeypatch.setattr(svc, "JOB_LOCK_SEC", 1)
    monkeypatch.setattr(svc, "JOB_HEARTBEAT_SEC", 0.2)
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    polled = {}

    def slow_subscribe(self, topic, qos, max_msgs, timeout_sec, **kwargs):
        kwargs["on_message"](ROWS[0])
        time.sleep(1.6)
        polled["status"] = svc.get_mq_query_job(query_user, job_id)["status"]
        result = ResultSet(full_sql="", column_list=svc.MQTT_COLUMN_LIST)
        result.rows = [ROWS[0]]
        return result

    monkeypatch.setattr("sql.engines.mqtt.MqttEngine.run_subscribe", slow_subscribe)
    svc.run_mq_query_job(job_id)

    assert polled["status"] == "partial"
    assert cache.get(svc.job_cache_key(job_id))["status"] == "done"


@pytest.mark.django_db
def test_revoked_query_submit_does_not_start_queued_job(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    query_user.user_permissions.remove(Permission.objects.get(codename="query_submit"))
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _fail_if_subscribed
    )

    svc.run_mq_query_job(job_id)

    assert cache.get(svc.job_cache_key(job_id))["status"] == "failed"
    assert QueryLog.objects.count() == 0


@pytest.mark.django_db
def test_evicted_first_row_reports_failed_instead_of_empty_done(
    mqtt_instance, query_user, monkeypatch
):
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _subscribe_returning(ROWS)
    )
    svc.run_mq_query_job(job_id)
    cache.delete(svc.job_row_key(job_id, 0))

    polled = svc.get_mq_query_job(query_user, job_id, since=0)

    assert polled["status"] == "failed"
    assert polled["error"] == svc.LOST_ROWS_MSG
    assert polled["rows"] == []
    assert polled["row_count"] == 2
    assert QueryLog.objects.get().effect_row == 2


@pytest.mark.django_db
def test_evicted_middle_row_returns_contiguous_prefix_and_stops_active_job(
    mqtt_instance, query_user, monkeypatch
):
    three_rows = [
        ["demo", "a", 0, False],
        ["demo", "b", 0, False],
        ["demo", "c", 0, False],
    ]
    job_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    monkeypatch.setattr(
        "sql.engines.mqtt.MqttEngine.run_subscribe", _subscribe_returning(three_rows)
    )
    svc.run_mq_query_job(job_id)

    # Evicting an already-delivered row beyond the client's `since` cursor
    # must not fail a poll whose unread rows are intact.
    cache.delete(svc.job_row_key(job_id, 0))
    ok_poll = svc.get_mq_query_job(query_user, job_id, since=1)
    assert ok_poll["status"] == "done"
    assert ok_poll["rows"] == three_rows[1:]

    # Restore row 0 and evict row 1: a poll from 0 keeps row 0 and fails.
    cache.set(svc.job_row_key(job_id, 0), three_rows[0], 300)
    cache.delete(svc.job_row_key(job_id, 1))
    gap_poll = svc.get_mq_query_job(query_user, job_id, since=0)
    assert gap_poll["status"] == "failed"
    assert gap_poll["error"] == svc.LOST_ROWS_MSG
    assert gap_poll["rows"] == [three_rows[0]]

    # When an active job loses an unread row, the poll also signals cancel so
    # the worker stops subscribing promptly.
    active_id = _queued_job(query_user, mqtt_instance, monkeypatch)
    _simulate_dead_worker(active_id, three_rows)
    cache.set(svc.job_lock_key(active_id), "live-worker", svc.JOB_LOCK_SEC)
    cache.delete(svc.job_row_key(active_id, 1))
    active_poll = svc.get_mq_query_job(query_user, active_id, since=1)
    assert active_poll["status"] == "failed"
    assert active_poll["error"] == svc.LOST_ROWS_MSG
    assert cache.get(svc.cancel_cache_key(active_id)) is True
