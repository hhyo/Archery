# -*- coding: UTF-8 -*-
import logging
import traceback

from django.db import close_old_connections, connection, transaction
from django_redis import get_redis_connection
from common.utils.const import WorkflowStatus, WorkflowType
from common.config import SysConfig
from sql.engines.models import ReviewResult, ReviewSet
from sql.models import SqlWorkflow
from sql.notify import notify_for_execute, EventType
from sql.utils.workflow_audit import Audit
from sql.engines import engine_map, get_engine
from sql.offlinedownload import OffLineDownLoad

logger = logging.getLogger("default")


def _format_execution_row_ids(ids):
    shown = "、".join(f"第{row_id}条" for row_id in ids[:10])
    if len(ids) > 10:
        shown += "、..."
    return shown


def summarize_execution_result(execute_result):
    """Summarize per-statement execution status for the workflow audit log.

    Only meaningful for engines that commit each statement on its own, so the
    statements reported as executed really stay applied after a failure.
    """
    rows = getattr(execute_result, "rows", None) or []
    if not rows:
        return ""

    executed, failed, warning, unexecuted = [], [], [], []
    for position, row in enumerate(rows, start=1):
        row_id = getattr(row, "id", None) or position
        try:
            errlevel = int(getattr(row, "errlevel", 0) or 0)
        except (TypeError, ValueError):
            errlevel = 0
        errormessage = str(getattr(row, "errormessage", "") or "")
        stagestatus = str(getattr(row, "stagestatus", "") or "")

        if errlevel >= 2:
            failed.append(row_id)
        elif "未执行" in errormessage or stagestatus in (
            "Not Executed",
            "Audit completed",
        ):
            unexecuted.append(row_id)
        elif errlevel == 1:
            warning.append(row_id)
        else:
            executed.append(row_id)

    def describe(label, ids):
        detail = f"{label} {len(ids)} 条"
        if ids:
            detail += f"（{_format_execution_row_ids(ids)}）"
        return detail

    parts = [
        describe("已执行", executed),
        describe("失败", failed),
        describe("未执行", unexecuted),
    ]
    if warning:
        parts.append(describe("告警", warning))
    return "执行明细：" + "，".join(parts) + "。已执行的语句不会自动回滚。"


def execute(workflow_id, user=None):
    """为延时或异步任务准备的execute, 传入工单ID和执行人信息"""
    audit_id = Audit.detail_by_workflow_id(
        workflow_id=workflow_id, workflow_type=WorkflowType.SQL_REVIEW
    ).audit_id
    # 使用当前读防止重复执行
    with transaction.atomic():
        workflow_detail = SqlWorkflow.objects.select_for_update().get(id=workflow_id)
        # 只有排队中和定时执行的数据才可以继续执行，否则直接抛错
        if workflow_detail.status not in ["workflow_queuing", "workflow_timingtask"]:
            logger.error(f"工单号[{workflow_id}] 可能被任务调度器重试")
            Audit.add_log(
                audit_id=audit_id,
                operation_type=5,
                operation_type_desc="执行工单发生异常",
                operation_info="请检查工单执行情况",
                operator=user.username if user else "",
                operator_display=user.display if user else "系统",
            )
            result = ReviewSet(
                rows=[
                    ReviewResult(
                        id=1,
                        errlevel=2,
                        stagestatus="执行发生错误",
                        errormessage=f"任务[{workflow_id}]被重试。可能是执行时发生超时，请检查数据库会话及执行状态,或联系管理员",
                    )
                ],
            )
            result.error = (
                f"任务[{workflow_id}]被重试。可能是执行时发生超时，请检查数据库会话及执行状态,或联系管理员",
            )
            return result
        # 将工单状态修改为执行中
        else:
            SqlWorkflow(id=workflow_id, status="workflow_executing").save(
                update_fields=["status"]
            )
    # 增加执行日志
    Audit.add_log(
        audit_id=audit_id,
        operation_type=5,
        operation_type_desc="执行工单",
        operation_info="工单开始执行" if user else "系统定时执行工单",
        operator=user.username if user else "",
        operator_display=user.display if user else "系统",
    )
    execute_engine = get_engine(instance=workflow_detail.instance)
    if workflow_detail.is_offline_export:
        return OffLineDownLoad().execute_offline_download(workflow=workflow_detail)
    else:
        return execute_engine.execute_workflow(workflow=workflow_detail)


def execute_callback(task):
    """异步任务的回调, 将结果填入数据库等等
    使用django-q的hook, 传入参数为整个task
    task.result 是真正的结果
    """
    # https://stackoverflow.com/questions/7835272/django-operationalerror-2006-mysql-server-has-gone-away
    if connection.connection and not connection.is_usable():
        close_old_connections()
    workflow_id = task.args[0]
    # 判断工单状态，如果不是执行中的，不允许更新信息，直接抛错记录日志
    with transaction.atomic():
        workflow = SqlWorkflow.objects.get(id=workflow_id)
        if workflow.status != "workflow_executing":
            raise Exception(f"工单{workflow.id}状态不正确，禁止重复更新执行结果！")

    workflow.finish_time = task.stopped

    execution_detail = ""
    if not task.success:
        # 不成功会返回错误堆栈信息，构造一个错误信息
        workflow.status = "workflow_exception"
        execute_result = ReviewSet(full_sql=workflow.sqlworkflowcontent.sql_content)
        execute_result.rows = [
            ReviewResult(
                stage="Execute failed",
                errlevel=2,
                stagestatus="异常终止",
                errormessage=task.result,
                sql=workflow.sqlworkflowcontent.sql_content,
            )
        ]
    elif task.result.warning or task.result.error:
        execute_result = task.result
        workflow.status = "workflow_exception"
        engine = engine_map.get(workflow.instance.db_type)
        if getattr(engine, "commits_each_statement", False):
            execution_detail = summarize_execution_result(execute_result)
    else:
        execute_result = task.result
        workflow.status = "workflow_finish"
    try:
        # 保存执行结果
        workflow.sqlworkflowcontent.execute_result = execute_result.json()
        workflow.sqlworkflowcontent.save()
        workflow.save()
    except Exception as e:
        logger.error(f"SQL工单回调异常: {workflow_id} {traceback.format_exc()}")
        SqlWorkflow.objects.filter(id=workflow_id).update(
            finish_time=task.stopped,
            status="workflow_exception",
        )
        workflow.sqlworkflowcontent.execute_result = {f"{e}"}
        workflow.sqlworkflowcontent.save()
    # 增加工单日志
    audit_id = Audit.detail_by_workflow_id(
        workflow_id=workflow_id, workflow_type=WorkflowType.SQL_REVIEW
    ).audit_id
    execution_info = "执行结果：{}".format(workflow.get_status_display())
    if execution_detail:
        execution_info = f"{execution_info}；{execution_detail}"
    Audit.add_log(
        audit_id=audit_id,
        operation_type=6,
        operation_type_desc="执行结束",
        operation_info=execution_info,
        operator="",
        operator_display="系统",
    )

    # DDL工单结束后清空实例资源缓存
    if workflow.syntax_type == 1:
        try:
            r = get_redis_connection("default")
            for key in r.scan_iter(match="*insRes*", count=2000):
                r.delete(key)
        except NotImplementedError:
            logger.debug("当前缓存后端不支持Redis扫描，跳过实例资源缓存清理")

    # 开启了Execute阶段通知参数才发送消息通知
    sys_config = SysConfig()
    is_notified = (
        "Execute" in sys_config.get("notify_phase_control").split(",")
        if sys_config.get("notify_phase_control")
        else True
    )
    if is_notified:
        notify_for_execute(workflow)
