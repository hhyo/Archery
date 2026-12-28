from django.utils.translation import gettext as _

# -*- coding: UTF-8 -*-
"""ClickHouse engine backed by the HTTP protocol client ``clickhouse-connect``.

The native TCP driver (``clickhouse-driver``) is no longer maintained and only
supports ClickHouse up to roughly v20.10. ClickHouse Connect is the official
HTTP client and keeps working with newer ClickHouse versions because the HTTP
interface is protocol-version independent.

HTTP port resolution:
- The ClickHouse instance port is used as the HTTP(S) port directly, so
  several instances on one host can expose different HTTP/HTTPS ports and
  HTTPS ports (e.g. 8443) can be configured per instance.
- When an SSH tunnel is configured Archery rewrites ``self.host``/``self.port``
  to the local forwarded endpoint; the tunnel forwards to the instance port.
- Existing instances configured with the old native TCP port (9000) must be
  updated to the ClickHouse HTTP(S) port (8123 by default, 8443 for HTTPS).
"""

import logging
import math
import os
import re
import tempfile
from datetime import datetime, timezone as dt_timezone, tzinfo as dt_tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import clickhouse_connect
import sqlparse
from clickhouse_connect.datatypes.registry import get_from_name
from sqlparse.tokens import Comment, Operator, Punctuation, String

from sql.utils.sql_utils import get_syntax_type
from .models import ResultSet, ReviewResult, ReviewSet
from common.utils.timer import FuncTimer
from common.config import SysConfig
from . import EngineBase

logger = logging.getLogger("default")

# clickhouse-connect's default read timeout is 300 seconds, which is too short
# for long running workflow statements (e.g. INSERT ... SELECT, ALTER TABLE
# UPDATE). Interactive queries use max_execution_time + 10s instead; workflow
# execution gets this longer client-side read timeout.
EXECUTE_SEND_RECEIVE_TIMEOUT = 3600

# FixedString defaults to clickhouse-connect's "native" read format, returning
# NUL padded bytes. Fetch it as text so trailing \x00 padding is stripped, as
# the previous clickhouse-driver connector did. Binary (non-UTF-8) FixedString
# values are safe too: clickhouse-connect's read_fixed_str_col catches the
# UnicodeDecodeError and returns the value as a lossless hex string, so the
# query never fails on undecodable bytes.
_CLICKHOUSE_QUERY_FORMATS = {"FixedString": "string"}

# A ClickHouse identifier segment: backtick-, double-quote- or bare-quoted.
_CK_IDENT = r"(?:`(?:[^`]|``)+`|\"(?:[^\"]|\"\")+\"|[A-Za-z_][0-9A-Za-z_]*)"

# A cluster name in an ``ON CLUSTER <name>`` clause. ClickHouse also accepts a
# single-quoted string literal for the cluster name, which _CK_IDENT does not
# cover.
_CLUSTER_NAME = rf"(?:{_CK_IDENT}|'(?:[^']|'')+')"

# Optional database-qualified table reference.
_TABLE_REF = rf"{_CK_IDENT}(?:\s*\.\s*{_CK_IDENT})?"

_ALTER_TABLE_RE = re.compile(
    rf"^alter\s+table\s+(?:if\s+exists\s+)?({_TABLE_REF})\s+", re.IGNORECASE
)
_TRUNCATE_TABLE_RE = re.compile(
    rf"^truncate\s+table\s+(?:if\s+exists\s+)?({_TABLE_REF})(?:\s|$)", re.IGNORECASE
)

# INSERT INTO [TABLE] db.t [(col, ...)] [SETTINGS k = v, ...] VALUES|FORMAT|SELECT|WITH ...
# ClickHouse accepts backtick/double-quoted identifiers for the database and
# table name, e.g. INSERT INTO `aibet`.`track_event`.`event` (`id`, ...).
_INSERT_PREFIX_RE = re.compile(r"^\s*insert\s+into\s+(?:table\s+)?", re.IGNORECASE)
_TABLE_REF_RE = re.compile(_TABLE_REF)
_INSERT_DATA_CLAUSE_KEYWORDS = frozenset({"VALUES", "FORMAT", "SELECT", "WITH"})

# Output formats accepted in a trailing ``FORMAT <name>`` clause. Requiring a
# known format name prevents identifier/keyword pairs such as the trailing
# ``format DESC`` of ``SELECT 1 AS format ORDER BY format DESC`` from being
# mistaken for a FORMAT clause.
_CLICKHOUSE_FORMATS = frozenset(
    name.lower()
    for name in (
        "Arrow",
        "ArrowStream",
        "Avro",
        "BSON",
        "BSONEachRow",
        "CapnProto",
        "CSV",
        "CSVWithNames",
        "CSVWithNamesAndTypes",
        "CustomSeparated",
        "CustomSeparatedIgnoreSpaces",
        "CustomSeparatedIgnoreSpacesWithNames",
        "CustomSeparatedIgnoreSpacesWithNamesAndTypes",
        "CustomSeparatedWithNames",
        "CustomSeparatedWithNamesAndTypes",
        "GeoJSON",
        "GeoJSONEachRow",
        "GeoJSONStringsEachRow",
        "HiveText",
        "JSON",
        "JSONAsObject",
        "JSONAsString",
        "JSONColumns",
        "JSONColumnsWithMetadata",
        "JSONCompact",
        "JSONCompactColumns",
        "JSONCompactEachRow",
        "JSONCompactEachRowWithNames",
        "JSONCompactEachRowWithNamesAndTypes",
        "JSONCompactEachRowWithProgress",
        "JSONCompactStrings",
        "JSONCompactStringsEachRow",
        "JSONCompactStringsEachRowWithNames",
        "JSONCompactStringsEachRowWithNamesAndTypes",
        "JSONCompactStringsEachRowWithProgress",
        "JSONEachRow",
        "JSONEachRowWithProgress",
        "JSONLines",
        "JSONObjectEachRow",
        "JSONStrings",
        "JSONStringsEachRow",
        "JSONStringsEachRowWithProgress",
        "LinesAsString",
        "Markdown",
        "MsgPack",
        "NDJSON",
        "Native",
        "Null",
        "ODBCDriver2",
        "ORC",
        "Parquet",
        "PostgreSQLWire",
        "Pretty",
        "PrettyCompact",
        "PrettyCompactMonoBlock",
        "PrettyCompactMonoBlockNoEscapes",
        "PrettyCompactNoEscapes",
        "PrettyMonoBlock",
        "PrettyMonoBlockNoEscapes",
        "PrettyNoEscapes",
        "PrettySpace",
        "PrettySpaceMonoBlock",
        "PrettySpaceMonoBlockNoEscapes",
        "PrettySpaceNoEscapes",
        "Prometheus",
        "Protobuf",
        "ProtobufList",
        "ProtobufSingle",
        "RawBLOB",
        "RowBinary",
        "RowBinaryWithDefaults",
        "RowBinaryWithNames",
        "RowBinaryWithNamesAndTypes",
        "SQLInsert",
        "TabSeparated",
        "TabSeparatedRaw",
        "TabSeparatedRawWithNames",
        "TabSeparatedRawWithNamesAndTypes",
        "TabSeparatedWithNames",
        "TabSeparatedWithNamesAndTypes",
        "TSV",
        "TSVRaw",
        "TSVWithNames",
        "TSVWithNamesAndTypes",
        "Values",
        "Vertical",
        "XML",
    )
)


def _unquote_identifier(segment):
    """Strip surrounding quotes from one ClickHouse identifier segment."""
    segment = segment.strip()
    if len(segment) >= 2 and segment[0] == segment[-1] and segment[0] in ('"', "`"):
        quote = segment[0]
        segment = segment[1:-1].replace(quote * 2, quote)
    return segment


def _normalize_table_name(raw_name, db_name=None):
    """Convert a (possibly quoted) table reference into ``db.table``.

    ``'`aibet`.`track_event_detail`'`` becomes ``'aibet.track_event_detail'``;
    an unqualified name is prefixed with *db_name*. Qualification is decided by
    the number of identifier segments, not by whether the joined name contains
    a dot: a single quoted segment such as ``'`events.v2`'`` is a table name
    whose dot is literal, so it still receives the *db_name* prefix.
    """
    segments = re.findall(_CK_IDENT, raw_name or "")
    if not segments:
        return raw_name
    table_name = ".".join(_unquote_identifier(segment) for segment in segments)
    if db_name and len(segments) == 1:
        table_name = f"{db_name}.{table_name}"
    return table_name


def _skip_quoted(sql, index):
    """Return the index just past the quoted string/identifier at *index*.

    ClickHouse accepts both doubled quotes and backslash escapes inside
    single-quoted strings, double-quoted identifiers and backtick-quoted
    identifiers (e.g. ```a\\`b```), so backslashes are honored for all three.
    """
    quote = sql[index]
    index += 1
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            if index + 1 < length and sql[index + 1] == quote:
                index += 2
                continue
            return index + 1
        index += 1
    return length


def _find_closing_paren(sql, open_index):
    """Return the index just past the ``)`` matching ``sql[open_index]``.

    Quoted strings and identifiers are skipped, so column names containing a
    literal parenthesis such as ``("price (USD)")`` stay balanced.
    """
    depth = 0
    index = open_index
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in ("'", '"', "`"):
            index = _skip_quoted(sql, index)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _insert_data_clause_keyword(rest):
    """Return the INSERT data-clause keyword, one of VALUES/FORMAT/SELECT/WITH.

    Returns ``None`` when *rest* does not hold ``[SETTINGS ...] VALUES|FORMAT|SELECT|WITH``.
    Only top-level tokens count, and strings/comments are ignored, so a
    SETTINGS value containing a keyword-like word is not mistaken for the
    data clause.
    """
    tokens = _flatten_tokens(rest)
    if not tokens:
        return None
    depth = 0
    seen_first = False
    for token, _, _ in tokens:
        if token.is_whitespace or token.ttype in Comment:
            continue
        if token.ttype in String:
            if not seen_first:
                return None
            continue
        value = token.value
        if value == "(":
            depth += 1
            continue
        if value == ")":
            depth = max(depth - 1, 0)
            continue
        if depth:
            continue
        keyword = value.upper()
        if not seen_first:
            seen_first = True
            if keyword == "SETTINGS":
                continue
            return keyword if keyword in _INSERT_DATA_CLAUSE_KEYWORDS else None
        if keyword in _INSERT_DATA_CLAUSE_KEYWORDS:
            return keyword
    return None


def _has_insert_data_clause(rest):
    """Return True when *rest* holds ``[SETTINGS ...] VALUES|FORMAT|SELECT|WITH``."""
    return _insert_data_clause_keyword(rest) is not None


def _parse_insert_table(statement, db_name=None):
    """Return the normalized ``db.table`` (or ``table``) of an INSERT.

    Returns ``None`` when *statement* is not a recognized INSERT statement.
    Quoting is removed so the result can be passed to ``get_table_engine`` and
    compared with the instance database name. The optional column list is
    scanned with quote-aware parenthesis matching instead of a regular
    expression, so identifiers such as ``"price (USD)"`` are handled.
    """
    text = statement or ""
    prefix = _INSERT_PREFIX_RE.match(text)
    if not prefix:
        return None
    table_match = _TABLE_REF_RE.match(text, prefix.end())
    if not table_match:
        return None
    raw_table = table_match.group(0)
    index = table_match.end()
    while index < len(text) and text[index].isspace():
        index += 1
    if index < len(text) and text[index] == "(":
        closing = _find_closing_paren(text, index)
        if closing is None:
            return None
        index = closing
    if not _has_insert_data_clause(text[index:]):
        return None
    return _normalize_table_name(raw_table, db_name)


