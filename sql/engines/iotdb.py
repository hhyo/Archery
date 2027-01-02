# -*- coding: UTF-8 -*-
import logging
import re

import regex as safe_regex
import sqlparse
from iotdb.table_session import TableSession, TableSessionConfig
from iotdb.utils.IoTDBConstants import TSDataType

from common.config import SysConfig
from common.utils.timer import FuncTimer
from . import EngineBase
from .models import ResultSet, ReviewResult, ReviewSet
from sql.models import DataMaskingColumns, DataMaskingRules

logger = logging.getLogger("default")

CRITICAL_DDL_REGEX_MAX_LENGTH = 2048
CRITICAL_DDL_REGEX_TIMEOUT = 0.1

_IDENTIFIER_RE = re.compile(r'\s*(?:"((?:[^"]|"")*)"|([A-Za-z_][A-Za-z0-9_]*))')
_COLUMN_TYPE_NAMES = {data_type.name.upper() for data_type in TSDataType}


def _read_identifier(text):
    """读取一个 IoTDB 标识符，返回名称和剩余文本。"""
    match = _IDENTIFIER_RE.match(text)
    if not match:
        return None, text
    if match.group(1) is not None:
        return match.group(1).replace('""', '"'), text[match.end() :]
    return match.group(2), text[match.end() :]


def _read_name_parts(text, max_parts=2):
    """读取最多 max_parts 段、以点分隔的名称，返回名称列表和剩余文本。"""
    parts = []
    rest = text
    while len(parts) < max_parts:
        name, rest = _read_identifier(rest)
        if name is None:
            return None, text
        parts.append(name)
        if len(parts) >= max_parts:
            break
        stripped = rest.lstrip()
        if not stripped.startswith("."):
            return parts, rest
        rest = stripped[1:]
    if rest.lstrip().startswith("."):
        return None, text
    return parts, rest


def _consume_parenthesized(text):
    """消费以左括号开头的片段，返回括号内文本和剩余文本。"""
    text = text.lstrip()
    if not text.startswith("("):
        return None, text
    depth = 0
    quote = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[1:index], text[index + 1 :]
        index += 1
    return None, text


# 与 IoTDB RelationalSql.g4 的词法规则一致：字符串只认 '' 转义，双引号是标识符，
# 注释只有 -- 和 /* */。保留字取自语法的 token 定义减去 nonReserved。
_RESERVED_KEYWORDS = frozenset("""
    ACCOUNT AINODE AINODES AI_DEVICES ALTER AND AS ASOF BETWEEN BY CASE CAST
    CLUSTER_ID CONSTRAINT CREATE CROSS CUBE CURRENT_CATALOG CURRENT_DATABASE
    CURRENT_DATE CURRENT_PATH CURRENT_ROLE CURRENT_SCHEMA CURRENT_SQL_DIALECT
    CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER DATE_BIN DATE_BIN_GAPFILL
    DEALLOCATE DELETE DESCRIBE DISTINCT DROP ELSE END ESCAPE EXCEPT EXECUTE
    EXISTS EXTEND EXTRACT FALSE FILL FILL_GROUP FOR FROM FULL GROUP GROUPING
    HAVING IN INFERENCE INNER INSERT INTERSECT INTO IS JOIN JSON_ARRAY
    JSON_EXISTS JSON_OBJECT JSON_QUERY JSON_TABLE JSON_VALUE LEFT LIKE LIST
    LISTAGG LOADED LOCALTIME LOCALTIMESTAMP NATURAL NORMALIZE NOT NOW NULL ON
    OR ORDER OUTER PASSWORD PREPARE RECURSIVE RIGHT ROLLUP SELECT SKIP
    SQL_DIALECT TABLE THEN TIME_BOUND TIME_COLUMN TOLERANCE TREE TRIM TRUE
    UESCAPE UNION UNLOAD UNLOCK UNNEST USING VALUES WHEN WHERE WITH
    """.split())
# 取反引号、反斜杠、$ 等不在 IoTDB 语法里的字符会被拒绝，与 IoTDB 的解析结果保持一致。
_SYMBOLS = frozenset("()[]{},.;:+-*/%<>=!|&^~?")
_NUMBER_RE = re.compile(
    r"0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+"
    r"|(?:\d[\d_]*(?:\.\d[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?"
)
_DML_EXPRESSION_ATOMS = frozenset(
    {
        "NULL",
        "TRUE",
        "FALSE",
        "CURRENT_DATE",
        "CURRENT_TIME",
        "CURRENT_TIMESTAMP",
        "CURRENT_USER",
        "CURRENT_DATABASE",
        "CURRENT_CATALOG",
        "CURRENT_SCHEMA",
        "CURRENT_ROLE",
        "CURRENT_PATH",
        "CURRENT_SQL_DIALECT",
        "LOCALTIME",
        "LOCALTIMESTAMP",
        "NOW",
    }
)
_DML_EXPRESSION_OPERATORS = frozenset(
    {
        "AND",
        "OR",
        "NOT",
        "IS",
        "IN",
        "LIKE",
        "BETWEEN",
        "ESCAPE",
        "DISTINCT",
        "FROM",
        "AS",
    }
)
_DML_CLAUSE_KEYWORDS = frozenset(
    {
        "SELECT",
        "FROM",
        "WHERE",
        "GROUP",
        "HAVING",
        "ORDER",
        "WITH",
        "INSERT",
        "DELETE",
        "VALUES",
        "TABLE",
        "CREATE",
        "ALTER",
        "DROP",
        "JOIN",
        "ON",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "AS",
        "BY",
        "INTO",
        "FILL",
    }
)
_DML_QUERY_DANGLING_KEYWORDS = frozenset(
    {
        "SELECT",
        "FROM",
        "WHERE",
        "GROUP",
        "HAVING",
        "ORDER",
        "WITH",
        "INSERT",
        "DELETE",
        "VALUES",
        "TABLE",
        "CREATE",
        "ALTER",
        "DROP",
        "JOIN",
        "ON",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "WHEN",
        "THEN",
        "ELSE",
        "AS",
        "BY",
        "INTO",
        "FILL",
        "AND",
        "OR",
        "NOT",
        "IS",
        "IN",
        "LIKE",
        "BETWEEN",
        "ESCAPE",
        "DISTINCT",
    }
)
_DML_QUERY_SUFFIX_STARTERS = frozenset({"FILL", "ORDER", "LIMIT", "OFFSET", "TZ"})
_DML_QUERY_FINAL_SYMBOLS = frozenset({")", "*", "?"})
_DML_EXPRESSION_OPERATOR_SYMBOLS = frozenset("+-*/%=<>!|&^~.")
_DURATION_UNIT_PATTERN = (
    r"(?:millisecond|microsecond|nanosecond|month|minute|second|year|week|day|hour"
    r"|ms|us|ns|mo|y|w|d|h|m|s)"
)
_DML_DURATION_WORD_RE = re.compile(
    rf"^{_DURATION_UNIT_PATTERN}(?:\d+{_DURATION_UNIT_PATTERN})*$",
    re.I,
)


class _Token:
    __slots__ = ("kind", "value", "start", "end")

    def __init__(self, kind, value, start, end):
        self.kind = kind
        self.value = value
        self.start = start
        self.end = end


def _scan_string(sql, open_index):
    index = open_index + 1
    length = len(sql)
    while index < length:
        if sql[index] == "'":
            if index + 1 < length and sql[index + 1] == "'":
                index += 2
                continue
            return index + 1
        index += 1
    raise ValueError("字符串未闭合")


def _scan_quoted_identifier(sql, open_index):
    index = open_index + 1
    length = len(sql)
    parts = []
    while index < length:
        if sql[index] == '"':
            if index + 1 < length and sql[index + 1] == '"':
                parts.append('"')
                index += 2
                continue
            return index + 1, "".join(parts)
        parts.append(sql[index])
        index += 1
    raise ValueError("标识符未闭合")


def _lex_sql(sql):
    """按 IoTDB 词法切分 SQL，返回 (tokens, 去掉注释后的等长文本)。"""
    tokens = []
    chars = list(sql)
    length = len(sql)
    index = 0

    def hide(start, end):
        for position in range(start, end):
            if chars[position] not in "\r\n":
                chars[position] = " "

    while index < length:
        char = sql[index]
        if char in " \t\r\n\f\v":
            index += 1
            continue
        if sql.startswith("--", index):
            end = index + 2
            while end < length and sql[end] not in "\r\n":
                end += 1
            hide(index, end)
            index = end
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end < 0:
                raise ValueError("注释未闭合")
            hide(index, end + 2)
            index = end + 2
            continue
        if char == "'":
            end = _scan_string(sql, index)
            tokens.append(_Token("string", sql[index:end], index, end))
            index = end
            continue
        if char in "uU" and sql[index + 1 : index + 3] == "&'":
            end = _scan_string(sql, index + 2)
            tokens.append(_Token("string", sql[index:end], index, end))
            index = end
            continue
        if char in "xX" and index + 1 < length and sql[index + 1] == "'":
            close = sql.find("'", index + 2)
            if close < 0:
                raise ValueError("字符串未闭合")
            end = close + 1
            tokens.append(_Token("string", sql[index:end], index, end))
            index = end
            continue
        if char == '"':
            end, value = _scan_quoted_identifier(sql, index)
            tokens.append(_Token("ident", value, index, end))
            index = end
            continue
        if char == "`":
            raise ValueError("IoTDB 不支持反引号标识符")
        if char.isascii() and (char.isalpha() or char == "_"):
            end = index + 1
            while (
                end < length
                and sql[end].isascii()
                and (sql[end].isalnum() or sql[end] == "_")
            ):
                end += 1
            tokens.append(_Token("word", sql[index:end], index, end))
            index = end
            continue
        if char.isascii() and (
            char.isdigit()
            or (
                char == "."
                and index + 1 < length
                and sql[index + 1].isascii()
                and sql[index + 1].isdigit()
            )
        ):
            match = _NUMBER_RE.match(sql, index)
            end = match.end() if match else index + 1
            tokens.append(_Token("number", sql[index:end], index, end))
            index = end
            continue
        if char in _SYMBOLS:
            tokens.append(_Token("symbol", char, index, index + 1))
            index += 1
            continue
        raise ValueError(f"无法解析 SQL 片段：{char}")
    return tokens, "".join(chars)


def _consume_string_literal(text, quote="'"):
    """消费一个带引号的字符串，返回值和剩余文本；格式错误时返回 (None, text)。"""
    text = text.lstrip()
    if not text.startswith(quote):
        return None, text
    value = []
    index = 1
    while index < len(text):
        char = text[index]
        if char == quote:
            if index + 1 < len(text) and text[index + 1] == quote:
                value.append(quote)
                index += 2
                continue
            return "".join(value), text[index + 1 :]
        if char == "\\" and index + 1 < len(text):
            value.append(text[index + 1])
            index += 2
            continue
        value.append(char)
        index += 1
    return None, text


