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
from sql.utils.data_masking import simple_column_mask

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
    # 工单语句逐条执行、逐条生效；中途失败时，此前已执行的语句不会回滚。
    commits_each_statement = True

    _DEFAULT_FETCH_SIZE = 5000
    _CONNECTION_TIMEOUT_MS = 10000
    _SYSTEM_DATABASES = {"information_schema", "__internal"}
    _READ_ONLY_RE = re.compile(r"^(?:select|show|desc|describe)\b", re.I)
    _SELECT_RE = re.compile(r"^select\b", re.I)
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

    def _read_only_statement(self, sql):
        try:
            sql = sqlparse.format(sql or "", strip_comments=True)
            statements = sqlparse.split(sql)
        except Exception as e:
            return "", f"SQL解析失败：{e}"
        if not statements:
            return "", "没有有效的SQL语句"
        statement = statements[0].strip().rstrip(";").strip()
        if not statement:
            return "", "没有有效的SQL语句"
        if not self._READ_ONLY_RE.match(statement):
            return "", "仅支持 SELECT、SHOW、DESC、DESCRIBE 只读查询！"
        return statement, ""

    def query_check(self, db_name=None, sql=""):
        result = {"msg": "", "bad_query": False, "filtered_sql": sql, "has_star": False}
        statement, error = self._read_only_statement(sql)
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
            statement, error = self._read_only_statement(sql)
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

    def query_masking(self, db_name=None, sql="", resultset=None):
        """使用 Archery 已有的列脱敏规则；无法执行时返回明确错误。"""
        if not resultset or not self._MASKABLE_SQL_RE.match((sql or "").lstrip()):
            return resultset
        if not resultset.column_list:
            resultset.error = "查询结果缺少列名，无法执行数据脱敏"
            return resultset
        try:
            masked_result = simple_column_mask(self.instance, resultset)
        except Exception as e:
            resultset.error = str(e) or "IoTDB 数据脱敏失败"
            return resultset
        if masked_result.error:
            return masked_result
        masked_result.is_masked = True
        return masked_result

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
                tail = rest.lstrip()
                if not tail or not (
                    tail.startswith("(")
                    or re.match(r"^(?:values|select|table|with)\b", tail, re.I)
                ):
                    return syntax_error("INSERT INTO 语法不正确！")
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
                tail = rest.strip()
                set_match = re.match(r"^set\b", tail, re.I)
                if not set_match or not tail[set_match.end() :].strip():
                    return syntax_error("UPDATE 语法不正确！")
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
                tail = rest.strip()
                if tail and not re.match(r"^where\b", tail, re.I):
                    return syntax_error("DELETE 语法不正确！")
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
            conn = self.get_connection(db_name=db_name)
            formatted_sql = sqlparse.format(sql or "", strip_comments=True)
            for statement in sqlparse.split(formatted_sql):
                statement = statement.strip().rstrip(";").strip()
                if statement:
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