def _is_format_insert(sql):
    """Return True when *sql* is an INSERT whose payload is a raw FORMAT.

    ``INSERT INTO t FORMAT CSV`` (or TabSeparated/JSONEachRow/...) is followed
    by raw data rather than a SQL expression, so the payload's trailing
    semicolon is data and must not be stripped as a statement terminator.
    """
    text = sql or ""
    prefix = _INSERT_PREFIX_RE.match(text)
    if not prefix:
        return False
    table_match = _TABLE_REF_RE.match(text, prefix.end())
    if not table_match:
        return False
    index = table_match.end()
    while index < len(text) and text[index].isspace():
        index += 1
    if index < len(text) and text[index] == "(":
        closing = _find_closing_paren(text, index)
        if closing is None:
            return False
        index = closing
    return _insert_data_clause_keyword(text[index:]) == "FORMAT"


# Trailing request URL appended by clickhouse-connect to HTTP errors.
_ERROR_URL_RE = re.compile(r"\s*\(for url [^)]*\)")


def get_client(**kwargs):
    """Indirection to clickhouse_connect.get_client for easier mocking."""
    return clickhouse_connect.get_client(**kwargs)


# Backslash escapes for string/identifier literals, matching clickhouse_driver's
# ``escape_chars_map``. Used by ``escape_string``; backticks are intentionally
# absent (see the ``escape_string`` docstring for why).
_ESCAPE_CHARS_MAP = {
    "\b": "\\b",
    "\f": "\\f",
    "\r": "\\r",
    "\n": "\\n",
    "\t": "\\t",
    "\0": "\\0",
    "\a": "\\a",
    "\v": "\\v",
    "\\": "\\\\",
    "'": "\\'",
}


# Transport exception type names (urllib3 / ssl) used to turn the generic
# "Error executing HTTP request" (produced by show_clickhouse_errors="scrub")
# into a short, address-free reason. A read timeout is reported separately
# because the server may have kept running and committed the statement.
_READ_TIMEOUT_NAMES = frozenset({"ReadTimeoutError", "ReadTimeout", "ReadTimedOut"})
# A connection reset while reading the response means the statement may
# already have been committed (just like a read timeout), so it must be
# reported as an unknown outcome rather than a pre-execution connection
# failure: retrying a non-idempotent write after a reset can duplicate
# committed data. ``RemoteDisconnected`` is raised by urllib3 when a proxy or
# the peer closes the connection mid-response, which has the same ambiguous
# commit state.
_RESET_NAMES = frozenset({"ConnectionResetError", "RemoteDisconnected"})
_CONNECT_TIMEOUT_NAMES = frozenset({"ConnectTimeoutError", "ConnectTimeout"})
_CONNECTION_REFUSED_NAMES = frozenset(
    {
        "NewConnectionError",
        "ConnectionRefusedError",
        "NameResolutionError",
        "ConnectionError",
    }
)
_SSL_ERROR_NAMES = frozenset(
    {
        "SSLError",
        "SSLCertVerificationError",
        "SSLCertificateError",
        "CertificateError",
        "CertificateVerifyError",
    }
)


def _error_cause_chain(error):
    """Yield *error* and its ``__cause__``/``__context__`` chain, deduplicated."""
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _describe_connection_error(error):
    """Return a short, address-free reason for a transport error, or None.

    The host/port and certificate names stay hidden; only the failure category
    (read timeout / connect timeout / connection refused / TLS) is reported.
    """
    names = {type(exc).__name__ for exc in _error_cause_chain(error)}
    if names & _READ_TIMEOUT_NAMES:
        return "读取超时，结果未知，请先核对数据库状态，再决定是否重试"
    if names & _RESET_NAMES:
        return "连接被重置，结果未知，请先核对数据库状态，再决定是否重试"
    if names & _SSL_ERROR_NAMES:
        return "TLS 连接失败（证书不受信任或主机名不符），请检查实例证书配置"
    if names & _CONNECT_TIMEOUT_NAMES:
        return "连接超时，请检查实例地址、端口与网络连通性"
    if names & _CONNECTION_REFUSED_NAMES:
        return "无法连接数据库，请检查实例地址、端口与网络连通性"
    return None


def _format_error(error):
    """Normalize exception text for display in the query result."""
    message = str(error).split("Stack trace")[0].strip()
    # Never expose the database address (clickhouse-connect appends
    # ``(for url http://host:port)`` when show_clickhouse_errors is True).
    message = _ERROR_URL_RE.sub("", message).strip()
    # Transport errors all collapse to "Error executing HTTP request" under
    # show_clickhouse_errors="scrub"; surface a short reason from the cause
    # chain instead of the generic message.
    reason = _describe_connection_error(error)
    if reason:
        return reason
    return message or error.__class__.__name__


# ClickHouse rejects a modified setting for read-only accounts (code 164,
# READONLY) and when a profile constraint forbids changing it (code 452,
# SETTING_CONSTRAINT_VIOLATION). Only these two situations justify dropping
# the client-side max_execution_time override and retrying; matching the
# setting name in arbitrary exception text would re-run statements whose own
# logic merely mentions it (e.g. ``throwIf(..., 'max_execution_time')``) and
# duplicate their side effects.
_READONLY_ERROR_CODES = frozenset({164, 452})
_READONLY_ERROR_NAMES = frozenset({"READONLY", "SETTING_CONSTRAINT_VIOLATION"})
# clickhouse-connect raises this client-side, *before* the statement is sent,
# when a settings profile marks max_execution_time readonly. It carries no
# error code or name and its text has no "in readonly mode", so it needs its
# own (anchored) pattern. Anchoring to the exact client message keeps a user
# ``throwIf(..., 'Setting max_execution_time is readonly')`` (a server error
# prefixed with ``Code: 395 ...``) from being mistaken for it.
_READONLY_SETTING_MESSAGE_RE = re.compile(r"^Setting .+ is readonly$")


def _is_readonly_settings_error(error):
    """Return True only for a verified read-only/settings-constraint error.

    clickhouse-connect sets ``code`` (numeric) and ``name`` (symbolic) on
    server errors, so the check is precise; the message fallbacks cover
    transports that expose neither attribute, including the client-side
    ``Setting <key> is readonly`` ProgrammingError raised before the statement
    is sent (retrying without the setting is safe in that case).
    """
    if getattr(error, "code", None) in _READONLY_ERROR_CODES:
        return True
    if getattr(error, "name", None) in _READONLY_ERROR_NAMES:
        return True
    message = str(error)
    if " in readonly mode" in message:
        return True
    return _READONLY_SETTING_MESSAGE_RE.match(message) is not None


def _flatten_tokens(sql):
    """Return ``[(token, start, end), ...]`` covering *sql* in order.

    Returns ``None`` when sqlparse cannot parse the input so callers can fall
    back to plain string handling.
    """
    try:
        statements = sqlparse.parse(sql or "")
    except Exception:
        return None
    tokens = []
    offset = 0
    for statement in statements:
        for token in statement.flatten():
            value = token.value
            start = offset
            offset += len(value)
            tokens.append((token, start, offset))
    return tokens


def _meaningful_indices(tokens):
    """Token indices ignoring whitespace and SQL comments."""
    indices = []
    for index, (token, _, _) in enumerate(tokens):
        if token.is_whitespace:
            continue
        if token.ttype in Comment:
            continue
        indices.append(index)
    return indices


def _strip_trailing_semicolons(sql):
    """Remove trailing statement terminators without touching quotes/comments."""
    sql = sql or ""
    tokens = _flatten_tokens(sql)
    if tokens is None:
        return sql.strip()
    meaningful = _meaningful_indices(tokens)
    if not meaningful:
        return sql.strip()

    remove = set()
    position = len(meaningful) - 1
    while position >= 0:
        token_index = meaningful[position]
        token = tokens[token_index][0]
        if token.ttype == Punctuation and token.value == ";":
            remove.add(token_index)
            position -= 1
        else:
            break
    if not remove:
        return sql.strip()
    return "".join(
        token.value for index, (token, _, _) in enumerate(tokens) if index not in remove
    ).strip()


def _split_trailing_format_clause(sql):
    """Split a genuine top-level ``FORMAT <format>`` suffix from a query.

    Returns ``(body, clause)`` where *clause* is ``""`` when no FORMAT clause
    is recognized. Detection works on parsed tokens and only accepts a known
    ClickHouse output format name, so FORMAT inside string literals, comments,
    identifiers or ``ORDER BY format DESC`` stays untouched.
    """
    tokens = _flatten_tokens(sql)
    if not tokens:
        return sql, ""
    meaningful = _meaningful_indices(tokens)
    if len(meaningful) < 2:
        return sql, ""

    format_index = meaningful[-2]
    name_index = meaningful[-1]
    format_token = tokens[format_index][0]
    name_token = tokens[name_index][0]

    if format_token.ttype in String:
        return sql, ""
    if format_token.value.upper() != "FORMAT":
        return sql, ""
    if name_token.ttype in String or name_token.ttype in Comment:
        return sql, ""
    if name_token.value.lower() not in _CLICKHOUSE_FORMATS:
        return sql, ""

    # ``format`` is not a reserved word, so ``SELECT format JSON`` /
    # ``SELECT a, format JSON`` put ``format`` in the SELECT list with an
    # implicit ``JSON`` alias -- the two tokens are an expression, not an
    # output clause. A genuine FORMAT clause always follows a completed query
    # body, so the FORMAT token is never the first token after SELECT/DISTINCT,
    # a comma, or a binary operator.
    previous = tokens[meaningful[-3]][0] if len(meaningful) >= 3 else None
    if previous is not None:
        if previous.value == ",":
            return sql, ""
        if previous.ttype in Operator:
            return sql, ""
        if previous.value.upper() in ("SELECT", "DISTINCT", "ALL"):
            return sql, ""

    start = tokens[format_index][1]
    end = tokens[name_index][2]
    return (sql[:start] + sql[end:]).strip(), sql[start:end].strip()


def _strip_trailing_format_clause(sql):
    """Remove a genuine top-level ``FORMAT <format>`` suffix from a query.

    clickhouse-connect always requests and parses ClickHouse's native format
    itself. A user supplied FORMAT clause would make the server return another
    wire format and break the client parser. A ``SETTINGS`` clause may follow
    the FORMAT clause and is kept. See ``_split_trailing_clauses`` for the
    matching rules.
    """
    body, clauses = _split_trailing_clauses(sql)
    if not any(kind == "format" for kind, _ in clauses):
        return sql
    parts = [body]
    parts.extend(clause for kind, clause in clauses if kind != "format")
    return " ".join(part for part in parts if part)


_SETTINGS_KEY_RE = re.compile(r"\s*[A-Za-z_][0-9A-Za-z_]*\s*=")


