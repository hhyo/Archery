import logging
import re
import traceback
import MySQLdb

# import simplejson as json
import json
from django.contrib.auth.decorators import permission_required

from django.http import HttpResponse
from django.utils.translation import gettext as _

from sql.engines import get_engine
from common.utils.extend_json_encoder import ExtendJSONEncoder, ExtendJSONEncoderBytes
from sql.utils.resource_group import user_instances
from .models import Instance

logger = logging.getLogger("default")


def stringify_big_thread_ids(rows):
    """TiDB的会话id有19位，超过js的安全整数范围，以数字返回时前端会丢失精度，改为字符串返回"""
    for row in rows:
        if isinstance(row.get("id"), int) and row["id"] >= 2**53:
            row["id"] = str(row["id"])


def load_thread_ids(instance, thread_ids):
    """解析前端传入的会话id，只还原stringify_big_thread_ids转出的字符串，其他内容交由引擎校验"""
    thread_ids = json.loads(thread_ids)
    if instance.db_type in ["mysql", "doris"] and isinstance(thread_ids, list):
        for n, text in enumerate(thread_ids):
            is_id = isinstance(text, str) and re.fullmatch("[1-9][0-9]{15,19}", text)
            if is_id and int(text) >= 2**53:
                thread_ids[n] = int(text)
    return thread_ids


# 问题诊断--进程列表
@permission_required("sql.process_view", raise_exception=True)
def process(request):
    instance_name = request.POST.get("instance_name")
    command_type = request.POST.get("command_type")
    request_kwargs = {
        key: value for key, value in request.POST.items() if key != "command_type"
    }

    try:
        instance = user_instances(request.user).get(instance_name=instance_name)
    except Instance.DoesNotExist:
        result = {"status": 1, "msg": _("你所在组未关联该实例"), "data": []}
        return HttpResponse(json.dumps(result), content_type="application/json")

    query_engine = get_engine(instance=instance)
    query_result = None
    # processlist方法已提升为父类方法，简化此处的逻辑。进程添加新数据库支持时，改前端即可。
    query_result = query_engine.processlist(command_type=command_type, **request_kwargs)
    if query_result:
        if not query_result.error:
            processlist = query_result.to_dict()
            if instance.db_type in ["mysql", "doris"]:
                stringify_big_thread_ids(processlist)
            result = {"status": 0, "msg": "ok", "rows": processlist}
        else:
            result = {"status": 1, "msg": query_result.error}

    # 返回查询结果
    # ExtendJSONEncoderBytes 使用json模块，bigint_as_string只支持simplejson
    return HttpResponse(
        json.dumps(result, cls=ExtendJSONEncoderBytes), content_type="application/json"
    )


# 问题诊断--通过线程id构建请求 这里只是用于确定将要kill的线程id还在运行
@permission_required("sql.process_kill", raise_exception=True)
def create_kill_session(request):
    instance_name = request.POST.get("instance_name")
    thread_ids = request.POST.get("ThreadIDs")

    try:
        instance = user_instances(request.user).get(instance_name=instance_name)
    except Instance.DoesNotExist:
        result = {"status": 1, "msg": _("你所在组未关联该实例"), "data": []}
        return HttpResponse(json.dumps(result), content_type="application/json")

    result = {"status": 0, "msg": "ok", "data": []}
    query_engine = get_engine(instance=instance)
    try:
        result["data"] = query_engine.get_kill_command(
            load_thread_ids(instance, thread_ids)
        )
    except AttributeError:
        result = {
            "status": 1,
            "msg": _("暂时不支持%(db_type)s类型数据库通过进程id构建请求")
            % {"db_type": instance.db_type},
            "data": [],
        }
        return HttpResponse(json.dumps(result), content_type="application/json")
    # 返回查询结果
    return HttpResponse(
        json.dumps(result, cls=ExtendJSONEncoder, bigint_as_string=True),
        content_type="application/json",
    )


# 问题诊断--终止会话 这里是实际执行kill的操作
@permission_required("sql.process_kill", raise_exception=True)
def kill_session(request):
    instance_name = request.POST.get("instance_name")
    thread_ids = request.POST.get("ThreadIDs")
    result = {"status": 0, "msg": "ok", "data": []}

    try:
        instance = user_instances(request.user).get(instance_name=instance_name)
    except Instance.DoesNotExist:
        result = {"status": 1, "msg": _("你所在组未关联该实例"), "data": []}
        return HttpResponse(json.dumps(result), content_type="application/json")

    engine = get_engine(instance=instance)
    r = None
    if instance.db_type in ["mysql", "doris", "clickhouse", "gaussdb"]:
        r = engine.kill(load_thread_ids(instance, thread_ids))
    elif instance.db_type == "mongo":
        r = engine.kill_op(json.loads(thread_ids))
    elif instance.db_type == "oracle":
        r = engine.kill_session(json.loads(thread_ids))
    elif instance.db_type == "tdengine":
        r = engine.kill_query(json.loads(thread_ids))
    else:
        result = {
            "status": 1,
            "msg": _("暂时不支持%(db_type)s类型数据库终止会话")
            % {"db_type": instance.db_type},
            "data": [],
        }
        return HttpResponse(json.dumps(result), content_type="application/json")

    if r and r.error:
        result = {"status": 1, "msg": r.error, "data": []}
    # 返回查询结果
    return HttpResponse(
        json.dumps(result, cls=ExtendJSONEncoder, bigint_as_string=True),
        content_type="application/json",
    )


