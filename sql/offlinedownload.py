# -*- coding: UTF-8 -*-
import logging
import os
import re
import tempfile
import csv
import hashlib
import shutil
import datetime
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
import zipfile
import sqlparse
import time
import traceback
import gc

import simplejson as json
import pandas as pd
from django.http import JsonResponse, FileResponse
from django.utils.translation import gettext as _


from sql.models import SqlWorkflow, AuditEntry
from sql.engines import EngineBase
from sql.engines.models import ReviewSet, ReviewResult
from sql.storage import DynamicStorage
from sql.utils.data_masking import contains_union
from sql.utils.sql_review import can_view
from sql.engines import get_engine
from common.config import SysConfig
from common.utils.extend_json_encoder import plain_decimal

logger = logging.getLogger("default")

SQL_COUNT_ENGINES = {
    "mysql",
    "mssql",
    "pgsql",
    "gaussdb",
    "oracle",
    "phoenix",
    "odps",
    "clickhouse",
    "cassandra",
    "doris",
}

LINE_BASED_COMMAND_ENGINES = {"redis", "memcached"}
MQ_EXPORT_UNSUPPORTED = frozenset({"mqtt", "rabbitmq"})


def get_single_export_statement(raw_sql, db_type):
    """Return one export statement while preserving non-SQL native commands."""
    sql = raw_sql.strip()
    if db_type in SQL_COUNT_ENGINES:
        sql = sqlparse.format(sql, strip_comments=True)
        sql_list = sqlparse.split(sql)
        return sql_list, sql

    if db_type in LINE_BASED_COMMAND_ENGINES:
        sql_list = [line.strip() for line in sql.splitlines() if line.strip()]
        return sql_list, sql

    sql = sql.rstrip(";").strip()
    if ";" in sql:
        return [stmt.strip() for stmt in sql.split(";") if stmt.strip()], sql
    return [sql] if sql else [], sql


def restore_unmasked_types(original_rows, masked_rows):
    """还原未命中脱敏规则时被转成字符串的原始值。

    MSSQL 的 brute_mask 会把所有单元格 str() 一遍，导致未命中的数字、NULL
    在导出（SQL/JSON 等）里变成字符串。未命中时脱敏结果等于 str(原始值)，
    此时恢复原始值及其类型；命中规则的值仍保留掩码字符串。
    """
    if len(original_rows) != len(masked_rows):
        return masked_rows
    restored = []
    for original_row, masked_row in zip(original_rows, masked_rows):
        if len(original_row) != len(masked_row):
            restored.append(masked_row)
            continue
        row = []
        for original, masked in zip(original_row, masked_row):
            if isinstance(masked, str) and masked == str(original):
                row.append(original)
            else:
                row.append(masked)
        restored.append(tuple(row))
    return restored