def _split_trailing_settings_clause(sql):
    """Split a trailing top-level ``SETTINGS k = v, ...`` clause from a query.

    Returns ``(body, clause)`` where *clause* is ``""`` when no SETTINGS
    clause is found. ``settings`` is not a reserved word, so a token only
    counts as the clause when it is at parenthesis depth 0 and is followed by
    ``key =``; column/alias usage such as ``SELECT settings FROM t`` is left
    alone.
    """
    tokens = _flatten_tokens(sql)
    if not tokens:
        return (sql or "").strip(), ""
    depth = 0
    candidates = []
    setop_indices = []
    for index, (token, start, _) in enumerate(tokens):
        value = token.value
        if value == "(":
            depth += 1
        elif value == ")":
            depth = max(depth - 1, 0)
        elif (
            depth == 0
            and not token.is_whitespace
            and token.ttype not in String
            and token.ttype not in Comment
        ):
            upper = value.upper()
            if upper == "SETTINGS":
                candidates.append((index, start))
            # sqlparse folds ``union all`` / ``union distinct`` into one token,
            # so match on the leading word. A SETTINGS clause followed by a
            # set-operation boundary is not the query's trailing clause (the
            # union arms continue after it), so it must stay in the body for
            # arm-aware LIMIT detection.
            elif upper.split()[0] in _SET_OPERATION_KEYWORDS:
                setop_indices.append(index)
    for index, start in reversed(candidates):
        if any(setop_index > index for setop_index in setop_indices):
            continue
        if _SETTINGS_KEY_RE.match(sql, tokens[index][2]):
            return sql[:start].strip(), sql[start:].strip()
    return (sql or "").strip(), ""


def _split_trailing_clauses(sql):
    """Peel trailing ``FORMAT``/``SETTINGS`` clauses off a query.

    ClickHouse accepts both orders (``... FORMAT CSV SETTINGS k = 1`` and
    ``... SETTINGS k = 1 FORMAT CSV``), so clauses are stripped repeatedly
    from the end until none is left. Returns ``(body, clauses)`` where
    *clauses* is a list of ``(kind, clause_text)`` pairs in original order and
    *kind* is ``"format"`` or ``"settings"``.
    """
    body = (sql or "").strip()
    clauses = []
    for _ in range(4):
        # Peel FORMAT first: a SETTINGS suffix may itself end with
        # ``FORMAT <name>`` (``... SETTINGS k = 1 FORMAT JSON``), and the
        # SETTINGS splitter would otherwise swallow the FORMAT clause.
        stripped, format_clause = _split_trailing_format_clause(body)
        if format_clause:
            body = stripped
            clauses.insert(0, ("format", format_clause))
            continue
        stripped, settings_clause = _split_trailing_settings_clause(body)
        if settings_clause:
            body = stripped
            clauses.insert(0, ("settings", settings_clause))
            continue
        break
    return body, clauses


def _split_statements(sql):
    """Split SQL into executable statements, ignoring empty/comment-only ones."""
    if not sql:
        return []
    try:
        raw_statements = sqlparse.split(sql)
    except Exception:
        raw_statements = [sql]
    statements = []
    for raw_statement in raw_statements:
        if _is_format_insert(raw_statement):
            # ``INSERT ... FORMAT <fmt>`` carries raw data after the FORMAT
            # clause; a trailing semicolon there is data, not a SQL terminator,
            # so it is preserved verbatim (only surrounding whitespace is
            # trimmed).
            statement = raw_statement.strip()
        else:
            statement = _strip_trailing_semicolons(raw_statement)
        if not statement:
            continue
        tokens = _flatten_tokens(statement)
        if tokens is not None and not _meaningful_indices(tokens):
            continue
        statements.append(statement)
    return statements


def _split_body_and_tail(sql):
    """Split a statement into its body and trailing terminators/comments.

    The returned ``tail`` contains trailing semicolons, whitespace and comments
    only; comments appearing before the last meaningful token stay in ``body``.
    """
    tokens = _flatten_tokens(sql or "")
    if not tokens:
        return (sql or "").strip(), ""
    meaningful = [
        index
        for index in _meaningful_indices(tokens)
        if not (tokens[index][0].ttype == Punctuation and tokens[index][0].value == ";")
    ]
    if not meaningful:
        return "", (sql or "").strip()
    end = tokens[meaningful[-1]][2]
    return (sql or "")[:end].strip(), (sql or "")[end:].strip()


def _first_keyword(sql):
    tokens = _flatten_tokens(sql)
    if tokens is None:
        match = re.match(r"\s*([A-Za-z_]+)", sql or "")
        return match.group(1).upper() if match else ""
    for index in _meaningful_indices(tokens):
        value = tokens[index][0].value
        if value:
            return value.upper()
    return ""


# The token after LIMIT/OFFSET that proves it is not a limit clause (for
# example the identifier in ``SELECT limit FROM t``).
_LIMIT_NOT_CLAUSE_FOLLOWERS = frozenset(
    {
        "AS",
        "BY",
        "EXCEPT",
        "FORMAT",
        "FROM",
        "GROUP",
        "HAVING",
        "INTERSECT",
        "ORDER",
        "SELECT",
        "SETTINGS",
        "UNION",
        "WHERE",
        "WITH",
    }
)

# Set-operation keywords that start a new SELECT arm. A LIMIT/OFFSET before one
# of these only bounds that earlier arm, so it must not be treated as bounding
# the final arm's result.
_SET_OPERATION_KEYWORDS = frozenset({"UNION", "INTERSECT", "EXCEPT"})

_DESCRIBABLE_QUERY_KEYWORDS = frozenset(
    {"SELECT", "WITH", "SHOW", "DESC", "DESCRIBE", "EXPLAIN", "EXISTS", "VALUES"}
)

_DATETIME_TYPE_TZ_RE = re.compile(
    r"DateTime(?:64)?\s*\((?:[^()]*,\s*)?'([^']+)'\s*\)", re.IGNORECASE
)


def _has_trailing_limit_clause(sql):
    """Return True when *sql* already ends with a top-level LIMIT/OFFSET clause.

    Handles forms such as ``LIMIT n WITH TIES``, ``LIMIT 1+1``, standalone
    ``OFFSET n`` and ``LIMIT n BY expr`` so ``filter_sql`` does not append a
    second LIMIT clause (which would be a syntax error). Detection is token
    based so LIMIT inside strings, comments or subqueries is ignored.
    """
    tokens = _flatten_tokens(sql)
    if tokens is None:
        return bool(re.search(r"\b(?:limit|offset)\b", sql or "", re.IGNORECASE))
    depth = 0
    top_tokens = []
    for token, _, _ in tokens:
        if token.is_whitespace or token.ttype in Comment:
            continue
        value = token.value
        if value == "(":
            if depth == 0:
                top_tokens.append(token)
            depth += 1
            continue
        if value == ")":
            depth = max(depth - 1, 0)
            if depth == 0:
                top_tokens.append(token)
            continue
        if depth == 0:
            top_tokens.append(token)

    for index in range(len(top_tokens) - 1, -1, -1):
        token = top_tokens[index]
        if token.ttype in String:
            continue
        keyword = token.value.upper()
        # sqlparse folds ``union all`` / ``union distinct`` into one token, so
        # match on the leading word of the keyword.
        if keyword.split()[0] in _SET_OPERATION_KEYWORDS:
            # Reached a set-operation arm boundary: the final arm has no
            # LIMIT/OFFSET, so the result is not globally bounded.
            break
        if keyword == "FETCH":
            # ``FETCH FIRST/NEXT n ROWS {ONLY|WITH TIES}`` is SQL-standard row
            # limiting and bounds the result like a LIMIT; ``FETCH PART`` /
            # ``FETCH PARTITION`` (replica parts) is not. Only the former
            # counts.
            if index < len(top_tokens) - 1:
                next_token = top_tokens[index + 1]
                if next_token.ttype not in String and next_token.value.upper() in (
                    "FIRST",
                    "NEXT",
                ):
                    return True
            continue
        if keyword not in ("LIMIT", "OFFSET"):
            continue
        if index == len(top_tokens) - 1:
            # ``SELECT limit`` / ``ORDER BY limit``: trailing identifier.
            continue
        previous = top_tokens[index - 1] if index > 0 else None
        if previous is not None and previous.value.upper() in ("AS", "."):
            continue
        next_token = top_tokens[index + 1]
        if next_token.ttype in String:
            return True
        next_value = next_token.value.upper()
        if next_value in _LIMIT_NOT_CLAUSE_FOLLOWERS:
            continue
        if next_value in (")", ",", ".", ";"):
            continue
        return True
    return False


def _ends_with_limit_by(sql):
    """Return True when *sql* ends with a ``LIMIT n BY expr`` clause.

    ``LIMIT n BY expr`` limits rows per group instead of globally, so a
    high-cardinality key can still return a huge number of rows and exhaust the
    worker's memory before ``query()`` slices them in Python. ClickHouse
    accepts a global ``LIMIT m`` after it (``LIMIT n BY expr LIMIT m``), so
    ``filter_sql`` appends one; every other LIMIT/OFFSET variant already bounds
    the total result and must not receive a second LIMIT. The ``OFFSET m`` in
    ``LIMIT n OFFSET m BY expr`` is the per-group offset, not a global cap, so
    it must not stop the scan before the ``BY`` is reached.
    """
    tokens = _flatten_tokens(sql)
    if tokens is None:
        return False
    depth = 0
    top_tokens = []
    for token, _, _ in tokens:
        if token.is_whitespace or token.ttype in Comment:
            continue
        value = token.value
        if value == "(":
            if depth == 0:
                top_tokens.append(token)
            depth += 1
            continue
        if value == ")":
            depth = max(depth - 1, 0)
            if depth == 0:
                top_tokens.append(token)
            continue
        if depth == 0:
            top_tokens.append(token)

    # Locate the last genuine LIMIT clause: a LIMIT whose next token is not an
    # identifier follower (e.g. the ``limit`` column of ``SELECT limit FROM t``).
    last_limit = -1
    for index in range(len(top_tokens) - 1, -1, -1):
        token = top_tokens[index]
        if token.ttype in String or token.value.upper() != "LIMIT":
            continue
        if index == len(top_tokens) - 1:
            continue
        previous = top_tokens[index - 1] if index > 0 else None
        if previous is not None and previous.value.upper() in ("AS", "."):
            continue
        next_token = top_tokens[index + 1]
        if (
            next_token.ttype not in String
            and next_token.value.upper() in _LIMIT_NOT_CLAUSE_FOLLOWERS
        ):
            continue
        last_limit = index
        break
    if last_limit < 0:
        return False

    # A global LIMIT/OFFSET after the BY expression already caps the result;
    # only a bare ``LIMIT n BY expr`` needs a global LIMIT appended.
    saw_by = False
    for index in range(last_limit + 1, len(top_tokens)):
        token = top_tokens[index]
        if token.ttype in String:
            continue
        value = token.value.upper()
        if value == "BY":
            saw_by = True
        elif value in ("LIMIT", "OFFSET"):
            # A LIMIT/OFFSET before BY is the per-group offset of
            # ``LIMIT n OFFSET m BY expr`` and does not bound the whole result;
            # only one after BY is a global cap.
            if saw_by:
                return False
            continue
        elif (
            saw_by
            and value in _LIMIT_NOT_CLAUSE_FOLLOWERS
            and value
            not in (
                "SETTINGS",
                "FORMAT",
            )
        ):
            return False
    return saw_by