# 问题诊断--表空间信息
@permission_required("sql.tablespace_view", raise_exception=True)
def tablespace(request):
    instance_name = request.POST.get("instance_name")
    offset = int(request.POST.get("offset", 0))
    limit = int(request.POST.get("limit", 14))
    schema_search = request.POST.get("schema_search", "")
    try:
        instance = user_instances(request.user).get(instance_name=instance_name)
    except Instance.DoesNotExist:
        result = {"status": 1, "msg": _("你所在组未关联该实例"), "data": []}
        return HttpResponse(json.dumps(result), content_type="application/json")

    query_engine = get_engine(instance=instance)
    query_result = query_engine.tablespace(offset, limit, schema_search=schema_search)
    if not query_result.rows and not query_result.error:
        result = {
            "status": 1,
            "msg": _("暂时不支持%(db_type)s类型数据库的表空间信息查询")
            % {"db_type": instance.db_type},
            "data": [],
        }
        return HttpResponse(json.dumps(result), content_type="application/json")

    if query_result.error:
        result = {"status": 1, "msg": query_result.error}
    else:
        table_space = query_result.to_dict()
        r = query_engine.tablespace_count(schema_search=schema_search)
        total = r.rows[0][0]
        result = {"status": 0, "msg": "ok", "rows": table_space, "total": total}
    # 返回查询结果
    return HttpResponse(
        json.dumps(result, cls=ExtendJSONEncoder, bigint_as_string=True),
        content_type="application/json",
    )


# 问题诊断--锁等待
@permission_required("sql.trxandlocks_view", raise_exception=True)
def trxandlocks(request):
    instance_name = request.POST.get("instance_name")

    try:
        instance = user_instances(request.user).get(instance_name=instance_name)
    except Instance.DoesNotExist:
        result = {"status": 1, "msg": _("你所在组未关联该实例"), "data": []}
        return HttpResponse(json.dumps(result), content_type="application/json")

    query_engine = get_engine(instance=instance)
    if instance.db_type == "mysql":
        query_result = query_engine.trxandlocks()
    elif instance.db_type in ["oracle", "gaussdb"]:
        query_result = query_engine.lock_info()
    else:
        result = {
            "status": 1,
            "msg": _("暂时不支持%(db_type)s类型数据库的锁等待查询")
            % {"db_type": instance.db_type},
            "data": [],
        }
        return HttpResponse(json.dumps(result), content_type="application/json")

    if not query_result.error:
        trxandlocks = query_result.to_dict()
        result = {"status": 0, "msg": "ok", "rows": trxandlocks}
    else:
        result = {"status": 1, "msg": query_result.error}

    # 返回查询结果
    return HttpResponse(
        json.dumps(result, cls=ExtendJSONEncoder, bigint_as_string=True),
        content_type="application/json",
    )


# 问题诊断--长事务
@permission_required("sql.trx_view", raise_exception=True)
def innodb_trx(request):
    instance_name = request.POST.get("instance_name")

    try:
        instance = user_instances(request.user).get(instance_name=instance_name)
    except Instance.DoesNotExist:
        result = {"status": 1, "msg": _("你所在组未关联该实例"), "data": []}
        return HttpResponse(json.dumps(result), content_type="application/json")

    query_engine = get_engine(instance=instance)
    try:
        query_result = query_engine.get_long_transaction()
    except AttributeError:
        result = {
            "status": 1,
            "msg": _("暂时不支持%(db_type)s类型数据库的长事务查询")
            % {"db_type": instance.db_type},
            "data": [],
        }
        return HttpResponse(json.dumps(result), content_type="application/json")

    if not query_result.error:
        trx = query_result.to_dict()
        result = {"status": 0, "msg": "ok", "rows": trx}
    else:
        result = {"status": 1, "msg": query_result.error}

    # 返回查询结果
    return HttpResponse(
        json.dumps(result, cls=ExtendJSONEncoder, bigint_as_string=True),
        content_type="application/json",
    )
