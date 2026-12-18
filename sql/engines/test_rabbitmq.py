# -*- coding: UTF-8 -*-
import time
from unittest import TestCase
from unittest.mock import MagicMock, PropertyMock, patch

from sql.engines.rabbitmq import RabbitmqEngine
from sql.models import Instance


class TestRabbitmqEngine(TestCase):
    def setUp(self):
        self.ins = Instance(
            instance_name="rmq_test",
            type="master",
            db_type="rabbitmq",
            host="127.0.0.1",
            port=5672,
            user="root",
            password="secret",
            db_name="/",
        )

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_test_connection_ok(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        engine = RabbitmqEngine(instance=self.ins)
        result = engine.test_connection()
        self.assertFalse(result.error)
        mock_conn.close.assert_called()

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_client_cert_and_key_are_validated_without_ssl(self, mock_conn_cls):
        self.ins.is_ssl = False
        self.ins.client_cert = "CERT PEM"
        self.ins.client_key = ""
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.test_connection()

        self.assertIn("必须同时配置", result.error)
        mock_conn_cls.assert_not_called()

    def test_get_all_databases_returns_plain_names(self):
        engine = RabbitmqEngine(instance=self.ins)
        self.assertEqual(engine.get_all_databases().rows, ["/"])
        self.ins.db_name = "app"
        self.assertEqual(
            RabbitmqEngine(instance=self.ins).get_all_databases().rows, ["app"]
        )

    def test_query_check_rejects_message_retrieval(self):
        engine = RabbitmqEngine(instance=self.ins)
        for sql in (
            "get queue=q",
            "get queue=q count=1 ackmode=ack_requeue_true",
            "get queue=q ackmode=bogus",
        ):
            with self.subTest(sql=sql):
                result = engine.query_check(sql=sql)
                self.assertTrue(result["bad_query"])
                self.assertIn("取消息", result["msg"])

    def test_query_check_list_queues_requires_a_name(self):
        engine = RabbitmqEngine(instance=self.ins)
        self.assertFalse(engine.query_check(sql="list queues name=demo.q")["bad_query"])
        for sql in ("list queues", "list exchanges", "list exchanges name=amq.direct"):
            with self.subTest(sql=sql):
                result = engine.query_check(sql=sql)
                self.assertTrue(result["bad_query"])
                self.assertIn("list queues name=", result["msg"])

    def test_query_check_allows_help(self):
        engine = RabbitmqEngine(instance=self.ins)
        result = engine.query_check(sql="help")
        self.assertFalse(result["bad_query"])

    def test_query_check_blocks_publish(self):
        engine = RabbitmqEngine(instance=self.ins)
        result = engine.query_check(sql="publish routing_key=q payload=x")
        self.assertTrue(result["bad_query"])

    def test_query_check_rejects_old_dsl(self):
        engine = RabbitmqEngine(instance=self.ins)
        for command in (
            "basic_get myqueue",
            "get myqueue",
            "queue_declare_passive myqueue",
        ):
            with self.subTest(command=command):
                self.assertTrue(engine.query_check(sql=command)["bad_query"])

    def test_rabbitmq_query_check_rejects_explain_prefix(self):
        engine = RabbitmqEngine(instance=self.ins)
        for sql in ("explain get queue=q count=1", "explain", "EXPLAIN\nget queue=q"):
            with self.subTest(sql=sql):
                out = engine.query_check(sql=sql)
                self.assertTrue(out["bad_query"])
                self.assertIn("不支持执行计划", out["msg"])

    def test_execute_check_allows_write_commands(self):
        engine = RabbitmqEngine(instance=self.ins)
        commands = [
            'publish routing_key=myqueue payload="hello"',
            "declare queue name=myqueue",
            "declare exchange name=myexchange type=direct",
            "declare binding source=myexchange destination=myqueue routing_key=rk",
            "purge queue name=myqueue",
            "delete queue name=myqueue",
            "delete exchange name=myexchange",
            "delete binding source=myexchange destination=myqueue",
        ]

        for command in commands:
            with self.subTest(command=command):
                result = engine.execute_check(sql=command)
                self.assertEqual(result.rows[0].errlevel, 0)

    def test_execute_check_rejects_legacy_binding(self):
        engine = RabbitmqEngine(instance=self.ins)
        result = engine.execute_check(
            sql="declare binding queue=myqueue exchange=myexchange routing_key=rk"
        )
        self.assertEqual(result.rows[0].errlevel, 2)

    def test_execute_check_rejects_get(self):
        engine = RabbitmqEngine(instance=self.ins)
        result = engine.execute_check(sql="get queue=myqueue count=1")
        self.assertEqual(result.rows[0].errlevel, 2)
        self.assertEqual(result.rows[0].errormessage, "禁止使用查询命令！")

    def test_execute_check_counts_errors(self):
        """Codex #10: errlevel=2 rows must increment error_count."""
        engine = RabbitmqEngine(instance=self.ins)
        # `get` is a blocked query command; `publish` without payload is a parse error.
        result = engine.execute_check(sql="get queue=q\npublish routing_key=q")
        self.assertEqual(result.error_count, 2)
        self.assertTrue(all(row.errlevel == 2 for row in result.rows))

        clean = engine.execute_check(sql="declare queue name=q1")
        self.assertEqual(clean.error_count, 0)

    def test_query_help(self):
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.query(sql="help")

        self.assertEqual(result.error, None)
        self.assertTrue(
            any("list queues name=" in row[0] for row in result.rows),
            result.rows,
        )
        self.assertFalse(any("ackmode" in row[0] for row in result.rows))
        self.assertTrue(
            any(
                "source=" in row[0] and "destination=" in row[0] for row in result.rows
            ),
            result.rows,
        )
        self.assertTrue(any("list queues name=" in row[0] for row in result.rows))
        self.assertIn(["help"], result.rows)

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_query_lists_one_queue_without_touching_messages(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        mock_ch.queue_declare.return_value = MagicMock(
            method=MagicMock(message_count=4, consumer_count=2)
        )
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.query(sql="list queues name=demo.q")

        self.assertIsNone(result.error)
        self.assertEqual(result.column_list, ["queue", "messages_ready", "consumers"])
        self.assertEqual(result.rows, [["demo.q", 4, 2]])
        mock_ch.queue_declare.assert_called_once_with(queue="demo.q", passive=True)
        mock_ch.basic_get.assert_not_called()

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_query_get_never_connects(self, mock_conn_cls):
        engine = RabbitmqEngine(instance=self.ins)
        for sql in ("get queue=q", "get queue=q ackmode=ack_requeue_false"):
            with self.subTest(sql=sql):
                result = engine.query(sql=sql)
                self.assertIn("取消息", result.error or "")
        mock_conn_cls.assert_not_called()

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_query_reports_missing_and_exclusive_queues(self, mock_conn_cls):
        import pika.exceptions

        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        engine = RabbitmqEngine(instance=self.ins)

        mock_ch.queue_declare.side_effect = pika.exceptions.ChannelClosedByBroker(
            404, "NOT_FOUND"
        )
        missing = engine.query(db_name="app", sql="list queues name=gone")
        self.assertEqual(missing.error, "队列不存在：gone（vhost app）")

        mock_ch.queue_declare.side_effect = pika.exceptions.ChannelClosedByBroker(
            405, "RESOURCE_LOCKED"
        )
        exclusive = engine.query(sql="list queues name=locked")
        self.assertEqual(exclusive.error, "该队列为其他连接独占，无法查看")

    def test_query_list_without_name_does_not_connect(self):
        engine = RabbitmqEngine(instance=self.ins)
        result = engine.query(sql="list queues")
        self.assertIn("list queues name=", result.error or "")

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def _mock_get_once(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        method = MagicMock(delivery_tag=7, routing_key="rk")
        mock_ch.basic_get.side_effect = [
            (method, MagicMock(), b"body"),
            (None, None, None),
        ]
        return mock_ch

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_execute_workflow_publish(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = (
            'publish routing_key=myqueue payload="hello"'
        )
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.execute_workflow(workflow)

        mock_ch.confirm_delivery.assert_called_once_with()
        mock_ch.basic_publish.assert_called_once_with(
            exchange="",
            routing_key="myqueue",
            body="hello",
            mandatory=True,
        )
        self.assertEqual(result.rows[0].errlevel, 0)
        mock_conn.close.assert_called_once()

    @staticmethod
    def _connection_with_withheld_confirm():
        """A BlockingConnection stand-in whose broker never confirms a publish.

        Uses pika's real select IOLoop; basic_publish spins on it the way
        BlockingConnection._flush_output waits for a Basic.Ack, and only ends
        when the stream is terminated.
        """
        from pika.adapters.select_connection import IOLoop

        ioloop = IOLoop()
        terminated = {}
        impl = MagicMock()
        impl.ioloop = ioloop
        impl._terminate_stream.side_effect = lambda error: terminated.update(
            error=error
        )
        channel = MagicMock()
        channel.connection._impl = impl

        def basic_publish(**kwargs):
            give_up = time.monotonic() + 5
            while "error" not in terminated:
                if time.monotonic() > give_up:
                    raise AssertionError("publisher-confirm wait was not bounded")
                ioloop.process_timeouts()
                time.sleep(0.01)
            raise terminated["error"]

        channel.basic_publish.side_effect = basic_publish
        conn = MagicMock()
        conn.channel.return_value = channel
        type(conn).is_open = PropertyMock(side_effect=lambda: "error" not in terminated)
        return conn, channel, ioloop

    @patch("sql.engines.rabbitmq.PUBLISH_CONFIRM_TIMEOUT_SEC", 0.05)
    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_withheld_publish_confirm_frees_worker_for_next_job(self, mock_conn_cls):
        stalled_conn, stalled_ch, ioloop = self._connection_with_withheld_confirm()
        self.addCleanup(ioloop.close)
        healthy_conn = MagicMock()
        healthy_conn.is_open = True
        mock_conn_cls.side_effect = [stalled_conn, healthy_conn]
        engine = RabbitmqEngine(instance=self.ins)

        stalled = engine.execute_workflow(
            self._workflow('publish routing_key=q payload="x"\npurge queue name=q')
        )

        self.assertTrue(stalled.error)
        self.assertEqual(stalled.rows[0].stagestatus, "Execute Failed")
        self.assertIn("投递状态未知", stalled.rows[0].errormessage)
        self.assertEqual(stalled.rows[1].errormessage, "前序语句失败, 未执行")
        # The outcome is unknown, so the publish is attempted exactly once and
        # the following purge never runs.
        stalled_ch.basic_publish.assert_called_once()
        stalled_ch.queue_purge.assert_not_called()
        # The stream was aborted; no close handshake with the stalled broker.
        stalled_conn.close.assert_not_called()

        next_job = engine.execute_workflow(self._workflow("purge queue name=q"))

        self.assertFalse(next_job.error)
        self.assertEqual(next_job.rows[0].stagestatus, "Execute Successfully")
        healthy_conn.channel.return_value.queue_purge.assert_called_once_with(queue="q")

    @staticmethod
    def _workflow(sql):
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = sql
        return workflow

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_execute_workflow_declare_and_purge(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = "\n".join(
            [
                "declare queue name=myqueue auto_delete=true",
                "declare exchange name=myexchange type=topic durable=true",
                "declare binding source=myexchange destination=myqueue routing_key=rk",
                "purge queue name=myqueue",
                "delete queue name=myqueue",
            ]
        )
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.execute_workflow(workflow)

        mock_ch.queue_declare.assert_called_once_with(queue="myqueue", auto_delete=True)
        mock_ch.exchange_declare.assert_called_once_with(
            exchange="myexchange", exchange_type="topic", durable=True
        )
        mock_ch.queue_bind.assert_called_once_with(
            queue="myqueue", exchange="myexchange", routing_key="rk"
        )
        mock_ch.queue_purge.assert_called_once_with(queue="myqueue")
        mock_ch.queue_delete.assert_called_once_with(queue="myqueue")
        self.assertEqual(len(result.rows), 5)
        self.assertTrue(all(row.errlevel == 0 for row in result.rows))

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_execute_declare_binding_official(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = (
            "declare binding source=demo.ex destination=demo.q routing_key=demo.q"
        )
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.execute_workflow(workflow)

        mock_ch.queue_bind.assert_called_once_with(
            queue="demo.q", exchange="demo.ex", routing_key="demo.q"
        )
        self.assertEqual(result.rows[0].errlevel, 0)

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_execute_delete_exchange(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = "delete exchange name=demo.ex"
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.execute_workflow(workflow)

        mock_ch.exchange_delete.assert_called_once_with(exchange="demo.ex")
        self.assertEqual(result.rows[0].errlevel, 0)

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_execute_delete_binding(self, mock_conn_cls):
        mock_conn = MagicMock()
        mock_ch = MagicMock()
        mock_conn.channel.return_value = mock_ch
        mock_conn.is_open = True
        mock_conn_cls.return_value = mock_conn
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = (
            "delete binding source=demo.ex destination=demo.q properties_key=rk"
        )
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.execute_workflow(workflow)

        mock_ch.queue_unbind.assert_called_once_with(
            queue="demo.q", exchange="demo.ex", routing_key="rk"
        )
        self.assertEqual(result.rows[0].errlevel, 0)

    def test_queue_declare_passes_durable(self):
        from sql.engines.mq_cli import parse_rabbitmq_line

        channel = MagicMock()
        cmd = parse_rabbitmq_line("declare queue name=q1 durable=true")
        RabbitmqEngine._execute_write_command(channel, cmd)
        channel.queue_declare.assert_called_once_with(queue="q1", durable=True)

    def test_queue_declare_passes_auto_delete(self):
        from sql.engines.mq_cli import parse_rabbitmq_line

        channel = MagicMock()
        cmd = parse_rabbitmq_line("declare queue name=q1 auto_delete=true")
        RabbitmqEngine._execute_write_command(channel, cmd)
        channel.queue_declare.assert_called_once_with(queue="q1", auto_delete=True)

    def test_publish_unroutable_raises(self):
        import pika.exceptions
        from sql.engines.mq_cli import parse_rabbitmq_line

        cmd_publish = parse_rabbitmq_line('publish routing_key=q1 payload="hello"')

        class Ch:
            def __init__(self):
                self.confirmed = False
                self.connection = MagicMock()

            def confirm_delivery(self):
                self.confirmed = True

            def basic_publish(self, **kwargs):
                assert kwargs.get("mandatory") is True
                raise pika.exceptions.UnroutableError("x")

        channel = Ch()
        with self.assertRaises((pika.exceptions.UnroutableError, ValueError)):
            RabbitmqEngine._execute_write_command(channel, cmd_publish)
        self.assertTrue(channel.confirmed)

    def test_publish_calls_confirm_delivery(self):
        from sql.engines.mq_cli import parse_rabbitmq_line

        channel = MagicMock()
        cmd = parse_rabbitmq_line('publish routing_key=q1 payload="hello"')
        RabbitmqEngine._execute_write_command(channel, cmd)
        channel.confirm_delivery.assert_called_once_with()
        channel.basic_publish.assert_called_once_with(
            exchange="",
            routing_key="q1",
            body="hello",
            mandatory=True,
        )

    def test_validate_write_command_missing_required(self):
        from sql.engines.mq_cli import MqCommand

        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(engine="rabbitmq", action="get", args={}, raw_line="")
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="publish",
                    args={"payload": "x"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="publish",
                    args={"routing_key": "q"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="declare",
                    args={"target": "queue"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="declare",
                    args={"target": "exchange"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="declare",
                    args={"target": "exchange", "name": "ex"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="declare",
                    args={"target": "binding", "source": "ex"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="purge",
                    args={"target": "queue"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="delete",
                    args={"target": "queue"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="delete",
                    args={"target": "exchange"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="delete",
                    args={"target": "binding", "source": "ex"},
                    raw_line="",
                )
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._validate_write_command(
                MqCommand(
                    engine="rabbitmq",
                    action="delete",
                    args={"target": "fanout", "name": "x"},
                    raw_line="",
                )
            )

    def test_exchange_declare_passes_auto_delete(self):
        from sql.engines.mq_cli import parse_rabbitmq_line

        channel = MagicMock()
        cmd = parse_rabbitmq_line(
            "declare exchange name=ex1 type=fanout auto_delete=true"
        )
        RabbitmqEngine._execute_write_command(channel, cmd)
        channel.exchange_declare.assert_called_once_with(
            exchange="ex1", exchange_type="fanout", auto_delete=True
        )

    def test_execute_write_rejects_unknown_declare_delete_target(self):
        from sql.engines.mq_cli import MqCommand

        channel = MagicMock()
        with self.assertRaises(ValueError):
            RabbitmqEngine._execute_write_command(
                channel,
                MqCommand(
                    engine="rabbitmq",
                    action="declare",
                    args={"target": "fanout", "name": "x"},
                    raw_line="",
                ),
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._execute_write_command(
                channel,
                MqCommand(
                    engine="rabbitmq",
                    action="delete",
                    args={"target": "fanout", "name": "x"},
                    raw_line="",
                ),
            )
        with self.assertRaises(ValueError):
            RabbitmqEngine._execute_write_command(
                channel,
                MqCommand(
                    engine="rabbitmq",
                    action="help",
                    args={},
                    raw_line="",
                ),
            )

    @patch("sql.engines.rabbitmq.pika.BlockingConnection")
    def test_execute_workflow_connection_failure_records_first_command(
        self, mock_conn_cls
    ):
        """Codex #13: a connection failure (before the loop assigns `statement`)
        must still record the first command instead of sql=None and dropping it."""
        mock_conn_cls.side_effect = ConnectionError("broker down")
        workflow = MagicMock()
        workflow.db_name = "/"
        workflow.sqlworkflowcontent.sql_content = "\n".join(
            [
                "delete queue name=q1",
                "delete queue name=q2",
                "delete queue name=q3",
            ]
        )
        engine = RabbitmqEngine(instance=self.ins)

        result = engine.execute_workflow(workflow)

        self.assertTrue(result.error)
        self.assertEqual(len(result.rows), 3)
        self.assertEqual(result.rows[0].sql, "delete queue name=q1")
        self.assertEqual(result.rows[0].errlevel, 2)
        self.assertEqual(result.rows[1].sql, "delete queue name=q2")
        self.assertEqual(result.rows[2].sql, "delete queue name=q3")

    def test_get_connection_uses_external_credentials_for_cert_only(self):
        """Codex: a cert-only instance (no user) must use SASL EXTERNAL, not the
        default PLAIN guest credentials."""
        from pika.credentials import ExternalCredentials

        self.ins.user = ""
        self.ins.password = ""
        self.ins.client_cert = "CERT PEM"
        self.ins.client_key = "KEY PEM"
        engine = RabbitmqEngine(instance=self.ins)
        with patch("sql.engines.rabbitmq.pika.BlockingConnection"), patch(
            "sql.engines.rabbitmq.pika.ConnectionParameters"
        ) as mock_params:
            engine.get_connection()
        self.assertIsInstance(
            mock_params.call_args.kwargs["credentials"], ExternalCredentials
        )

    @patch("sql.engines.rabbitmq.pika.SSLOptions")
    @patch("sql.engines.rabbitmq.ssl.create_default_context")
    def test_ssl_options_uses_instance_host_for_sni(self, mock_ctx, mock_ssl_options):
        """Codex: TLS SNI / cert hostname must be the original broker host, not
        the SSH-tunnel-rewritten endpoint."""
        self.ins.is_ssl = True
        self.ins.host = "broker.example.com"
        engine = RabbitmqEngine(instance=self.ins)
        engine.host = "127.0.0.1"  # simulate a tunnel-rewritten host

        engine._ssl_options()

        args, _kwargs = mock_ssl_options.call_args
        self.assertEqual(args[1], "broker.example.com")