def _has_top_clause(sql):
    """Return True when the final set-operation arm's SELECT carries ``TOP n``.

    ClickHouse accepts SQL Server style ``SELECT TOP n [WITH TIES] ...`` as a
    LIMIT alias and forbids combining TOP with LIMIT, so ``filter_sql`` must
    not append one. Detection is token based and depth aware: TOP only counts
    when it follows the final arm's top-level SELECT (a CTE's SELECT qualifies),
    skipping an optional ``DISTINCT [ON (...)]`` modifier, and is followed by an
    integer, so ``SELECT top FROM t`` (an identifier) is not a match. TOP in an
    earlier set-operation arm does not bound the final arm (``SELECT TOP 1 ...
    UNION ALL SELECT ...`` still needs a cap on the final arm).
    """
    tokens = _flatten_tokens(sql)
    if tokens is None:
        return False
    depth = 0
    top_tokens = []
    for token, _, _ in tokens:
        if token.is_whitespace or token.ttype in Comment:
            continue
        value = token.value
        if value == "(":
            if depth == 0:
                top_tokens.append(token)
            depth += 1
            continue
        if value == ")":
            depth = max(depth - 1, 0)
            if depth == 0:
                top_tokens.append(token)
            continue
        if depth == 0:
            top_tokens.append(token)

    # Restrict the scan to the final set-operation arm: TOP in an earlier arm
    # does not bound the final arm, which must still receive its cap.
    start = 0
    for index in range(len(top_tokens) - 1, -1, -1):
        token = top_tokens[index]
        if token.ttype in String:
            continue
        keyword = token.value.upper()
        if keyword.split()[0] in _SET_OPERATION_KEYWORDS:
            # ``* EXCEPT (col)`` is a column transformer, not a set operation:
            # its EXCEPT directly follows a ``*`` and must not reset the scan.
            previous = top_tokens[index - 1] if index > 0 else None
            if previous is not None and previous.value == "*":
                continue
            start = index + 1
            break

    for index in range(start, len(top_tokens)):
        token = top_tokens[index]
        if token.ttype in String or token.value.upper() != "SELECT":
            continue
        # Skip an optional ``DISTINCT [ON (...)]`` modifier between SELECT and
        # TOP: ClickHouse accepts ``SELECT DISTINCT TOP n`` and
        # ``SELECT DISTINCT ON (a, b) TOP n``. The ON (...) expression list is
        # already depth-filtered, so its balanced parentheses appear in
        # ``top_tokens`` as a single ``(`` ... ``)`` pair.
        cursor = index + 1
        if cursor < len(top_tokens):
            modifier = top_tokens[cursor]
            if modifier.ttype not in String and modifier.value.upper() == "DISTINCT":
                cursor += 1
                if cursor < len(top_tokens):
                    nxt = top_tokens[cursor]
                    if nxt.ttype not in String and nxt.value.upper() == "ON":
                        cursor += 1
                        if cursor < len(top_tokens) and top_tokens[cursor].value == "(":
                            cursor += 1
                            while (
                                cursor < len(top_tokens)
                                and top_tokens[cursor].value != ")"
                            ):
                                cursor += 1
                            if cursor < len(top_tokens):
                                cursor += 1
        if cursor + 1 >= len(top_tokens):
            continue
        top_token = top_tokens[cursor]
        if top_token.ttype in String or top_token.value.upper() != "TOP":
            continue
        after = top_tokens[cursor + 1]
        if after.ttype in String or after.ttype in Comment:
            continue
        if re.match(r"^\d+$", after.value):
            return True
    return False


def _standalone_offset_index(sql):
    """Return the start index of a trailing standalone ``OFFSET n`` clause.

    A standalone OFFSET (with no LIMIT before it) discards only the first *n*
    rows and does not bound the total result, so ``filter_sql`` inserts a LIMIT
    before it instead of leaving the statement unchanged. Returns ``None`` when
    the statement already ends with a LIMIT clause, has no genuine OFFSET, or
    cannot be parsed. Detection is token based so OFFSET inside strings,
    comments or subqueries is ignored.
    """
    tokens = _flatten_tokens(sql)
    if tokens is None:
        return None
    depth = 0
    top_tokens = []
    for token, start, end in tokens:
        if token.is_whitespace or token.ttype in Comment:
            continue
        value = token.value
        if value == "(":
            if depth == 0:
                top_tokens.append((token, start, end))
            depth += 1
            continue
        if value == ")":
            depth = max(depth - 1, 0)
            if depth == 0:
                top_tokens.append((token, start, end))
            continue
        if depth == 0:
            top_tokens.append((token, start, end))

    offset_start = None
    for index in range(len(top_tokens) - 1, -1, -1):
        token, start, _end = top_tokens[index]
        if token.ttype in String:
            continue
        keyword = token.value.upper()
        # sqlparse folds ``union all`` / ``union distinct`` into one token.
        if keyword.split()[0] in _SET_OPERATION_KEYWORDS:
            # A set-operation arm boundary: the final arm has no OFFSET.
            break
        if keyword == "FETCH":
            # ``FETCH FIRST/NEXT n ROWS`` already bounds the result, so a
            # preceding bare OFFSET must not trigger a LIMIT insertion.
            if index < len(top_tokens) - 1:
                next_token = top_tokens[index + 1][0]
                if next_token.ttype not in String and next_token.value.upper() in (
                    "FIRST",
                    "NEXT",
                ):
                    return None
            continue
        if keyword not in ("LIMIT", "OFFSET"):
            continue
        if index == len(top_tokens) - 1:
            # ``SELECT offset`` / ``ORDER BY offset``: trailing identifier.
            continue
        previous = top_tokens[index - 1][0] if index > 0 else None
        if previous is not None and previous.value.upper() in ("AS", "."):
            continue
        next_token = top_tokens[index + 1][0]
        if next_token.ttype not in String:
            next_value = next_token.value.upper()
            if next_value in _LIMIT_NOT_CLAUSE_FOLLOWERS:
                continue
            if next_value in (")", ",", ".", ";"):
                continue
        # A genuine LIMIT/OFFSET clause keyword.
        if keyword == "LIMIT":
            return None
        offset_start = start
    return offset_start


def _alter_has_mutation(sql_tail):
    """Return True when any top-level ALTER action is a DELETE/UPDATE mutation.

    ALTER actions are comma-separated, and DELETE/UPDATE actions are mutations
    that only *MergeTree engines support. Matching only the first action (as a
    ``re.match`` on the tail does) misses a later mutation such as
    ``ADD COLUMN x UInt8, DELETE WHERE id = 1`` and lets the audit fall through
    to the syntax-only EXPLAIN branch. Detection is token based so DELETE /
    UPDATE inside strings, comments, identifiers or bracketed expressions is
    ignored.
    """
    tokens = _flatten_tokens(sql_tail)
    if tokens is None:
        return bool(
            re.search(
                rf"(?:^|,)\s*(?:on\s+cluster\s+{_CLUSTER_NAME}\s+)?(?:delete|update)\b",
                sql_tail or "",
                re.IGNORECASE,
            )
        )
    depth = 0
    top_tokens = []
    for token, _, _ in tokens:
        if token.is_whitespace or token.ttype in Comment:
            continue
        value = token.value
        # Parentheses group expressions and function/type arguments; square
        # and curly brackets delimit array/map/struct literals. All three must
        # be depth-tracked so a comma inside them (``[id, update]`` or
        # ``{'a': 1, 'b': 2}``) is not mistaken for an action separator.
        if value in ("(", "[", "{"):
            depth += 1
            continue
        if value in (")", "]", "}"):
            depth = max(depth - 1, 0)
            continue
        if depth == 0:
            top_tokens.append(token)

    start = 0
    length = len(top_tokens)
    # Skip the optional leading ``ON CLUSTER <name>`` clause.
    if (
        start + 1 < length
        and top_tokens[start].value.upper() == "ON"
        and top_tokens[start + 1].value.upper() == "CLUSTER"
    ):
        start += 2
        if start < length:
            start += 1  # the cluster name identifier / string literal

    at_action_start = True
    for token in top_tokens[start:]:
        if token.ttype in String:
            at_action_start = False
            continue
        keyword = token.value.upper()
        if keyword == ",":
            at_action_start = True
            continue
        if at_action_start:
            if keyword in ("DELETE", "UPDATE"):
                return True
            at_action_start = False
    return False


def _is_describable_query(statement):
    return _first_keyword(statement) in _DESCRIBABLE_QUERY_KEYWORDS


# EXPLAIN modifier keywords that precede the explained statement. ``EXPLAIN
# ESTIMATE SELECT ...`` and ``EXPLAIN AST INSERT ...`` both skip these to reach
# the statement's own leading keyword.
_EXPLAIN_OPTION_KEYWORDS = frozenset(
    {
        "AST",
        "SYNTAX",
        "QUERY",
        "TREE",
        "PLAN",
        "PIPELINE",
        "ESTIMATE",
        "TABLE",
        "OVERRIDE",
    }
)


def _is_explain_insert(sql):
    """Return True for an EXPLAIN statement whose subject is an INSERT.

    ``EXPLAIN AST/SYNTAX ... INSERT ...`` replies with a textual AST/syntax
    dump that some ClickHouse servers do not deliver in Native format, so the
    native decoder fails. Only the explained statement's *leading* keyword is
    inspected (after skipping EXPLAIN modifiers such as AST/ESTIMATE and any
    ``setting = value`` options such as ``PLAN header = 1``), so an ``INSERT``
    alias such as ``SELECT id AS insert`` does not trigger the raw path.
    Detection is token based, so string/comment literals cannot trigger false
    positives.
    """
    tokens = _flatten_tokens(sql)
    if tokens is None:
        return False
    meaningful = _meaningful_indices(tokens)
    if not meaningful:
        return False
    first = tokens[meaningful[0]][0]
    if first.ttype in String or first.value.upper() != "EXPLAIN":
        return False

    count = len(meaningful)
    position = 1
    while position < count:
        token = tokens[meaningful[position]][0]
        if token.ttype in String or token.ttype in Comment:
            position += 1
            continue
        if token.value.upper() in _EXPLAIN_OPTION_KEYWORDS:
            position += 1
            continue
        # EXPLAIN accepts a ``setting = value[, ...]`` list between the
        # modifier keywords and the explained statement (e.g. ``EXPLAIN PLAN
        # header = 1 INSERT ...``). An identifier followed by ``=`` is a
        # setting name, so skip the whole assignment list: each value is a
        # single token, and further settings are comma-separated.
        if position + 1 < count and tokens[meaningful[position + 1]][0].value == "=":
            position += 3  # setting name, '=', value
            while position < count and tokens[meaningful[position]][0].value == ",":
                position += 4  # ',', setting name, '=', value
            continue
        return token.value.upper() == "INSERT"
    return False


# ClickHouse TabSeparated escape sequences: ``\\``, ``\t``, ``\n``, ``\0``
# (and ``\r`` for completeness). raw_query() without a FORMAT returns the
# default TabSeparated output, so these must be unescaped. Some servers escape
# single quotes in raw EXPLAIN output (e.g. ``\'x\'``), so ``\'`` is folded
# back to a bare quote as well.
_TSV_ESCAPES = {"\\": "\\", "t": "\t", "n": "\n", "r": "\r", "0": "\0", "'": "'"}


