# -*- coding: UTF-8 -*-
"""MQTTX / rabbitmqadmin CLI subset parser for MQTT and RabbitMQ engines."""

from __future__ import annotations

import shlex
from dataclasses import dataclass

MQTT_CONN_FLAGS = frozenset(
    {
        "-h",
        "--host",
        "-p",
        "--port",
        "-u",
        "--username",
        "-P",
        "--password",
        "--ca",
        "--cert",
        "--key",
        "--insecure",
        "--protocol",
        "--ws",
        "--ws-path",
    }
)

# MQTTX connection flags that take NO value. These must advance by a single
# token; otherwise a valueless flag placed before the subcommand
# (e.g. `mqttx --insecure sub -t demo`) would greedily consume `sub` as its
# value and the command would be rejected.
MQTT_VALUELESS_CONN_FLAGS = frozenset({"--insecure", "--ws"})

RABBITMQ_CONN_FLAGS = frozenset(
    {
        "-H",
        "--host",
        "-P",
        "--port",
        "-u",
        "--username",
        "-p",
        "--password",
        "-V",
        "--vhost",
    }
)

MQTT_ACTIONS = frozenset({"pub", "sub", "help"})
RABBITMQ_ACTIONS = frozenset(
    {"get", "publish", "declare", "purge", "delete", "list", "help"}
)
RABBITMQ_UNSUPPORTED_ACTIONS = frozenset({"list", "close"})
RABBITMQ_PUBLISH_KEYS = frozenset({"routing_key", "payload", "exchange"})
RABBITMQ_DECLARE_QUEUE_KEYS = frozenset({"name", "durable", "auto_delete"})
RABBITMQ_DECLARE_EXCHANGE_KEYS = frozenset({"name", "type", "durable", "auto_delete"})
RABBITMQ_DECLARE_BINDING_KEYS = frozenset(
    {"source", "destination", "destination_type", "routing_key"}
)
RABBITMQ_DELETE_QUEUE_KEYS = frozenset({"name"})
RABBITMQ_DELETE_EXCHANGE_KEYS = frozenset({"name"})
RABBITMQ_DELETE_BINDING_KEYS = frozenset(
    {"source", "destination", "destination_type", "properties_key"}
)
RABBITMQ_PURGE_KEYS = frozenset({"name"})
RABBITMQ_BOOL_TRUE = frozenset({"true", "1", "yes"})
RABBITMQ_BOOL_FALSE = frozenset({"false", "0", "no"})
RABBITMQ_BOOL_VALUES = RABBITMQ_BOOL_TRUE | RABBITMQ_BOOL_FALSE


@dataclass
class MqCommand:
    engine: str
    action: str
    args: dict
    raw_line: str


def split_mq_lines(sql: str) -> list[str]:
    lines: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(stripped)
    return lines


def _consume_flag_value(tokens: list[str], index: int) -> int:
    if index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
        return index + 2
    return index + 1


def _skip_leading_conn_flags(
    tokens: list[str],
    conn_flags: frozenset,
    valueless: frozenset = frozenset(),
) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in valueless:
            i += 1
            continue
        if tok in conn_flags:
            i = _consume_flag_value(tokens, i)
            continue
        if tok.startswith("--") and "=" in tok:
            name = tok.split("=", 1)[0]
            if name in conn_flags or name in valueless:
                i += 1
                continue
        break
    return tokens[i:]


def _drop_leading_shell_words(text: str, count: int) -> str:
    """Return ``text`` with ``count`` leading POSIX shell words removed.

    The remainder keeps the user's original spelling and quotes. shlex's
    stream position lands on the next word, so this does not re-quote.
    """
    if count <= 0:
        return text
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    for _ in range(count):
        token = lexer.get_token()
        if token == lexer.eof:
            return text
    rest = text[lexer.instream.tell() :]
    return rest.lstrip()


