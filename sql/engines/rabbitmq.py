# -*- coding: UTF-8 -*-
import logging
import os
import ssl
import tempfile

import pika
from pika.credentials import ExternalCredentials

from common.utils.timer import FuncTimer
from . import EngineBase
from .models import ResultSet, ReviewResult, ReviewSet
from .mq_cli import parse_rabbitmq_line, rabbitmq_review_sql, split_mq_lines

logger = logging.getLogger("default")

RABBITMQ_HELP_ROWS = [
    ["publish routing_key=… payload=… [exchange=…]"],
    ["declare queue name=… [durable=…] [auto_delete=…]"],
    ["declare exchange name=… type=… [durable=…] [auto_delete=…]"],
    ["declare binding source=… destination=… [routing_key=…]"],
    ["purge queue name=…"],
    ["delete queue name=…"],
    ["delete exchange name=…"],
    [
        "delete binding source=… destination=… "
        "[destination_type=queue] [properties_key=…]"
    ],
    ["help"],
]
DEFAULT_QUERY_TIMEOUT_SEC = 60
MAX_QUERY_TIMEOUT_SEC = 3600
# Ordinary queries never retrieve messages (ADR 0002): basic.get holds them
# until the batch finishes and changes their delivery state.
GET_NOT_SUPPORTED_MSG = (
    "普通查询不支持从队列取消息（会影响队列中的消息），也不提供队列状态查看"
)
# Bound for the publisher-confirm wait. socket_timeout only covers connection
# setup and blocked_connection_timeout only covers Connection.Blocked; a broker
# that keeps heartbeating but withholds Basic.Ack (e.g. a quorum queue without
# quorum) would otherwise block the workflow worker forever.
PUBLISH_CONFIRM_TIMEOUT_SEC = 10
PUBLISH_CONFIRM_TIMEOUT_MSG = (
    "发布确认超时（{}s），消息投递状态未知：broker 可能已接收该消息。"
    "请先到 broker 核实，不要直接重新提交，以免重复投递。"
).format(PUBLISH_CONFIRM_TIMEOUT_SEC)


class PublishConfirmTimeout(Exception):
    """The broker did not confirm a publish in time; the outcome is unknown."""


def _publish_with_confirm_deadline(channel, **publish_kwargs):
    """basic_publish in confirm mode, aborting the connection at the deadline.

    pika 1.3.x BlockingChannel.basic_publish has no timeout: it spins in
    BlockingConnection._flush_output until the confirm arrives, processing the
    underlying ioloop's timers on every pass. A timer on that ioloop therefore
    still fires during the wait; it terminates the stream the same way pika's
    own heartbeat timeout does (no close handshake with the stalled broker), so
    basic_publish raises PublishConfirmTimeout and the connection ends closed.
    """
    impl = channel.connection._impl

    def on_deadline():
        impl._terminate_stream(PublishConfirmTimeout(PUBLISH_CONFIRM_TIMEOUT_MSG))

    timer = impl.ioloop.call_later(PUBLISH_CONFIRM_TIMEOUT_SEC, on_deadline)
    try:
        channel.basic_publish(**publish_kwargs)
    finally:
        impl.ioloop.remove_timeout(timer)