def _unescape_tsv_field(value):
    """Decode TabSeparated escape sequences in a single field value."""
    out = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "\\" and index + 1 < length:
            replacement = _TSV_ESCAPES.get(value[index + 1])
            if replacement is not None:
                out.append(replacement)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _extract_raw_explain_result(raw):
    """Build a ``(column_list, rows)`` pair from a raw TabSeparated response.

    ``EXPLAIN`` returns a single ``explain`` String column; ``raw_query()`` is
    called with ``fmt="TabSeparated"`` so the response is headerless
    TabSeparated regardless of the account's default_format, and its escaped
    fields (``\\n``, ``\\t``, ``\\\\``) are unescaped here before splitting.
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        text = "" if raw is None else str(raw)
    rows = []
    for line in text.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        if not line:
            continue
        rows.append(tuple(_unescape_tsv_field(field) for field in line.split("\t")))
    return ["explain"], rows


def _is_unlocalized_datetime_column(column_type):
    """True for a DateTime/DateTime64 type (possibly nested) missing its timezone.

    Old ClickHouse servers strip the timezone from HTTP Native format type
    names; clickhouse-connect then decodes the column in UTC (or server tz).
    Container types (Array/Tuple/Map/Nested) are inspected recursively so a
    nested DateTime also triggers timezone recovery. Nullable/LowCardinality
    are wrappers on the underlying type, so their ``base_type`` is already
    DateTime/DateTime64 and needs no special handling.
    """
    base_type = getattr(column_type, "base_type", None) or type(column_type).__name__
    if base_type in ("DateTime", "DateTime64"):
        return getattr(column_type, "tzinfo", None) is None
    if base_type in ("Array", "Map", "Tuple", "Nested"):
        children = []
        for attribute in ("element_type", "key_type", "value_type"):
            element = getattr(column_type, attribute, None)
            if element is not None:
                children.append(element)
        element_types = getattr(column_type, "element_types", None)
        if isinstance(element_types, (list, tuple)):
            children.extend(element_types)
        return any(_is_unlocalized_datetime_column(child) for child in children)
    return False


def _has_unlocalized_datetime_column(column_types):
    if not isinstance(column_types, (list, tuple)):
        return False
    return any(
        _is_unlocalized_datetime_column(column_type) for column_type in column_types
    )


def _extract_schema_timezone(type_name):
    match = _DATETIME_TYPE_TZ_RE.search(type_name or "")
    return match.group(1) if match else None


def _resolve_timezone(tz_name):
    if not tz_name:
        return None
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _parse_column_type(type_name):
    """Parse a DESCRIBE type name back into a ClickHouse datatype, or None.

    Uses clickhouse-connect's own parser so each nested DateTime member keeps
    its own timezone. Returns None when the name cannot be parsed.
    """
    if not type_name:
        return None
    try:
        return get_from_name(type_name)
    except Exception:
        return None


def _has_explicit_timezone(column_type):
    """True when *column_type* (possibly nested) carries an explicit timezone."""
    if column_type is None:
        return False
    base_type = getattr(column_type, "base_type", None) or type(column_type).__name__
    if base_type in ("DateTime", "DateTime64"):
        return getattr(column_type, "tzinfo", None) is not None
    children = []
    for attribute in ("element_type", "key_type", "value_type"):
        child = getattr(column_type, attribute, None)
        if child is not None:
            children.append(child)
    element_types = getattr(column_type, "element_types", None)
    if isinstance(element_types, (list, tuple)):
        children.extend(element_types)
    return any(_has_explicit_timezone(child) for child in children)


def _apply_timezone(value, tz):
    """Convert a (possibly nested) decoded value to *tz*, recursively.

    A container (list/tuple/dict) is converted element-wise so nested
    DateTime values inside Array/Tuple/Map are repaired too. Used for the
    legacy fallback where only a single timezone is known for the column.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_timezone.utc)
        return value.astimezone(tz)
    if isinstance(value, list):
        return [_apply_timezone(item, tz) for item in value]
    if isinstance(value, tuple):
        return tuple(_apply_timezone(item, tz) for item in value)
    if isinstance(value, dict):
        return {key: _apply_timezone(item, tz) for key, item in value.items()}
    return value


def _apply_column_timezone(value, column_type):
    """Apply the timezone(s) described by *column_type* to *value*, recursively.

    Walks the parsed ClickHouse datatype alongside the decoded value so each
    nested DateTime member keeps its own timezone (e.g. a ``Tuple(DateTime
    ('Asia/Shanghai'), DateTime('America/New_York'))``). A bare ``tzinfo``
    (the legacy fallback) applies that single timezone to the whole value.
    """
    if column_type is None:
        return value
    if isinstance(column_type, dt_tzinfo):
        return _apply_timezone(value, column_type)
    base_type = getattr(column_type, "base_type", None) or type(column_type).__name__
    if base_type in ("DateTime", "DateTime64"):
        tz = getattr(column_type, "tzinfo", None)
        if tz is None or not isinstance(value, datetime):
            return value
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_timezone.utc)
        return value.astimezone(tz)
    if base_type == "Array":
        element_type = getattr(column_type, "element_type", None)
        if isinstance(value, list):
            return [_apply_column_timezone(item, element_type) for item in value]
        if isinstance(value, tuple):
            return tuple(_apply_column_timezone(item, element_type) for item in value)
        return value
    if base_type in ("Tuple", "Nested"):
        element_types = getattr(column_type, "element_types", ()) or ()
        element_names = getattr(column_type, "element_names", ()) or ()
        if isinstance(value, dict) and element_names:
            # Named Tuples decode to dicts keyed by element name; apply each
            # member's own type by name so their timezones are recovered.
            converted = {}
            for index, name in enumerate(element_names):
                if name is None or name not in value or index >= len(element_types):
                    continue
                converted[name] = _apply_column_timezone(
                    value[name], element_types[index]
                )
            for key, item in value.items():
                if key not in converted:
                    converted[key] = item
            return converted
        if isinstance(value, (list, tuple)) and element_types:
            converted = [
                (
                    _apply_column_timezone(item, element_types[index])
                    if index < len(element_types)
                    else item
                )
                for index, item in enumerate(value)
            ]
            return type(value)(converted)
        return value
    if base_type == "Map":
        key_type = getattr(column_type, "key_type", None)
        value_type = getattr(column_type, "value_type", None)
        if isinstance(value, dict):
            return {
                _apply_column_timezone(key, key_type): _apply_column_timezone(
                    item, value_type
                )
                for key, item in value.items()
            }
        return value
    return value


def _apply_schema_timezones(rows, schema):
    """Convert naive/UTC decoded DateTime values to each column's timezone.

    Used only for servers that strip the timezone from HTTP Native type names.
    *schema* is the result of ``DESCRIBE (<query>)``: a list of
    ``(column_name, column_type)`` pairs in result column order. Each column
    type is parsed back into a datatype so nested DateTime members keep their
    own timezone; a parse failure falls back to the first timezone in the name.
    """
    if not rows:
        return rows
    specs = []
    has_explicit_tz = False
    for _, type_name in schema:
        spec = _parse_column_type(type_name)
        if spec is None:
            spec = _resolve_timezone(_extract_schema_timezone(type_name))
        if isinstance(spec, dt_tzinfo):
            has_explicit_tz = True
        elif _has_explicit_timezone(spec):
            has_explicit_tz = True
        specs.append(spec)
    if not has_explicit_tz:
        return rows

    converted = []
    for row in rows:
        new_row = list(row)
        for index, spec in enumerate(specs):
            if index >= len(new_row):
                break
            new_row[index] = _apply_column_timezone(new_row[index], spec)
        converted.append(tuple(new_row))
    return converted