def rabbitmq_review_sql(line: str) -> str:
    """Command text the auto-review regex should see.

    ``AuditV2.is_auto_review`` matches an anchored pattern (the default
    includes ``^delete``) against the stored review SQL. The parser also
    accepts an optional ``rabbitmqadmin`` binary and leading connection
    flags, so ``rabbitmqadmin -H 127.0.0.1 delete queue name=orders`` would
    miss ``^delete`` and be auto-approved. Drop that prefix and keep the
    action onward, with the original spelling of the rest.
    """
    stripped = _strip_statement_terminator(line).strip()
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return line
    if not tokens:
        return line
    binary = 0
    if tokens[0] == "rabbitmqadmin":
        binary = 1
        tokens = tokens[1:]
    kept = _skip_leading_conn_flags(tokens, RABBITMQ_CONN_FLAGS)
    dropped = binary + (len(tokens) - len(kept))
    if dropped <= 0:
        return line
    return _drop_leading_shell_words(stripped, dropped)


def _strip_statement_terminator(line: str) -> str:
    """Drop a single trailing SQL terminator (`;`).

    The query page conventions terminate statements with `;`, but MQ CLI lines
    are passed to shlex verbatim. A trailing `;` would otherwise corrupt the
    last argument (`delete queue name=orders;` targets a queue named `orders;`,
    `get queue=q count=1;` fails integer parsing). Only a terminator outside
    quotes is stripped — a line ending in a closing quote is left intact.
    """
    stripped = line.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    return stripped


def redact_mq_credentials(line: str, engine: str | None = None) -> str:
    """Mask password flag values in an MQ CLI line for safe logging/display.

    The parser ignores connection credentials (the instance's saved
    credentials are used for execution), so this only keeps broker passwords
    out of QueryLog / audit views (Codex review). ``-p``/``-P`` have opposite
    meanings per engine (mqtt: -P=password/-p=port; rabbitmq: -p=password/
    -P=port), so the engine selects which short flag is the password.

    Strip a trailing ``;`` before tokenize/re-quote so history re_query does
    not replay a corrupted last argument (``sub -t 'demo;'`` / ``count=1;``).
    """
    line = _strip_statement_terminator(line)
    if engine == "mqtt":
        password_flags = {"-P", "--password"}
    elif engine == "rabbitmq":
        password_flags = {"-p", "--password"}
    else:
        # Unknown engine: redact both short forms to be safe.
        password_flags = {"-p", "-P", "--password"}
    try:
        tokens = shlex.split(line, posix=True)
    except ValueError:
        return line
    redacted: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--password="):
            redacted.append("--password=***")
            i += 1
            continue
        if tok in password_flags:
            redacted.append(tok)
            if i + 1 < len(tokens):
                redacted.append("***")
                i += 2
            else:
                i += 1
            continue
        redacted.append(tok)
        i += 1
    return " ".join(shlex.quote(t) for t in redacted)


# Bound for a single decoded message payload kept in the job cache, so one
# large broker message cannot exceed the cache backend's item limit or exhaust
# Redis (Codex review).
MAX_MESSAGE_BYTES = 1024 * 1024


def truncate_payload(value, max_bytes: int = MAX_MESSAGE_BYTES):
    """Cap a decoded message payload at ``max_bytes`` (UTF-8)."""
    if not isinstance(value, str):
        return value
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "...[truncated]"


def _parse_kv(token: str) -> tuple[str, str] | None:
    if "=" not in token:
        return None
    key, _, value = token.partition("=")
    if not key:
        return None
    return key, value