def _split_top_level(text, separator=","):
    """按顶层分隔符拆分文本，忽略引号和括号内的分隔符。"""
    parts = []
    start = 0
    depth = 0
    quote = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        elif char == separator and depth == 0:
            parts.append(text[start:index])
            start = index + 1
        index += 1
    if quote is not None or depth != 0:
        return None
    parts.append(text[start:])
    return parts


def _consume_scalar_value(text):
    text = text.lstrip()
    if text and text[0] in ("'", '"'):
        return _consume_string_literal(text, text[0])
    match = re.match(r"[A-Za-z0-9_.+\-]+", text)
    if not match:
        return None, text
    return match.group(0), text[match.end() :]


def _consume_comment_value(text, allow_null=False):
    text = text.lstrip()
    if allow_null:
        match = re.match(r"^null\b", text, re.I)
        if match:
            return text[match.end() :]
    value, rest = _consume_string_literal(text, "'")
    if value is None:
        return None
    return rest


def _consume_charset_clause(text, allow_default=False):
    rest = text.lstrip()
    default_seen = False
    if allow_default:
        match = re.match(r"^default\b", rest, re.I)
        if match:
            default_seen = True
            rest = rest[match.end() :].lstrip()
    match = re.match(r"^(?:character\s+set|char\s+set|charset)\b", rest, re.I)
    if not match:
        return None if default_seen else rest
    rest = rest[match.end() :].lstrip()
    if rest.startswith("="):
        rest = rest[1:].lstrip()
    value, rest = _consume_scalar_value(rest)
    if value is None:
        return None
    return rest


def _consume_comment_clause(text):
    rest = text.lstrip()
    match = re.match(r"^comment\b", rest, re.I)
    if not match:
        return rest
    return _consume_comment_value(rest[match.end() :], allow_null=False)


def _consume_column_definition(text):
    column_name, rest = _read_identifier(text)
    if column_name is None:
        return None
    rest = rest.lstrip()
    category = re.match(r"^(?:tag|attribute|time)\b", rest, re.I)
    if category:
        rest = rest[category.end() :]
    else:
        type_name, rest = _read_identifier(rest)
        if type_name is None or type_name.upper() not in _COLUMN_TYPE_NAMES:
            return None
        rest = rest.lstrip()
        category = re.match(r"^(?:tag|attribute|time|field)\b", rest, re.I)
        if category:
            rest = rest[category.end() :]
    rest = _consume_charset_clause(rest)
    if rest is None:
        return None
    return _consume_comment_clause(rest)


def _consume_property_assignment(text):
    property_name, rest = _read_identifier(text)
    if property_name is None:
        return None
    rest = rest.lstrip()
    if not rest.startswith("="):
        return None
    value, rest = _consume_scalar_value(rest[1:])
    if value is None:
        return None
    return rest


def _validate_column_definitions(text):
    if not text.strip():
        return True
    definitions = _split_top_level(text)
    if definitions is None:
        return False
    for definition in definitions:
        definition = definition.strip()
        if not definition:
            return False
        rest = _consume_column_definition(definition)
        if rest is None or rest.strip():
            return False
    return True


def _validate_property_assignments(text):
    if not text.strip():
        return False
    assignments = _split_top_level(text)
    if assignments is None:
        return False
    for assignment in assignments:
        assignment = assignment.strip()
        if not assignment:
            return False
        rest = _consume_property_assignment(assignment)
        if rest is None or rest.strip():
            return False
    return True


def _validate_table_options(text):
    rest = _consume_charset_clause(text, allow_default=True)
    if rest is None:
        return False
    rest = _consume_comment_clause(rest)
    if rest is None:
        return False
    rest = rest.lstrip()
    with_match = re.match(r"^with\b", rest, re.I)
    if with_match:
        properties, rest = _consume_parenthesized(rest[with_match.end() :])
        if properties is None or not _validate_property_assignments(properties):
            return False
    return not rest.strip()


