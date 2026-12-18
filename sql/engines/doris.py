# -*- coding: UTF-8 -*-
from sql.utils.sql_utils import get_syntax_type, remove_comments
from sql.engines.mysql import MysqlEngine
from .models import ResultSet, ReviewResult, ReviewSet
from common.utils.timer import FuncTimer
from common.config import SysConfig
from MySQLdb.constants import FIELD_TYPE
import traceback
import MySQLdb
import pymysql
import sqlparse
import logging
import re

logger = logging.getLogger("default")


class DorisEngine(MysqlEngine):
    name = "Doris"
    info = "Doris engine"

    auto_backup = False

    @property
    def seconds_behind_master(self):
        # MySQL replication status does not apply to Doris. Reading it can
        # close the selected-database connection while fetching server_version.
        return None

    @property
    def server_version(self):
        sql = "show frontends"
        result = self.query(sql=sql)

        # Find Version column by name (robust against column reordering/additions)
        if not result.rows:
            raise ValueError("No frontend information returned from 'show frontends'")

        version_col_index = None
        if result.column_list:
            # Search for 'Version' column by name
            for idx, col_name in enumerate(result.column_list):
                if col_name.lower() == "version":
                    version_col_index = idx
                    break

        # Fallback: if no column_list or Version column not found, use -2 (second-to-last)
        if version_col_index is None:
            version_col_index = -2

        # Extract version string: "doris-2.1.11-rc01-97b77e6cda"
        version_string = result.rows[0][version_col_index]

        # Vendor prefixes may contain multiple hyphen-separated components,
        # e.g. "tencent-cdw-doris-3.0.9-...". Locate the numeric release instead
        # of assuming it is the second component.
        version_match = re.search(
            r"(?:^|-)(\d+)\.(\d+)\.(\d+)(?:$|[-+])", version_string
        )
        if version_match is None:
            raise ValueError(f"Unexpected version format: '{version_string}'")

        return tuple(int(n) for n in version_match.groups())

    forbidden_databases = [
        "__internal_schema",
        "INFORMATION_SCHEMA",
        "information_schema",
    ]

    def processlist(
        self,
        command_type,
        base_sql="select id, user, host, catalog, db, command, time, state, query_id, ifnull(info,'') as info, fe from information_schema.processlist",
        **kwargs,
    ):
        return super(DorisEngine, self).processlist(command_type, base_sql)

    def get_kill_command(self, thread_ids, thread_ids_check=False):
        return super(DorisEngine, self).get_kill_command(thread_ids, thread_ids_check)

    def kill(self, thread_ids, thread_ids_check=False):
        return super(DorisEngine, self).kill(thread_ids, thread_ids_check)

    def execute_check(self, db_name=None, sql=""):
        """上线单执行前的检查, 返回Review set"""
        check_result = ReviewSet(full_sql=sql)
        # 禁用/高危语句检查
        line = 1
        critical_ddl_regex = self.config.get("critical_ddl_regex", "")
        p = re.compile(critical_ddl_regex)
        check_result.syntax_type = 2  # TODO 工单类型 0、其他 1、DDL，2、DML
        for statement in sqlparse.split(sql):
            statement = sqlparse.format(statement, strip_comments=True)
            # 禁用语句
            if re.match(r"^select|^show|^explain", statement.lower()):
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
            # 驳回未带where数据修改语句，如确实需做全部删除或更新，显示的带上where 1=1
            elif re.match(
                r"^update((?!where).)*$|^delete((?!where).)*$", statement.lower()
            ):
                result = ReviewResult(
                    id=line,
                    errlevel=2,
                    stagestatus="驳回未带where数据修改",
                    errormessage="数据修改需带where条件！",
                    sql=statement,
                )
            # 正常语句
            else:
                result = ReviewResult(
                    id=line,
                    errlevel=0,
                    stagestatus="Audit completed",
                    errormessage="None",
                    sql=statement,
                    affected_rows=0,
                    execute_time=0,
                )
            # 判断工单类型
            if get_syntax_type(statement) == "DDL":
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
        return self.execute(
            db_name=workflow.db_name, sql=workflow.sqlworkflowcontent.sql_content
        )

    def execute(self, db_name=None, sql="", close_conn=True):
        """执行sql语句 返回 Review set"""
        execute_result = ReviewSet(full_sql=sql)
        conn = self.get_connection(db_name=db_name)
        rowid = 1
        effect_row = 0
        sql_list = sqlparse.split(sql)
        for statement in sql_list:
            try:
                cursor = conn.cursor()
                with FuncTimer() as t:
                    effect_row = cursor.execute(statement)
                cursor.close()
                execute_result.rows.append(
                    ReviewResult(
                        id=rowid,
                        errlevel=0,
                        stagestatus="Execute Successfully",
                        errormessage="None",
                        sql=statement,
                        affected_rows=effect_row,
                        execute_time=t.cost,
                    )
                )
            except Exception as e:
                logger.warning(
                    f"{self.name} 命令执行报错，语句：{sql}， 错误信息：{traceback.format_exc()}"
                )
                execute_result.error = str(e)
                execute_result.rows.append(
                    ReviewResult(
                        id=rowid,
                        errlevel=2,
                        stagestatus="Execute Failed",
                        errormessage=f"异常信息：{e}",
                        sql=statement,
                        affected_rows=effect_row,
                        execute_time=t.cost,
                    )
                )
                break
            rowid += 1
        if execute_result.error:
            for statement in sql_list[rowid:]:
                execute_result.rows.append(
                    ReviewResult(
                        id=rowid + 1,
                        errlevel=2,
                        stagestatus="Audit Completed",
                        errormessage="前序语句失败, 未执行",
                        sql=statement,
                        affected_rows=0,
                        execute_time=0,
                    )
                )
                rowid += 1
        if close_conn:
            self.close()
        return execute_result

    def get_long_transaction(self, *args, **kwargs):
        # 不支持的方法需要抛出错误
        raise AttributeError(
            f"{self.__class__.__name__} has no attribute 'get_long_transaction'"
        )

    def trxandlocks(self, *args, **kwargs):
        raise AttributeError(
            f"{self.__class__.__name__} has no attribute 'trxandlocks'"
        )