class OffLineDownLoad(EngineBase):
    """
    离线下载类，用于执行离线下载操作。
    """

    def execute_offline_download(self, workflow):
        """
        执行离线下载操作
        :param workflow: 工单实例
        :return: 下载结果
        """
        instance = workflow.instance
        raw_sql = workflow.sqlworkflowcontent.sql_content
        if instance.db_type in MQ_EXPORT_UNSUPPORTED:
            execute_result = ReviewSet(full_sql=raw_sql)
            execute_result.rows = [
                ReviewResult(
                    stage="Execute failed",
                    error=1,
                    errlevel=2,
                    stagestatus="异常终止",
                    errormessage="MQTT/RabbitMQ 不支持离线导出",
                    sql=raw_sql,
                )
            ]
            execute_result.error = "MQTT/RabbitMQ 不支持离线导出"
            execute_result.error_count = 1
            return execute_result

        with tempfile.TemporaryDirectory() as temp_dir:
            # 获取系统配置
            config = SysConfig()
            # 先进行 max_execution_time 变量的判断是否存在以及是否为空,默认值60
            max_execution_time_str = config.get("max_export_rows", "60")
            max_execution_time = (
                int(max_execution_time_str) if max_execution_time_str else 60
            )
            # 获取前端提交的 SQL 和其他工单信息
            full_sql = raw_sql
            full_sql = sqlparse.format(full_sql, strip_comments=True)
            full_sql = sqlparse.split(full_sql)[0]
            sql = full_sql.strip()
            execute_result = ReviewSet(full_sql=sql)
            check_engine = get_engine(instance=instance)

            start_time = time.time()

            try:
                # 执行 SQL 查询
                storage = DynamicStorage()
                query_options = {}
                if instance.db_type == "mongo":
                    max_export_rows_str = config.get("max_export_rows", "10000")
                    max_export_rows = (
                        int(max_export_rows_str) if max_export_rows_str else 10000
                    )
                    query_options["limit_num"] = max_export_rows + 1
                results = check_engine.query(
                    db_name=workflow.db_name,
                    sql=sql,
                    max_execution_time=max_execution_time * 1000,
                    **query_options,
                )
                if results.error:
                    raise Exception(results.error)
                if (
                    instance.db_type == "mongo"
                    and results.affected_rows > max_export_rows
                ):
                    raise Exception(
                        _("导出数据行数(%(rows)s)超过阈值(%(limit)s)。")
                        % {"rows": results.affected_rows, "limit": max_export_rows}
                    )

                # 开启数据脱敏时，对导出结果集执行与在线查询一致的脱敏。
                # 导出会落地为可下载的文件，因此脱敏失败时必须阻断导出
                # （fail-closed），避免生成包含明文敏感数据的文件。
                if config.get("data_masking"):
                    if getattr(check_engine, "support_data_masking", False) is not True:
                        raise Exception("当前数据库引擎不支持数据脱敏，已阻止本次导出")
                    # 各引擎只对 SELECT 开头的语句脱敏，WITH、sp_helptext 等会原样返回明文
                    if not re.match(r"select\b", sql, re.I):
                        raise Exception(
                            "数据脱敏只支持 SELECT 开头的查询，不支持 WITH 等其他语句，"
                            "已阻止本次导出"
                        )
                    # UNION 各分支同一位置的字段可能不同，按字段脱敏会漏掉其中的敏感数据；
                    # MSSQL 按内容脱敏，不受影响
                    if instance.db_type != "mssql" and contains_union(sql):
                        raise Exception(
                            "数据脱敏不支持包含 UNION 的查询，已阻止本次导出"
                        )
                    original_rows = results.rows
                    masking_sql = sql.rstrip().rstrip(";") + ";"
                    try:
                        results = check_engine.query_masking(
                            db_name=workflow.db_name,
                            sql=masking_sql,
                            resultset=results,
                        )
                    except Exception as e:
                        raise Exception(f"数据脱敏失败，已阻止本次导出：{e}") from e
                    if results is None:
                        raise Exception("数据脱敏失败，已阻止本次导出：未返回结果集")
                    if results.error:
                        raise Exception(
                            f"数据脱敏失败，已阻止本次导出：{results.error}"
                        )
                    results.rows = restore_unmasked_types(original_rows, results.rows)

                if results:
                    columns = results.column_list
                    result = results.rows
                    actual_rows = results.affected_rows

                # 保存查询结果为 CSV or JSON or XML or XLSX or SQL 文件
                get_format_type = workflow.export_format
                file_name = save_to_format_file(
                    get_format_type, result, workflow, columns, temp_dir
                )

                # 将导出的文件保存到存储
                tmp_file = os.path.join(temp_dir, file_name)
                with open(tmp_file, "rb") as f:
                    storage.save(file_name, f)

                end_time = time.time()  # 记录结束时间
                elapsed_time = round(end_time - start_time, 3)
                execute_result.rows = [
                    ReviewResult(
                        stage="Executed",
                        errlevel=0,
                        stagestatus="执行正常",
                        errormessage=f"保存文件: {file_name}",
                        sql=full_sql,
                        execute_time=elapsed_time,
                        affected_rows=actual_rows,
                    )
                ]

                change_workflow = SqlWorkflow.objects.get(id=workflow.id)
                change_workflow.file_name = file_name
                change_workflow.save()

                return execute_result
            except Exception as e:
                # 返回工单执行失败的状态和错误信息
                execute_result.rows = [
                    ReviewResult(
                        stage="Execute failed",
                        error=1,
                        errlevel=2,
                        stagestatus="异常终止",
                        errormessage=f"{e}",
                        sql=full_sql,
                    )
                ]
                execute_result.error = e
                return execute_result
            finally:
                # 关闭存储连接（主要是sftp情况save后需要关闭连接）
                storage.close()
                # 清理本地文件和临时目录
                shutil.rmtree(temp_dir)

    def pre_count_check(self, workflow):
        """
        提交工单时进行后端检查，检查行数是否符合阈值 以及 是否允许的查询语句
        :param workflow: 工单实例
        :return: 检查结果字典
        """
        # 获取系统配置
        config = SysConfig()
        # 获取前端提交的 SQL 和其他工单信息
        full_sql = workflow.sql_content
        instance = workflow if hasattr(workflow, "db_type") else workflow.instance
        db_name = getattr(workflow, "selected_db_name", workflow.db_name)
        check_result = ReviewSet(full_sql=full_sql)
        check_result.syntax_type = 3

        if instance.db_type in MQ_EXPORT_UNSUPPORTED:
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage="MQTT/RabbitMQ 不支持离线导出",
                affected_rows=0,
                sql=full_sql,
            )
            check_result.rows = [result]
            check_result.error_count = 1
            return check_result

        check_engine = get_engine(instance=instance)
        max_export_rows_str = config.get("max_export_rows", "10000")
        max_export_rows = int(max_export_rows_str) if max_export_rows_str else 10000
        max_execution_time = int(config.get("max_execution_time", 300))

        try:
            sql_list, full_sql = get_single_export_statement(full_sql, instance.db_type)
        except Exception as e:
            sql_list = []
            parse_error = str(e)
        else:
            parse_error = ""

        if not sql_list:
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=parse_error or _("没有有效的查询语句"),
                affected_rows=0,
                sql=full_sql,
            )
            check_result.rows = [result]
            check_result.error_count = 1
            return check_result
        elif len(sql_list) > 1:
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=_("检测到多个查询语句，只能提交一个导出查询。"),
                affected_rows=0,
                sql=full_sql,
            )
            check_result.rows = [result]
            check_result.error_count = 1
            return check_result

        sql = sql_list[0].strip()
        check_result.full_sql = sql

        try:
            query_check_info = check_engine.query_check(db_name=db_name, sql=sql)
        except Exception as e:
            logger.warning(
                f"导出查询校验报错，语句：{sql}，错误信息：{traceback.format_exc()}"
            )
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=str(e),
                affected_rows=0,
                sql=sql,
            )
            check_result.rows = [result]
            check_result.error_count = 1
            return check_result
        if not query_check_info:
            query_check_info = {"bad_query": False, "filtered_sql": sql}
        if query_check_info.get("bad_query"):
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=query_check_info.get("msg") or _("不支持的查询语法类型!"),
                affected_rows=0,
                sql=sql,
            )
            check_result.rows = [result]
            check_result.error_count = 1
            return check_result

        sql = query_check_info.get("filtered_sql") or sql
        sql = sql.strip()
        limit_num = max_export_rows + 1

        try:
            if instance.db_type in SQL_COUNT_ENGINES:
                check_sql = f"SELECT COUNT(*) FROM ({sql.rstrip(';')}) t"
                result_set = check_engine.query(
                    db_name=db_name,
                    sql=check_sql,
                    max_execution_time=max_execution_time * 1000,
                )
                if result_set.error:
                    check_sql = check_engine.filter_sql(sql=sql, limit_num=limit_num)
                    result_set = check_engine.query(
                        db_name=db_name,
                        sql=check_sql,
                        limit_num=limit_num,
                        max_execution_time=max_execution_time * 1000,
                    )
                    actual_rows_check = getattr(result_set, "affected_rows", 0) or len(
                        getattr(result_set, "rows", []) or []
                    )
                else:
                    actual_rows_check = result_set.rows[0][0]
            else:
                check_sql = check_engine.filter_sql(sql=sql, limit_num=limit_num)
                result_set = check_engine.query(
                    db_name=db_name,
                    sql=check_sql,
                    limit_num=limit_num,
                    max_execution_time=max_execution_time * 1000,
                )
                actual_rows_check = getattr(result_set, "affected_rows", 0) or len(
                    getattr(result_set, "rows", []) or []
                )
        except Exception as e:
            logger.warning(
                f"导出行数统计报错，语句：{sql}，错误信息：{traceback.format_exc()}"
            )
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=str(e),
                affected_rows=0,
                sql=sql,
            )
            check_result.rows = [result]
            check_result.error_count = 1
            return check_result

        if result_set.error:
            result = ReviewResult(
                stage="自动审核失败",
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=result_set.error,
                affected_rows=actual_rows_check,
                sql=sql,
            )
        elif actual_rows_check > max_export_rows:
            result = ReviewResult(
                errlevel=2,
                stagestatus="检查未通过！",
                errormessage=_("导出数据行数(%(rows)s)超过阈值(%(limit)s)。")
                % {"rows": actual_rows_check, "limit": max_export_rows},
                affected_rows=actual_rows_check,
                sql=sql,
            )
        else:
            result = ReviewResult(
                errlevel=0,
                stagestatus="行数统计完成",
                errormessage="None",
                sql=sql,
                affected_rows=actual_rows_check,
                execute_time=0,
            )
        check_result.rows = [result]
        # 统计警告和错误数量
        for r in check_result.rows:
            if r.errlevel == 1:
                check_result.warning_count += 1
            if r.errlevel == 2:
                check_result.error_count += 1
        return check_result


