from django.utils.translation import gettext as _

# -*- coding: UTF-8 -*-
"""ClickHouse engine using HTTP protocol for compatibility with newer server versions.

The native TCP protocol (clickhouse-driver) only supports ClickHouse up to ~v20.10
(revision 54468). Newer versions like 23.x and above use a revised protocol that
causes "Unknown packet" errors. This engine uses the HTTP interface (port 8123)
which is protocol-version-independent.

The HTTP port is configurable via the SysConfig key 'ck_http_port', defaulting to 8123.
"""

import json
import urllib.request
import urllib.parse
import urllib.error
from sql.utils.sql_utils import get_syntax_type
from .models import ResultSet, ReviewResult, ReviewSet
from common.utils.timer import FuncTimer
from common.config import SysConfig
from . import EngineBase
import sqlparse
import logging
import re

logger = logging.getLogger("default")

DEFAULT_HTTP_PORT = 8123


class ClickHouseEngine(EngineBase):
    test_query = "SELECT 1"

    def __init__(self, instance=None):
        super(ClickHouseEngine, self).__init__(instance=instance)
        self.config = SysConfig()
        self.http_port = int(self.config.get("ck_http_port", DEFAULT_HTTP_PORT))
        self._server_version = None

    @property
    def http_url(self):
        host = self.host
        if "," in host:
            host = host.split(",")[0].strip()
        return f"http://{host}:{self.http_port}"

    def _build_url(self, db_name=None, params=None):
        query_params = {
            "user": self.user,
            "password": self.password,
        }
        if db_name:
            query_params["database"] = db_name
        if params:
            for key, val in params.items():
                query_params[f"param_{key}"] = str(val)
        return f"{self.http_url}/?{urllib.parse.urlencode(query_params)}"

    def _http_execute(self, sql, db_name=None, timeout=30, params=None, want_json=True):
        """Execute SQL via ClickHouse HTTP interface.

        For queries that return data, appends FORMAT JSONCompact to get structured
        results. For DDL/DML statements, sends the SQL directly.

        Returns:
            - If want_json and query returns data: dict with 'meta', 'data', 'rows'
            - Otherwise: raw response string
        """
        is_query = bool(re.match(r"^select|^show|^explain|^with|^desc", sql.strip(), re.I))

        if want_json and is_query:
            # Don't add FORMAT if SQL already has one
            if re.search(r"\bFORMAT\b", sql, re.I):
                sql_to_send = sql.rstrip(";").rstrip()
            else:
                sql_to_send = sql.rstrip(";").rstrip() + " FORMAT JSONCompact"
        else:
            sql_to_send = sql

        url = self._build_url(db_name=db_name, params=params)
        req = urllib.request.Request(url, data=sql_to_send.encode("utf-8"), method="POST")
        req.add_header("Content-Type", "text/plain; charset=utf-8")

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace")
            # CK HTTP errors contain the error message in the body
            raise Exception(error_body.split("Stack trace")[0].strip())
        except Exception as e:
            raise e

        if want_json and is_query:
            try:
                return json.loads(body)
            except json.JSONDecodeError:
                # If JSON parsing fails, return raw body
                return body
        return body

    def get_connection(self, db_name=None):
        """HTTP connections are stateless, this returns the URL for reference."""
        if not self.conn:
            self.conn = self._build_url(db_name=db_name)
        return self.conn

    name = "ClickHouse"
    info = "ClickHouse engine"

    def escape_string(self, value: str) -> str:
        """字符串参数转义"""
        # Simple escaping for CK identifiers
        return value.replace("\\", "\\\\").replace("'", "\\'")

    @property
    def auto_backup(self):
        return False

    @property
    def server_version(self):
        if self._server_version:
            return self._server_version
        try:
            result = self._http_execute("SELECT version()", timeout=10)
            if isinstance(result, dict):
                version_str = result["data"][0][0]
            else:
                version_str = result.strip()
            # Parse version like "23.3.22.3" or "23.3.22.3-altinity-stable"
            version_parts = version_str.split(" ")[0].split(".")
            self._server_version = tuple(int(n) for n in version_parts[:3])
        except Exception as e:
            logger.warning(f"ClickHouse获取版本失败: {e}")
            self._server_version = (0, 0, 0)
        return self._server_version

    def get_table_engine(self, tb_name):
        """获取某个table的engine type"""
        db, tb = tb_name.split(".", 1)
        sql = "SELECT engine FROM system.tables WHERE database = {db:String} AND name = {tb:String} FORMAT JSONCompact"
        try:
            result = self._http_execute(
                sql, params={"db": db, "tb": tb}, timeout=30
            )
            if isinstance(result, dict) and result["data"]:
                return {"status": 1, "engine": result["data"][0][0]}
        except Exception:
            pass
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
            database = {db_name:String}
        and table = {tb_name:String}"""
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
        sql = f"show create table `{tb_name}`"
        result = self.query(db_name=db_name, sql=sql)

        result.rows[0] = (tb_name,) + (
            result.rows[0][0].replace("(", "(\n ").replace(",", ",\n "),
        )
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
            raw = self._http_execute(sql, db_name=db_name, params=parameters)
            if isinstance(raw, dict):
                # JSONCompact format: {"meta": [{"name": "col1"...}], "data": [["val1"...]], "rows": N}
                result_set.column_list = [col["name"] for col in raw.get("meta", [])]
                result_set.rows = [tuple(row) for row in raw.get("data", [])]
                if int(limit_num) > 0:
                    result_set.rows = result_set.rows[:int(limit_num)]
                result_set.affected_rows = len(result_set.rows)
            else:
                # Non-JSON response (shouldn't happen for SELECT, but handle gracefully)
                result_set.error = f"Unexpected response format: {str(raw)[:200]}"
        except Exception as e:
            logger.warning(f"ClickHouse语句执行报错，语句：{sql}，错误信息{e}")
            result_set.error = str(e).split("Stack trace")[0]
        finally:
            if close_conn:
                self.close()
        return result_set

    def query_check(self, db_name=None, sql=""):
        # 查询语句的检查、注释去除、切分
        result = {"msg": "", "bad_query": False, "filtered_sql": sql, "has_star": False}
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
            explain_result = self.query(db_name=db_name, sql=f"explain {sql}")
            if explain_result.error:
                result["bad_query"] = True
                result["msg"] = explain_result.error

        return result

    def filter_sql(self, sql="", limit_num=0):
        # 对查询sql增加limit限制
        sql = sql.rstrip(";").strip()
        if re.match(r"^select", sql, re.I):
            limit_n = re.compile(r"limit\s+(\d+)\s*$", re.I)
            limit_offset = re.compile(r"limit\s+(\d+)\s+offset\s+(\d+)\s*$", re.I)
            offset_comma_limit = re.compile(r"limit\s+(\d+)\s*,\s*(\d+)\s*$", re.I)
            if limit_n.search(sql):
                sql_limit = limit_n.search(sql).group(1)
                limit_num = min(int(limit_num), int(sql_limit))
                sql = limit_n.sub(f"limit {limit_num};", sql)
            elif limit_offset.search(sql):
                sql_limit = limit_offset.search(sql).group(1)
                sql_offset = limit_offset.search(sql).group(2)
                limit_num = min(int(limit_num), int(sql_limit))
                sql = limit_offset.sub(f"limit {limit_num} offset {sql_offset};", sql)
            elif offset_comma_limit.search(sql):
                sql_offset = offset_comma_limit.search(sql).group(1)
                sql_limit = offset_comma_limit.search(sql).group(2)
                limit_num = min(int(limit_num), int(sql_limit))
                sql = offset_comma_limit.sub(f"limit {sql_offset},{limit_num};", sql)
            else:
                sql = f"{sql} limit {limit_num};"
        else:
            sql = f"{sql};"
        return sql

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
        if self.server_version >= (21, 1, 2):
            explain_result = self.query(db_name=db_name, sql=f"explain ast {statement}")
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

        check_result = ReviewSet(full_sql=sql)
        line = 1
        critical_ddl_regex = self.config.get("critical_ddl_regex", "")
        p = re.compile(critical_ddl_regex)
        check_result.syntax_type = 2

        for statement in sql_list:
            statement = statement.rstrip(";")
            if re.match(r"^select|^show", statement, re.M | re.IGNORECASE):
                result = ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="驳回不支持语句",
                    errormessage="仅支持DML和DDL语句，查询语句请使用SQL查询功能！",
                    sql=statement,
                )
            elif critical_ddl_regex and p.match(statement.strip().lower()):
                result = ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="驳回高危SQL",
                    errormessage="禁止提交匹配" + critical_ddl_regex + "条件的语句！",
                    sql=statement,
                )
            elif re.match(r"^alter", statement, re.M | re.IGNORECASE):
                if re.match(r"^alter\s+table\s+(.+?)\s+", statement, re.M | re.IGNORECASE):
                    table_name = re.match(
                        r"^alter\s+table\s+(.+?)\s+", statement, re.M | re.IGNORECASE
                    ).group(1)
                    if "." not in table_name:
                        table_name = f"{db_name}.{table_name}"
                    table_engine = self.get_table_engine(table_name)["engine"]
                    table_exist = self.get_table_engine(table_name)["status"]
                    if table_exist == 1:
                        if not table_engine.endswith("MergeTree") and table_engine not in ("Merge", "Distributed"):
                            result = ReviewResult(
                                id=line, errlevel=2, stagestatus="驳回不支持SQL",
                                errormessage="ALTER TABLE仅支持*MergeTree，Merge以及Distributed等引擎表！",
                                sql=statement,
                            )
                        else:
                            if re.match(r"^alter\s+table\s+(.+?)\s+(delete|update)\s+", statement, re.M | re.IGNORECASE):
                                if not table_engine.endswith("MergeTree"):
                                    result = ReviewResult(
                                        id=line, errlevel=2, stagestatus="驳回不支持SQL",
                                        errormessage="DELETE与UPDATE仅支持*MergeTree引擎表！",
                                        sql=statement,
                                    )
                                else:
                                    result = self.explain_check(check_result, db_name, line, statement)
                            else:
                                result = self.explain_check(check_result, db_name, line, statement)
                    else:
                        result = ReviewResult(
                            id=line, errlevel=2, stagestatus="表不存在",
                            errormessage=f"表 {table_name} 不存在！", sql=statement,
                        )
                else:
                    result = self.explain_check(check_result, db_name, line, statement)
            elif re.match(r"^truncate\s+table\s+(.+?)(\s|$)", statement, re.M | re.IGNORECASE):
                table_name = re.match(r"^truncate\s+table\s+(.+?)(\s|$)", statement, re.M | re.IGNORECASE).group(1)
                if "." not in table_name:
                    table_name = f"{db_name}.{table_name}"
                table_engine = self.get_table_engine(table_name)["engine"]
                table_exist = self.get_table_engine(table_name)["status"]
                if table_exist == 1:
                    if table_engine in ("View", "File", "URL", "Buffer", "Null"):
                        result = ReviewResult(
                            id=line, errlevel=2, stagestatus="驳回不支持SQL",
                            errormessage="TRUNCATE不支持View,File,URL,Buffer和Null表引擎！",
                            sql=statement,
                        )
                    else:
                        result = self.explain_check(check_result, db_name, line, statement)
                else:
                    result = ReviewResult(
                        id=line, errlevel=2, stagestatus="表不存在",
                        errormessage=f"表 {table_name} 不存在！", sql=statement,
                    )
            elif re.match(r"^insert", statement, re.M | re.IGNORECASE):
                if re.match(r"^insert\s+into\s+([a-zA-Z_][0-9a-zA-Z_.]+)([\w\W]*?)(values|format|select)(\s+|\()", statement, re.M | re.IGNORECASE):
                    table_name = re.match(
                        r"^insert\s+into\s+([a-zA-Z_][0-9a-zA-Z_.]+)([\w\W]*?)(values|format|select)(\s+|\()",
                        statement, re.M | re.IGNORECASE
                    ).group(1)
                    if "." not in table_name:
                        table_name = f"{db_name}.{table_name}"
                    table_exist = self.get_table_engine(table_name)["status"]
                    if table_exist == 1:
                        result = ReviewResult(
                            id=line, errlevel=0, stagestatus="Audit completed",
                            errormessage="None", sql=statement, affected_rows=0, execute_time=0,
                        )
                    else:
                        result = ReviewResult(
                            id=line, errlevel=2, stagestatus="表不存在",
                            errormessage=f"表 {table_name} 不存在！", sql=statement,
                        )
                else:
                    result = ReviewResult(
                        id=line, errlevel=2, stagestatus="驳回不支持SQL",
                        errormessage="INSERT语法不正确！", sql=statement,
                    )
            else:
                result = self.explain_check(check_result, db_name, line, statement)

            if check_result.syntax_type == 2:
                if get_syntax_type(statement, parser=False, db_type="mysql") == "DDL":
                    check_result.syntax_type = 1
            check_result.rows += [result]
            line += 1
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
        for statement in sql_list:
            with FuncTimer() as t:
                result = self.execute(db_name=workflow.db_name, sql=statement, close_conn=True)
            if not result.error:
                execute_result.rows.append(
                    ReviewResult(
                        id=line, errlevel=0, stagestatus="Execute Successfully",
                        errormessage="None", sql=statement, affected_rows=0, execute_time=t.cost,
                    )
                )
                line += 1
            else:
                execute_result.error = result.error
                execute_result.rows.append(
                    ReviewResult(
                        id=line, errlevel=2, stagestatus="Execute Failed",
                        errormessage=f"异常信息：{result.error}",
                        sql=statement, affected_rows=0, execute_time=0,
                    )
                )
                line += 1
                for statement in sql_list[line - 1:]:
                    execute_result.rows.append(
                        ReviewResult(
                            id=line, errlevel=0, stagestatus="Audit completed",
                            errormessage=f"前序语句失败, 未执行",
                            sql=statement, affected_rows=0, execute_time=0,
                        )
                    )
                    line += 1
                break
        return execute_result

    def execute(self, db_name=None, sql="", close_conn=True, parameters=None):
        """原生执行语句"""
        result = ResultSet(full_sql=sql)
        try:
            for statement in sqlparse.split(sql):
                self._http_execute(statement.strip(), db_name=db_name, params=parameters, want_json=False)
        except Exception as e:
            logger.warning(f"ClickHouse语句执行报错，语句：{sql}，错误信息{e}")
            result.error = str(e).split("Stack trace")[0]
        if close_conn:
            self.close()
        return result

    def get_group_tables_by_db(self, db_name):
        """获取首字符分组的table列表，返回一个dict"""
        data = {}
        sql = """SELECT
                    name,
                    comment
                FROM
                    system.tables
                WHERE
                    database = {db_name:String}"""
        result = self.query(db_name=db_name, sql=sql, parameters={"db_name": db_name})
        for row in result.rows:
            table_name, table_cmt = row[0], row[1]
            if table_name[0] not in data:
                data[table_name[0]] = list()
            data[table_name[0]].append([table_name, table_cmt])
        return data

    def get_table_meta_data(self, db_name, tb_name, **kwargs):
        """数据字典页面使用：获取表格的元信息"""
        sql = """SELECT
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
                    database = {db_name:String}
                    AND name = {tb_name:String}"""
        _meta_data = self.query(
            db_name=db_name, sql=sql, parameters={"db_name": db_name, "tb_name": tb_name},
        )
        return {"column_list": _meta_data.column_list, "rows": _meta_data.rows[0]}

    def get_table_desc_data(self, db_name, tb_name, **kwargs):
        """获取表格字段信息"""
        sql = """SELECT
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
                    database = {db_name:String}
                    AND table = {tb_name:String}
                ORDER BY position"""
        _desc_data = self.query(
            db_name=db_name, sql=sql, parameters={"db_name": db_name, "tb_name": tb_name},
        )
        return {"column_list": _desc_data.column_list, "rows": _desc_data.rows}

    def get_table_index_data(self, db_name, tb_name, **kwargs):
        """获取表格索引信息（ClickHouse的data skipping index）"""
        sql = """SELECT
                    name as `索引名`,
                    type_full as `索引类型`,
                    expr as `索引表达式`,
                    granularity as `粒度`
                FROM
                    system.data_skipping_indices
                WHERE
                    database = {db_name:String}
                    AND table = {tb_name:String}"""
        _index_data = self.query(
            db_name=db_name, sql=sql, parameters={"db_name": db_name, "tb_name": tb_name},
        )
        return {"column_list": _index_data.column_list, "rows": _index_data.rows}

    def get_tables_metas_data(self, db_name, **kwargs):
        """获取数据库所有表格信息，用作数据字典导出接口"""
        sql_tbs = """SELECT
                        name as TABLE_NAME,
                        comment as TABLE_COMMENT,
                        engine as ENGINE
                    FROM
                        system.tables
                    WHERE
                        database = {db_name:String}
                    ORDER BY name"""
        result = self.query(
            db_name=db_name, sql=sql_tbs, close_conn=False,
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
            sql_cols = """SELECT
                            name as COLUMN_NAME,
                            type as COLUMN_TYPE,
                            default_expression as COLUMN_DEFAULT,
                            is_in_primary_key as IS_IN_PRIMARY_KEY,
                            comment as COLUMN_COMMENT
                        FROM
                            system.columns
                        WHERE
                            database = {db_name:String}
                            AND table = {tb_name:String}
                        ORDER BY position"""
            query_result = self.query(
                db_name=db_name, sql=sql_cols, close_conn=False,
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

    def close(self):
        """HTTP connections are stateless, just clear the reference."""
        self.conn = None
