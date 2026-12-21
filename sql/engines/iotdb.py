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
    _SELECT_RE = re.compile(r"^select\b", re.I)
    _SHOW_DATABASES_RE = re.compile(r"^show\s+databases$", re.I)
    _SET_OPERATORS = {"UNION", "EXCEPT", "INTERSECT"}
    # SHOW DEVICES 会返回 TAG/ATTRIBUTE 值，必须与 SELECT 一样进入列脱敏。
    _MASKABLE_SQL_RE = re.compile(r"^(?:select|show\s+devices)\b", re.I)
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
        if not statement:
            return "", "没有有效的SQL语句"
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

    def query_databases(self, db_name, sql):
        """返回查询涉及的全部库，供按库鉴权；返回 None 表示需要实例级权限。

        IoTDB 只能用 db.table 引用其他库，这种写法可以出现在子查询、CTE、派生表、
        JOIN 和表函数参数中，所以不按语句结构解析，而是按 IoTDB 词法收集所有限定名
        的起始前缀（db.table.col 只取 db）。
        """
        statement, error = self._read_only_statement(sql, db_name=db_name)
        if error:
            raise ValueError(error)
        if self._SHOW_DATABASES_RE.match(statement):
            # SHOW DATABASES 会列出实例账号可见的全部库名。
            return None
        tokens = self._lex_tokens(statement)
        self._paren_pairs(tokens)
        qualifiers, names = set(), set()
        for index, token in enumerate(tokens):
            if not self._is_name(token):
                continue
            previous_is_dot = (
                index > 0
                and tokens[index - 1].kind == "symbol"
                and tokens[index - 1].value == "."
            )
            next_is_dot = (
                index + 1 < len(tokens)
                and tokens[index + 1].kind == "symbol"
                and tokens[index + 1].value == "."
            )
            if next_is_dot and not previous_is_dot:
                qualifiers.add(self._name(token))
            else:
                names.add(self._name(token))
        current = str(db_name).lower() if db_name else None
        databases = {db_name} if db_name else set()
        # 限定名前缀若没有在语句里作为表名或别名出现，只能是库名。同时作为别名
        # 出现时（如 FROM sensor s ... s.device_id）再用实例库列表确认，避免把与库同名
        # 的别名当成表别名放过。
        ambiguous = set()
        for name in qualifiers - {current}:
            if name in names:
                ambiguous.add(name)
            else:
                databases.add(name)
        if ambiguous:
            existing = self._database_names()
            databases.update(existing[name] for name in ambiguous if name in existing)
        return sorted(databases)

    def _database_names(self):
        result = self.query(sql="SHOW DATABASES")
        if result.error:
            raise ValueError(f"获取 IoTDB 库列表失败：{result.error}")
        return {
            str(row[0]).lower(): str(row[0])
            for row in result.rows
            if row and row[0] is not None
        }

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
            self._mask_result(sql, resultset)
        except Exception as e:
            resultset.error = str(e) or "IoTDB 数据脱敏失败"
        return resultset

    def _mask_result(self, sql, resultset):
        masked = {
            mc.column_name.lower(): mc.rule_type
            for mc in DataMaskingColumns.objects.filter(
                instance=self.instance, active=True
            )
        }
        if not masked:
            return
        error = self._trace_masked_columns(sql, masked)
        # 同名列可能重复出现（SELECT a, a），每个位置都要脱敏。
        positions = [
            (index, masked[str(column).lower()])
            for index, column in enumerate(resultset.column_list)
            if str(column).lower() in masked
        ]
        resultset.mask_rule_hit = bool(positions)
        if positions:
            rules = {}
            rows = [list(row) for row in resultset.rows]
            for index, rule_type in positions:
                if rule_type not in rules:
                    rules[rule_type] = self._masking_rule(rule_type)
                pattern, replacement = rules[rule_type]
                for row in rows:
                    if row[index] is not None:
                        row[index] = pattern.sub(replacement, str(row[index]))
            resultset.rows = [tuple(row) for row in rows]
            resultset.is_masked = True
        if error:
            raise ValueError(error)

    @staticmethod
    def _masking_rule(rule_type):
        rule = DataMaskingRules.objects.get(rule_type=rule_type)
        pattern = re.compile(rule.rule_regex, re.I | re.S)
        replacement = "".join(
            "****" if group == int(rule.hide_group) else f"\\{group}"
            for group in range(1, pattern.groups + 1)
        )
        return pattern, replacement

    def _trace_masked_columns(self, sql, masked):
        """把敏感列经过别名后的输出列名并入 masked；无法确认敏感列输出位置时返回错误。"""
        statement, error = self._read_only_statement(sql)
        if error:
            return error
        if not self._SELECT_RE.match(statement):
            # SHOW DEVICES 的列名就是 TAG/ATTRIBUTE 名，按列名脱敏即可。
            return ""
        tokens = self._lex_tokens(statement)
        pairs = self._paren_pairs(tokens)
        if self._has_column_alias_list(tokens, pairs):
            return "查询使用了列别名列表，无法确认脱敏字段在结果中的位置"
        names = {self._name(token) for token in tokens if self._is_name(token)}
        if any(self._is_word(token, "MATCH_RECOGNIZE") for token in tokens) and (
            names & set(masked)
        ):
            return "MATCH_RECOGNIZE 查询引用了脱敏字段，无法确认其在结果中的位置"
        selects = self._select_lists(tokens, 0, len(tokens), pairs)
        # 投影中只有简单列引用可以确定输出位置；先传播别名，直到没有新的敏感输出列名。
        changed = True
        while changed:
            changed = False
            for _, _, items in selects:
                for start, end in items:
                    kind, detail = self._classify_item(tokens, start, end)
                    if kind == "column":
                        column, output = detail
                        if column in masked and output not in masked:
                            masked[output] = masked[column]
                            changed = True
        set_query = any(self._is_set_operator(token) for token in tokens)
        memo = {}
        for _, _, items in selects:
            for start, end in items:
                kind, detail = self._classify_item(tokens, start, end)
                if kind == "invalid":
                    return detail
                if kind == "wildcard":
                    if set_query:
                        return "集合查询中使用了 *，无法确认脱敏字段在结果中的位置"
                    continue
                if kind == "column":
                    if set_query and detail[0] in masked:
                        return "集合查询的结果列名取自第一个子查询，无法确认脱敏字段在结果中的位置"
                    continue
                tainted = self._item_taint(tokens, start, end, selects, masked, memo)
                if tainted:
                    if set_query:
                        return "集合查询的结果列名取自第一个子查询，无法确认脱敏字段在结果中的位置"
                    return (
                        f"脱敏字段 {tainted} 出现在投影表达式中，"
                        "无法确认其在结果中的位置"
                    )
        return ""

    def _select_lists(self, tokens, start, end, pairs):
        """返回 (SELECT 位置, 结束位置, 各投影项范围)，并递归收集子查询中的 SELECT。"""
        selects = []
        index = start
        while index < end:
            token = tokens[index]
            if token.kind == "symbol" and token.value == "(":
                selects.extend(
                    self._select_lists(tokens, index + 1, pairs[index], pairs)
                )
                index = pairs[index] + 1
                continue
            if not self._is_word(token, "SELECT"):
                index += 1
                continue
            select_start = index
            cursor = index + 1
            while cursor < end and (
                self._is_word(tokens[cursor], "DISTINCT")
                or self._is_word(tokens[cursor], "ALL")
            ):
                cursor += 1
            items = []
            item_start = cursor
            while cursor < end:
                current = tokens[cursor]
                if self._is_word(current, "FROM") or self._is_set_operator(current):
                    break
                if current.kind == "symbol" and current.value == "(":
                    selects.extend(
                        self._select_lists(tokens, cursor + 1, pairs[cursor], pairs)
                    )
                    cursor = pairs[cursor] + 1
                    continue
                if current.kind == "symbol" and current.value == ",":
                    items.append((item_start, cursor))
                    item_start = cursor + 1
                cursor += 1
            items.append((item_start, cursor))
            # 子查询的范围延伸到所在括号或语句末尾，WHERE 等子句中的引用也算在子查询内。
            selects.append((select_start, end, items))
            index = cursor
        return selects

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
                and tokens[position].kind == "symbol"
                and tokens[position].value == "."
                and self._is_name(tokens[position + 1])
            ):
                parts.append(self._name(tokens[position + 1]))
                position += 2
            if position == end:
                return "column", (parts[-1], parts[-1])
            if self._is_word(tokens[position], "AS"):
                position += 1
            if position + 1 == end and self._is_name(tokens[position]):
                return "column", (parts[-1], self._name(tokens[position]))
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

    def _item_taint(self, tokens, start, end, selects, masked, memo):
        """返回投影表达式中无法脱敏的敏感字段名，没有则返回 None。"""
        nested = [
            (select_index, select_start, select_end)
            for select_index, (select_start, select_end, _) in enumerate(selects)
            if select_start >= start and select_end <= end
        ]
        alias_index = self._alias_index(tokens, start, end)
        for index in range(start, end):
            if index == alias_index:
                continue
            if any(
                select_start <= index < select_end
                for _, select_start, select_end in nested
            ):
                continue
            token = tokens[index]
            if self._is_name(token) and self._name(token) in masked:
                return self._name(token)
        for select_index, _, _ in nested:
            name = self._select_taint(tokens, select_index, selects, masked, memo)
            if name:
                return name
        return None

    def _select_taint(self, tokens, select_index, selects, masked, memo):
        """子查询的输出里含有敏感字段时返回字段名。"""
        if select_index in memo:
            return memo[select_index]
        memo[select_index] = None
        _, _, items = selects[select_index]
        taint = None
        for start, end in items:
            kind, detail = self._classify_item(tokens, start, end)
            if kind == "wildcard":
                taint = "*"
                break
            if kind == "column" and (detail[0] in masked or detail[1] in masked):
                taint = detail[1] if detail[1] in masked else detail[0]
                break
            if kind == "expr":
                taint = self._item_taint(tokens, start, end, selects, masked, memo)
                if taint:
                    break
        memo[select_index] = taint
        return taint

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
                and tokens[close + 2].kind == "symbol"
                and tokens[close + 2].value == "("
            ):
                return True
            if open_index < 2:
                continue
            if not self._is_name(tokens[open_index - 1]):
                continue
            before = tokens[open_index - 2]
            if before.kind == "symbol" and before.value == ")":
                return True
            if self._is_word(before, "AS"):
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
