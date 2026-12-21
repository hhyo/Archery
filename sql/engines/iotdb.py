# -*- coding: UTF-8 -*-
import logging
import re

from iotdb.table_session import TableSession, TableSessionConfig
from iotdb.utils.IoTDBConstants import TSDataType

from . import EngineBase
from .models import ResultSet, ReviewResult, ReviewSet
from sql.models import DataMaskingColumns, DataMaskingRules

logger = logging.getLogger("default")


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


class _Scope:
    __slots__ = (
        "tokens",
        "select_index",
        "range_start",
        "range_end",
        "items",
        "sources",
        "ctes",
        "parent",
    )

    def __init__(self, tokens, select_index, range_start, range_end, ctes, parent):
        self.tokens = tokens
        self.select_index = select_index
        self.range_start = range_start
        self.range_end = range_end
        self.items = []
        self.sources = []
        self.ctes = ctes
        self.parent = parent


class IoTDBEngine(EngineBase):
    """Apache IoTDB engine using the Table model in read-only mode."""

    test_query = "SHOW DATABASES"
    name = "IoTDB"
    info = "Apache IoTDB engine (Table model, read-only)"
    read_only = True

    _DEFAULT_FETCH_SIZE = 5000
    _CONNECTION_TIMEOUT_MS = 10000
    _SYSTEM_DATABASES = {"information_schema", "__internal"}
    # 只开放查询页实际用到的元数据命令。SHOW CLUSTER、SHOW QUERIES、SHOW REGIONS 等
    # 是管理员查看运行信息的命令，不属于普通查询。SHOW TABLES 和 DESC 只作用于当前
    # 选择的库，避免绕过按库授权查看其他库的结构。
    _READ_ONLY_RE = re.compile(
        r"^(?:select\b"
        r'|desc(?:ribe)?\s+(?:"(?:[^"]|"")+"|[^\s".]+)$'
        r"|show\s+databases$"
        r"|show\s+tables$"
        r"|show\s+devices\s+from\s)",
        re.I,
    )
    _SYSTEM_DATABASE_RE = re.compile(
        r'(?<![\w"])"?(?:information_schema|__internal)"?\s*\.', re.I
    )
    _SELECT_RE = re.compile(r"^(?:select|with)\b", re.I)
    _SHOW_DATABASES_RE = re.compile(r"^show\s+databases$", re.I)
    _SET_OPERATORS = {"UNION", "EXCEPT", "INTERSECT"}
    # SHOW DEVICES 会返回 TAG/ATTRIBUTE 值，必须与 SELECT 一样进入列脱敏。
    _MASKABLE_SQL_RE = re.compile(r"^(?:select|with|show\s+devices)\b", re.I)
    _LIMIT_ALL_RE = re.compile(r"\blimit\s+(all)\s*$", re.I)
    _LIMIT_ALL_OFFSET_RE = re.compile(r"\blimit\s+(all)\s+offset\s+(\d+)\s*$", re.I)
    _OFFSET_LIMIT_ALL_RE = re.compile(r"\boffset\s+(\d+)\s+limit\s+(all)\s*$", re.I)
    _LIMIT_N_RE = re.compile(r"\blimit\s+(\d+)\s*$", re.I)
    _LIMIT_OFFSET_RE = re.compile(r"\blimit\s+(\d+)\s+offset\s+(\d+)\s*$", re.I)
    _OFFSET_LIMIT_RE = re.compile(r"\boffset\s+(\d+)\s+limit\s+(\d+)\s*$", re.I)

    def __init__(self, instance=None):
        super().__init__(instance=instance)
        self._connected_db_name = None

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
        return statement, ""

    def _is_read_only_tokens(self, tokens):
        head = tokens[0]
        if self._is_word(head, "SELECT"):
            return True
        if self._is_word(head, "WITH"):
            try:
                pairs = self._paren_pairs(tokens)
            except ValueError:
                return False
            _, index = self._parse_with_clause(
                tokens, 0, len(tokens), pairs, {}, None, []
            )
            if index >= len(tokens):
                return False
            if self._is_word(tokens[index], "SELECT"):
                return True
            if self._is_symbol(tokens[index], "("):
                return self._starts_query(tokens, index, len(tokens), pairs)
            return False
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
        for index in range(len(tokens) - 1):
            token = tokens[index]
            next_token = tokens[index + 1]
            if (
                self._is_name(token)
                and self._name(token) in self._SYSTEM_DATABASES
                and next_token.kind == "symbol"
                and next_token.value == "."
            ):
                return True
        return False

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

    def _is_set_operator(self, token):
        return token.kind == "word" and token.value.upper() in self._SET_OPERATORS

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

    @staticmethod
    def _is_join_word(token):
        return token.kind == "word" and token.value.upper() in {
            "JOIN",
            "INNER",
            "LEFT",
            "RIGHT",
            "FULL",
            "OUTER",
            "CROSS",
            "NATURAL",
            "ASOF",
        }

    def _limit_clause_at(self, tokens, index, end):
        token = tokens[index]
        if token.kind != "word" or token.value.upper() not in {
            "LIMIT",
            "OFFSET",
            "FILL",
            "SLIMIT",
            "SOFFSET",
        }:
            return False
        if index + 1 >= end:
            return True
        following = tokens[index + 1]
        if following.kind == "number":
            return True
        if following.kind == "word" and following.value.upper() in {
            "ALL",
            "PREVIOUS",
            "LINEAR",
            "NONE",
        }:
            return True
        return self._is_symbol(following, "(")

    def _relation_stops(self, tokens, index, end):
        token = tokens[index]
        if self._is_set_operator(token):
            return True
        if token.kind == "word" and token.value.upper() in {
            "WHERE",
            "GROUP",
            "HAVING",
            "ORDER",
        }:
            return True
        return self._limit_clause_at(tokens, index, end)

    @staticmethod
    def _starts_query(tokens, start, end, pairs):
        while (
            start < end
            and tokens[start].kind == "symbol"
            and tokens[start].value == "("
        ):
            close = pairs.get(start)
            if close is None or close > end:
                break
            start += 1
            end = close
        if start >= end:
            return False
        token = tokens[start]
        return token.kind == "word" and token.value.upper() in ("SELECT", "WITH")

    def _scan_for_subqueries(self, tokens, start, end, pairs, ctes, parent, scopes):
        index = start
        while index < end:
            token = tokens[index]
            if self._is_symbol(token, "("):
                close = pairs[index]
                if self._starts_query(tokens, index + 1, close, pairs):
                    self._parse_query(
                        tokens, index + 1, close, pairs, ctes, parent, scopes
                    )
                else:
                    self._scan_for_subqueries(
                        tokens, index + 1, close, pairs, ctes, parent, scopes
                    )
                index = close + 1
                continue
            index += 1

    def _parse_query(
        self, tokens, start, end, pairs, ctes=None, parent=None, scopes=None
    ):
        """解析 [start, end) 内的查询，返回 (分支作用域列表, 全部作用域列表)。"""
        if scopes is None:
            scopes = []
        local_ctes, index = self._parse_with_clause(
            tokens, start, end, pairs, ctes, parent, scopes
        )
        branches = []
        while index < end:
            token = tokens[index]
            if self._is_symbol(token, "("):
                close = pairs[index]
                if self._starts_query(tokens, index + 1, close, pairs):
                    sub_branches, _ = self._parse_query(
                        tokens, index + 1, close, pairs, local_ctes, parent, scopes
                    )
                    branches.extend(sub_branches)
                else:
                    self._scan_for_subqueries(
                        tokens, index + 1, close, pairs, local_ctes, parent, scopes
                    )
                index = close + 1
            elif self._is_word(token, "SELECT"):
                scope, index = self._parse_select(
                    tokens,
                    index,
                    end,
                    pairs,
                    local_ctes,
                    parent,
                    scopes,
                    start,
                    end,
                )
                branches.append(scope)
            else:
                index += 1
            if index < end and self._is_set_operator(tokens[index]):
                index += 1
                if index < end and (
                    self._is_word(tokens[index], "DISTINCT")
                    or self._is_word(tokens[index], "ALL")
                ):
                    index += 1
                continue
            break
        return branches, scopes

    def _parse_with_clause(self, tokens, index, end, pairs, ctes, parent, scopes):
        local_ctes = dict(ctes or {})
        if not (index < end and self._is_word(tokens[index], "WITH")):
            return local_ctes, index
        index += 1
        if index < end and self._is_word(tokens[index], "RECURSIVE"):
            index += 1
        while index < end:
            if not self._is_name(tokens[index]):
                break
            cte_name = self._name(tokens[index])
            index += 1
            if index < end and self._is_symbol(tokens[index], "("):
                index = pairs[index] + 1
            if index < end and self._is_word(tokens[index], "AS"):
                index += 1
            else:
                break
            if index < end and self._is_word(tokens[index], "MATERIALIZED"):
                index += 1
            if not (index < end and self._is_symbol(tokens[index], "(")):
                break
            close = pairs[index]
            cte_branches, _ = self._parse_query(
                tokens, index + 1, close, pairs, local_ctes, parent, scopes
            )
            local_ctes[cte_name] = cte_branches
            index = close + 1
            if index < end and self._is_symbol(tokens[index], ","):
                index += 1
                continue
            break
        return local_ctes, index

    def _parse_select(
        self,
        tokens,
        select_index,
        end,
        pairs,
        ctes,
        parent,
        scopes,
        range_start,
        range_end,
    ):
        scope = _Scope(tokens, select_index, range_start, range_end, ctes, parent)
        scopes.append(scope)
        cursor = select_index + 1
        while cursor < end and (
            self._is_word(tokens[cursor], "DISTINCT")
            or self._is_word(tokens[cursor], "ALL")
        ):
            cursor += 1
        items = []
        item_start = cursor
        while cursor < end:
            token = tokens[cursor]
            if self._is_symbol(token, "("):
                close = pairs[cursor]
                if self._starts_query(tokens, cursor + 1, close, pairs):
                    self._parse_query(
                        tokens, cursor + 1, close, pairs, ctes, scope, scopes
                    )
                else:
                    self._scan_for_subqueries(
                        tokens, cursor + 1, close, pairs, ctes, scope, scopes
                    )
                cursor = close + 1
                continue
            if self._is_word(token, "FROM") or self._is_set_operator(token):
                break
            if self._is_symbol(token, ","):
                items.append((item_start, cursor))
                item_start = cursor + 1
            cursor += 1
        items.append((item_start, cursor))
        scope.items = items
        if cursor < end and self._is_word(tokens[cursor], "FROM"):
            cursor += 1
            sources, cursor = self._parse_relations(
                tokens, cursor, end, pairs, ctes, scope, scopes
            )
            scope.sources = sources
        while cursor < end:
            token = tokens[cursor]
            if self._is_set_operator(token):
                break
            if self._is_symbol(token, "("):
                close = pairs[cursor]
                if self._starts_query(tokens, cursor + 1, close, pairs):
                    self._parse_query(
                        tokens, cursor + 1, close, pairs, ctes, scope, scopes
                    )
                else:
                    self._scan_for_subqueries(
                        tokens, cursor + 1, close, pairs, ctes, scope, scopes
                    )
                cursor = close + 1
                continue
            cursor += 1
        return scope, cursor

    def _parse_alias(self, tokens, index, end, pairs):
        alias = None
        if index < end and self._is_word(tokens[index], "AS"):
            index += 1
            if index < end and self._is_name(tokens[index]):
                alias = self._name(tokens[index])
                index += 1
        elif (
            index < end
            and self._is_name(tokens[index])
            and not self._is_word(tokens[index], "MATCH_RECOGNIZE")
            and not self._relation_stops(tokens, index, end)
        ):
            alias = self._name(tokens[index])
            index += 1
        if alias and index < end and self._is_symbol(tokens[index], "("):
            index = pairs[index] + 1
        return alias, index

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

    @staticmethod
    def _table_source(parts, alias=None):
        db = parts[-2] if len(parts) >= 2 else None
        table = parts[-1]
        return {
            "kind": "table",
            "db": db,
            "table": table,
            "alias": alias or table,
            "parts": parts,
        }

    def _parse_relations(self, tokens, start, end, pairs, ctes, scope, scopes):
        sources = []
        index = start
        while index < end:
            token = tokens[index]
            if self._relation_stops(tokens, index, end):
                break
            if self._is_symbol(token, ","):
                index += 1
                continue
            if self._is_join_word(token):
                index += 1
                continue
            if self._is_word(token, "ON"):
                index += 1
                while index < end:
                    current = tokens[index]
                    if (
                        self._relation_stops(tokens, index, end)
                        or self._is_join_word(current)
                        or self._is_symbol(current, ",")
                    ):
                        break
                    if self._is_symbol(current, "("):
                        close = pairs[index]
                        if self._starts_query(tokens, index + 1, close, pairs):
                            self._parse_query(
                                tokens, index + 1, close, pairs, ctes, scope, scopes
                            )
                        else:
                            self._scan_for_subqueries(
                                tokens, index + 1, close, pairs, ctes, scope, scopes
                            )
                        index = close + 1
                        continue
                    index += 1
                continue
            if self._is_word(token, "USING"):
                index += 1
                if index < end and self._is_symbol(tokens[index], "("):
                    index = pairs[index] + 1
                continue
            if self._is_word(token, "MATCH_RECOGNIZE"):
                index += 1
                if index < end and self._is_symbol(tokens[index], "("):
                    close = pairs[index]
                    self._scan_for_subqueries(
                        tokens, index + 1, close, pairs, ctes, scope, scopes
                    )
                    index = close + 1
                alias, index = self._parse_alias(tokens, index, end, pairs)
                if alias:
                    sources.append({"kind": "opaque", "alias": alias, "args": []})
                continue
            if (
                self._is_word(token, "TABLE")
                and index + 1 < end
                and self._is_symbol(tokens[index + 1], "(")
            ):
                close = pairs[index + 1]
                inner_sources, _ = self._parse_relations(
                    tokens, index + 2, close, pairs, ctes, scope, scopes
                )
                sources.extend(inner_sources)
                index = close + 1
                alias, index = self._parse_alias(tokens, index, end, pairs)
                if alias:
                    sources.append({"kind": "opaque", "alias": alias, "args": []})
                continue
            if self._is_symbol(token, "("):
                close = pairs[index]
                if self._starts_query(tokens, index + 1, close, pairs):
                    sub_branches, _ = self._parse_query(
                        tokens, index + 1, close, pairs, ctes, scope, scopes
                    )
                    index = close + 1
                    alias, index = self._parse_alias(tokens, index, end, pairs)
                    sources.append(
                        {
                            "kind": "derived",
                            "alias": alias or "",
                            "branches": sub_branches,
                        }
                    )
                else:
                    inner_sources, _ = self._parse_relations(
                        tokens, index + 1, close, pairs, ctes, scope, scopes
                    )
                    sources.extend(inner_sources)
                    index = close + 1
                    alias, index = self._parse_alias(tokens, index, end, pairs)
                    if alias:
                        sources.append({"kind": "opaque", "alias": alias, "args": []})
                continue
            if self._is_name(token):
                parts = [self._name(token)]
                index += 1
                while (
                    index + 1 < end
                    and self._is_symbol(tokens[index], ".")
                    and self._is_name(tokens[index + 1])
                ):
                    parts.append(self._name(tokens[index + 1]))
                    index += 2
                if index < end and self._is_symbol(tokens[index], "("):
                    close = pairs[index]
                    args = self._parse_table_args(
                        tokens, index + 1, close, pairs, ctes, scope, scopes
                    )
                    index = close + 1
                    alias, index = self._parse_alias(tokens, index, end, pairs)
                    sources.append(
                        {
                            "kind": "opaque",
                            "alias": alias or parts[-1],
                            "args": args,
                        }
                    )
                else:
                    alias, index = self._parse_alias(tokens, index, end, pairs)
                    if len(parts) == 1 and parts[0] in ctes:
                        sources.append(
                            {
                                "kind": "derived",
                                "alias": alias or parts[-1],
                                "branches": ctes[parts[0]],
                            }
                        )
                    else:
                        sources.append(self._table_source(parts, alias))
                continue
            index += 1
        return sources, index

    def _parse_table_args(self, tokens, start, end, pairs, ctes, scope, scopes):
        sources = []
        segments = []
        segment_start = start
        index = start
        while index < end:
            token = tokens[index]
            if self._is_symbol(token, "("):
                index = pairs[index] + 1
                continue
            if self._is_symbol(token, ","):
                segments.append((segment_start, index))
                segment_start = index + 1
            index += 1
        segments.append((segment_start, end))
        for seg_start, seg_end in segments:
            if seg_start >= seg_end:
                continue
            position = seg_start
            if (
                position + 2 < seg_end
                and self._is_name(tokens[position])
                and self._is_symbol(tokens[position + 1], "=")
                and self._is_symbol(tokens[position + 2], ">")
            ):
                position += 3
            if position >= seg_end:
                continue
            token = tokens[position]
            if (
                self._is_word(token, "TABLE")
                and position + 1 < seg_end
                and self._is_symbol(tokens[position + 1], "(")
            ):
                close = pairs[position + 1]
                if self._starts_query(tokens, position + 2, close, pairs):
                    sub_branches, _ = self._parse_query(
                        tokens, position + 2, close, pairs, ctes, scope, scopes
                    )
                    sources.append(
                        {"kind": "derived", "alias": "", "branches": sub_branches}
                    )
                else:
                    parts = self._read_name_chain(tokens, position + 2, close)
                    if parts:
                        sources.append(self._table_source(parts))
                self._scan_for_subqueries(
                    tokens, close + 1, seg_end, pairs, ctes, scope, scopes
                )
                continue
            if self._is_symbol(token, "("):
                close = pairs[position]
                if self._starts_query(tokens, position + 1, close, pairs):
                    sub_branches, _ = self._parse_query(
                        tokens, position + 1, close, pairs, ctes, scope, scopes
                    )
                    sources.append(
                        {"kind": "derived", "alias": "", "branches": sub_branches}
                    )
                else:
                    self._scan_for_subqueries(
                        tokens, position + 1, close, pairs, ctes, scope, scopes
                    )
                self._scan_for_subqueries(
                    tokens, close + 1, seg_end, pairs, ctes, scope, scopes
                )
                continue
            if self._is_name(token):
                parts = [self._name(token)]
                position += 1
                while (
                    position + 1 < seg_end
                    and self._is_symbol(tokens[position], ".")
                    and self._is_name(tokens[position + 1])
                ):
                    parts.append(self._name(tokens[position + 1]))
                    position += 2
                if position < seg_end and self._is_symbol(tokens[position], "("):
                    close = pairs[position]
                    nested = self._parse_table_args(
                        tokens, position + 1, close, pairs, ctes, scope, scopes
                    )
                    sources.extend(nested)
                    self._scan_for_subqueries(
                        tokens, close + 1, seg_end, pairs, ctes, scope, scopes
                    )
                    continue
                sources.append(self._table_source(parts))
                self._scan_for_subqueries(
                    tokens, position, seg_end, pairs, ctes, scope, scopes
                )
                continue
            self._scan_for_subqueries(
                tokens, seg_start, seg_end, pairs, ctes, scope, scopes
            )
        return sources

    def query_databases(self, db_name, sql):
        """返回查询涉及的全部库，供按库鉴权；返回 None 表示需要实例级权限。

        按查询作用域解析 FROM/JOIN、子查询、CTE、派生表和表函数里的表引用，
        再补充表达式中无法解释为表或别名限定符的库前缀。
        """
        statement, error = self._read_only_statement(sql, db_name=db_name)
        if error:
            raise ValueError(error)
        if self._SHOW_DATABASES_RE.match(statement):
            # SHOW DATABASES 会列出实例账号可见的全部库名。
            return None
        tokens = self._lex_tokens(statement)
        pairs = self._paren_pairs(tokens)
        databases = {db_name} if db_name else set()
        scopes = []
        sources = []
        if self._is_word(tokens[0], "SELECT") or self._is_word(tokens[0], "WITH"):
            _, scopes = self._parse_query(tokens, 0, len(tokens), pairs)
            for scope in scopes:
                sources.extend(scope.sources)
        elif self._is_word(tokens[0], "SHOW"):
            from_index = None
            for index, token in enumerate(tokens):
                if self._is_word(token, "FROM"):
                    from_index = index + 1
                    break
            if from_index is not None:
                dummy = _Scope(tokens, 0, 0, len(tokens), {}, None)
                parsed, _ = self._parse_relations(
                    tokens, from_index, len(tokens), pairs, {}, dummy, scopes
                )
                sources.extend(parsed)
        known_names = set()
        pending = list(sources)
        while pending:
            source = pending.pop()
            if source["kind"] == "table":
                if source["db"]:
                    databases.add(source["db"])
                known_names.add(source["table"])
                if source["alias"]:
                    known_names.add(source["alias"])
            elif source["kind"] in ("derived", "opaque"):
                if source.get("alias"):
                    known_names.add(source["alias"])
                pending.extend(source.get("args") or [])
        # MATCH_RECOGNIZE 中 A.col 的 A 是 PATTERN 声明的模式变量，不是库名。
        pattern_ranges = []
        for index, token in enumerate(tokens[:-1]):
            if self._is_word(token, "MATCH_RECOGNIZE") and self._is_symbol(
                tokens[index + 1], "("
            ):
                start, end = index + 1, pairs[index + 1]
                variables = set()
                for position in range(start, end - 1):
                    if self._is_word(tokens[position], "PATTERN") and self._is_symbol(
                        tokens[position + 1], "("
                    ):
                        variables.update(
                            self._name(item)
                            for item in tokens[position + 2 : pairs[position + 1]]
                            if self._is_name(item)
                        )
                pattern_ranges.append((start, end, variables))
        current = str(db_name).lower() if db_name else None
        for index, token in enumerate(tokens):
            if not self._is_name(token):
                continue
            if not (
                index + 1 < len(tokens)
                and self._is_symbol(tokens[index + 1], ".")
                and not (index > 0 and self._is_symbol(tokens[index - 1], "."))
            ):
                continue
            qualifier = self._name(token)
            if qualifier == current or qualifier in known_names:
                continue
            if any(
                start < index < end
                and qualifier in variables
                and not any(
                    start < scope.range_start <= index < scope.range_end <= end
                    for scope in scopes
                )
                for start, end, variables in pattern_ranges
            ):
                continue
            # 不在已知表、别名或 CTE 作用域内的限定名前缀按库名处理并鉴权。
            databases.add(qualifier)
        return sorted(databases)

    def query_masking(self, db_name=None, sql="", resultset=None):
        """按脱敏字段配置对每个输出列位置脱敏；无法确认敏感列输出位置时返回错误。"""
        if not resultset:
            return resultset
        statement, error = self._read_only_statement(sql)
        if error or not self._MASKABLE_SQL_RE.match(statement):
            return resultset
        if not resultset.column_list:
            resultset.error = "查询结果缺少列名，无法执行数据脱敏"
            return resultset
        try:
            self._mask_result(db_name, sql, resultset)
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
    def _combine_rules(results, column):
        errors = [value for status, value in results if status == "error"]
        if errors:
            return "error", errors[0]
        rules = [value for status, value in results if status == "ok"]
        masked = {rule for rule in rules if rule is not None}
        if not masked:
            return "ok", None
        if len(masked) > 1:
            return (
                "error",
                f"脱敏字段 {column} 的脱敏规则不唯一，无法确认其在结果中的位置",
            )
        if any(rule is None for rule in rules):
            return (
                "error",
                f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
            )
        return "ok", next(iter(masked))

    @staticmethod
    def _source_names(source):
        # 与 IoTDB 一致：写了别名后只能用别名限定列，未写别名时用表名；库名不能单独限定列。
        alias = source.get("alias")
        return {alias} if alias else set()

    def _resolve_source_rule(self, source, column, config, current_db, stack):
        if source["kind"] == "table":
            db = source["db"] or current_db
            return self._lookup_rule(config, db, source["table"], column)
        if source["kind"] == "derived":
            return self._resolve_derived_rule(
                source["branches"], column, config, current_db, stack
            )
        column = column.lower()
        if column in config["columns"]:
            return (
                "error",
                f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
            )
        return "ok", None

    def _resolve_derived_rule(self, branches, column, config, current_db, stack):
        key = (id(branches), column.lower())
        if key in stack:
            if column.lower() in config["columns"]:
                return (
                    "error",
                    f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
                )
            return "ok", None
        stack = stack | {key}
        if not branches:
            if column.lower() in config["columns"]:
                return (
                    "error",
                    f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
                )
            return "ok", None
        if len(branches) > 1:
            for branch in branches:
                for start, end in branch.items:
                    kind, _ = self._classify_item(branch.tokens, start, end)
                    if kind == "wildcard":
                        return (
                            "error",
                            "集合查询中使用了 *，无法确认脱敏字段在结果中的位置",
                        )
            first = branches[0]
            target = column.lower()
            positions = []
            for position, (start, end) in enumerate(first.items):
                kind, detail = self._classify_item(first.tokens, start, end)
                if kind == "column" and detail[1] == target:
                    positions.append(position)
                elif kind == "expr" and (
                    self._expr_output_name(first.tokens, start, end) == target
                ):
                    positions.append(position)
            if not positions:
                return "ok", None
            results = []
            for position in positions:
                for branch in branches:
                    if position >= len(branch.items):
                        return (
                            "error",
                            "集合查询的结果列名取自第一个子查询，无法确认脱敏字段在结果中的位置",
                        )
                    start, end = branch.items[position]
                    status, value = self._resolve_item_rule(
                        branch, start, end, config, current_db, stack
                    )
                    if status == "error":
                        return status, value
                    results.append((status, value))
            return self._combine_rules(results, column)
        status, value = self._resolve_output_name(
            branches[0], column, config, current_db, stack
        )
        return status, value

    def _resolve_item_rule(self, scope, start, end, config, current_db, stack):
        kind, detail = self._classify_item(scope.tokens, start, end)
        if kind == "invalid":
            return "error", detail
        if kind == "column":
            return self._resolve_parts(scope, detail[0], config, current_db, stack)
        if kind == "wildcard":
            return (
                "error",
                "集合查询中使用了 *，无法确认脱敏字段在结果中的位置",
            )
        return "ok", None

    def _resolve_output_name(self, scope, column, config, current_db, stack):
        column = column.lower()
        results = []
        matched = False
        tokens = scope.tokens
        for start, end in scope.items:
            kind, detail = self._classify_item(tokens, start, end)
            if kind == "column":
                parts, output = detail
                if output == column:
                    matched = True
                    results.append(
                        self._resolve_parts(scope, parts, config, current_db, stack)
                    )
            elif kind == "wildcard":
                matched = True
                target_sources = self._wildcard_sources(scope, tokens, start, end)
                results.append(
                    self._resolve_column_in_sources(
                        target_sources, column, config, current_db, stack
                    )
                )
            elif kind == "expr":
                output = self._expr_output_name(tokens, start, end)
                if output == column:
                    matched = True
                    results.append(
                        self._resolve_parts(scope, [column], config, current_db, stack)
                    )
        if not matched:
            return "ok", None
        return self._combine_rules(results, column)

    def _wildcard_sources(self, scope, tokens, start, end):
        parts = []
        for token in tokens[start:end]:
            if self._is_symbol(token, "*"):
                break
            if self._is_name(token):
                parts.append(self._name(token))
        if not parts:
            return list(scope.sources)
        matches = [
            source for source in scope.sources if parts[0] in self._source_names(source)
        ]
        if matches:
            return matches
        current = scope
        while current.parent is not None:
            current = current.parent
            matches = [
                source
                for source in current.sources
                if parts[0] in self._source_names(source)
            ]
            if matches:
                return matches
        return []

    def _resolve_column_in_sources(self, sources, column, config, current_db, stack):
        if not sources:
            if column.lower() in config["columns"]:
                return (
                    "error",
                    f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
                )
            return "ok", None
        results = [
            self._resolve_source_rule(source, column, config, current_db, stack)
            for source in sources
        ]
        return self._combine_rules(results, column)

    def _resolve_parts(self, scope, parts, config, current_db, stack):
        parts = [part.lower() for part in parts]
        column = parts[-1]
        if len(parts) == 1:
            if not scope.sources:
                if scope.parent is not None:
                    return self._resolve_parts(
                        scope.parent, parts, config, current_db, stack
                    )
                if column in config["columns"]:
                    return (
                        "error",
                        f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
                    )
                return "ok", None
            status, value = self._resolve_column_in_sources(
                scope.sources, column, config, current_db, stack
            )
            return status, value
        qualifier = parts[0]
        if len(parts) >= 3:
            db, table = parts[-3], parts[-2]
            matches = [
                source
                for source in scope.sources
                if source["kind"] == "table"
                and (source["db"] or current_db) == db
                and source["table"] == table
            ]
        else:
            matches = [
                source
                for source in scope.sources
                if qualifier in self._source_names(source)
            ]
        if not matches:
            if scope.parent is not None:
                status, value = self._resolve_parts(
                    scope.parent, parts, config, current_db, stack
                )
                if status == "error" or value is not None:
                    return status, value
            if column in config["columns"]:
                return (
                    "error",
                    f"无法确定脱敏字段 {column} 的来源，无法确认其在结果中的位置",
                )
            return "ok", None
        results = [
            self._resolve_source_rule(source, column, config, current_db, stack)
            for source in matches
        ]
        return self._combine_rules(results, column)

    def _expr_output_name(self, tokens, start, end):
        alias_index = self._alias_index(tokens, start, end)
        if alias_index is not None:
            return self._name(tokens[alias_index])
        return None

    def _check_expression(self, scope, start, end, ctx, stack):
        tokens = ctx["tokens"]
        config = ctx["config"]
        current_db = ctx["current_db"]
        nested = [
            child
            for child in ctx["scopes"]
            if child.range_start >= start
            and child.range_end <= end
            and child.range_start < child.range_end
        ]
        alias_index = self._alias_index(tokens, start, end)
        index = start
        while index < end:
            if index == alias_index:
                index += 1
                continue
            if any(child.range_start <= index < child.range_end for child in nested):
                index += 1
                continue
            token = tokens[index]
            if not self._is_name(token):
                index += 1
                continue
            if index > start and self._is_symbol(tokens[index - 1], "."):
                index += 1
                continue
            parts = [self._name(token)]
            cursor = index + 1
            while (
                cursor + 1 < end
                and self._is_symbol(tokens[cursor], ".")
                and self._is_name(tokens[cursor + 1])
            ):
                parts.append(self._name(tokens[cursor + 1]))
                cursor += 2
            is_function = cursor < end and self._is_symbol(tokens[cursor], "(")
            if not is_function:
                status, value = self._resolve_parts(
                    scope, parts, config, current_db, stack
                )
                if status == "error":
                    return value
                if value is not None:
                    return (
                        f"脱敏字段 {parts[-1]} 出现在投影表达式中，"
                        "无法确认其在结果中的位置"
                    )
            index = cursor
        memo = ctx["taint"]
        for child in nested:
            error = self._scope_taint(child, ctx, stack)
            if error:
                return error
        return ""

    def _scope_taint(self, scope, ctx, stack):
        key = id(scope)
        memo = ctx["taint"]
        if key in memo:
            return memo[key]
        memo[key] = ""
        tokens = ctx["tokens"]
        result = ""
        for start, end in scope.items:
            kind, detail = self._classify_item(tokens, start, end)
            if kind == "invalid":
                result = detail
                break
            if kind == "wildcard":
                result = "子查询的投影使用了 *，无法确认脱敏字段在结果中的位置"
                break
            if kind == "column":
                parts, _ = detail
                status, value = self._resolve_parts(
                    scope, parts, ctx["config"], ctx["current_db"], stack
                )
                if status == "error":
                    result = value
                    break
                if value is not None:
                    result = (
                        f"脱敏字段 {parts[-1]} 出现在投影表达式中，"
                        "无法确认其在结果中的位置"
                    )
                    break
            if kind == "expr":
                error = self._check_expression(scope, start, end, ctx, stack)
                if error:
                    result = error
                    break
        memo[key] = result
        return result

    def _validate_scopes(self, ctx):
        tokens = ctx["tokens"]
        for scope in ctx["scopes"]:
            for start, end in scope.items:
                kind, detail = self._classify_item(tokens, start, end)
                if kind == "invalid":
                    return detail
                if kind == "column":
                    parts, _ = detail
                    status, value = self._resolve_parts(
                        scope, parts, ctx["config"], ctx["current_db"], set()
                    )
                    if status == "error":
                        return value
                elif kind == "expr":
                    error = self._check_expression(scope, start, end, ctx, set())
                    if error:
                        return error
        return ""

    def _plan_for_scope(self, scope, ctx, column_list):
        tokens = ctx["tokens"]
        config = ctx["config"]
        current_db = ctx["current_db"]
        plan = {}
        errors = []
        classified = [
            (start, end, self._classify_item(tokens, start, end))
            for start, end in scope.items
        ]
        wildcard_items = [entry for entry in classified if entry[2][0] == "wildcard"]
        if wildcard_items:
            if len(classified) == 1 and len(wildcard_items) == 1:
                start, end, _ = classified[0]
                targets = self._wildcard_sources(scope, tokens, start, end)
                for position, name in enumerate(column_list):
                    status, value = self._resolve_column_in_sources(
                        targets, str(name), config, current_db, set()
                    )
                    if status == "error":
                        errors.append(value)
                    elif value is not None:
                        plan[position] = value
                return plan, errors[0] if errors else ""
            for start, end, (kind, detail) in classified:
                if kind == "invalid":
                    errors.append(detail)
                elif kind == "column":
                    status, value = self._resolve_parts(
                        scope, detail[0], config, current_db, set()
                    )
                    if status == "error" or value is not None:
                        errors.append(
                            "投影中同时使用了通配符和其他列，无法确认脱敏字段在结果中的位置"
                        )
                elif kind == "expr":
                    output = self._expr_output_name(tokens, start, end)
                    if output:
                        status, value = self._resolve_parts(
                            scope, [output], config, current_db, set()
                        )
                        if status == "error" or value is not None:
                            errors.append(
                                "投影中同时使用了通配符和其他列，无法确认脱敏字段在结果中的位置"
                            )
            for start, end, _ in wildcard_items:
                targets = self._wildcard_sources(scope, tokens, start, end)
                for name in column_list:
                    status, value = self._resolve_column_in_sources(
                        targets, str(name), config, current_db, set()
                    )
                    if status == "error" or value is not None:
                        errors.append(
                            "投影中同时使用了通配符和其他列，无法确认脱敏字段在结果中的位置"
                        )
                        break
            return {}, errors[0] if errors else ""
        if len(classified) != len(column_list):
            return (
                {},
                "查询结果列数与投影不一致，无法确认脱敏字段在结果中的位置",
            )
        for position, (start, end, (kind, detail)) in enumerate(classified):
            if kind == "invalid":
                errors.append(detail)
            elif kind == "column":
                status, value = self._resolve_parts(
                    scope, detail[0], config, current_db, set()
                )
                if status == "error":
                    errors.append(value)
                elif value is not None:
                    plan[position] = value
            elif kind == "expr":
                name = self._expr_output_name(tokens, start, end)
                if name is None:
                    name = str(column_list[position]).lower()
                if name in config["columns"]:
                    status, value = self._resolve_parts(
                        scope, [name], config, current_db, set()
                    )
                    if status == "error":
                        errors.append(value)
                    elif value is not None:
                        plan[position] = value
        return plan, errors[0] if errors else ""

    def _masking_plan(self, db_name, statement, column_list, config):
        tokens = self._lex_tokens(statement)
        pairs = self._paren_pairs(tokens)
        if self._has_column_alias_list(tokens, pairs):
            return {}, "查询使用了列别名列表，无法确认脱敏字段在结果中的位置"
        current_db = str(db_name).lower() if db_name else None
        is_query = self._is_word(tokens[0], "SELECT") or self._is_word(
            tokens[0], "WITH"
        )
        if not is_query:
            # SHOW DEVICES FROM db.table
            from_index = None
            for index, token in enumerate(tokens):
                if self._is_word(token, "FROM"):
                    from_index = index + 1
                    break
            parts = (
                self._read_name_chain(tokens, from_index, len(tokens))
                if from_index is not None
                else []
            )
            plan = {}
            errors = []
            db = parts[-2] if len(parts) >= 2 else current_db
            table = parts[-1]
            for position, name in enumerate(column_list):
                status, value = self._lookup_rule(config, db, table, str(name))
                if status == "error":
                    errors.append(value)
                elif value is not None:
                    plan[position] = value
            return plan, errors[0] if errors else ""
        names = {self._name(token) for token in tokens if self._is_name(token)}
        if any(self._is_word(token, "MATCH_RECOGNIZE") for token in tokens) and (
            names & config["columns"]
        ):
            return {}, "MATCH_RECOGNIZE 查询引用了脱敏字段，无法确认其在结果中的位置"
        branches, scopes = self._parse_query(tokens, 0, len(tokens), pairs)
        ctx = {
            "tokens": tokens,
            "config": config,
            "current_db": current_db,
            "scopes": scopes,
            "taint": {},
        }
        validation_error = self._validate_scopes(ctx)
        if len(branches) > 1:
            set_error = ""
            plan = {}
            for branch in branches:
                branch_plan, branch_error = self._plan_for_scope(
                    branch, ctx, column_list
                )
                if branch_error:
                    set_error = branch_error
                for start, end in branch.items:
                    kind, detail = self._classify_item(tokens, start, end)
                    if kind == "wildcard":
                        return (
                            {},
                            "集合查询中使用了 *，无法确认脱敏字段在结果中的位置",
                        )
                if branch_plan:
                    set_error = "集合查询的结果列名取自第一个子查询，无法确认脱敏字段在结果中的位置"
            if validation_error and "表达式" in validation_error:
                return {}, validation_error
            return plan, set_error
        if not branches:
            return {}, validation_error
        plan, plan_error = self._plan_for_scope(branches[0], ctx, column_list)
        return plan, validation_error or plan_error

    def _mask_result(self, db_name, sql, resultset):
        config = self._masking_config()
        if not config["columns"]:
            return
        statement, _ = self._read_only_statement(sql)
        plan, error = self._masking_plan(
            db_name, statement, resultset.column_list, config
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

    def _alias_index(self, tokens, start, end):
        """表达式投影末尾的输出别名位置；别名本身就是结果列名，按列名脱敏即可。"""
        if (
            end - start >= 3
            and self._is_word(tokens[end - 2], "AS")
            and self._is_name(tokens[end - 1])
        ):
            return end - 1
        if (
            end - start >= 2
            and tokens[end - 2].kind == "symbol"
            and tokens[end - 2].value == ")"
            and self._is_name(tokens[end - 1])
        ):
            return end - 1
        return None

    def _has_column_alias_list(self, tokens, pairs):
        """识别 t (a, b)、AS t (a, b)、(子查询) t (a, b) 和 WITH w (a, b) AS (...)。"""
        for open_index, close in pairs.items():
            inner = tokens[open_index + 1 : close]
            if not inner or len(inner) % 2 == 0:
                continue
            if not all(
                (
                    self._is_name(token)
                    if offset % 2 == 0
                    else (token.kind == "symbol" and token.value == ",")
                )
                for offset, token in enumerate(inner)
            ):
                continue
            if (
                close + 2 < len(tokens)
                and self._is_word(tokens[close + 1], "AS")
                and self._is_symbol(tokens[close + 2], "(")
            ):
                return True
            if open_index < 2:
                continue
            if not self._is_name(tokens[open_index - 1]):
                continue
            before = tokens[open_index - 2]
            if self._is_symbol(before, ")") or self._is_word(before, "AS"):
                return True
            if self._is_name(before):
                return True
        return False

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

    def execute_check(self, db_name=None, sql=""):
        result = ReviewSet(full_sql=sql)
        result.syntax_type = 2
        result.error_count = 1
        result.rows = [
            ReviewResult(
                id=1,
                errlevel=2,
                stagestatus="驳回不支持语句",
                errormessage="IoTDB 引擎当前仅支持只读 SQL 查询，不支持 SQL 上线/执行工单！",
                sql=sql,
                affected_rows=0,
                execute_time=0,
            )
        ]
        return result

    def execute(self, **kwargs):
        result = ReviewSet(full_sql=kwargs.get("sql", ""))
        result.error = "IoTDB 引擎当前仅支持只读 SQL 查询，不支持执行语句！"
        return result

    def execute_workflow(self, workflow):
        result = ReviewSet(full_sql=workflow.sqlworkflowcontent.sql_content)
        result.error = "IoTDB 引擎当前仅支持只读 SQL 查询，不支持执行工单！"
        return result