class IoTDBEngine(EngineBase):
    """Apache IoTDB engine using the Table model."""

    test_query = "SHOW DATABASES"
    name = "IoTDB"
    info = "Apache IoTDB engine (Table model)"
    support_data_masking = True
    # 工单语句逐条执行、逐条生效；中途失败时，此前已执行的语句不会回滚。
    commits_each_statement = True

    _DEFAULT_FETCH_SIZE = 5000
    _CONNECTION_TIMEOUT_MS = 10000
    _SYSTEM_DATABASES = {"information_schema", "__internal"}
    _SELECT_RE = re.compile(r"^select\b", re.I)
    _SHOW_DATABASES_RE = re.compile(r"^show\s+databases$", re.I)
    # 首版只开放能确定库权限和脱敏来源的查询写法，出现这些关键字直接拒绝。
    _UNSUPPORTED_KEYWORDS = {
        "WITH": "WITH/CTE",
        "TABLE": "TABLE 写法",
        "VALUES": "VALUES",
        "UNION": "集合查询",
        "EXCEPT": "集合查询",
        "INTERSECT": "集合查询",
        "MATCH_RECOGNIZE": "MATCH_RECOGNIZE",
        "USING": "JOIN ... USING",
        "NATURAL": "NATURAL JOIN",
        "ASOF": "ASOF JOIN",
    }
    _JOIN_WORDS = {"JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "OUTER"}
    _JOIN_FORMS = {
        ("JOIN",),
        ("INNER", "JOIN"),
        ("LEFT", "JOIN"),
        ("LEFT", "OUTER", "JOIN"),
        ("RIGHT", "JOIN"),
        ("RIGHT", "OUTER", "JOIN"),
        ("FULL", "JOIN"),
        ("FULL", "OUTER", "JOIN"),
        ("CROSS", "JOIN"),
    }
    # SHOW DEVICES 会返回 TAG/ATTRIBUTE 值，必须与 SELECT 一样进入列脱敏。
    _MASKABLE_SQL_RE = re.compile(r"^(?:select|show\s+devices)\b", re.I)
    _QUERY_SQL_RE = re.compile(r"^(?:select|show|desc|describe|explain|with)\b", re.I)
    _DDL_SQL_RE = re.compile(r"^(?:create|alter|drop|comment)\b", re.I)
    _LIMIT_ALL_RE = re.compile(r"\blimit\s+(all)\s*$", re.I)
    _LIMIT_ALL_OFFSET_RE = re.compile(r"\blimit\s+(all)\s+offset\s+(\d+)\s*$", re.I)
    _OFFSET_LIMIT_ALL_RE = re.compile(r"\boffset\s+(\d+)\s+limit\s+(all)\s*$", re.I)
    _LIMIT_N_RE = re.compile(r"\blimit\s+(\d+)\s*$", re.I)
    _LIMIT_OFFSET_RE = re.compile(r"\blimit\s+(\d+)\s+offset\s+(\d+)\s*$", re.I)
    _OFFSET_LIMIT_RE = re.compile(r"\boffset\s+(\d+)\s+limit\s+(\d+)\s*$", re.I)

    def __init__(self, instance=None):
        super().__init__(instance=instance)
        self._connected_db_name = None
        self.config = SysConfig()

    def _node_url(self):
        host = self.host or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{host}:{self.port}"

    def get_connection(self, db_name=None):
        target_db = db_name or None
        if self.conn:
            if self._connected_db_name == target_db:
                return self.conn
            self.close()
        config = TableSessionConfig(
            node_urls=[self._node_url()],
            username=self.user,
            password=self.password,
            database=target_db,
            fetch_size=self._DEFAULT_FETCH_SIZE,
            connection_timeout_in_ms=self._CONNECTION_TIMEOUT_MS,
        )
        self.conn = TableSession(config)
        self._connected_db_name = target_db
        return self.conn

    def close(self):
        conn, self.conn = self.conn, None
        self._connected_db_name = None
        if conn:
            try:
                conn.close()
            except Exception as e:
                logger.warning(f"IoTDB关闭连接报错，错误信息{e}")

    @staticmethod
    def _quote_identifier(value):
        return '"' + str(value).replace('"', '""') + '"'

    @staticmethod
    def _field_value(field):
        if field is None or field.is_null():
            return None
        data_type = field.get_data_type()
        if data_type == TSDataType.BOOLEAN:
            return bool(field.get_bool_value())
        if data_type == TSDataType.INT32:
            return int(field.get_int_value())
        if data_type == TSDataType.INT64:
            return int(field.get_long_value())
        if data_type == TSDataType.FLOAT:
            return float(field.get_float_value())
        if data_type == TSDataType.DOUBLE:
            return float(field.get_double_value())
        if data_type == TSDataType.TIMESTAMP:
            # Keep the server precision and timezone offset for every renderer.
            return field.get_string_value()
        if data_type == TSDataType.DATE:
            return field.get_date_value()
        if data_type == TSDataType.BLOB:
            value = field.get_binary_value()
            return f"0x{value.hex()}" if value is not None else None
        # TEXT and STRING are returned as JSON-safe strings.
        return field.get_string_value()

    def _row_to_tuple(self, row):
        return tuple(self._field_value(field) for field in row.get_fields() or [])

    def _read_only_statement(self, sql, db_name=None):
        try:
            tokens, cleaned = _lex_sql(sql or "")
        except ValueError as e:
            return "", f"SQL解析失败：{e}"
        statement_tokens = []
        for token in tokens:
            if token.kind == "symbol" and token.value == ";":
                if statement_tokens:
                    break
                continue
            statement_tokens.append(token)
        if not statement_tokens:
            return "", "没有有效的SQL语句"
        statement = cleaned[
            statement_tokens[0].start : statement_tokens[-1].end
        ].strip()
        if not self._is_read_only_tokens(statement_tokens):
            return "", (
                "仅支持 SELECT、DESC/DESCRIBE 当前库的表、SHOW DATABASES、"
                "SHOW TABLES、SHOW DEVICES FROM 只读查询！"
            )
        if self._references_system_database(statement_tokens, db_name):
            return "", "不支持查询 IoTDB 系统库！"
        try:
            self._parse_statement(statement_tokens)
        except ValueError as e:
            return "", f"不支持的查询写法：{e}"
        return statement, ""

    # 只开放查询页实际用到的元数据命令。SHOW CLUSTER、SHOW QUERIES、SHOW REGIONS 等
    # 是管理员查看运行信息的命令，不属于普通查询。SHOW TABLES 和 DESC 只作用于当前
    # 选择的库，避免绕过按库授权查看其他库的结构。
    def _is_read_only_tokens(self, tokens):
        head = tokens[0]
        if self._is_word(head, "SELECT"):
            return True
        if self._is_word(head, "DESC") or self._is_word(head, "DESCRIBE"):
            return len(tokens) == 2 and self._is_name(tokens[1])
        if not self._is_word(head, "SHOW"):
            return False
        if len(tokens) == 2:
            return self._is_word(tokens[1], "DATABASES") or self._is_word(
                tokens[1], "TABLES"
            )
        return (
            len(tokens) >= 4
            and self._is_word(tokens[1], "DEVICES")
            and self._is_word(tokens[2], "FROM")
        )

    def _references_system_database(self, tokens, db_name):
        # information_schema 中的 queries、regions、configurations 等表与运维类
        # SHOW 返回相同的运行信息，普通查询同样不开放。
        if db_name and str(db_name).lower() in self._SYSTEM_DATABASES:
            return True
        for index, token in enumerate(tokens):
            if not (
                self._is_name(token) and self._name(token) in self._SYSTEM_DATABASES
            ):
                continue
            if (
                index + 1 < len(tokens)
                and tokens[index + 1].kind == "symbol"
                and tokens[index + 1].value == "."
            ):
                return True
            # DDL 直接指定库名时没有点号，例如 DROP DATABASE information_schema。
            # 允许 IF EXISTS / IF NOT EXISTS 这几类语法词出现在 DATABASE 与库名之间。
            for previous in range(index - 1, max(index - 5, -1), -1):
                previous_token = tokens[previous]
                if self._is_word(previous_token, "DATABASE"):
                    return True
                if not (
                    self._is_word(previous_token, "IF")
                    or self._is_word(previous_token, "NOT")
                    or self._is_word(previous_token, "EXISTS")
                ):
                    break
        return False

    def _write_system_database_error(self, statement, db_name):
        try:
            tokens, _ = _lex_sql(statement)
        except ValueError as e:
            return f"SQL解析失败：{e}"
        if self._references_system_database(tokens, db_name):
            return "不支持写入 IoTDB 系统库！"
        return ""

    def _dml_token_stream(self, text):
        try:
            tokens, _ = _lex_sql(text)
            pairs = self._paren_pairs(tokens)
        except ValueError as e:
            return None, None, f"SQL解析失败：{e}"
        return tokens, pairs, ""

    def _dml_name_chain_end(self, tokens, start, end):
        if start >= end or not self._is_name(tokens[start]):
            return start
        index = start + 1
        while (
            index + 1 < end
            and self._is_symbol(tokens[index], ".")
            and self._is_name(tokens[index + 1])
        ):
            index += 2
        return index

    def _dml_identifier_list_error(self, tokens, start, end):
        if start >= end:
            return "列名列表为空"
        expect_name = True
        for index in range(start, end):
            token = tokens[index]
            if expect_name:
                if not self._is_name(token):
                    return "列名列表语法不正确"
                expect_name = False
            else:
                if not self._is_symbol(token, ","):
                    return "列名列表语法不正确"
                expect_name = True
        if expect_name:
            return "列名列表语法不正确"
        return ""

    def _dml_top_level_word_indexes(self, tokens, pairs, keyword):
        indexes = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if self._is_symbol(token, "("):
                index = pairs[index] + 1
                continue
            if self._is_word(token, keyword):
                indexes.append(index)
            index += 1
        return indexes

    def _dml_top_level_csv_segments(self, tokens, pairs, start, end):
        segments = []
        segment_start = start
        index = start
        while index < end:
            if self._is_symbol(tokens[index], "("):
                index = pairs[index] + 1
                continue
            if self._is_symbol(tokens[index], ","):
                segments.append((segment_start, index))
                segment_start = index + 1
            index += 1
        segments.append((segment_start, end))
        return segments

    @staticmethod
    def _dml_time_tail_end(tokens, start, end, hour_in_token):
        index = start
        if not hour_in_token:
            if index >= end or tokens[index].kind != "number":
                return None
            index += 1
        for _ in range(2):
            if (
                index + 1 >= end
                or tokens[index].kind != "symbol"
                or tokens[index].value != ":"
                or tokens[index + 1].kind != "number"
            ):
                return None
            index += 2
        return index

    def _dml_datetime_time_end(self, tokens, index, end):
        i = index
        if (
            i < end
            and tokens[i].kind == "word"
            and re.fullmatch(r"[Tt]\d{1,2}", tokens[i].value)
        ):
            time_end = self._dml_time_tail_end(tokens, i + 1, end, True)
            if time_end is None:
                return None
            i = time_end
        elif (
            i + 1 < end
            and tokens[i].kind == "word"
            and tokens[i].value.upper() == "T"
            and tokens[i + 1].kind == "number"
        ):
            time_end = self._dml_time_tail_end(tokens, i + 1, end, False)
            if time_end is None:
                return None
            i = time_end
        elif i < end and tokens[i].kind == "number":
            time_end = self._dml_time_tail_end(tokens, i, end, False)
            if time_end is None:
                return None
            i = time_end
        else:
            return None
        # datetime 可选时区偏移：+08:00 / -05:00。
        if (
            i + 3 < end
            and tokens[i].kind == "symbol"
            and tokens[i].value in ("+", "-")
            and tokens[i + 1].kind == "number"
            and tokens[i + 2].kind == "symbol"
            and tokens[i + 2].value == ":"
            and tokens[i + 3].kind == "number"
        ):
            i += 4
        return i

    def _dml_datetime_end(self, tokens, index, end):
        if index >= end or tokens[index].kind != "number":
            return index
        i = index
        if (
            i + 4 < end
            and tokens[i + 1].kind == "symbol"
            and tokens[i + 1].value in ("-", "/")
            and tokens[i + 2].kind == "number"
            and tokens[i + 3].kind == "symbol"
            and tokens[i + 3].value == tokens[i + 1].value
            and tokens[i + 4].kind == "number"
        ):
            i += 5
        elif (
            i + 1 < end
            and re.fullmatch(r"\d+\.\d+", tokens[i].value)
            and tokens[i + 1].kind == "number"
            and re.fullmatch(r"\.\d+", tokens[i + 1].value)
        ):
            i += 2
        else:
            return index
        time_end = self._dml_datetime_time_end(tokens, i, end)
        return time_end if time_end is not None else i

    def _dml_duration_end(self, tokens, index, end):
        if index + 1 >= end or tokens[index].kind != "number":
            return index
        next_token = tokens[index + 1]
        if next_token.kind != "word" or not _DML_DURATION_WORD_RE.fullmatch(
            next_token.value
        ):
            return index
        i = index + 2
        while (
            i + 1 < end
            and tokens[i].kind == "number"
            and tokens[i + 1].kind == "word"
            and _DML_DURATION_WORD_RE.fullmatch(tokens[i + 1].value)
        ):
            i += 2
        return i

    def _dml_case_end(self, tokens, pairs, start, end):
        depth = 0
        index = start
        while index < end:
            token = tokens[index]
            if self._is_symbol(token, "("):
                close = pairs[index]
                if close >= end:
                    return None
                index = close + 1
                continue
            if self._is_word(token, "CASE"):
                depth += 1
            elif self._is_word(token, "END"):
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return None

    def _dml_expression_error(self, tokens, pairs, start, end):
        """检查 DML 表达式的基本结构，不解析完整表达式语义。

        函数调用、括号、CASE、日期时间和 duration 作为一个操作数处理；
        重点是识别不完整表达式和尾部多余内容。
        """
        if start >= end:
            return "表达式不完整"
        index = start
        operand_count = 0
        previous_operand = False
        while index < end:
            token = tokens[index]
            kind = None
            prefix_operator = False
            next_index = None

            if self._is_word(token, "CASE"):
                case_end = self._dml_case_end(tokens, pairs, index, end)
                if case_end is None:
                    return "CASE 表达式不完整"
                next_index, kind = case_end, "operand"
            elif self._is_symbol(token, "("):
                close = pairs[index]
                if close >= end or close == index + 1:
                    return "括号表达式不完整"
                next_index, kind = close + 1, "operand"
            elif token.kind == "word":
                upper = token.value.upper()
                if previous_operand and upper in ("OVER", "FILTER"):
                    # OVER/FILTER 不是保留字，只有跟在表达式后才按窗口/聚合
                    # 修饰符处理；作为列名时仍按普通标识符解析。
                    kind, next_index = "operator", index + 1
                elif upper in _DML_EXPRESSION_OPERATORS:
                    kind, next_index = "operator", index + 1
                    prefix_operator = upper == "NOT"
                elif (
                    index + 1 < end
                    and self._is_symbol(tokens[index + 1], "(")
                    and upper not in _DML_CLAUSE_KEYWORDS
                ):
                    close = pairs[index + 1]
                    if close >= end:
                        return "函数调用括号不完整"
                    next_index, kind = close + 1, "operand"
                elif upper in _DML_EXPRESSION_ATOMS:
                    next_index, kind = index + 1, "operand"
                elif upper in _DML_CLAUSE_KEYWORDS:
                    return "表达式不完整"
                elif self._is_name(token):
                    next_index = self._dml_name_chain_end(tokens, index, end)
                    if next_index < end and self._is_symbol(tokens[next_index], "("):
                        close = pairs[next_index]
                        if close >= end:
                            return "函数调用括号不完整"
                        next_index = close + 1
                    kind = "operand"
                else:
                    kind, next_index = "operator", index + 1
            elif token.kind == "ident":
                next_index = self._dml_name_chain_end(tokens, index, end)
                if next_index < end and self._is_symbol(tokens[next_index], "("):
                    close = pairs[next_index]
                    if close >= end:
                        return "函数调用括号不完整"
                    next_index = close + 1
                kind = "operand"
            elif token.kind == "number":
                next_index = self._dml_datetime_end(tokens, index, end)
                if next_index == index:
                    next_index = self._dml_duration_end(tokens, index, end)
                if next_index == index:
                    next_index = index + 1
                kind = "operand"
            elif token.kind == "string":
                next_index, kind = index + 1, "operand"
            elif self._is_symbol(token, "?"):
                next_index, kind = index + 1, "operand"
            elif (
                token.kind == "symbol"
                and token.value in _DML_EXPRESSION_OPERATOR_SYMBOLS
            ):
                kind, next_index = "operator", index + 1
                prefix_operator = token.value in ("+", "-", "!", "~")
            else:
                return "表达式不完整"

            if kind == "operand":
                if previous_operand:
                    return "表达式不完整"
                previous_operand = True
                operand_count += 1
            else:
                if operand_count == 0 and not prefix_operator:
                    return "表达式不完整"
                previous_operand = False
            index = next_index

        if operand_count == 0 or not previous_operand:
            return "表达式不完整"
        return ""

    def _dml_query_end_error(self, tokens, end):
        if end == 0:
            return "查询语句不完整"
        last = tokens[end - 1]
        if last.kind == "word" and last.value.upper() in _DML_QUERY_DANGLING_KEYWORDS:
            return "查询语句不完整"
        if last.kind == "symbol" and last.value not in _DML_QUERY_FINAL_SYMBOLS:
            return "查询语句不完整"
        return ""

    def _dml_values_error(self, tokens, pairs, start, end):
        if start >= end:
            return "VALUES 后缺少值"
        for item_start, item_end in self._dml_top_level_csv_segments(
            tokens, pairs, start, end
        ):
            if item_start >= item_end:
                return "VALUES 后缺少值"
            if self._dml_expression_error(tokens, pairs, item_start, item_end):
                return "VALUES 语法不正确"
        return ""

    def _dml_insert_source_error(self, tokens, pairs, start, end):
        if start >= end:
            return "INSERT INTO 语法不正确"
        first = tokens[start]
        if self._is_word(first, "SELECT") or self._is_word(first, "WITH"):
            if start + 1 >= end:
                return "INSERT INTO 语法不正确"
            if self._is_word(first, "SELECT"):
                projection_index = start + 1
                while projection_index < end and (
                    self._is_word(tokens[projection_index], "DISTINCT")
                ):
                    projection_index += 1
                if projection_index >= end or (
                    tokens[projection_index].kind == "word"
                    and tokens[projection_index].value.upper() in _DML_CLAUSE_KEYWORDS
                ):
                    return "INSERT INTO 语法不正确"
            return self._dml_query_end_error(tokens, end)
        if self._is_word(first, "VALUES"):
            return self._dml_values_error(tokens, pairs, start + 1, end)
        if self._is_word(first, "TABLE"):
            name_end = self._dml_name_chain_end(tokens, start + 1, end)
            if name_end == start + 1:
                return "INSERT INTO 语法不正确"
            if name_end < end:
                suffix = tokens[name_end]
                if not (
                    suffix.kind == "word"
                    and suffix.value.upper() in _DML_QUERY_SUFFIX_STARTERS
                ):
                    return "INSERT INTO 语法不正确"
                return self._dml_query_end_error(tokens, end)
            return ""
        if self._is_symbol(first, "("):
            close = pairs[start]
            if close >= end:
                return "INSERT INTO 语法不正确"
            inner_error = self._dml_insert_source_error(tokens, pairs, start + 1, close)
            if inner_error:
                return inner_error
            if close + 1 < end:
                suffix = tokens[close + 1]
                if not (
                    suffix.kind == "word"
                    and suffix.value.upper() in _DML_QUERY_SUFFIX_STARTERS
                ):
                    return "INSERT INTO 语法不正确"
                return self._dml_query_end_error(tokens, end)
            return ""
        return "INSERT INTO 语法不正确"

    def _dml_insert_tail_error(self, rest):
        """检查 INSERT 的列名列表、数据来源和尾部基本结构。"""
        tokens, pairs, error = self._dml_token_stream(rest)
        if error:
            return error
        if not tokens:
            return "INSERT INTO 语法不正确"
        source_start = 0
        if self._is_symbol(tokens[0], "("):
            close = pairs[0]
            if not self._dml_identifier_list_error(tokens, 1, close):
                source_start = close + 1
                if source_start >= len(tokens):
                    return "INSERT INTO 语法不正确"
        return self._dml_insert_source_error(tokens, pairs, source_start, len(tokens))

    def _dml_update_tail_error(self, rest):
        """检查 UPDATE 的 SET 赋值列表、可选 WHERE 和尾部基本结构。"""
        tokens, pairs, error = self._dml_token_stream(rest)
        if error:
            return error
        if not tokens or not self._is_word(tokens[0], "SET"):
            return "UPDATE 语法不正确"
        where_indexes = self._dml_top_level_word_indexes(tokens, pairs, "WHERE")
        if len(where_indexes) > 1:
            return "UPDATE 语法不正确"
        assignment_end = where_indexes[0] if where_indexes else len(tokens)
        if assignment_end <= 1:
            return "UPDATE 语法不正确"
        for start, end in self._dml_top_level_csv_segments(
            tokens, pairs, 1, assignment_end
        ):
            if (
                start >= end
                or not self._is_name(tokens[start])
                or start + 1 >= end
                or not self._is_symbol(tokens[start + 1], "=")
            ):
                return "UPDATE 语法不正确"
            if self._dml_expression_error(tokens, pairs, start + 2, end):
                return "UPDATE 语法不正确"
        if where_indexes:
            where_start = where_indexes[0] + 1
            if where_start >= len(tokens):
                return "UPDATE 语法不正确"
            if self._dml_expression_error(tokens, pairs, where_start, len(tokens)):
                return "UPDATE 语法不正确"
        return ""

    def _dml_delete_tail_error(self, rest):
        """检查 DELETE 的可选 WHERE 和条件尾部基本结构。"""
        tokens, pairs, error = self._dml_token_stream(rest)
        if error:
            return error
        if not tokens:
            return ""
        if not self._is_word(tokens[0], "WHERE"):
            return "DELETE 语法不正确"
        if len(self._dml_top_level_word_indexes(tokens, pairs, "WHERE")) > 1:
            return "DELETE 语法不正确"
        if len(tokens) < 2:
            return "DELETE 语法不正确"
        if self._dml_expression_error(tokens, pairs, 1, len(tokens)):
            return "DELETE 语法不正确"
        return ""

    def query_check(self, db_name=None, sql=""):
        result = {"msg": "", "bad_query": False, "filtered_sql": sql, "has_star": False}
        statement, error = self._read_only_statement(sql, db_name=db_name)
        if error:
            result["bad_query"] = True
            result["msg"] = error
            return result
        result["filtered_sql"] = statement
        if "*" in statement:
            result["has_star"] = True
            result["msg"] = "SQL语句中含有 * "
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
        """执行只读查询，返回 ResultSet。"""
        result_set = ResultSet(full_sql=sql)
        try:
            statement, error = self._read_only_statement(sql, db_name=db_name)
            if error:
                result_set.error = error
                return result_set
            result_set.full_sql = statement
            conn = self.get_connection(db_name=db_name)
            timeout_in_ms = int(kwargs.get("max_execution_time") or 0)
            with conn.execute_query_statement(
                statement, timeout_in_ms=timeout_in_ms
            ) as data_set:
                result_set.column_list = list(data_set.get_column_names() or [])
                rows = []
                max_rows = max(int(limit_num or 0), 0)
                while data_set.has_next():
                    row = data_set.next()
                    if row is None:
                        break
                    rows.append(self._row_to_tuple(row))
                    if max_rows and len(rows) >= max_rows:
                        break
                result_set.rows = rows
                result_set.affected_rows = len(rows)
        except Exception as e:
            logger.warning(f"IoTDB语句执行报错，语句：{sql}，错误信息{e}")
            result_set.error = str(e)
        finally:
            if close_conn:
                self.close()
        return result_set

    def filter_sql(self, sql="", limit_num=0):
        statement, error = self._read_only_statement(sql)
        if error:
            return sql.strip()
        if not self._SELECT_RE.match(statement):
            return f"{statement};"
        limit_num = int(limit_num or 0)
        if limit_num <= 0:
            return f"{statement};"

        for pattern, limit_group in (
            (self._LIMIT_ALL_OFFSET_RE, 1),
            (self._OFFSET_LIMIT_ALL_RE, 2),
            (self._LIMIT_ALL_RE, 1),
        ):
            match = pattern.search(statement)
            if match:
                statement = self._replace_limit_value(
                    statement, match, limit_group, limit_num
                )
                return f"{statement};"

        patterns = (
            (self._LIMIT_N_RE, 1),
            (self._LIMIT_OFFSET_RE, 1),
            (self._OFFSET_LIMIT_RE, 2),
        )
        for pattern, limit_group in patterns:
            match = pattern.search(statement)
            if match:
                limit = min(int(match.group(limit_group)), limit_num)
                statement = self._replace_limit_value(
                    statement, match, limit_group, limit
                )
                return f"{statement};"
        return f"{statement} LIMIT {limit_num};"

    @staticmethod
    def _replace_limit_value(statement, match, group, value):
        return (
            statement[: match.start(group)] + str(value) + statement[match.end(group) :]
        )

    @staticmethod
    def _is_word(token, keyword):
        return token.kind == "word" and token.value.upper() == keyword

    @staticmethod
    def _is_name(token):
        return token.kind == "ident" or (
            token.kind == "word" and token.value.upper() not in _RESERVED_KEYWORDS
        )

    @staticmethod
    def _name(token):
        return token.value.lower()

    @staticmethod
    def _lex_tokens(statement):
        return _lex_sql(statement)[0]

    @staticmethod
    def _paren_pairs(tokens):
        pairs, stack = {}, []
        for index, token in enumerate(tokens):
            if token.kind != "symbol":
                continue
            if token.value == "(":
                stack.append(index)
            elif token.value == ")":
                if not stack:
                    raise ValueError("SQL 括号不匹配")
                pairs[stack.pop()] = index
        if stack:
            raise ValueError("SQL 括号不匹配")
        return pairs

    @staticmethod
    def _is_symbol(token, value):
        return token.kind == "symbol" and token.value == value

    def _check_supported_keywords(self, tokens):
        for index, token in enumerate(tokens):
            if token.kind != "word":
                continue
            label = self._UNSUPPORTED_KEYWORDS.get(token.value.upper())
            if label:
                raise ValueError(f"不支持 {label}")
            # COLUMNS(...) 按正则展开为实际列，无法从投影确定输出列来源；COLUMNS
            # 是非保留字，只拒绝函数调用形式，不影响名为 columns 的列或别名。
            if (
                token.value.upper() == "COLUMNS"
                and index + 1 < len(tokens)
                and self._is_symbol(tokens[index + 1], "(")
            ):
                raise ValueError("不支持 COLUMNS(...)")

    def _parse_statement(self, tokens):
        """按首版白名单解析 SELECT 和 SHOW DEVICES，其他元数据命令返回 None。"""
        if not tokens:
            raise ValueError("没有有效的SQL语句")
        self._check_supported_keywords(tokens)
        pairs = self._paren_pairs(tokens)
        if self._is_word(tokens[0], "SELECT"):
            return self._parse_select(tokens, 0, len(tokens), pairs, nested=False)
        if self._is_word(tokens[0], "SHOW") and len(tokens) > 1:
            if self._is_word(tokens[1], "DEVICES"):
                return self._parse_show_devices(tokens, pairs)
        return None

    def _parse_show_devices(self, tokens, pairs):
        query = {"items": [], "sources": [], "subqueries": []}
        index = self._parse_table_ref(tokens, 3, len(tokens), query)
        if index < len(tokens) and not self._is_clause_start(
            tokens, index, len(tokens)
        ):
            raise ValueError(f"无法识别的写法：{tokens[index].value}")
        self._scan_expression(tokens, index, len(tokens), pairs, query, False)
        return query

    def _parse_select(self, tokens, start, end, pairs, nested):
        query = {"items": [], "sources": [], "subqueries": []}
        index = start + 1
        while index < end and (
            self._is_word(tokens[index], "DISTINCT")
            or self._is_word(tokens[index], "ALL")
        ):
            index += 1
        projection_start = item_start = index
        while index < end and not self._is_word(tokens[index], "FROM"):
            if self._is_symbol(tokens[index], "("):
                index = pairs[index] + 1
                continue
            if self._is_symbol(tokens[index], ","):
                query["items"].append((item_start, index))
                item_start = index + 1
            index += 1
        query["items"].append((item_start, index))
        if any(item_start >= item_end for item_start, item_end in query["items"]):
            raise ValueError("投影不完整")
        if any(
            self._has_wildcard_alias_list(tokens, item_start, item_end)
            for item_start, item_end in query["items"]
        ):
            raise ValueError("不支持通配符列的别名列表")
        if index >= end:
            raise ValueError("查询必须包含 FROM")
        self._scan_expression(tokens, projection_start, index, pairs, query, False)
        index = self._parse_from(tokens, index + 1, end, pairs, query, nested)
        self._parse_clauses(tokens, index, end, pairs, query, nested)
        return query

    def _parse_from(self, tokens, index, end, pairs, query, nested):
        index = self._parse_table_ref(tokens, index, end, query)
        while index < end:
            if self._is_clause_start(tokens, index, end):
                break
            if self._is_symbol(tokens[index], ","):
                if nested:
                    raise ValueError("子查询只能引用一张表")
                index = self._parse_table_ref(tokens, index + 1, end, query)
                continue
            join_end = self._join_end(tokens, index, end)
            if join_end is None:
                raise ValueError(f"无法识别的写法：{tokens[index].value}")
            if nested:
                raise ValueError("子查询不能使用 JOIN")
            cross = self._is_word(tokens[index], "CROSS")
            index = self._parse_table_ref(tokens, join_end, end, query)
            if cross:
                continue
            if not (index < end and self._is_word(tokens[index], "ON")):
                raise ValueError("JOIN 必须使用 ON 条件")
            index += 1
            condition_start = index
            while index < end and not (
                self._is_symbol(tokens[index], ",")
                or self._join_end(tokens, index, end) is not None
                or self._is_clause_start(tokens, index, end)
            ):
                if self._is_symbol(tokens[index], "("):
                    index = pairs[index] + 1
                    continue
                index += 1
            if condition_start == index:
                raise ValueError("JOIN 条件为空")
            self._scan_expression(tokens, condition_start, index, pairs, query, False)
        return index

    def _join_end(self, tokens, index, end):
        """返回 JOIN 关键字之后的位置；不是 JOIN 时返回 None。"""
        words = []
        cursor = index
        while cursor < end and tokens[cursor].kind == "word" and len(words) < 3:
            words.append(tokens[cursor].value.upper())
            if words[-1] == "JOIN":
                break
            cursor += 1
        if not words or words[0] not in self._JOIN_WORDS:
            return None
        if tuple(words) not in self._JOIN_FORMS:
            raise ValueError(
                "仅支持 [INNER|LEFT|RIGHT|FULL] [OUTER] JOIN 和 CROSS JOIN"
            )
        return index + len(words)

    def _parse_table_ref(self, tokens, index, end, query):
        parts = self._read_name_chain(tokens, index, end)
        if not parts:
            raise ValueError("FROM/JOIN 只能直接引用表名或 库.表")
        if len(parts) > 2:
            raise ValueError("表名只能写成 表 或 库.表")
        index += len(parts) * 2 - 1
        if index < end and self._is_symbol(tokens[index], "("):
            raise ValueError("不支持表函数")
        alias = None
        if index < end and self._is_word(tokens[index], "AS"):
            index += 1
            if not (index < end and self._is_name(tokens[index])):
                raise ValueError("表别名无效")
            alias = self._name(tokens[index])
            index += 1
        elif (
            index < end
            and self._is_name(tokens[index])
            and not self._is_clause_start(tokens, index, end)
        ):
            alias = self._name(tokens[index])
            index += 1
        if index < end and self._is_symbol(tokens[index], "("):
            raise ValueError("不支持列别名列表")
        query["sources"].append(
            {
                "db": parts[0] if len(parts) == 2 else None,
                "table": parts[-1],
                "alias": alias or parts[-1],
                "explicit": alias is not None,
            }
        )
        return index

    def _is_row_count_start(self, tokens, index, end):
        if index >= end:
            return False
        following = tokens[index]
        return (
            following.kind == "number"
            or self._is_word(following, "ALL")
            or self._is_symbol(following, "?")
        )

    def _is_clause_start(self, tokens, index, end, in_clauses=False):
        token = tokens[index]
        if token.kind != "word":
            return False
        keyword = token.value.upper()
        if keyword in ("WHERE", "GROUP", "HAVING", "FILL", "ORDER"):
            return True
        if keyword == "WINDOW":
            # WINDOW 是非保留字，只有 WINDOW name AS (...) 才是窗口子句，否则是表别名。
            return (
                index + 3 < end
                and self._is_name(tokens[index + 1])
                and self._is_word(tokens[index + 2], "AS")
                and self._is_symbol(tokens[index + 3], "(")
            )
        if keyword not in ("LIMIT", "OFFSET"):
            return False
        if in_clauses and index + 1 < end and self._is_symbol(tokens[index + 1], "("):
            # 子句扫描阶段把 LIMIT/OFFSET 后的括号表达式按非法 rowCount 拒绝，
            # 避免其中子查询被当成 WHERE 子查询；普通标识符用法保留原有判断。
            return True
        return self._is_row_count_start(tokens, index + 1, end)

    def _parse_clauses(self, tokens, index, end, pairs, query, nested):
        clause, clause_start = None, index
        while index <= end:
            if index == end or self._is_clause_start(
                tokens, index, end, in_clauses=True
            ):
                self._scan_expression(
                    tokens,
                    clause_start,
                    index,
                    pairs,
                    query,
                    clause == "WHERE" and not nested,
                )
                if index == end:
                    break
                clause, clause_start = tokens[index].value.upper(), index + 1
                if clause in ("LIMIT", "OFFSET") and not self._is_row_count_start(
                    tokens, clause_start, end
                ):
                    raise ValueError("LIMIT/OFFSET 后只允许整数、ALL 或 ?")
            elif self._is_symbol(tokens[index], "("):
                index = pairs[index]
            index += 1

    def _scan_expression(
        self, tokens, start, end, pairs, query, allow_subquery, top_level=True
    ):
        """检查表达式；子查询只能是 WHERE 中的单表 SELECT。"""
        index = start
        while index < end:
            token = tokens[index]
            if self._is_symbol(token, "("):
                close = pairs[index]
                head = tokens[index + 1] if index + 1 < close else None
                if head is not None and self._is_word(head, "SELECT"):
                    if not allow_subquery:
                        raise ValueError("仅 WHERE 条件中允许一层子查询")
                    query["subqueries"].append(
                        self._parse_select(tokens, index + 1, close, pairs, nested=True)
                    )
                elif head is not None and self._is_word(head, "FROM"):
                    raise ValueError("不支持 FROM 开头的查询")
                else:
                    self._scan_expression(
                        tokens, index + 1, close, pairs, query, allow_subquery, False
                    )
                index = close + 1
                continue
            if self._is_word(token, "SELECT") or self._is_word(token, "JOIN"):
                raise ValueError(f"无法识别的写法：{token.value}")
            if top_level and self._is_word(token, "FROM"):
                raise ValueError("无法识别的写法：FROM")
            index += 1

    def _read_name_chain(self, tokens, start, end):
        parts = []
        index = start
        if index < end and self._is_name(tokens[index]):
            parts.append(self._name(tokens[index]))
            index += 1
            while (
                index + 1 < end
                and self._is_symbol(tokens[index], ".")
                and self._is_name(tokens[index + 1])
            ):
                parts.append(self._name(tokens[index + 1]))
                index += 2
        return parts

    def query_databases(self, db_name, sql):
        """返回查询涉及的全部库，供按库鉴权；返回 None 表示需要实例级权限。

        白名单内的查询只能在 FROM/JOIN 和 WHERE 子查询中直接引用表，收集这些表的库即可。
        """
        statement, error = self._read_only_statement(sql, db_name=db_name)
        if error:
            raise ValueError(error)
        if self._SHOW_DATABASES_RE.match(statement):
            # SHOW DATABASES 会列出实例账号可见的全部库名。
            return None
        databases = {db_name} if db_name else set()
        query = self._parse_statement(self._lex_tokens(statement))
        if query:
            for item in [query, *query["subqueries"]]:
                databases.update(
                    source["db"] for source in item["sources"] if source["db"]
                )
        return sorted(databases)

    def query_masking(self, db_name=None, sql="", resultset=None):
        """按脱敏字段配置对每个输出列位置脱敏；无法确定敏感列来源时返回错误。"""
        if not resultset:
            return resultset
        statement, error = self._read_only_statement(sql)
        if error or not self._MASKABLE_SQL_RE.match(statement):
            return resultset
        if not resultset.column_list:
            resultset.error = "查询结果缺少列名，无法执行数据脱敏"
            return resultset
        try:
            self._mask_result(db_name, statement, resultset)
        except Exception as e:
            resultset.error = str(e) or "IoTDB 数据脱敏失败"
        return resultset

    def _masking_config(self):
        exact, wildcard = {}, {}
        exact_columns = set()
        columns = set()
        for item in DataMaskingColumns.objects.filter(
            instance=self.instance, active=True
        ):
            column = str(item.column_name).lower()
            schema = str(item.table_schema).strip().lower()
            table = str(item.table_name).strip().lower()
            columns.add(column)
            if schema == "*" and table == "*":
                target, key = wildcard, column
            else:
                target, key = exact, (schema, table, column)
                exact_columns.add(column)
            if key in target and target[key] != item.rule_type:
                target[key] = "conflict"
            else:
                target.setdefault(key, item.rule_type)
        return {
            "exact": exact,
            "wildcard": wildcard,
            "columns": columns,
            "exact_columns": exact_columns,
        }

    @staticmethod
    def _lookup_rule(config, db, table, column):
        column = column.lower()
        if db is not None and table is not None:
            rule = config["exact"].get((str(db).lower(), str(table).lower(), column))
            if rule == "conflict":
                return "error", f"脱敏字段 {column} 的脱敏配置冲突，无法确认脱敏规则"
            if rule is not None:
                return "ok", rule
        elif column in config["exact_columns"]:
            return (
                "error",
                f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
            )
        rule = config["wildcard"].get(column)
        if rule == "conflict":
            return "error", f"脱敏字段 {column} 的脱敏配置冲突，无法确认脱敏规则"
        if rule is not None:
            return "ok", rule
        return "ok", None

    @staticmethod
    def _masking_rule(rule_type):
        if rule_type == 100:
            rule, _ = DataMaskingRules.objects.get_or_create(
                rule_type=100,
                defaults={
                    "rule_regex": (r"^([\s\S]{0,}?)([\s\S]{0,}?)([\s\S]{0,}?)$"),
                    "hide_group": 2,
                },
            )
            hide_group = int(rule.hide_group)

            def mask_builtin(value):
                # 按展示文本长度三等分，数值类型同样转换为文本后处理。
                value = str(value)
                average, remainder = divmod(len(value), 3)
                sizes = (
                    average,
                    average + (1 if remainder > 0 else 0),
                    average + (1 if remainder > 1 else 0),
                )
                groups, start = [], 0
                for size in sizes:
                    groups.append(value[start : start + size])
                    start += size
                groups[-1] += value[start:]
                return "".join(
                    "*" * len(group) if index == hide_group else group
                    for index, group in enumerate(groups, start=1)
                )

            return mask_builtin
        rule = DataMaskingRules.objects.get(rule_type=rule_type)
        pattern = re.compile(rule.rule_regex, re.I | re.S)
        replacement = "".join(
            "****" if group == int(rule.hide_group) else f"\\{group}"
            for group in range(1, pattern.groups + 1)
        )
        return lambda value: pattern.sub(replacement, str(value))

    def _classify_item(self, tokens, start, end):
        """投影项分为列引用、通配符、表达式或无法识别的写法。"""
        if start >= end:
            return "expr", None
        if self._is_wildcard_usage(tokens, start, end):
            if self._is_pure_wildcard(tokens, start, end):
                return "wildcard", None
            return "invalid", "投影中的通配符写法无法确认脱敏字段在结果中的位置"
        if self._is_name(tokens[start]):
            position = start + 1
            parts = [self._name(tokens[start])]
            while (
                position + 1 < end
                and self._is_symbol(tokens[position], ".")
                and self._is_name(tokens[position + 1])
            ):
                parts.append(self._name(tokens[position + 1]))
                position += 2
            if position == end:
                return "column", (parts, parts[-1])
            if self._is_word(tokens[position], "AS"):
                position += 1
            if position + 1 == end and self._is_name(tokens[position]):
                return "column", (parts, self._name(tokens[position]))
        return "expr", None

    def _is_wildcard_usage(self, tokens, start, end):
        for index in range(start, end):
            token = tokens[index]
            if token.kind != "symbol" or token.value != "*":
                continue
            if index == start or (
                tokens[index - 1].kind == "symbol" and tokens[index - 1].value == "."
            ):
                return True
        return False

    def _is_pure_wildcard(self, tokens, start, end):
        index = start
        if (
            index < end
            and tokens[index].kind == "symbol"
            and tokens[index].value == "*"
        ):
            return index + 1 == end
        if not self._is_name(tokens[index]):
            return False
        index += 1
        while index + 1 < end and tokens[index].value == ".":
            if tokens[index + 1].kind == "symbol" and tokens[index + 1].value == "*":
                return index + 2 == end
            if not self._is_name(tokens[index + 1]):
                return False
            index += 2
        return False

    def _has_wildcard_alias_list(self, tokens, start, end):
        """投影中使用通配符时不允许再写 AS 列别名列表。"""
        if not self._is_wildcard_usage(tokens, start, end):
            return False
        depth = 0
        for index in range(start, end - 1):
            token = tokens[index]
            if self._is_symbol(token, "("):
                depth += 1
            elif self._is_symbol(token, ")"):
                depth -= 1
            elif (
                depth == 0
                and self._is_word(token, "AS")
                and self._is_symbol(tokens[index + 1], "(")
            ):
                return True
        return False

    def _alias_index(self, tokens, start, end):
        """表达式投影末尾的输出别名位置；别名本身就是结果列名，按列名脱敏即可。"""
        if (
            end - start >= 3
            and self._is_word(tokens[end - 2], "AS")
            and self._is_name(tokens[end - 1])
        ):
            return end - 1
        if end - start >= 2 and self._is_name(tokens[end - 1]):
            # 省略 AS 的别名：名称紧跟在 )、数字、字符串或 END 之后只能是别名；
            # 跟在运算符、关键字或其他名称之后时仍按列引用检查。
            before = tokens[end - 2]
            if (
                self._is_symbol(before, ")")
                or before.kind in ("number", "string")
                or self._is_word(before, "END")
            ):
                return end - 1
        return None

    @staticmethod
    def _column_alias(tokens, start, end, parts):
        """简单列投影末尾的输出别名；仅对分类为 column 的投影项调用。"""
        if end - start == len(parts) * 2 - 1:
            return None
        return tokens[end - 1].value.lower()

    def _lateral_alias_reference_error(
        self, tokens, start, end, alias_index, sensitive_aliases
    ):
        """后续投影项引用前面脱敏列的输出别名时拒绝。"""
        if not sensitive_aliases:
            return ""
        index = start
        while index < end:
            if index == alias_index or not self._is_name(tokens[index]):
                index += 1
                continue
            parts = self._read_name_chain(tokens, index, end)
            index += len(parts) * 2 - 1
            if index < end and self._is_symbol(tokens[index], "("):
                continue
            if len(parts) == 1 and parts[0] in sensitive_aliases:
                return (
                    f"投影引用了脱敏字段的前序别名 {parts[0]}，"
                    "无法确认脱敏字段在结果中的位置"
                )
        return ""

    def _mask_result(self, db_name, statement, resultset):
        config = self._masking_config()
        if not config["columns"]:
            return
        tokens = self._lex_tokens(statement)
        query = self._parse_statement(tokens)
        plan, error = self._masking_plan(
            db_name, tokens, query, resultset.column_list, config
        )
        positions = sorted(plan.items())
        resultset.mask_rule_hit = bool(positions)
        if positions:
            rules = {}
            rows = [list(row) for row in resultset.rows]
            for index, rule_type in positions:
                if rule_type not in rules:
                    rules[rule_type] = self._masking_rule(rule_type)
                mask_value = rules[rule_type]
                for row in rows:
                    if row[index] is not None:
                        row[index] = mask_value(row[index])
            resultset.rows = [tuple(row) for row in rows]
            resultset.is_masked = True
        if error:
            raise ValueError(error)

    def _masking_plan(self, db_name, tokens, query, column_list, config):
        """返回 {输出列位置: 脱敏规则} 和第一条错误；只分析最外层投影。"""
        current_db = str(db_name).lower() if db_name else None
        sources = query["sources"]
        plan, errors = {}, []

        def record(position, result):
            status, value = result
            if status == "error":
                errors.append(value)
            elif value is not None:
                plan[position] = value

        if not query["items"]:
            # SHOW DEVICES 的列名就是该表的 TAG/ATTRIBUTE 名。
            for position, name in enumerate(column_list):
                record(
                    position,
                    self._source_rule(config, current_db, sources[0], str(name)),
                )
            return plan, errors[0] if errors else ""
        items = [
            (start, end, self._classify_item(tokens, start, end))
            for start, end in query["items"]
        ]
        wildcards = [item for item in items if item[2][0] == "wildcard"]
        if len(wildcards) > 1:
            return {}, "投影中只能使用一个通配符"
        width = len(column_list) - len(items) + 1
        if width < 1 or (not wildcards and width != 1):
            return {}, "查询结果列数与投影不一致，无法确认脱敏字段在结果中的位置"
        # 后续投影项可以引用前面的输出别名，脱敏列的别名一旦被引用就拒绝。
        sensitive_aliases = set()
        position = 0
        for start, end, (kind, detail) in items:
            alias = None
            alias_index = None
            if kind == "column":
                alias = self._column_alias(tokens, start, end, detail[0])
                if alias is not None:
                    alias_index = end - 1
            elif kind == "expr":
                alias_index = self._alias_index(tokens, start, end)
            if kind in ("column", "expr"):
                error = self._lateral_alias_reference_error(
                    tokens, start, end, alias_index, sensitive_aliases
                )
                if error:
                    errors.append(error)
            if kind == "wildcard":
                candidates, error = self._wildcard_sources(
                    tokens, start, end, sources, current_db
                )
                for offset in range(width):
                    if error:
                        errors.append(error)
                        break
                    record(
                        position + offset,
                        self._resolve_name(
                            config,
                            current_db,
                            candidates,
                            str(column_list[position + offset]),
                        ),
                    )
                position += width
                continue
            if kind == "invalid":
                errors.append(detail)
            elif kind == "column":
                result = self._column_rule(config, current_db, sources, detail[0])
                record(position, result)
                if (
                    alias is not None
                    and alias != detail[0][-1]
                    and result[0] == "ok"
                    and result[1] is not None
                ):
                    sensitive_aliases.add(alias)
            else:
                error = self._expression_error(
                    tokens, start, end, sources, config, current_db
                )
                if error:
                    errors.append(error)
            position += 1
        return plan, errors[0] if errors else ""

    def _source_rule(self, config, current_db, source, column):
        return self._lookup_rule(
            config, source["db"] or current_db, source["table"], column
        )

    def _resolve_name(self, config, current_db, candidates, column):
        """在候选表中解析未限定的列；多张表都可能提供受保护列时无法确定来源。"""
        results = [
            self._source_rule(config, current_db, source, column)
            for source in candidates
        ]
        for status, value in results:
            if status == "error":
                return status, value
        rules = [value for _, value in results if value is not None]
        if not rules:
            return "ok", None
        if len(candidates) == 1:
            return "ok", rules[0]
        return (
            "error",
            f"多表查询中的脱敏字段 {column} 需要写成 表.列，无法确定其来源",
        )

    def _match_sources(self, sources, qualifier, current_db):
        """按 IoTDB 规则匹配限定符：写了别名只能用别名，未写别名可用 表 或 库.表。"""
        if len(qualifier) == 1:
            return [source for source in sources if source["alias"] == qualifier[0]]
        if len(qualifier) == 2:
            db, table = qualifier
            return [
                source
                for source in sources
                if not source["explicit"]
                and source["table"] == table
                and (source["db"] or current_db) == db
            ]
        return []

    def _column_rule(self, config, current_db, sources, parts):
        if len(parts) == 1:
            return self._resolve_name(config, current_db, sources, parts[0])
        matches = self._match_sources(sources, parts[:-1], current_db)
        if len(matches) != 1:
            return "error", f"无法确定列 {'.'.join(parts)} 的来源"
        return self._source_rule(config, current_db, matches[0], parts[-1])

    def _wildcard_sources(self, tokens, start, end, sources, current_db):
        qualifier = [
            self._name(token) for token in tokens[start:end] if self._is_name(token)
        ]
        if not qualifier:
            if len(sources) > 1:
                # 多表时 * 会混入各表同名列，首版要求写成 表.* 指定唯一来源。
                return [], "多表查询中不能使用 *，请写成 表.* 指定来源"
            return sources, ""
        matches = self._match_sources(sources, qualifier, current_db)
        if len(matches) != 1:
            return [], f"无法确定 {'.'.join(qualifier)}.* 的来源"
        return matches, ""

    def _expression_error(self, tokens, start, end, sources, config, current_db):
        """投影表达式引用受保护列时返回错误；函数名和末尾的输出别名不是列引用。"""
        alias_index = self._alias_index(tokens, start, end)
        index = start
        while index < end:
            if index == alias_index or not self._is_name(tokens[index]):
                index += 1
                continue
            parts = self._read_name_chain(tokens, index, end)
            index += len(parts) * 2 - 1
            if index < end and self._is_symbol(tokens[index], "("):
                continue
            status, value = self._column_rule(config, current_db, sources, parts)
            if status == "error":
                return value
            if value is not None:
                return (
                    f"脱敏字段 {parts[-1]} 出现在投影表达式中，"
                    "无法确认其在结果中的位置"
                )
        return ""

    def get_all_databases(self):
        result = self.query(sql="SHOW DATABASES")
        if result.error:
            return result
        result.rows = sorted(
            str(row[0])
            for row in result.rows
            if row and row[0] is not None and row[0] not in self._SYSTEM_DATABASES
        )
        return result

    def get_all_tables(self, db_name, **kwargs):
        result = self.query(db_name=db_name, sql="SHOW TABLES")
        if result.error:
            return result
        result.rows = sorted(
            str(row[0]) for row in result.rows if row and row[0] is not None
        )
        return result

    def get_all_columns_by_tb(self, db_name, tb_name, **kwargs):
        result = self.query(
            db_name=db_name,
            sql=f"DESCRIBE {self._quote_identifier(tb_name)}",
        )
        if result.error:
            return result
        result.rows = [str(row[0]) for row in result.rows if row and row[0] is not None]
        return result

    def describe_table(self, db_name, tb_name, **kwargs):
        return self.query(
            db_name=db_name,
            sql=f"DESCRIBE {self._quote_identifier(tb_name)}",
        )

    @staticmethod
    def _compile_critical_regex(pattern):
        if not pattern:
            return None
        if len(pattern) > CRITICAL_DDL_REGEX_MAX_LENGTH:
            raise ValueError(
                f"critical_ddl_regex长度超过{CRITICAL_DDL_REGEX_MAX_LENGTH}，已拒绝执行"
            )
        try:
            return safe_regex.compile(pattern)
        except safe_regex.error as e:
            raise ValueError(f"critical_ddl_regex配置不合法：{e}") from e

    @staticmethod
    def _review_result(
        line,
        statement,
        errlevel=0,
        stagestatus="Audit completed",
        errormessage="None",
    ):
        return ReviewResult(
            id=line,
            errlevel=errlevel,
            stagestatus=stagestatus,
            errormessage=errormessage,
            sql=statement,
            affected_rows=0,
            execute_time=0,
        )

    def execute_check(self, db_name=None, sql=""):
        """SQL 上线前的检查，返回 ReviewSet。"""
        result = ReviewSet(full_sql=sql)
        result.syntax_type = 2

        formatted_sql = sqlparse.format(sql or "", strip_comments=True)
        statements = []
        for statement in sqlparse.split(formatted_sql):
            statement = statement.strip().rstrip(";").strip()
            if statement:
                statements.append(statement)

        if not statements:
            result.rows = [
                self._review_result(
                    1,
                    sql or "",
                    errlevel=2,
                    stagestatus="驳回不支持语句",
                    errormessage="SQL内容不能为空！",
                )
            ]
            result.error_count = 1
            return result

        if any(self._DDL_SQL_RE.match(statement) for statement in statements):
            result.syntax_type = 1

        critical_ddl_regex = self.config.get("critical_ddl_regex", "") or ""
        try:
            critical_regex = self._compile_critical_regex(critical_ddl_regex)
        except ValueError as e:
            for line, statement in enumerate(statements, start=1):
                result.rows.append(
                    self._review_result(
                        line,
                        statement,
                        errlevel=2,
                        stagestatus="驳回高危SQL",
                        errormessage=str(e),
                    )
                )
            result.error_count = len(result.rows)
            result.error = str(e)
            return result

        initial_databases = None
        initial_tables = {}
        fresh_databases = set()
        dropped_databases = set()
        created_tables = {}
        dropped_tables = {}

        def _initial_database_names():
            nonlocal initial_databases
            if initial_databases is None:
                query_result = self.query(sql="SHOW DATABASES")
                if query_result.error:
                    raise RuntimeError(query_result.error)
                initial_databases = {
                    str(row[0]).lower()
                    for row in query_result.rows
                    if row and row[0] is not None
                }
            return initial_databases

        def _database_exists(name):
            key = name.lower()
            if key in dropped_databases:
                return False
            return key in fresh_databases or key in _initial_database_names()

        def _initial_table_names(db):
            key = db.lower()
            if key in fresh_databases:
                return set()
            if key not in initial_tables:
                query_result = self.query(db_name=db, sql="SHOW TABLES")
                if query_result.error:
                    raise RuntimeError(query_result.error)
                initial_tables[key] = {
                    str(row[0]).lower()
                    for row in query_result.rows
                    if row and row[0] is not None
                }
            return initial_tables[key]

        def _table_exists(db, table):
            if not _database_exists(db):
                return False
            db_key = db.lower()
            table_key = table.lower()
            if table_key in created_tables.get(db_key, set()):
                return True
            if table_key in dropped_tables.get(db_key, set()):
                return False
            return table_key in _initial_table_names(db)

        def _mark_database_created(name):
            key = name.lower()
            fresh_databases.add(key)
            dropped_databases.discard(key)
            initial_tables.pop(key, None)
            created_tables.pop(key, None)
            dropped_tables.pop(key, None)

        def _mark_database_dropped(name):
            key = name.lower()
            dropped_databases.add(key)
            fresh_databases.discard(key)
            initial_tables.pop(key, None)
            created_tables.pop(key, None)
            dropped_tables.pop(key, None)

        def _mark_table_created(db, table):
            db_key = db.lower()
            table_key = table.lower()
            created_tables.setdefault(db_key, set()).add(table_key)
            dropped_tables.setdefault(db_key, set()).discard(table_key)

        def _mark_table_dropped(db, table):
            db_key = db.lower()
            table_key = table.lower()
            created_tables.setdefault(db_key, set()).discard(table_key)
            dropped_tables.setdefault(db_key, set()).add(table_key)

        def _resolve_table(parts):
            if len(parts) == 2:
                return parts[0], parts[1]
            if len(parts) == 1 and db_name:
                return db_name, parts[0]
            return None, None

        def audit_statement(line, statement):
            def error(status, message):
                return self._review_result(
                    line,
                    statement,
                    errlevel=2,
                    stagestatus=status,
                    errormessage=message,
                )

            def success():
                return self._review_result(line, statement)

            def syntax_error(message):
                return self._review_result(
                    line,
                    statement,
                    errlevel=2,
                    stagestatus="驳回不支持SQL",
                    errormessage=message,
                )

            if self._QUERY_SQL_RE.match(statement):
                return self._review_result(
                    line,
                    statement,
                    errlevel=2,
                    stagestatus="驳回不支持语句",
                    errormessage="仅支持DML和DDL语句，查询语句请使用SQL查询功能！",
                )

            system_database_error = self._write_system_database_error(
                statement, db_name
            )
            if system_database_error:
                return syntax_error(system_database_error)

            if critical_regex:
                try:
                    matched = critical_regex.match(
                        statement.strip().lower(),
                        timeout=CRITICAL_DDL_REGEX_TIMEOUT,
                    )
                except TimeoutError:
                    return self._review_result(
                        line,
                        statement,
                        errlevel=2,
                        stagestatus="驳回高危SQL",
                        errormessage="critical_ddl_regex匹配超时，已拒绝执行以避免ReDoS",
                    )
                if matched:
                    return self._review_result(
                        line,
                        statement,
                        errlevel=2,
                        stagestatus="驳回高危SQL",
                        errormessage="禁止提交匹配"
                        + critical_ddl_regex
                        + "条件的语句！",
                    )

            match = re.match(
                r"^create\s+database\s+(if\s+not\s+exists\s+)?",
                statement,
                re.I,
            )
            if match:
                if_not_exists = bool(match.group(1))
                parts, rest = _read_name_parts(statement[match.end() :], 1)
                if not parts:
                    return syntax_error("CREATE DATABASE 语法不正确！")
                tail = rest.strip()
                if tail:
                    with_match = re.match(r"^with\s*", tail, re.I)
                    if not with_match:
                        return syntax_error("CREATE DATABASE 语法不正确！")
                    properties, leftover = _consume_parenthesized(
                        tail[with_match.end() :]
                    )
                    if (
                        properties is None
                        or leftover.strip()
                        or not _validate_property_assignments(properties)
                    ):
                        return syntax_error("CREATE DATABASE 语法不正确！")
                database = parts[0]
                if _database_exists(database):
                    if not if_not_exists:
                        return error(
                            "对象已存在",
                            f"数据库 {database} 已存在，不允许重复创建！",
                        )
                    return success()
                _mark_database_created(database)
                return success()

            match = re.match(
                r"^alter\s+database\s+(if\s+exists\s+)?",
                statement,
                re.I,
            )
            if match:
                if_exists = bool(match.group(1))
                parts, rest = _read_name_parts(statement[match.end() :], 1)
                if not parts:
                    return syntax_error("ALTER DATABASE 语法不正确！")
                tail = rest.strip()
                properties_match = re.match(r"^set\s+properties\b", tail, re.I)
                if not properties_match or not _validate_property_assignments(
                    tail[properties_match.end() :]
                ):
                    return syntax_error("ALTER DATABASE 语法不正确！")
                database = parts[0]
                if not _database_exists(database):
                    if if_exists:
                        return success()
                    return error("对象不存在", f"数据库 {database} 不存在！")
                return success()

            match = re.match(
                r"^drop\s+database\s+(if\s+exists\s+)?",
                statement,
                re.I,
            )
            if match:
                if_exists = bool(match.group(1))
                parts, rest = _read_name_parts(statement[match.end() :], 1)
                if not parts or rest.strip():
                    return syntax_error("DROP DATABASE 语法不正确！")
                database = parts[0]
                exists = _database_exists(database)
                if not exists and not if_exists:
                    return error("对象不存在", f"数据库 {database} 不存在！")
                if exists:
                    _mark_database_dropped(database)
                return success()

            match = re.match(
                r"^create\s+table\s+(if\s+not\s+exists\s+)?",
                statement,
                re.I,
            )
            if match:
                if_not_exists = bool(match.group(1))
                parts, rest = _read_name_parts(statement[match.end() :], 2)
                if not parts:
                    return syntax_error("CREATE TABLE 语法不正确！")
                database, table = _resolve_table(parts)
                if not database:
                    return syntax_error("CREATE TABLE 未指定数据库！")
                columns, tail = _consume_parenthesized(rest)
                if (
                    columns is None
                    or not _validate_column_definitions(columns)
                    or not _validate_table_options(tail)
                ):
                    return syntax_error("CREATE TABLE 语法不正确！")
                exists = _table_exists(database, table)
                if exists:
                    if not if_not_exists:
                        return error(
                            "对象已存在",
                            f"表 {database}.{table} 已存在，不允许重复创建！",
                        )
                    return success()
                if not _database_exists(database):
                    return error("对象不存在", f"数据库 {database} 不存在！")
                _mark_table_created(database, table)
                return success()

            match = re.match(
                r"^alter\s+table\s+(if\s+exists\s+)?",
                statement,
                re.I,
            )
            if match:
                if_exists = bool(match.group(1))
                parts, rest = _read_name_parts(statement[match.end() :], 2)
                if not parts:
                    return syntax_error("ALTER TABLE 语法不正确！")
                database, table = _resolve_table(parts)
                if not database:
                    return syntax_error("ALTER TABLE 未指定数据库！")
                action = rest.strip()
                add_column = re.match(
                    r"^add\s+column\s+(if\s+not\s+exists\s+)?",
                    action,
                    re.I,
                )
                drop_column = re.match(
                    r"^drop\s+column\s+(if\s+exists\s+)?",
                    action,
                    re.I,
                )
                set_properties = re.match(r"^set\s+properties\b", action, re.I)
                if add_column:
                    column_tail = _consume_column_definition(action[add_column.end() :])
                    if column_tail is None or column_tail.strip():
                        return syntax_error("ALTER TABLE ADD COLUMN 语法不正确！")
                elif drop_column:
                    column_name, column_tail = _read_identifier(
                        action[drop_column.end() :]
                    )
                    if not column_name or column_tail.strip():
                        return syntax_error("ALTER TABLE DROP COLUMN 语法不正确！")
                elif set_properties:
                    if not _validate_property_assignments(
                        action[set_properties.end() :]
                    ):
                        return syntax_error("ALTER TABLE SET PROPERTIES 语法不正确！")
                else:
                    return syntax_error("不支持的 ALTER TABLE 语法！")
                if not _database_exists(database):
                    return error("对象不存在", f"数据库 {database} 不存在！")
                if not _table_exists(database, table):
                    if if_exists:
                        return success()
                    return error("对象不存在", f"表 {database}.{table} 不存在！")
                return success()

            match = re.match(
                r"^drop\s+table\s+(if\s+exists\s+)?",
                statement,
                re.I,
            )
            if match:
                if_exists = bool(match.group(1))
                parts, rest = _read_name_parts(statement[match.end() :], 2)
                if not parts or rest.strip():
                    return syntax_error("DROP TABLE 语法不正确！")
                database, table = _resolve_table(parts)
                if not database:
                    return syntax_error("DROP TABLE 未指定数据库！")
                if not _database_exists(database):
                    return error("对象不存在", f"数据库 {database} 不存在！")
                exists = _table_exists(database, table)
                if not exists and not if_exists:
                    return error("对象不存在", f"表 {database}.{table} 不存在！")
                if exists:
                    _mark_table_dropped(database, table)
                return success()

            match = re.match(
                r"^comment\s+on\s+(table|column)\s+",
                statement,
                re.I,
            )
            if match:
                target_type = match.group(1).lower()
                if target_type == "table":
                    parts, rest = _read_name_parts(statement[match.end() :], 2)
                    if not parts:
                        return syntax_error("COMMENT ON TABLE 语法不正确！")
                    database, table = _resolve_table(parts)
                    if not database:
                        return syntax_error("COMMENT ON TABLE 未指定数据库！")
                else:
                    parts, rest = _read_name_parts(statement[match.end() :], 3)
                    if not parts:
                        return syntax_error("COMMENT ON COLUMN 语法不正确！")
                    if len(parts) == 3:
                        database, table, _column = parts
                    elif len(parts) == 2 and db_name:
                        database, table = db_name, parts[0]
                    else:
                        return syntax_error("COMMENT ON COLUMN 语法不正确！")
                tail = rest.strip()
                comment_match = re.match(r"^is\b", tail, re.I)
                if not comment_match:
                    return syntax_error("COMMENT ON 语法不正确！")
                comment_rest = _consume_comment_value(
                    tail[comment_match.end() :], allow_null=True
                )
                if comment_rest is None or comment_rest.strip():
                    return syntax_error("COMMENT ON 语法不正确！")
                if not _table_exists(database, table):
                    return error("对象不存在", f"表 {database}.{table} 不存在！")
                return success()

            match = re.match(r"^insert\s+into\s+", statement, re.I)
            if match:
                parts, rest = _read_name_parts(statement[match.end() :], 2)
                if not parts:
                    return syntax_error("INSERT INTO 语法不正确！")
                database, table = _resolve_table(parts)
                if not database:
                    return syntax_error("INSERT INTO 未指定数据库！")
                tail_error = self._dml_insert_tail_error(rest)
                if tail_error:
                    return syntax_error(tail_error)
                if not _table_exists(database, table):
                    return error("对象不存在", f"表 {database}.{table} 不存在！")
                return success()

            match = re.match(r"^update\s+", statement, re.I)
            if match:
                parts, rest = _read_name_parts(statement[match.end() :], 2)
                if not parts:
                    return syntax_error("UPDATE 语法不正确！")
                database, table = _resolve_table(parts)
                if not database:
                    return syntax_error("UPDATE 未指定数据库！")
                tail_error = self._dml_update_tail_error(rest)
                if tail_error:
                    return syntax_error(tail_error)
                if not _table_exists(database, table):
                    return error("对象不存在", f"表 {database}.{table} 不存在！")
                return success()

            match = re.match(
                r"^delete\s+(?:devices\s+)?from\s+",
                statement,
                re.I,
            )
            if match:
                parts, rest = _read_name_parts(statement[match.end() :], 2)
                if not parts:
                    return syntax_error("DELETE 语法不正确！")
                database, table = _resolve_table(parts)
                if not database:
                    return syntax_error("DELETE 未指定数据库！")
                tail_error = self._dml_delete_tail_error(rest)
                if tail_error:
                    return syntax_error(tail_error)
                if not _table_exists(database, table):
                    return error("对象不存在", f"表 {database}.{table} 不存在！")
                return success()

            return syntax_error("仅支持 IoTDB 表模型的数据库、表结构及数据变更语句！")

        for line, statement in enumerate(statements, start=1):
            result.rows.append(audit_statement(line, statement))

        result.error_count = sum(1 for row in result.rows if row.errlevel == 2)
        result.warning_count = sum(1 for row in result.rows if row.errlevel == 1)
        return result

    def execute(self, db_name=None, sql="", close_conn=True, parameters=None):
        """执行 DDL/DML 语句。"""
        result = ResultSet(full_sql=sql)
        try:
            formatted_sql = sqlparse.format(sql or "", strip_comments=True)
            statements = []
            for statement in sqlparse.split(formatted_sql):
                statement = statement.strip().rstrip(";").strip()
                if statement:
                    statements.append(statement)
            for statement in statements:
                system_database_error = self._write_system_database_error(
                    statement, db_name
                )
                if system_database_error:
                    result.error = system_database_error
                    return result
            conn = self.get_connection(db_name=db_name)
            for statement in statements:
                conn.execute_non_query_statement(statement)
        except Exception as e:
            logger.warning(f"IoTDB语句执行报错，语句：{sql}，错误信息{e}")
            result.error = str(e)
        finally:
            if close_conn:
                self.close()
        return result

    def execute_workflow(self, workflow):
        """执行 SQL 上线工单，遇到失败后停止后续语句。"""
        execute_result = ReviewSet(full_sql=workflow.sqlworkflowcontent.sql_content)
        formatted_sql = sqlparse.format(
            workflow.sqlworkflowcontent.sql_content or "", strip_comments=True
        )
        sql_list = []
        for statement in sqlparse.split(formatted_sql):
            statement = statement.strip().rstrip(";").strip()
            if statement:
                sql_list.append(statement)

        for line, statement in enumerate(sql_list, start=1):
            with FuncTimer() as timer:
                execute_result_item = self.execute(
                    db_name=workflow.db_name, sql=statement
                )
            if execute_result_item.error:
                execute_result.error = execute_result_item.error
                execute_result.rows.append(
                    ReviewResult(
                        id=line,
                        errlevel=2,
                        stagestatus="Execute Failed",
                        errormessage=(
                            f"异常信息：{execute_result_item.error}"
                            "；已执行的语句不会自动回滚"
                        ),
                        sql=statement,
                        affected_rows=0,
                        execute_time=timer.cost,
                    )
                )
                for index, remaining_statement in enumerate(
                    sql_list[line:], start=line + 1
                ):
                    execute_result.rows.append(
                        ReviewResult(
                            id=index,
                            errlevel=0,
                            stagestatus="Not Executed",
                            errormessage="前序语句失败, 未执行",
                            sql=remaining_statement,
                            affected_rows=0,
                            execute_time=0,
                        )
                    )
                break
            execute_result.rows.append(
                ReviewResult(
                    id=line,
                    errlevel=0,
                    stagestatus="Execute Successfully",
                    errormessage="None",
                    sql=statement,
                    affected_rows=execute_result_item.affected_rows,
                    execute_time=timer.cost,
                )
            )
        return execute_result