def save_to_format_file(
    format_type=None, result=None, workflow=None, columns=None, temp_dir=None
):
    """
    保存查询结果为指定格式的文件。
    :param format_type: 文件格式类型（csv、json、xml、xlsx、sql）
    :param result: 查询结果
    :param workflow: 工单实例
    :param columns: 列名
    :param temp_dir: 临时目录路径
    :return: 压缩后的文件名
    """
    # 生成唯一的文件名（包含工单ID、日期和随机哈希值）
    timestamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    hash_value = hashlib.sha256(os.urandom(32)).hexdigest()[:8]  # 使用前8位作为哈希值
    base_name = f"{workflow.db_name}_{timestamp}_{hash_value}"
    file_name = f"{base_name}.{format_type}"
    file_path = os.path.join(temp_dir, file_name)
    # 将查询结果写入 CSV 文件
    if format_type == "csv":
        save_csv(file_path, result, columns)
    elif format_type == "json":
        save_json(file_path, result, columns)
    elif format_type == "xml":
        save_xml(file_path, result, columns)
    elif format_type == "xlsx":
        save_xlsx(file_path, result, columns)
    elif format_type == "sql":
        save_sql(file_path, result, columns)
    else:
        raise ValueError(f"Unsupported format type: {format_type}")

    zip_file_name = f"{base_name}.zip"
    zip_file_path = os.path.join(temp_dir, zip_file_name)
    with zipfile.ZipFile(zip_file_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        zipf.write(file_path, os.path.basename(file_path))
    return zip_file_name


def save_csv(file_path, result, columns):
    """
    保存CSV文件，将查询结果写入CSV文件。
    :param file_path: CSV文件路径
    :param result: 查询结果
    :param columns: 列名
    """
    with open(file_path, "w", newline="", encoding="utf-8") as csv_file:
        csv_writer = csv.writer(csv_file, quoting=csv.QUOTE_ALL)

        if columns:
            csv_writer.writerow(columns)

        for row in result:
            csv_row = [
                "null" if value is None else plain_decimal(value) for value in row
            ]
            csv_writer.writerow(csv_row)


def save_json(file_path, result, columns):
    """
    保存JSON文件，将查询结果写入JSON文件。
    :param file_path: JSON文件路径
    :param result: 查询结果
    :param columns: 列名
    """
    with open(file_path, "w", encoding="utf-8") as json_file:
        json_file.write("[\n")
        for i, row in enumerate(result):
            if i > 0:
                json_file.write(",\n")
            row_dict = dict(zip(columns, row))
            json_file.write("  " + json.dumps(row_dict, ensure_ascii=False))
        json_file.write("\n]")


def save_xml(file_path, result, columns):
    """
    保存XML文件，将查询结果写入XML文件。
    :param file_path: XML文件路径
    :param result: 查询结果
    :param columns: 列名
    """
    with open(file_path, "w", encoding="utf-8") as f:
        f.write("<?xml version='1.0' encoding='utf-8'?>\n")
        f.write("<tabledata>\n")
        f.write("  <fields>\n")
        for column in columns:
            f.write(f"    <field>{escape(str(column))}</field>\n")
        f.write("  </fields>\n")
        f.write("  <data>\n")
        for row_id, row in enumerate(result, start=1):
            f.write(f'    <row id="{row_id}">\n')
            for col_idx, value in enumerate(row, start=1):
                if value is None:
                    text = "(null)"
                elif isinstance(value, (datetime.date, datetime.datetime)):
                    text = value.isoformat()
                else:
                    text = escape(str(plain_decimal(value)))
                f.write(f"      <column-{col_idx}>{text}</column-{col_idx}>\n")
            f.write("    </row>\n")
        f.write("  </data>\n")
        f.write("</tabledata>\n")


def save_xlsx(file_path, result, columns):
    """
    保存Excel文件，将查询结果写入Excel文件。
    :param file_path: Excel文件路径
    :param result: 查询结果
    :param columns: 列名
    """
    try:

        def generate_rows():
            for row in result:
                yield [
                    (
                        str(plain_decimal(value))
                        if value is not None and value != "NULL"
                        else ""
                    )
                    for value in row
                ]

        df = pd.DataFrame(generate_rows(), columns=columns)
        df.to_excel(file_path, index=False, header=True)

        # 显式删除大对象并强制垃圾回收
        del df
        gc.collect()
    except ValueError as e:
        raise ValueError(f"Excel最大支持行数为1048576,已超出!")


def save_sql(file_path, result, columns):
    """
    保存SQL文件，将查询结果写入SQL文件。
    :param file_path: SQL文件路径
    :param result: 查询结果
    :param columns: 列名
    """
    with open(file_path, "w", encoding="utf-8") as sql_file:
        for row in result:
            table_name = "your_table_name"
            if columns:
                sql_file.write(
                    f"INSERT INTO {table_name} ({', '.join(columns)}) VALUES "
                )

            values = ", ".join(
                [
                    (
                        "'{}'".format(str(value).replace("'", "''"))
                        if isinstance(value, str)
                        or isinstance(value, datetime.date)
                        or isinstance(value, datetime.datetime)
                        else (
                            "NULL"
                            if value is None or value == ""
                            else str(plain_decimal(value))
                        )
                    )
                    for value in row
                ]
            )
            sql_file.write(f"({values});\n")


class StorageFileResponse(FileResponse):
    """
    自定义文件响应类，用于处理文件下载，主要用于处理storages.backends.sftpstorage下载后无法关闭后台连接的问题。
    """

    def __init__(self, *args, storage=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.storage = storage

    def close(self):
        super().close()
        if hasattr(self, "storage") and self.storage:
            self.storage.close()


def offline_file_download(request):
    """
    下载文件，本地文件和sftp文件使用文件流，云对象存储服务的文件重定向到url。
    :param request:
    :return:
    """
    workflow_id = request.GET.get("workflow_id", " ")
    if not str(workflow_id).isdigit():
        return JsonResponse({"error": _("参数错误，workflow_id必须为数字")}, status=400)

    try:
        workflow = SqlWorkflow.objects.get(id=workflow_id)
        # 与工单详情保持一致，能查看工单的用户才能下载导出文件
        if not can_view(request.user, workflow_id):
            return JsonResponse(
                {"error": _("权限错误，您没有权限查看该数据！")}, status=403
            )
        file_name = workflow.file_name
        if not file_name:
            return JsonResponse({"error": _("该工单未生成下载文件")}, status=404)
    except SqlWorkflow.DoesNotExist:
        return JsonResponse({"error": _("工单不存在")}, status=404)

    if ".." in file_name or "/" in file_name or "\\" in file_name:
        return JsonResponse({"error": _("非法的文件名")}, status=400)

    action = "离线下载"
    extra_info = f"工单id：{workflow_id}，文件：{file_name}"
    config = SysConfig()
    storage_type = config.get("storage_type")
    storage = DynamicStorage()

    try:
        if not storage.exists(file_name):
            extra_info = extra_info + f"，error:文件不存在。"
            return JsonResponse({"error": _("文件不存在")}, status=404)
        elif storage.exists(file_name):
            if storage_type in ["sftp", "local"]:
                # SFTP/LOCAL处理 - 直接提供文件流
                try:
                    file = storage.open(file_name, "rb")
                    file_size = storage.size(file_name)
                    response = StorageFileResponse(file, storage=storage)
                    response["Content-Disposition"] = (
                        f'attachment; filename="{file_name}"'
                    )
                    response["Content-Length"] = str(file_size)
                    response["Content-Encoding"] = "identity"
                    return response
                except Exception as e:
                    extra_info = extra_info + f"，error:{str(e)}"
                    logger.error(extra_info)
                    return JsonResponse(
                        {"error": _("文件下载失败：请联系管理员。")}, status=500
                    )

            elif storage_type in ["s3c", "azure"]:
                try:
                    # 云对象存储生成带有效期的临时下载URL
                    presigned_url = storage.url(file_name)
                    return JsonResponse({"type": "redirect", "url": presigned_url})
                except Exception as e:
                    extra_info = extra_info + f"，error:{str(e)}"
                    logger.error(extra_info)
                    return JsonResponse(
                        {"error": _("文件下载失败：请联系管理员。")}, status=500
                    )

    except Exception as e:
        extra_info = extra_info + f"，error:{str(e)}"
        logger.error(extra_info)
        return JsonResponse({"error": _("内部错误，请联系管理员。")}, status=500)

    finally:
        if request.method != "HEAD":
            AuditEntry.objects.create(
                user_id=request.user.id,
                user_name=request.user.username,
                user_display=request.user.display,
                action=action,
                extra_info=extra_info,
            )