class RabbitmqEngine(EngineBase):
    name = "RabbitMQ"
    info = "RabbitMQ engine"
    write_commands = {"publish", "declare", "purge", "delete"}
    # Actions that must stay on the human approval path when auto-review is
    # enabled. Judged from the parsed action, not the shared AUTO_REVIEW_REGEX:
    # that pattern is global (a ``^purge`` alternative would also catch MySQL
    # ``PURGE BINARY LOGS``) and a saved config value would not pick up a new
    # code default. ``publish`` is intentionally absent, same as INSERT.
    manual_review_actions = frozenset({"delete", "purge", "declare"})

    def _vhost(self, db_name=None):
        return db_name or self.db_name or "/"

    def _validate_certs(self):
        cert = self.instance.client_cert or ""
        key = self.instance.client_key or ""
        if bool(cert) != bool(key):
            raise ValueError("客户端证书和客户端密钥必须同时配置")
        return cert, key

    @staticmethod
    def _write_temp_pem(content):
        pem = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False)
        try:
            pem.write(content)
            return pem.name
        finally:
            pem.close()

    def _ssl_options(self):
        cert, key = self._validate_certs()
        if not self.instance.is_ssl:
            return None

        ca_cert = self.instance.ca_cert or ""
        temp_paths = []
        try:
            if ca_cert:
                ca_path = self._write_temp_pem(ca_cert)
                temp_paths.append(ca_path)
                context = ssl.create_default_context(cafile=ca_path)
            else:
                context = ssl.create_default_context()

            if not self.instance.verify_ssl:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE

            if cert:
                cert_path = self._write_temp_pem(cert)
                key_path = self._write_temp_pem(key)
                temp_paths.extend((cert_path, key_path))
                context.load_cert_chain(certfile=cert_path, keyfile=key_path)

            # Use the original instance host as the TLS server name (SNI /
            # hostname validation). With an SSH tunnel, self.host is the local
            # tunnel endpoint (e.g. 127.0.0.1) while the certificate is issued
            # to the broker hostname (Codex review).
            return pika.SSLOptions(context, self.instance.host)
        finally:
            for path in temp_paths:
                try:
                    os.unlink(path)
                except OSError:
                    logger.warning("清理 RabbitMQ 临时证书文件失败: %s", path)

    def get_connection(self, db_name=None):
        parameters = {
            "host": self.host,
            "port": self.port,
            "virtual_host": self._vhost(db_name),
            "socket_timeout": 10,
            "blocked_connection_timeout": 10,
        }
        if self.user:
            parameters["credentials"] = pika.PlainCredentials(
                self.user, self.password or ""
            )
        elif self.instance.client_cert and self.instance.client_key:
            # Certificate-only auth (SASL EXTERNAL): a client certificate is
            # configured but no username/password. Without explicit credentials
            # pika would fall back to PLAIN guest, which a cert-only listener
            # rejects (Codex review).
            parameters["credentials"] = ExternalCredentials()
        ssl_options = self._ssl_options()
        if ssl_options:
            parameters["ssl_options"] = ssl_options
        return pika.BlockingConnection(pika.ConnectionParameters(**parameters))

    def test_connection(self):
        result = ResultSet(full_sql="connection")
        conn = None
        try:
            conn = self.get_connection()
            if not conn.is_open:
                raise ConnectionError("RabbitMQ 连接未打开")
            result.column_list = ["状态"]
            result.rows = [["连接成功"]]
            result.affected_rows = 1
        except Exception as exc:
            result.error = str(exc)
        finally:
            if conn is not None and conn.is_open:
                conn.close()
        return result

    def get_all_databases(self, **kwargs):
        # Plain names for queryapplylist.html (concatenates each row into
        # <option value="…">); sqlquery.html already accepts strings too.
        return ResultSet(rows=[self._vhost()])

    def get_all_tables(self, db_name, **kwargs):
        return ResultSet(rows=[])

    @classmethod
    def _validate_query_command(cls, cmd):
        if cmd.action == "help":
            return
        if cmd.action == "get":
            raise ValueError(GET_NOT_SUPPORTED_MSG)
        raise ValueError("禁止执行该命令！")

    @classmethod
    def _validate_write_command(cls, cmd):
        if cmd.action not in cls.write_commands:
            raise ValueError("禁止执行该命令！")
        if cmd.action == "publish":
            if "routing_key" not in cmd.args:
                raise ValueError("publish requires routing_key")
            if "payload" not in cmd.args:
                raise ValueError("publish requires payload")
        elif cmd.action == "declare":
            target = cmd.args.get("target")
            if target == "queue" and "name" not in cmd.args:
                raise ValueError("declare queue requires name")
            if target == "exchange":
                if "name" not in cmd.args:
                    raise ValueError("declare exchange requires name")
                if "type" not in cmd.args:
                    raise ValueError("declare exchange requires type")
            if target == "binding":
                for key in ("source", "destination"):
                    if key not in cmd.args:
                        raise ValueError(f"declare binding requires {key}")
        elif cmd.action == "purge":
            if cmd.args.get("target") != "queue" or "name" not in cmd.args:
                raise ValueError("purge queue requires name")
        elif cmd.action == "delete":
            target = cmd.args.get("target")
            if target == "queue":
                if "name" not in cmd.args:
                    raise ValueError("delete queue requires name")
            elif target == "exchange":
                if "name" not in cmd.args:
                    raise ValueError("delete exchange requires name")
            elif target == "binding":
                for key in ("source", "destination"):
                    if key not in cmd.args:
                        raise ValueError(f"delete binding requires {key}")
            else:
                raise ValueError("delete requires queue, exchange, or binding")

    @staticmethod
    def _clamp_timeout_sec(timeout_sec):
        try:
            value = int(timeout_sec)
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout_sec 必须为正整数") from exc
        if value <= 0:
            raise ValueError("timeout_sec 必须为正整数")
        return min(value, MAX_QUERY_TIMEOUT_SEC)

    def query_check(self, db_name=None, sql=""):
        filtered_sql = sql.strip()
        lowered = filtered_sql.lower()
        if (
            lowered.startswith("explain ")
            or lowered.startswith("explain\n")
            or lowered == "explain"
        ):
            return {
                "bad_query": True,
                "filtered_sql": filtered_sql,
                "msg": "MQTT/RabbitMQ 不支持执行计划",
            }
        try:
            lines = split_mq_lines(filtered_sql)
            if not lines:
                raise ValueError("empty rabbitmq command")
            for line in lines:
                cmd = parse_rabbitmq_line(line)
                self._validate_query_command(cmd)
        except ValueError as exc:
            return {
                "bad_query": True,
                "filtered_sql": filtered_sql,
                "msg": str(exc),
            }
        return {"bad_query": False, "filtered_sql": filtered_sql, "msg": ""}

    def query(
        self,
        db_name=None,
        sql="",
        limit_num=0,
        close_conn=True,
        parameters=None,
        **kwargs,
    ):
        result = ResultSet(full_sql=sql, column_list=["命令"])
        try:
            lines = split_mq_lines(sql)
            if not lines:
                raise ValueError("empty rabbitmq command")
            commands = [parse_rabbitmq_line(line) for line in lines]
            for cmd in commands:
                self._validate_query_command(cmd)

            result.rows = list(RABBITMQ_HELP_ROWS)
            result.affected_rows = len(result.rows)
        except Exception as exc:
            logger.warning("RabbitMQ 查询执行失败: %s", exc)
            result.error = str(exc)
        return result

    def execute_check(self, db_name=None, sql=""):
        """审核 RabbitMQ 上线写命令。"""
        check_result = ReviewSet(full_sql=sql)
        statements = split_mq_lines(sql)

        for line, statement in enumerate(statements, start=1):
            try:
                cmd = parse_rabbitmq_line(statement)
                # Store the command from the action onward. A leading
                # `rabbitmqadmin` or connection flags would hide `delete`
                # from the anchored auto-review regex and skip approval.
                review_sql = rabbitmq_review_sql(statement)
                if cmd.action in {"get", "list", "help"}:
                    errlevel = 2
                    status = "Audit failed"
                    message = "禁止使用查询命令！"
                else:
                    self._validate_write_command(cmd)
                    errlevel = 0
                    status = "Audit completed"
                    message = "暂不支持显示影响行数"
            except ValueError:
                review_sql = statement
                errlevel = 2
                status = "Audit failed"
                message = "禁止执行该命令！"

            check_result.rows.append(
                ReviewResult(
                    id=line,
                    errlevel=errlevel,
                    stagestatus=status,
                    errormessage=message,
                    sql=review_sql,
                    affected_rows=0,
                    execute_time=0,
                )
            )
            if errlevel == 2:
                # The submit page gates its warning confirmation on
                # error_count; without this, invalid MQ workflows report zero
                # errors and skip the confirmation (Codex #10).
                check_result.error_count += 1
        return check_result

    @staticmethod
    def _execute_write_command(channel, cmd):
        action = cmd.action
        args = cmd.args
        if action == "publish":
            channel.confirm_delivery()
            try:
                _publish_with_confirm_deadline(
                    channel,
                    exchange=args.get("exchange", ""),
                    routing_key=args["routing_key"],
                    body=args["payload"],
                    mandatory=True,
                )
            except Exception as exc:
                if type(exc).__name__ in {"UnroutableError", "NackError"}:
                    raise ValueError("消息不可路由或未被确认") from exc
                raise
        elif action == "declare":
            target = args.get("target")
            if target == "queue":
                kwargs = {"queue": args["name"]}
                if "durable" in args:
                    kwargs["durable"] = args["durable"]
                if "auto_delete" in args:
                    kwargs["auto_delete"] = args["auto_delete"]
                channel.queue_declare(**kwargs)
            elif target == "exchange":
                kwargs = {
                    "exchange": args["name"],
                    "exchange_type": args["type"],
                }
                if "durable" in args:
                    kwargs["durable"] = args["durable"]
                if "auto_delete" in args:
                    kwargs["auto_delete"] = args["auto_delete"]
                channel.exchange_declare(**kwargs)
            elif target == "binding":
                channel.queue_bind(
                    queue=args["destination"],
                    exchange=args["source"],
                    routing_key=args.get("routing_key", ""),
                )
            else:
                raise ValueError("禁止执行该命令！")
        elif action == "purge":
            channel.queue_purge(queue=args["name"])
        elif action == "delete":
            target = args.get("target")
            if target == "queue":
                channel.queue_delete(queue=args["name"])
            elif target == "exchange":
                channel.exchange_delete(exchange=args["name"])
            elif target == "binding":
                channel.queue_unbind(
                    queue=args["destination"],
                    exchange=args["source"],
                    routing_key=args.get("properties_key", ""),
                )
            else:
                raise ValueError("禁止执行该命令！")
        else:
            raise ValueError("禁止执行该命令！")

    def execute_workflow(self, workflow):
        """执行 RabbitMQ 上线工单。"""
        sql = workflow.sqlworkflowcontent.sql_content
        statements = split_mq_lines(sql)
        execute_result = ReviewSet(full_sql=sql)
        conn = None
        line = 1
        # Initialize to the first command so a connection failure (raised
        # before the loop assigns `statement`) still records it instead of
        # sql=None and dropping it from the pending rows (Codex #13).
        statement = statements[0] if statements else None
        try:
            conn = self.get_connection(db_name=workflow.db_name)
            channel = conn.channel()
            for statement in statements:
                cmd = parse_rabbitmq_line(statement)
                self._validate_write_command(cmd)
                with FuncTimer() as timer:
                    self._execute_write_command(channel, cmd)
                execute_result.rows.append(
                    ReviewResult(
                        id=line,
                        errlevel=0,
                        stagestatus="Execute Successfully",
                        errormessage="暂不支持显示影响行数",
                        sql=statement,
                        affected_rows=0,
                        execute_time=timer.cost,
                    )
                )
                line += 1
        except Exception as exc:
            logger.warning(
                "RabbitMQ 命令执行失败，语句：%s，错误信息：%s",
                statement or sql,
                exc,
            )
            execute_result.error = str(exc)
            execute_result.rows.append(
                ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="Execute Failed",
                    errormessage=f"异常信息：{exc}",
                    sql=statement,
                    affected_rows=0,
                    execute_time=0,
                )
            )
            line += 1
            for pending_statement in statements[line - 1 :]:
                execute_result.rows.append(
                    ReviewResult(
                        id=line,
                        errlevel=0,
                        stagestatus="Audit completed",
                        errormessage="前序语句失败, 未执行",
                        sql=pending_statement,
                        affected_rows=0,
                        execute_time=0,
                    )
                )
                line += 1
        finally:
            if conn is not None and conn.is_open:
                conn.close()
        return execute_result