def _parse_mqtt_flags(tokens: list[str], start: int, action: str) -> dict:
    args: dict = {}
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok in MQTT_VALUELESS_CONN_FLAGS:
            i += 1
            continue
        if tok in MQTT_CONN_FLAGS:
            i = _consume_flag_value(tokens, i)
            continue
        if tok in ("-t", "--topic"):
            i += 1
            if i >= len(tokens):
                raise ValueError("missing topic value")
            args["topic"] = tokens[i]
            i += 1
            continue
        if tok in ("-m", "--message"):
            i += 1
            if i >= len(tokens):
                raise ValueError("missing message value")
            args["payload"] = tokens[i]
            i += 1
            continue
        if tok in ("-q", "--qos"):
            i += 1
            if i >= len(tokens):
                raise ValueError("missing qos value")
            args["qos"] = int(tokens[i])
            i += 1
            continue
        if tok in ("-C", "--count"):
            if action != "sub":
                raise ValueError(f"unknown flag: {tok}")
            i += 1
            if i >= len(tokens):
                raise ValueError("missing count value")
            args["count"] = int(tokens[i])
            i += 1
            continue
        raise ValueError(f"unknown flag: {tok}")
    return args


def parse_mqtt_line(line: str) -> MqCommand:
    line = _strip_statement_terminator(line)
    tokens = shlex.split(line, posix=True)
    if not tokens:
        raise ValueError("empty mqtt command")
    if tokens[0] == "mqttx":
        tokens = tokens[1:]
    if not tokens:
        raise ValueError("empty mqtt command")

    tokens = _skip_leading_conn_flags(
        tokens, MQTT_CONN_FLAGS, MQTT_VALUELESS_CONN_FLAGS
    )
    if not tokens:
        raise ValueError("empty mqtt command")

    action = tokens[0]
    if action not in MQTT_ACTIONS:
        raise ValueError(f"unknown mqtt action: {action}")

    args = _parse_mqtt_flags(tokens, 1, action)

    if action == "sub":
        args.setdefault("qos", 0)
        args.setdefault("count", 10)
    elif action == "pub":
        if "topic" not in args:
            raise ValueError("pub requires topic")
        if "payload" not in args:
            raise ValueError("pub requires message")
        args.setdefault("qos", 0)

    return MqCommand(engine="mqtt", action=action, args=args, raw_line=line)


def _parse_rabbitmq_kv_args(tokens: list[str], start: int) -> dict:
    args: dict = {}
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok in RABBITMQ_CONN_FLAGS:
            i = _consume_flag_value(tokens, i)
            continue
        kv = _parse_kv(tok)
        if kv is None:
            raise ValueError(f"unexpected token: {tok}")
        key, value = kv
        args[key] = value
        i += 1
    return args


def _reject_unknown_keys(args: dict, allowed: frozenset, label: str) -> None:
    unknown = set(args) - allowed
    if unknown:
        bad = sorted(unknown)[0]
        raise ValueError(f"unsupported {label} parameter: {bad}")


def _parse_bool_arg(args: dict, key: str) -> None:
    if key not in args:
        return
    val = str(args[key]).lower()
    if val not in RABBITMQ_BOOL_VALUES:
        raise ValueError(f"{key} must be true or false")
    args[key] = val in RABBITMQ_BOOL_TRUE