class ClickHouseEngine(EngineBase):
    test_query = "SELECT 1"

    def __init__(self, instance=None):
        self.config = SysConfig()
        self._tls_server_host_name = None
        if instance is not None:
            host = getattr(instance, "host", "") or ""
            host = host if isinstance(host, str) else ""
            self._tls_server_host_name = host.split(",")[0].strip() or None
        super(ClickHouseEngine, self).__init__(instance=instance)
        self._server_version = None
        self._temp_cert_files = []

    @staticmethod
    def _write_temp_pem(content):
        pem = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False)
        try:
            pem.write(content)
            return pem.name
        finally:
            pem.close()

    def _ssl_connect_kwargs(self):
        kwargs = {
            "secure": True,
            "verify": bool(getattr(self.instance, "verify_ssl", True)),
        }
        # Behind an SSH tunnel the TCP host is 127.0.0.1, but the server
        # certificate is issued for the real instance host.
        if getattr(self.instance, "tunnel", None) and self._tls_server_host_name:
            kwargs["server_host_name"] = self._tls_server_host_name

        def field(name):
            value = getattr(self.instance, name, "") or ""
            return value if isinstance(value, str) else ""

        ca_cert = field("ca_cert")
        client_cert = field("client_cert")
        client_key = field("client_key")
        try:
            if ca_cert and kwargs["verify"]:
                ca_path = self._write_temp_pem(ca_cert)
                self._temp_cert_files.append(ca_path)
                kwargs["ca_cert"] = ca_path
            if client_cert:
                cert_path = self._write_temp_pem(client_cert)
                self._temp_cert_files.append(cert_path)
                kwargs["client_cert"] = cert_path
                if client_key:
                    key_path = self._write_temp_pem(client_key)
                    self._temp_cert_files.append(key_path)
                    kwargs["client_cert_key"] = key_path
                # clickhouse-connect defaults to "mutual" TLS auth when a
                # client cert is set, which switches to certificate-based
                # headers and drops the password (Basic) auth the server is
                # configured for, yielding a 516. "strict" keeps presenting the
                # client certificate at the TLS layer while still sending
                # username/password authentication.
                kwargs["tls_mode"] = "strict"
        except OSError as error:
            logger.warning("ClickHouse SSL 证书临时文件写入失败: %s", error)
        return kwargs

    @property
    def _connect_host(self):
        host = self.host or ""
        if "," in host:
            host = host.split(",")[0].strip()
        return host

    @property
    def _connect_port(self):
        # self.port is the instance port (the HTTP(S) port) and, when an SSH
        # tunnel is configured, EngineBase has already rewrote it to the local
        # forwarded port while the tunnel forwards to get_tunnel_remote_port().
        return int(self.port)

    def get_connection(self, db_name=None):
        if self.conn:
            return self.conn
        connect_kwargs = {
            "host": self._connect_host,
            "port": self._connect_port,
            "username": self.user,
            "password": self.password,
            "connect_timeout": 10,
            # Avoid appending the request URL (database address) to SQL errors.
            "show_clickhouse_errors": "scrub",
        }
        if getattr(self, "instance", None) is not None and bool(
            getattr(self.instance, "is_ssl", False)
        ):
            connect_kwargs.update(self._ssl_connect_kwargs())
        if db_name:
            connect_kwargs["database"] = db_name
        try:
            self.conn = get_client(**connect_kwargs)
        except Exception:
            # _ssl_connect_kwargs() wrote decrypted cert/key material to
            # temporary PEM files; a failed handshake/auth leaves them behind
            # because close() is never called on an engine that never
            # connected. Remove them before propagating the error.
            self._cleanup_temp_cert_files()
            raise
        return self.conn

    name = "ClickHouse"
    info = "ClickHouse engine"

    def escape_string(self, value: str) -> str:
        """字符串参数转义。

        与迁移前 clickhouse_driver 的 ``escape_chars_map`` 保持一致，转义
        反斜杠、单引号及控制字符。反引号**不**转义：本方法同时用于构造
        单引号字符串字面量（KILL QUERY、LIKE 模式），在那些上下文里反引号
        是普通字符；而反引号标识符路径（``show create table `name` ``）里
        需要的是成对反引号/反斜杠转义，语义不同，不应混在同一个转义函数里。
        """
        return "".join(_ESCAPE_CHARS_MAP.get(char, char) for char in value)

    @property
    def auto_backup(self):
        """是否支持备份"""
        return False

    @property
    def server_version(self):
        """ClickHouse 服务端版本号，格式为 (major, minor, patch)。

        版本号决定审核能力（如是否支持 EXPLAIN AST），查询失败时不能按旧版本
        处理，否则审核检查会被静默跳过，因此这里直接抛出异常由上层感知。
        """
        if self._server_version is not None:
            return self._server_version
        result = self.query(sql="SELECT version()")
        if result.error:
            raise RuntimeError(f"ClickHouse获取版本失败: {result.error}")
        if not result.rows:
            raise RuntimeError("ClickHouse获取版本失败: 版本查询未返回结果")
        version_str = str(result.rows[0][0])
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", version_str)
        if not match:
            raise RuntimeError(f"ClickHouse获取版本失败: 无法解析版本号 {version_str}")
        self._server_version = tuple(int(part) for part in match.groups())
        return self._server_version

    def get_table_engine(self, tb_name):
        """获取某个table的engine type"""
        try:
            db, tb = tb_name.split(".", 1)
            sql = (
                "select engine from system.tables where database=%(db)s and name=%(tb)s"
            )
            query_result = self.query(sql=sql, parameters={"db": db, "tb": tb})
            if query_result.rows:
                return {"status": 1, "engine": query_result.rows[0][0]}
        except Exception as e:
            logger.warning(f"ClickHouse获取表引擎失败: {e}")
        return {"status": 0, "engine": "None"}

    def get_all_databases(self):
        """获取数据库列表, 返回一个ResultSet"""
        sql = "show databases"
        result = self.query(sql=sql)
        db_list = [
            row[0]
            for row in result.rows
            if row[0]
            not in ("system", "INFORMATION_SCHEMA", "information_schema", "datasets")
        ]
        result.rows = db_list
        return result

    def get_all_tables(self, db_name, **kwargs):
        """获取table 列表, 返回一个ResultSet"""
        sql = "show tables"
        result = self.query(db_name=db_name, sql=sql)
        tb_list = [row[0] for row in result.rows]
        result.rows = tb_list
        return result

    def get_all_columns_by_tb(self, db_name, tb_name, **kwargs):
        """获取所有字段, 返回一个ResultSet"""
        sql = """select
            name,
            type,
            comment
        from
            system.columns
        where
            database = %(db_name)s
        and table = %(tb_name)s;"""
        result = self.query(
            db_name=db_name,
            sql=sql,
            parameters={"db_name": db_name, "tb_name": tb_name},
        )
        column_list = [row[0] for row in result.rows]
        result.rows = column_list
        return result

    def describe_table(self, db_name, tb_name, **kwargs):
        """return ResultSet 类似查询"""
        tb_name = self.escape_string(tb_name)
        sql = f"show create table `{tb_name}`;"
        result = self.query(db_name=db_name, sql=sql)

        result.rows[0] = (tb_name,) + (
            result.rows[0][0].replace("(", "(\n ").replace(",", ",\n "),
        )
        return result

    def _normalize_query_sql(self, sql, limit_num=0):
        """Normalize a query before handing it to clickhouse-connect.

        - strip trailing semicolons/comments safely (token based)
        - remove a real trailing FORMAT clause
        - push limit_num down into the SQL instead of only slicing in Python
        """
        normalized = _strip_trailing_semicolons(sql)
        normalized = _strip_trailing_format_clause(normalized)
        try:
            has_limit = int(limit_num) > 0
        except (TypeError, ValueError):
            has_limit = False
        if has_limit:
            normalized = self.filter_sql(normalized, limit_num)
            normalized = _strip_trailing_semicolons(normalized)
        return normalized

    @staticmethod
    def _build_settings(kwargs):
        settings = {}
        max_execution_time = kwargs.get("max_execution_time")
        if max_execution_time:
            try:
                timeout_ms = float(max_execution_time)
            except (TypeError, ValueError):
                timeout_ms = 0
            if timeout_ms > 0:
                # Archery passes max_execution_time in milliseconds (same as
                # MySQL/PostgreSQL engines), ClickHouse expects seconds.
                settings["max_execution_time"] = max(
                    1, int(math.ceil(timeout_ms / 1000.0))
                )
        return settings

    @staticmethod
    def _apply_http_timeout(conn, settings, min_read=0):
        seconds = settings.get("max_execution_time")
        if not seconds and not min_read:
            return
        try:
            from urllib3.util import Timeout

            current = getattr(conn, "timeout", None)
            connect_timeout = getattr(current, "connect_timeout", None)
            if not isinstance(connect_timeout, (int, float)):
                connect_timeout = 10
            read_timeout = max(int(seconds) + 10, 30) if seconds else 30
            if min_read:
                read_timeout = max(read_timeout, int(min_read))
            conn.timeout = Timeout(connect=connect_timeout, read=read_timeout)
        except Exception:
            # Timeout tuning is best effort; server-side max_execution_time
            # setting still applies.
            pass

    @staticmethod
    def _call_client(method, sql, settings, parameters=None, **extra_kwargs):
        """Call a clickhouse-connect query/command method with *settings*.

        ``max_execution_time`` is sent as a server setting, but accounts with
        ``readonly=1`` or a settings profile that makes the setting immutable
        reject any statement carrying a modified value. In that case the call
        is retried once without the setting; the client-side HTTP read timeout
        configured by ``_apply_http_timeout`` still bounds the request.
        """
        call_kwargs = {"settings": settings or None}
        if parameters is not None:
            call_kwargs["parameters"] = parameters
        call_kwargs.update(extra_kwargs)
        try:
            return method(sql, **call_kwargs)
        except Exception as error:
            if not settings or not _is_readonly_settings_error(error):
                raise
            logger.info(
                "ClickHouse当前账号不允许修改max_execution_time，改用客户端超时: %s",
                error,
            )
            call_kwargs["settings"] = {
                key: value
                for key, value in settings.items()
                if key != "max_execution_time"
            } or None
            return method(sql, **call_kwargs)

    @staticmethod
    def _describe_query_columns(conn, statement, parameters=None):
        """Return ``[(name, type), ...]`` for a readable *statement*.

        Older ClickHouse servers (no ``client_protocol_version`` support) omit
        the timezone from DateTime type names and return no header block for
        empty Native results. ``DESCRIBE (<query>)`` gives the real result
        columns for both cases. Failures are ignored so metadata probing never
        breaks the actual query.
        """
        body, clauses = _split_trailing_clauses(_strip_trailing_semicolons(statement))
        if not _is_describable_query(body):
            return []
        # Keep a trailing SETTINGS clause: settings can change the result
        # schema (e.g. asterisk_include_alias_columns), so dropping them here
        # would describe a different column set than the query returns. FORMAT
        # is dropped because DESCRIBE supplies its own output format.
        settings = " ".join(clause for kind, clause in clauses if kind == "settings")
        probe = f"{body} {settings}".strip() if settings else body
        try:
            # Newlines keep a trailing line comment from swallowing the ")".
            result = conn.query(f"DESCRIBE (\n{probe}\n)", parameters=parameters)
            _, rows = ClickHouseEngine._extract_result(result)
        except Exception as error:
            logger.debug("ClickHouse DESCRIBE 查询列信息失败: %s", error)
            return []
        schema = []
        for row in rows:
            if not row:
                continue
            name = "" if row[0] is None else str(row[0])
            type_name = "" if len(row) < 2 or row[1] is None else str(row[1])
            schema.append((name, type_name))
        return schema

    @staticmethod
    def _extract_result(query_result):
        column_names = getattr(query_result, "column_names", None)
        if not isinstance(column_names, (list, tuple)):
            column_names = getattr(query_result, "column_list", []) or []
        rows = getattr(query_result, "result_set", None)
        if not isinstance(rows, (list, tuple)):
            fallback = getattr(query_result, "result_rows", None)
            rows = fallback if isinstance(fallback, (list, tuple)) else []
        return list(column_names), [tuple(row) for row in rows]

    def _execute_single_command(self, db_name, sql, **kwargs):
        """Execute one statement with ``command`` and return a ResultSet.

        ``command`` never negotiates a result format and returns the raw
        response: success produces no rows (an empty result), while a syntax
        or execution error surfaces as an exception whose text is reported
        verbatim. That is exactly what a syntax check such as ``EXPLAIN AST``
        needs -- it only has to know whether the statement is valid.
        """
        result = ResultSet(full_sql=sql)
        try:
            conn = self.get_connection(db_name=db_name)
            settings = self._build_settings(kwargs)
            self._apply_http_timeout(conn, settings)
            self._call_client(conn.command, sql, settings)
        except Exception as e:
            logger.warning(f"ClickHouse语句执行报错，语句：{sql}，错误信息{e}")
            result.error = _format_error(e)
        finally:
            self.close()
        return result

    def query(
        self,
        db_name=None,
        sql="",
        limit_num=0,
        close_conn=True,
        parameters=None,
        **kwargs,
    ):
        """返回 ResultSet"""
        result_set = ResultSet(full_sql=sql)
        try:
            conn = self.get_connection(db_name=db_name)
            try:
                query_limit = int(limit_num or 0)
            except (TypeError, ValueError):
                query_limit = 0
            if query_limit < 0:
                query_limit = 0
            # LIMIT is pushed down by _normalize_query_sql()/filter_sql().
            # clickhouse-connect's own query_limit pushdown only checks for a
            # LIMIT keyword, so it appends a second LIMIT after e.g. a
            # standalone OFFSET clause and turns a valid query into a syntax
            # error. Rows are additionally sliced below as a safety net.
            settings = self._build_settings(kwargs)
            self._apply_http_timeout(conn, settings)
            statement = self._normalize_query_sql(sql, query_limit)
            # EXPLAIN of an INSERT statement returns a textual AST/syntax dump
            # that some servers do not deliver in Native format (they reply in
            # TabSeparated regardless of ``FORMAT Native``), which makes the
            # native decoder fail with "Unrecognized ClickHouse type base".
            # Those are fetched with raw_query() and unescaped into the single
            # ``explain`` column. fmt="TabSeparated" forces the wire format the
            # decoder expects instead of relying on the account's default_format
            # (a profile with default_format=JSON would otherwise be misread).
            # Everything else -- including a SELECT whose text merely mentions
            # INSERT -- goes through the Native path.
            if _is_explain_insert(statement):
                raw = self._call_client(
                    conn.raw_query, statement, settings, parameters, fmt="TabSeparated"
                )
                column_list, rows = _extract_raw_explain_result(raw)
                column_types = ()
                unlocalized_datetime = False
            else:
                query_result = self._call_client(
                    conn.query,
                    statement,
                    settings,
                    parameters,
                    query_formats=_CLICKHOUSE_QUERY_FORMATS,
                )
                column_list, rows = self._extract_result(query_result)
                column_types = getattr(query_result, "column_types", ()) or ()
                unlocalized_datetime = bool(
                    rows
                    and not getattr(conn, "protocol_version", 0)
                    and _has_unlocalized_datetime_column(column_types)
                )
            if not column_list or unlocalized_datetime:
                schema = self._describe_query_columns(
                    conn, statement, parameters=parameters
                )
                if schema:
                    if not column_list:
                        column_list = [name for name, _ in schema]
                    if unlocalized_datetime:
                        rows = _apply_schema_timezones(rows, schema)
            if query_limit > 0 and len(rows) > query_limit:
                rows = rows[:query_limit]
            result_set.column_list = column_list
            result_set.rows = rows
            result_set.affected_rows = len(rows)
        except Exception as e:
            logger.warning(f"ClickHouse语句执行报错，语句：{sql}，错误信息{e}")
            result_set.error = _format_error(e)
        finally:
            if close_conn:
                self.close()
        return result_set

    def query_check(self, db_name=None, sql=""):
        # 查询语句的检查、注释去除、切分
        result = {"msg": "", "bad_query": False, "filtered_sql": sql, "has_star": False}
        # 删除注释语句，进行语法判断，执行第一条有效sql
        try:
            sql = sqlparse.format(sql, strip_comments=True)
            sql = sqlparse.split(sql)[0]
            result["filtered_sql"] = sql.strip()
        except IndexError:
            result["bad_query"] = True
            result["msg"] = _("没有有效的SQL语句")
        if re.match(r"^select|^show|^explain|^with", sql, re.I) is None:
            result["bad_query"] = True
            result["msg"] = _("不支持的查询语法类型!")
        if "*" in sql:
            result["has_star"] = True
            result["msg"] = _("SQL语句中含有 * ")
        # clickhouse 20.6.3版本开始正式支持explain语法
        if re.match(r"^explain", sql, re.I) and self.server_version < (20, 6, 3):
            result["bad_query"] = True
            result["msg"] = _("当前ClickHouse实例版本低于20.6.3，不支持explain!")
        # select语句先使用Explain判断语法是否正确
        if re.match(r"^select", sql, re.I) and self.server_version >= (20, 6, 3):
            explain_result = self._execute_single_command(db_name, f"explain {sql}")
            if explain_result.error:
                result["bad_query"] = True
                result["msg"] = explain_result.error

        return result

    def filter_sql(self, sql="", limit_num=0):
        # 对查询sql增加limit限制,limit n 或 limit n,n 或 limit n offset n统一改写成limit n
        # ClickHouse requires LIMIT before trailing SETTINGS/FORMAT clauses, so
        # they are split off and re-attached after the LIMIT is applied.
        body, tail = _split_body_and_tail(sql or "")
        if _first_keyword(body) in ("SELECT", "WITH"):
            body, clauses = _split_trailing_clauses(body)
            # LIMIT N
            limit_n = re.compile(r"\blimit\s+(\d+)\s*$", re.I)
            # LIMIT M OFFSET N
            limit_offset = re.compile(r"\blimit\s+(\d+)\s+offset\s+(\d+)\s*$", re.I)
            # LIMIT M,N
            offset_comma_limit = re.compile(r"\blimit\s+(\d+)\s*,\s*(\d+)\s*$", re.I)
            try:
                target_limit = int(limit_num)
            except (TypeError, ValueError):
                target_limit = 0
            limit_n_match = limit_n.search(body)
            limit_offset_match = limit_offset.search(body)
            offset_comma_match = offset_comma_limit.search(body)
            if limit_n_match:
                sql_limit = int(limit_n_match.group(1))
                target_limit = min(target_limit, sql_limit)
                body = limit_n.sub(f"limit {target_limit}", body)
            elif limit_offset_match:
                sql_limit = int(limit_offset_match.group(1))
                sql_offset = limit_offset_match.group(2)
                target_limit = min(target_limit, sql_limit)
                body = limit_offset.sub(
                    f"limit {target_limit} offset {sql_offset}", body
                )
            elif offset_comma_match:
                sql_offset = offset_comma_match.group(1)
                sql_limit = int(offset_comma_match.group(2))
                target_limit = min(target_limit, sql_limit)
                body = offset_comma_limit.sub(
                    f"limit {sql_offset},{target_limit}", body
                )
            else:
                # LIMIT variants the simple patterns above do not rewrite
                # (LIMIT n WITH TIES, LIMIT 1+1) are left untouched: appending
                # another LIMIT would be a syntax error. Two exceptions still
                # get a global cap:
                # - ``LIMIT n BY expr`` limits rows per group, not globally
                #   (ClickHouse accepts ``LIMIT n BY expr LIMIT m``).
                # - a standalone ``OFFSET n`` only skips rows; it does not bound
                #   the result, so a LIMIT is inserted *before* the OFFSET.
                offset_index = _standalone_offset_index(body)
                if offset_index is not None and not _has_top_clause(body):
                    body = (
                        f"{body[:offset_index]}limit {target_limit} "
                        f"{body[offset_index:]}"
                    )
                elif (
                    not _has_trailing_limit_clause(body) or _ends_with_limit_by(body)
                ) and not _has_top_clause(body):
                    body = f"{body} limit {target_limit}"
            trailing_clauses = " ".join(clause for _, clause in clauses)
            if trailing_clauses:
                body = f"{body} {trailing_clauses}"

        trailing = tail.lstrip(";").strip()
        return f"{body};" + (f" {trailing}" if trailing else "")

    def explain_check(self, check_result, db_name=None, line=0, statement=""):
        """使用explain ast检查sql语法, 返回Review set"""
        result = ReviewResult(
            id=line,
            errlevel=0,
            stagestatus="Audit completed",
            errormessage="None",
            sql=statement,
            affected_rows=0,
            execute_time=0,
        )
        # clickhouse版本>=21.1.2 explain ast才支持非select语句检查
        if self.server_version >= (21, 1, 2):
            explain_result = self._execute_single_command(
                db_name, f"explain ast {statement}"
            )
            if explain_result.error:
                result = ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="驳回未通过检查SQL",
                    errormessage=f"explain语法检查错误：{explain_result.error}",
                    sql=statement,
                )
        return result

    def execute_check(self, db_name=None, sql=""):
        """上线单执行前的检查, 返回Review set"""
        sql = sqlparse.format(sql, strip_comments=True)
        sql_list = sqlparse.split(sql)

        # 禁用/高危语句检查
        check_result = ReviewSet(full_sql=sql)
        line = 1
        critical_ddl_regex = self.config.get("critical_ddl_regex", "")
        p = re.compile(critical_ddl_regex)
        check_result.syntax_type = 2  # TODO 工单类型 0、其他 1、DDL，2、DML

        for statement in sql_list:
            statement = statement.rstrip(";")
            # 禁用语句
            if re.match(r"^select|^show", statement, re.M | re.IGNORECASE):
                result = ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="驳回不支持语句",
                    errormessage="仅支持DML和DDL语句，查询语句请使用SQL查询功能！",
                    sql=statement,
                )
            # 高危语句
            elif critical_ddl_regex and p.match(statement.strip().lower()):
                result = ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="驳回高危SQL",
                    errormessage="禁止提交匹配" + critical_ddl_regex + "条件的语句！",
                    sql=statement,
                )
            # alter语句
            elif re.match(r"^alter", statement, re.M | re.IGNORECASE):
                # alter table语句
                alter_match = _ALTER_TABLE_RE.match(statement)
                if alter_match:
                    table_name = _normalize_table_name(
                        alter_match.group(1), db_name=db_name
                    )
                    table_info = self.get_table_engine(table_name)
                    table_engine = table_info["engine"]
                    table_exist = table_info["status"]
                    if table_exist == 1:
                        if not table_engine.endswith(
                            "MergeTree"
                        ) and table_engine not in ("Merge", "Distributed"):
                            result = ReviewResult(
                                id=line,
                                errlevel=2,
                                stagestatus="驳回不支持SQL",
                                errormessage="ALTER TABLE仅支持*MergeTree，Merge以及Distributed等引擎表！",
                                sql=statement,
                            )
                        else:
                            # delete与update语句，实际是alter语句的变种。检查
                            # 每一个顶层 action（而不是只匹配第一个）是否含
                            # DELETE/UPDATE mutation，否则多 action 的 ALTER
                            # 例如 ``ADD COLUMN x UInt8, DELETE WHERE id = 1``
                            # 会绕过下方仅 *MergeTree 的限制。
                            if _alter_has_mutation(statement[alter_match.end() :]):
                                if not table_engine.endswith("MergeTree"):
                                    result = ReviewResult(
                                        id=line,
                                        errlevel=2,
                                        stagestatus="驳回不支持SQL",
                                        errormessage="DELETE与UPDATE仅支持*MergeTree引擎表！",
                                        sql=statement,
                                    )
                                else:
                                    result = self.explain_check(
                                        check_result, db_name, line, statement
                                    )
                            else:
                                result = self.explain_check(
                                    check_result, db_name, line, statement
                                )
                    else:
                        result = ReviewResult(
                            id=line,
                            errlevel=2,
                            stagestatus="表不存在",
                            errormessage=f"表 {table_name} 不存在！",
                            sql=statement,
                        )
                # 其他alter语句
                else:
                    result = self.explain_check(check_result, db_name, line, statement)
            # truncate语句
            elif _TRUNCATE_TABLE_RE.match(statement):
                table_name = _normalize_table_name(
                    _TRUNCATE_TABLE_RE.match(statement).group(1), db_name=db_name
                )
                table_info = self.get_table_engine(table_name)
                table_engine = table_info["engine"]
                table_exist = table_info["status"]
                if table_exist == 1:
                    if table_engine in ("View", "File", "URL", "Buffer", "Null"):
                        result = ReviewResult(
                            id=line,
                            errlevel=2,
                            stagestatus="驳回不支持SQL",
                            errormessage="TRUNCATE不支持View,File,URL,Buffer和Null表引擎！",
                            sql=statement,
                        )
                    else:
                        result = self.explain_check(
                            check_result, db_name, line, statement
                        )
                else:
                    result = ReviewResult(
                        id=line,
                        errlevel=2,
                        stagestatus="表不存在",
                        errormessage=f"表 {table_name} 不存在！",
                        sql=statement,
                    )
            # insert语句，explain无法正确判断，暂时只做表存在性检查与简单关键字匹配
            elif re.match(r"^insert", statement, re.M | re.IGNORECASE):
                table_name = _parse_insert_table(statement, db_name=db_name)
                if table_name:
                    table_exist = self.get_table_engine(table_name)["status"]
                    if table_exist == 1:
                        result = ReviewResult(
                            id=line,
                            errlevel=0,
                            stagestatus="Audit completed",
                            errormessage="None",
                            sql=statement,
                            affected_rows=0,
                            execute_time=0,
                        )
                    else:
                        result = ReviewResult(
                            id=line,
                            errlevel=2,
                            stagestatus="表不存在",
                            errormessage=f"表 {table_name} 不存在！",
                            sql=statement,
                        )
                else:
                    result = ReviewResult(
                        id=line,
                        errlevel=2,
                        stagestatus="驳回不支持SQL",
                        errormessage="INSERT语法不正确！",
                        sql=statement,
                    )
            # 其他语句使用explain ast简单检查
            else:
                result = self.explain_check(check_result, db_name, line, statement)

            # 没有找出DDL语句的才继续执行此判断
            if check_result.syntax_type == 2:
                if get_syntax_type(statement, parser=False, db_type="mysql") == "DDL":
                    check_result.syntax_type = 1
            check_result.rows += [result]
            line += 1
        # 统计警告和错误数量
        for r in check_result.rows:
            if r.errlevel == 1:
                check_result.warning_count += 1
            if r.errlevel == 2:
                check_result.error_count += 1
        return check_result

    def execute_workflow(self, workflow):
        """执行上线单，返回Review set"""
        sql = workflow.sqlworkflowcontent.sql_content
        execute_result = ReviewSet(full_sql=sql)
        sqls = sqlparse.format(sql, strip_comments=True)
        sql_list = sqlparse.split(sqls)

        line = 1
        try:
            for statement in sql_list:
                with FuncTimer() as t:
                    # Keep the same underlying HTTP client/session across all
                    # statements so session state (USE/SET/temporary tables)
                    # is preserved.
                    result = self.execute(
                        db_name=workflow.db_name,
                        sql=statement,
                        close_conn=False,
                    )
                if not result.error:
                    execute_result.rows.append(
                        ReviewResult(
                            id=line,
                            errlevel=0,
                            stagestatus="Execute Successfully",
                            errormessage="None",
                            sql=statement,
                            affected_rows=0,
                            execute_time=t.cost,
                        )
                    )
                    line += 1
                else:
                    # 追加当前报错语句信息到执行结果中
                    execute_result.error = result.error
                    execute_result.rows.append(
                        ReviewResult(
                            id=line,
                            errlevel=2,
                            stagestatus="Execute Failed",
                            errormessage=f"异常信息：{result.error}",
                            sql=statement,
                            affected_rows=0,
                            execute_time=0,
                        )
                    )
                    line += 1
                    # 报错语句后面的语句标记为审核通过、未执行，追加到执行结果中
                    for statement in sql_list[line - 1 :]:
                        execute_result.rows.append(
                            ReviewResult(
                                id=line,
                                errlevel=0,
                                stagestatus="Audit completed",
                                errormessage=f"前序语句失败, 未执行",
                                sql=statement,
                                affected_rows=0,
                                execute_time=0,
                            )
                        )
                        line += 1
                    break
        finally:
            self.close()
        return execute_result

    def execute(self, db_name=None, sql="", close_conn=True, parameters=None, **kwargs):
        """原生执行语句"""
        result = ResultSet(full_sql=sql)
        try:
            conn = self.get_connection(db_name=db_name)
            settings = self._build_settings(kwargs)
            # Workflow statements (INSERT ... SELECT, ALTER TABLE UPDATE, ...)
            # can run without progress longer than clickhouse-connect's 300s
            # default read timeout; a client timeout would falsely mark them
            # failed while the server keeps running and commits the write.
            self._apply_http_timeout(
                conn, settings, min_read=EXECUTE_SEND_RECEIVE_TIMEOUT
            )
            for statement in _split_statements(sql):
                self._call_client(conn.command, statement, settings, parameters)
        except Exception as e:
            logger.warning(f"ClickHouse语句执行报错，语句：{sql}，错误信息{e}")
            result.error = _format_error(e)
        finally:
            if close_conn:
                self.close()
        return result

    def get_group_tables_by_db(self, db_name):
        """获取首字符分组的table列表，返回一个dict"""
        data = {}
        sql = f"""SELECT
                    name,
                    comment
                FROM
                    system.tables
                WHERE
                    database = %(db_name)s"""
        result = self.query(db_name=db_name, sql=sql, parameters={"db_name": db_name})
        for row in result.rows:
            table_name, table_cmt = row[0], row[1]
            if table_name[0] not in data:
                data[table_name[0]] = list()
            data[table_name[0]].append([table_name, table_cmt])
        return data

    def get_table_meta_data(self, db_name, tb_name, **kwargs):
        """数据字典页面使用：获取表格的元信息，返回一个dict{column_list: [], rows: []}"""
        sql = f"""SELECT
                    name as table_name,
                    engine,
                    total_rows as table_rows,
                    formatReadableSize(total_bytes) as data_length,
                    partition_key,
                    sorting_key,
                    primary_key,
                    sampling_key,
                    metadata_modification_time as create_time,
                    comment as table_comment
                FROM
                    system.tables
                WHERE
                    database = %(db_name)s
                    AND name = %(tb_name)s"""
        _meta_data = self.query(
            db_name=db_name,
            sql=sql,
            parameters={"db_name": db_name, "tb_name": tb_name},
        )
        return {"column_list": _meta_data.column_list, "rows": _meta_data.rows[0]}

    def get_table_desc_data(self, db_name, tb_name, **kwargs):
        """获取表格字段信息"""
        sql = f"""SELECT
                    name as `列名`,
                    type as `列类型`,
                    default_kind as `默认值类型`,
                    default_expression as `默认值`,
                    is_in_partition_key as `分区键`,
                    is_in_sorting_key as `排序键`,
                    is_in_primary_key as `主键`,
                    comment as `列说明`
                FROM
                    system.columns
                WHERE
                    database = %(db_name)s
                    AND table = %(tb_name)s
                ORDER BY position"""
        _desc_data = self.query(
            db_name=db_name,
            sql=sql,
            parameters={"db_name": db_name, "tb_name": tb_name},
        )
        return {"column_list": _desc_data.column_list, "rows": _desc_data.rows}

    def get_table_index_data(self, db_name, tb_name, **kwargs):
        """获取表格索引信息（ClickHouse的data skipping index）"""
        sql = f"""SELECT
                    name as `索引名`,
                    type_full as `索引类型`,
                    expr as `索引表达式`,
                    granularity as `粒度`
                FROM
                    system.data_skipping_indices
                WHERE
                    database = %(db_name)s
                    AND table = %(tb_name)s"""
        _index_data = self.query(
            db_name=db_name,
            sql=sql,
            parameters={"db_name": db_name, "tb_name": tb_name},
        )
        return {"column_list": _index_data.column_list, "rows": _index_data.rows}

    def get_tables_metas_data(self, db_name, **kwargs):
        """获取数据库所有表格信息，用作数据字典导出接口"""
        sql_tbs = f"""SELECT
                        name as TABLE_NAME,
                        comment as TABLE_COMMENT,
                        engine as ENGINE
                    FROM
                        system.tables
                    WHERE
                        database = %(db_name)s
                    ORDER BY name"""
        result = self.query(
            db_name=db_name,
            sql=sql_tbs,
            close_conn=False,
            parameters={"db_name": db_name},
        )
        tbs = []
        for row in result.rows:
            tbs.append(dict(zip(result.column_list, row)))

        table_metas = []
        for tb in tbs:
            _meta = dict()
            engine_keys = [
                {"key": "COLUMN_NAME", "value": "字段名"},
                {"key": "COLUMN_TYPE", "value": "数据类型"},
                {"key": "COLUMN_DEFAULT", "value": "默认值"},
                {"key": "IS_IN_PRIMARY_KEY", "value": "是否主键"},
                {"key": "COLUMN_COMMENT", "value": "备注"},
            ]
            _meta["ENGINE_KEYS"] = engine_keys
            _meta["TABLE_INFO"] = tb
            sql_cols = f"""SELECT
                            name as COLUMN_NAME,
                            type as COLUMN_TYPE,
                            default_expression as COLUMN_DEFAULT,
                            is_in_primary_key as IS_IN_PRIMARY_KEY,
                            comment as COLUMN_COMMENT
                        FROM
                            system.columns
                        WHERE
                            database = %(db_name)s
                            AND table = %(tb_name)s
                        ORDER BY position"""
            query_result = self.query(
                db_name=db_name,
                sql=sql_cols,
                close_conn=False,
                parameters={"db_name": db_name, "tb_name": tb["TABLE_NAME"]},
            )
            columns = []
            for row in query_result.rows:
                columns.append(dict(zip(query_result.column_list, row)))
            _meta["COLUMNS"] = tuple(columns)
            table_metas.append(_meta)
        return table_metas

    def processlist(self, command_type, **kwargs):
        """获取连接信息"""
        sql = """select
          query_id,
          user,
          replaceRegexpOne(toString(address), '^::ffff:', '') as ip,
          port,
          current_database,
          elapsed as time,
          total_rows_approx,
          formatReadableSize(memory_usage) AS memory,
          query_kind,
          query
        from
          system.processes;"""
        return self.query(sql=sql)

    def get_kill_command(self, thread_ids):
        """由传入的query_id列表生成kill命令"""
        if not thread_ids:
            return ""
        kill_sql = ""
        for query_id in thread_ids:
            # 转义
            safe_query_id = self.escape_string(str(query_id).strip())
            if not safe_query_id:
                continue
            kill_sql += "KILL QUERY WHERE query_id = '{}';".format(safe_query_id)
        return kill_sql

    def kill(self, thread_ids):
        """根据query_id列表终止会话"""
        kill_sql = self.get_kill_command(thread_ids)
        if not kill_sql:
            return ResultSet(full_sql="")
        return self.execute(sql=kill_sql)

    def tablespace(self, offset=0, row_count=14, schema_search=""):
        """获取表空间信息"""
        search_condition = ""
        if schema_search:
            search_escaped = self.escape_string(schema_search)
            search_condition = (
                " AND (database LIKE '%{keyword}%' OR table LIKE '%{keyword}%')".format(
                    keyword=search_escaped
                )
            )
        limit_clause = "{},{}".format(offset, row_count)
        sql = """SELECT
            database,
            table,
            engine,
            sum(rows) AS table_rows,
            formatReadableSize(sum(bytes_on_disk)) AS total_size,
            formatReadableSize(sum(marks_bytes)) AS marks_bytes,
            formatReadableSize(sum(data_uncompressed_bytes)) AS data_uncompressed,
            formatReadableSize(sum(data_compressed_bytes)) AS data_compressed,
            round((sum(data_compressed_bytes) / sum(data_uncompressed_bytes)) * 100, 2) AS compress_ratio
        FROM system.parts
        WHERE active = 1
            AND database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema'){search_condition}
        GROUP BY database, table, engine
        ORDER BY table_rows DESC
        LIMIT {limit_clause};""".format(
            search_condition=search_condition,
            limit_clause=limit_clause,
        )
        return self.query(sql=sql)

    def tablespace_count(self, schema_search=""):
        """获取表空间数量"""
        search_condition = ""
        if schema_search:
            search_escaped = self.escape_string(schema_search)
            search_condition = (
                " AND (database LIKE '%{keyword}%' OR table LIKE '%{keyword}%')".format(
                    keyword=search_escaped
                )
            )
        sql = """SELECT count(DISTINCT (database, table))
        FROM system.parts
        WHERE active
            AND database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema'){search_condition}""".format(
            search_condition=search_condition
        )
        return self.query(sql=sql)

    def _cleanup_temp_cert_files(self):
        for path in getattr(self, "_temp_cert_files", []):
            try:
                os.unlink(path)
            except OSError:
                pass
        if hasattr(self, "_temp_cert_files"):
            self._temp_cert_files = []

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None
        self._cleanup_temp_cert_files()
