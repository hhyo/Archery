# -*- coding: UTF-8 -*-
import logging
import re

import sqlparse
from iotdb.table_session import TableSession, TableSessionConfig
from iotdb.utils.IoTDBConstants import TSDataType

from . import EngineBase
from .models import ResultSet, ReviewResult, ReviewSet
from sql.utils.data_masking import simple_column_mask

logger = logging.getLogger("default")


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
            return "", (
                "仅支持 SELECT、DESC/DESCRIBE 当前库的表、SHOW DATABASES、"
                "SHOW TABLES、SHOW DEVICES FROM 只读查询！"
            )
        if self._references_system_database(statement, db_name):
            return "", "不支持查询 IoTDB 系统库！"
        return statement, ""

    def _references_system_database(self, statement, db_name):
        # information_schema 中的 queries、regions、configurations 等表与运维类
        # SHOW 返回相同的运行信息，普通查询同样不开放。
        if db_name and str(db_name).lower() in self._SYSTEM_DATABASES:
            return True
        return bool(self._SYSTEM_DATABASE_RE.search(statement))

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