def parse_rabbitmq_line(line: str) -> MqCommand:
    line = _strip_statement_terminator(line)
    tokens = shlex.split(line, posix=True)
    if not tokens:
        raise ValueError("empty rabbitmq command")
    if tokens[0] == "rabbitmqadmin":
        tokens = tokens[1:]
    if not tokens:
        raise ValueError("empty rabbitmq command")

    tokens = _skip_leading_conn_flags(tokens, RABBITMQ_CONN_FLAGS)
    if not tokens:
        raise ValueError("empty rabbitmq command")

    action = tokens[0]
    if action in RABBITMQ_UNSUPPORTED_ACTIONS:
        raise ValueError(f"{action} 需要 RabbitMQ Management API，当前不支持")
    if action not in RABBITMQ_ACTIONS:
        raise ValueError(f"unknown rabbitmq action: {action}")

    i = 1
    sub_target = None

    if action == "declare":
        if i >= len(tokens):
            raise ValueError("declare requires target")
        sub_target = tokens[i]
        if sub_target not in {"queue", "exchange", "binding"}:
            raise ValueError(f"unknown declare target: {sub_target}")
        i += 1
    elif action == "purge":
        if i >= len(tokens) or tokens[i] != "queue":
            raise ValueError("purge requires queue")
        sub_target = "queue"
        i += 1
    elif action == "delete":
        if i >= len(tokens) or tokens[i] not in {
            "queue",
            "exchange",
            "binding",
        }:
            raise ValueError("delete requires queue, exchange, or binding")
        sub_target = tokens[i]
        i += 1

    args = _parse_rabbitmq_kv_args(tokens, i)

    if action == "get":
        # Kept parseable so the query layer can reject every form of message
        # retrieval with one message, whatever ackmode it carries.
        pass
    elif action == "publish":
        _reject_unknown_keys(args, RABBITMQ_PUBLISH_KEYS, "publish")
        if "routing_key" not in args:
            raise ValueError("publish requires routing_key")
        if "payload" not in args:
            raise ValueError("publish requires payload")
        exchange = args.get("exchange", "")
        if exchange == "amq.default":
            exchange = ""
        args["exchange"] = exchange
    elif action == "declare":
        if sub_target == "queue":
            _reject_unknown_keys(args, RABBITMQ_DECLARE_QUEUE_KEYS, "declare queue")
            if "name" not in args:
                raise ValueError("declare queue requires name")
        elif sub_target == "exchange":
            _reject_unknown_keys(
                args, RABBITMQ_DECLARE_EXCHANGE_KEYS, "declare exchange"
            )
            if "name" not in args:
                raise ValueError("declare exchange requires name")
            if "type" not in args:
                raise ValueError("declare exchange requires type")
        elif sub_target == "binding":
            if "queue" in args or "exchange" in args:
                raise ValueError(
                    "declare binding uses source= and destination=, "
                    "not queue=/exchange="
                )
            _reject_unknown_keys(args, RABBITMQ_DECLARE_BINDING_KEYS, "declare binding")
            if "source" not in args:
                raise ValueError("declare binding requires source")
            if "destination" not in args:
                raise ValueError("declare binding requires destination")
            destination_type = args.get("destination_type", "queue")
            if destination_type != "queue":
                raise ValueError("declare binding destination_type must be queue")
            args["destination_type"] = destination_type
            args.setdefault("routing_key", "")
        _parse_bool_arg(args, "durable")
        _parse_bool_arg(args, "auto_delete")
    elif action == "purge":
        _reject_unknown_keys(args, RABBITMQ_PURGE_KEYS, "purge")
        if "name" not in args:
            raise ValueError("purge queue requires name")
    elif action == "delete":
        if sub_target == "queue":
            _reject_unknown_keys(args, RABBITMQ_DELETE_QUEUE_KEYS, "delete queue")
            if "name" not in args:
                raise ValueError("delete queue requires name")
        elif sub_target == "exchange":
            _reject_unknown_keys(args, RABBITMQ_DELETE_EXCHANGE_KEYS, "delete exchange")
            if "name" not in args:
                raise ValueError("delete exchange requires name")
        elif sub_target == "binding":
            if "queue" in args or "exchange" in args:
                raise ValueError(
                    "delete binding uses source= and destination=, "
                    "not queue=/exchange="
                )
            _reject_unknown_keys(args, RABBITMQ_DELETE_BINDING_KEYS, "delete binding")
            if "source" not in args:
                raise ValueError("delete binding requires source")
            if "destination" not in args:
                raise ValueError("delete binding requires destination")
            destination_type = args.get("destination_type", "queue")
            if destination_type != "queue":
                raise ValueError("delete binding destination_type must be queue")
            args["destination_type"] = destination_type
            args.setdefault("properties_key", "")

    if sub_target is not None:
        args["target"] = sub_target

    return MqCommand(engine="rabbitmq", action=action, args=args, raw_line=line)
