# -*- coding: UTF-8 -*-
"""Optional smoke tests against live RabbitMQ and MQTT brokers.

Uses MQTTX / rabbitmqadmin subset syntax (same as engines).
Requires brokers reachable and env vars; otherwise tests skip.
"""

import os
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sql.engines.mqtt import MqttEngine
from sql.engines.rabbitmq import RabbitmqEngine
from sql.models import Instance


def _env_port(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        pytest.skip(f"{name} must be an integer")


def _require_reachable(host, port):
    try:
        with socket.create_connection((host, port), timeout=1):
            pass
    except OSError as exc:
        pytest.skip(f"broker {host}:{port} is unreachable: {exc}")


def _tls_material():
    paths = {
        name: os.getenv(env_name)
        for name, env_name in (
            ("ca_cert", "ARCHERY_TEST_MQ_CA"),
            ("client_cert", "ARCHERY_TEST_MQ_CERT"),
            ("client_key", "ARCHERY_TEST_MQ_KEY"),
        )
    }
    if not all(paths.values()):
        pytest.skip("ARCHERY_TEST_MQ_CA/CERT/KEY are required for mTLS")
    try:
        return {name: Path(path).read_text() for name, path in paths.items()}
    except OSError as exc:
        pytest.skip(f"cannot read mTLS material: {exc}")


def _rabbitmq_engine(tls=False):
    password = os.getenv("ARCHERY_TEST_RABBITMQ_PASSWORD")
    if not password:
        pytest.skip("ARCHERY_TEST_RABBITMQ_PASSWORD is not set")

    host = os.getenv(
        "ARCHERY_TEST_RABBITMQ_TLS_HOST" if tls else "ARCHERY_TEST_RABBITMQ_HOST",
        "localhost" if tls else "127.0.0.1",
    )
    port = _env_port(
        "ARCHERY_TEST_RABBITMQ_TLS_PORT" if tls else "ARCHERY_TEST_RABBITMQ_PORT",
        5671 if tls else 5672,
    )
    _require_reachable(host, port)
    instance = Instance(
        instance_name="rabbitmq_integration",
        type="master",
        db_type="rabbitmq",
        host=host,
        port=port,
        user=os.getenv("ARCHERY_TEST_RABBITMQ_USER", "archery_test"),
        password=password,
        db_name=os.getenv("ARCHERY_TEST_RABBITMQ_VHOST", "/"),
        is_ssl=tls,
        verify_ssl=True,
        **(_tls_material() if tls else {}),
    )
    return RabbitmqEngine(instance=instance)


def _mqtt_engine(tls=False):
    host = os.getenv(
        "ARCHERY_TEST_MQTT_TLS_HOST" if tls else "ARCHERY_TEST_MQTT_HOST",
        "localhost" if tls else "127.0.0.1",
    )
    port = _env_port(
        "ARCHERY_TEST_MQTT_TLS_PORT" if tls else "ARCHERY_TEST_MQTT_PORT",
        8883 if tls else 1883,
    )
    _require_reachable(host, port)
    instance = Instance(
        instance_name="mqtt_integration",
        type="master",
        db_type="mqtt",
        host=host,
        port=port,
        user=os.getenv("ARCHERY_TEST_MQTT_USER", ""),
        password=os.getenv("ARCHERY_TEST_MQTT_PASSWORD", ""),
        db_name="default",
        is_ssl=tls,
        verify_ssl=True,
        **(_tls_material() if tls else {}),
    )
    return MqttEngine(instance=instance)


def _workflow(db_name, sql):
    workflow = MagicMock()
    workflow.db_name = db_name
    workflow.sqlworkflowcontent.sql_content = sql
    return workflow


def _assert_connection(engine):
    result = engine.test_connection()
    assert not result.error, result.error
    assert result.rows == [["连接成功"]]


def _rabbitmq_roundtrip(engine):
    queue = f"archery.integration.{uuid.uuid4().hex}"
    payload = f"rabbitmq-{uuid.uuid4().hex}"
    try:
        write_result = engine.execute_workflow(
            _workflow(
                engine.db_name,
                f"declare queue name={queue}\n"
                f'publish routing_key={queue} payload="{payload}"',
            )
        )
        assert not write_result.error, write_result.error

        # Metadata inspection must not consume the published message.
        for _ in range(3):
            read_result = engine.query(
                db_name=engine.db_name, sql=f"list queues name={queue}"
            )
            assert not read_result.error, read_result.error
            assert read_result.rows == [[queue, 1, 0]]
        missing = engine.query(
            db_name=engine.db_name, sql=f"list queues name={queue}.missing"
        )
        assert missing.error and "队列不存在" in missing.error
    finally:
        engine.execute_workflow(_workflow(engine.db_name, f"delete queue name={queue}"))


def _mqtt_roundtrip(engine):
    topic = f"archery/integration/{uuid.uuid4().hex}"
    payload = f"mqtt-{uuid.uuid4().hex}"
    with ThreadPoolExecutor(max_workers=1) as executor:
        subscribed = executor.submit(
            engine.query, sql=f"sub -t {topic} -C 1", timeout_sec=5
        )
        time.sleep(0.5)
        write_result = engine.execute_workflow(
            _workflow(engine.db_name, f'pub -t {topic} -m "{payload}"')
        )
        assert not write_result.error, write_result.error
        read_result = subscribed.result(timeout=7)

    assert not read_result.error, read_result.error
    assert read_result.rows == [[topic, payload, 0, False]]


def test_rabbitmq_plaintext_roundtrip():
    engine = _rabbitmq_engine()
    _assert_connection(engine)
    _rabbitmq_roundtrip(engine)


def test_rabbitmq_withheld_publish_confirm_frees_workflow_worker(monkeypatch):
    """A broker that never confirms a publish must not hold the worker.

    The real broker is reachable and heartbeating; only the Basic.Ack is
    swallowed inside pika. The workflow must fail as "outcome unknown" without
    replaying the publish, and the next workflow on the same worker must run.
    """
    import pika.channel

    import sql.engines.rabbitmq as rabbitmq_module

    engine = _rabbitmq_engine()
    queue = f"archery.integration.{uuid.uuid4().hex}"
    original_confirm_delivery = pika.channel.Channel.confirm_delivery

    def swallow_confirms(self, ack_nack_callback, callback=None):
        return original_confirm_delivery(
            self, ack_nack_callback=lambda _frame: None, callback=callback
        )

    monkeypatch.setattr(rabbitmq_module, "PUBLISH_CONFIRM_TIMEOUT_SEC", 1)
    monkeypatch.setattr(pika.channel.Channel, "confirm_delivery", swallow_confirms)
    try:
        started = time.monotonic()
        stalled = engine.execute_workflow(
            _workflow(
                engine.db_name,
                f"declare queue name={queue} durable=true\n"
                f'publish routing_key={queue} payload="x"\n'
                f"purge queue name={queue}",
            )
        )
        assert time.monotonic() - started < 10
        assert stalled.error
        assert [row.stagestatus for row in stalled.rows] == [
            "Execute Successfully",
            "Execute Failed",
            "Audit completed",
        ]
        assert "投递状态未知" in stalled.rows[1].errormessage
        assert stalled.rows[2].errormessage == "前序语句失败, 未执行"

        monkeypatch.setattr(
            pika.channel.Channel, "confirm_delivery", original_confirm_delivery
        )
        next_job = engine.execute_workflow(
            _workflow(engine.db_name, f"purge queue name={queue}")
        )
        assert not next_job.error, next_job.error
    finally:
        monkeypatch.setattr(
            pika.channel.Channel, "confirm_delivery", original_confirm_delivery
        )
        engine.execute_workflow(_workflow(engine.db_name, f"delete queue name={queue}"))


def test_mqtt_plaintext_roundtrip():
    engine = _mqtt_engine()
    _assert_connection(engine)
    _mqtt_roundtrip(engine)


def test_rabbitmq_mtls_roundtrip():
    engine = _rabbitmq_engine(tls=True)
    _assert_connection(engine)
    _rabbitmq_roundtrip(engine)


def test_mqtt_mtls_roundtrip():
    engine = _mqtt_engine(tls=True)
    _assert_connection(engine)
    _mqtt_roundtrip(engine)
