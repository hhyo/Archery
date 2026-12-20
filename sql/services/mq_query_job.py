# -*- coding: UTF-8 -*-
"""Cancelable async MQ query jobs backed by Django cache + django-q.

Job lifecycle: pending -> running -> partial -> done | failed | cancelled.
A pending job may also go straight to cancelled or failed. Every write after
creation goes through ``_update_job``, which never touches a terminal job.

Cache keys per job:
- payload: status, row_count, audit fields (never the rows themselves)
- ``row:<i>``: one key per received message
- ``cancel``: the stop request, read every 50 ms by the subscribe loop
- ``lock``: short-lived owner lock, renewed while the owning worker runs
- ``watch``: renewed by every status poll; once it lapses nobody is reading
  the result and the worker stops
"""

from __future__ import annotations

import logging
import threading
import time
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django_q.tasks import async_task

from common.config import SysConfig
from sql.engines import get_engine
from sql.engines.mq_cli import parse_mqtt_line, redact_mq_credentials
from sql.engines.mqtt import MAX_SUBSCRIBE_COUNT, MqttEngine
from sql.models import Instance, QueryLog
from sql.query_privileges import query_priv_check
from sql.utils.resource_group import user_instances

logger = logging.getLogger("default")

CACHE_KEY_PREFIX = "mq_query_job:"
DEFAULT_TIMEOUT_SEC = 60
DEFAULT_TIMEOUT_MAX_SEC = 3600
JOB_CACHE_TTL = DEFAULT_TIMEOUT_MAX_SEC + 600

AUDIT_NOT_PERSISTED_MSG = "审计记录写入失败：未开始订阅，请联系管理员"
AUDIT_NOT_UPDATED_MSG = "审计记录的返回行数未能更新，请联系管理员"
MQTT_COLUMN_LIST = ["topic", "payload", "qos", "retain"]
RABBITMQ_ASYNC_UNSUPPORTED_MSG = "仅 MQTT 支持异步查询任务"
ABANDONED_JOB_MSG = "查询任务已中断"
LOST_ROWS_MSG = "部分结果已从缓存中丢失"

ACTIVE_JOB_STATUSES = ("running", "partial")
TERMINAL_JOB_STATUSES = ("done", "failed", "cancelled")
# The owning worker renews the lock every JOB_HEARTBEAT_SEC. Once it dies the
# lock expires within JOB_LOCK_SEC and the job can be closed as abandoned.
JOB_LOCK_SEC = 30
JOB_HEARTBEAT_SEC = 5
# The query page polls every second (5 s when throttled). A page closed while
# its create request was in flight never learns the job id and cannot cancel.
JOB_WATCH_SEC = 60


def job_cache_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}"


def cancel_cache_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:cancel"


def job_lock_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:lock"


def job_row_key(job_id: str, index: int) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:row:{index}"


def job_watch_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:watch"


def _row_ttl(ttl: int) -> int:
    # Rows must not expire before the payload. The last payload write is the
    # terminal one, which comes at most one subscribe run after the last row,
    # or up to ``ttl`` later when a poll closes an abandoned job.
    return 2 * ttl + DEFAULT_TIMEOUT_MAX_SEC


def _touch_watch(job_id: str) -> None:
    cache.set(job_watch_key(job_id), True, JOB_WATCH_SEC)


def _enqueue_mq_query_job(job_id: str, timeout_sec: int | None = None) -> None:
    """Enqueue job without blocking the create HTTP request.

    When Q_CLUSTER sync=True, django-q runs async_task inline in the caller.
    That would hold POST /mq-jobs/ until sub finishes (often the full
    timeout), so the browser cannot poll partial rows. Use a daemon thread
    instead; locmem cache is process-local and shared with poll handlers.

    Non-sync: pass per-task django-q timeout = wait + 60 so long MQ waits
    are not killed by the cluster default (settings.Q_CLUSTER timeout stays 60).
    """
    sync = bool(settings.Q_CLUSTER.get("sync"))
    if sync:
        thread = threading.Thread(
            target=run_mq_query_job,
            args=(job_id,),
            name=f"mq-query-job-{job_id[:8]}",
            daemon=True,
        )
        thread.start()
        return
    wait = int(timeout_sec or DEFAULT_TIMEOUT_SEC)
    async_task(
        "sql.services.mq_query_job.run_mq_query_job",
        job_id,
        timeout=wait + 60,
    )


def _resolve_timeout_sec() -> tuple[int, int]:
    """Return (timeout_sec, cache_ttl) from SysConfig, clamped to [1, hard cap].

    The UI help tabs advertise ``mq_query_timeout_max`` as a 3600-second hard
    cap and the synchronous engine path clamps to MAX_QUERY_TIMEOUT_SEC=3600,
    so bound the configured max by DEFAULT_TIMEOUT_MAX_SEC here too.
    """
    config = SysConfig()
    try:
        default = int(config.get("mq_query_timeout_default", DEFAULT_TIMEOUT_SEC))
    except (TypeError, ValueError):
        default = DEFAULT_TIMEOUT_SEC
    try:
        max_sec = int(config.get("mq_query_timeout_max", DEFAULT_TIMEOUT_MAX_SEC))
    except (TypeError, ValueError):
        max_sec = DEFAULT_TIMEOUT_MAX_SEC
    max_sec = max(1, min(max_sec, DEFAULT_TIMEOUT_MAX_SEC))
    timeout_sec = max(1, min(default, max_sec))
    # The payload must survive the worst-case wait in the django-q queue: with
    # `workers` workers and a `queue_limit`-deep queue of max-duration jobs,
    # the last queued job waits ~ceil(queue_limit / workers) job durations.
    per_task = max_sec + 60
    q_workers = max(int(settings.Q_CLUSTER.get("workers", 4) or 4), 1)
    q_limit = max(int(settings.Q_CLUSTER.get("queue_limit", 0) or 0), 0)
    queue_wait_budget = ((q_limit + q_workers - 1) // q_workers) * per_task
    ttl = max(max_sec + 600, queue_wait_budget + max_sec + 600, JOB_CACHE_TTL)
    return timeout_sec, ttl


def _get_readable_instance(user, instance_id: int) -> Instance:
    return user_instances(user, tag_codes=["can_read"]).get(id=instance_id)


def _assert_job_owner(user, job: dict) -> None:
    if user.is_superuser:
        return
    if job.get("user_id") != user.id:
        raise PermissionError("无权访问该查询任务")


def _load_job(job_id: str) -> dict:
    job = cache.get(job_cache_key(job_id))
    if not job:
        raise KeyError(f"job not found: {job_id}")
    return job


def _update_job(job_id: str, mutator, ttl: int) -> dict:
    """Re-read the payload, apply ``mutator`` and write it back.

    A terminal payload is returned unchanged without calling ``mutator``.
    ``mutator`` returns False to skip the write.
    """
    key = job_cache_key(job_id)
    current = cache.get(key)
    if not current:
        raise KeyError(f"job not found: {job_id}")
    if current.get("status") in TERMINAL_JOB_STATUSES:
        return current
    if mutator(current) is False:
        return current
    # Most backends return None on success; only an explicit False is a failure.
    if cache.set(key, current, ttl) is False:
        logger.warning("MQ 任务缓存写入失败：job_id=%s", job_id)
    return current


def _is_cancelled(job_id: str) -> bool:
    return bool(cache.get(cancel_cache_key(job_id)))


def _should_stop(job_id: str, ttl: int) -> bool:
    """Stop requested, or nobody has polled the job for JOB_WATCH_SEC.

    Runs every 50 ms in the engine's wait loop, so it reads only small keys.
    """
    if _is_cancelled(job_id):
        return True
    if cache.get(job_watch_key(job_id)):
        return False
    cache.set(cancel_cache_key(job_id), True, ttl)
    return True


def _read_rows(job_id: str, start: int, end: int) -> tuple[list, bool]:
    if end <= start:
        return [], False
    keys = [job_row_key(job_id, index) for index in range(start, end)]
    found = cache.get_many(keys)
    rows = []
    for key in keys:
        if key not in found:
            return rows, True
        rows.append(found[key])
    return rows, False


def _append_row(job_id: str, row, ttl: int) -> None:
    def append(current):
        if current.get("status") not in ACTIVE_JOB_STATUSES:
            return False
        index = int(current.get("row_count") or 0)
        cache.set(job_row_key(job_id, index), row, _row_ttl(ttl))
        current["row_count"] = index + 1
        if not current.get("column_list"):
            current["column_list"] = list(MQTT_COLUMN_LIST)
        current["status"] = "partial"

    try:
        _update_job(job_id, append, ttl)
    except KeyError:
        pass


def _discard_stale_db_connection() -> None:
    """Drop the metadata DB connection if it died during the broker wait.

    The worker may wait up to mq_query_timeout_max with the connection idle,
    past MySQL wait_timeout. Unlike close_old_connections(), this closes an
    unusable connection even before CONN_MAX_AGE expires.
    """
    if connection.connection is not None and not connection.is_usable():
        connection.close()


def _create_query_log(job: dict, instance: Instance):
    """Create the audit record before subscribing. Returns its id or None."""
    try:
        _discard_stale_db_connection()
        user = get_user_model().objects.filter(pk=job.get("user_id")).first()
        # Password flags written into the command are ignored for execution
        # and must not reach query history.
        sqllog = redact_mq_credentials(job.get("sql_line") or "", instance.db_type)
        log = QueryLog.objects.create(
            username=user.username if user else str(job.get("user_id")),
            user_display=(getattr(user, "display", "") or "") if user else "",
            db_name=job.get("db_name") or "",
            instance_name=instance.instance_name,
            sqllog=sqllog,
            effect_row=0,
            cost_time="0",
            priv_check=True,
            hit_rule=False,
            masking=False,
        )
    except Exception as exc:
        logger.error("MQ 查询日志写入失败：%s", exc)
        return None
    return log.id


def _update_query_log(log_id: int, row_count: int, started_at) -> bool:
    cost = round(time.time() - started_at, 3) if started_at else 0
    try:
        _discard_stale_db_connection()
        QueryLog.objects.filter(pk=log_id).update(
            effect_row=row_count, cost_time=str(cost)
        )
    except Exception as exc:
        logger.error("MQ 查询日志更新失败：%s", exc)
        return False
    return True


def _finish(
    job_id: str,
    ttl: int,
    status: str,
    *,
    error: str = "",
    warning: str = "",
    column_list=None,
    audit_error: str = "",
    stop_worker: bool = False,
    only_from: tuple = (),
) -> dict | None:
    """Move a job to a terminal status. The first caller wins.

    The audit record is updated before the terminal status is published, so a
    client that stops polling at the terminal status sees the audit outcome.
    ``only_from`` restricts the statuses the job may be closed from.
    """
    job = cache.get(job_cache_key(job_id))
    if not job:
        return None
    if job.get("status") in TERMINAL_JOB_STATUSES:
        return job
    if only_from and job.get("status") not in only_from:
        return job
    log_id = job.get("audit_log_id")
    if log_id and not _update_query_log(
        log_id, int(job.get("row_count") or 0), job.get("started_at")
    ):
        audit_error = audit_error or AUDIT_NOT_UPDATED_MSG
    cancelled = _is_cancelled(job_id)

    def apply(current):
        if only_from and current.get("status") not in only_from:
            return False
        current["status"] = "cancelled" if cancelled else status
        current["cancel"] = cancelled
        if column_list:
            current["column_list"] = list(column_list)
        current["error"] = error or ""
        current["warning"] = warning or ""
        current["audit_logged"] = bool(log_id)
        current["audit_error"] = audit_error

    try:
        job = _update_job(job_id, apply, ttl)
    except KeyError:
        return None
    if stop_worker:
        cache.set(cancel_cache_key(job_id), True, ttl)
    return job


def _close_if_abandoned(job_id: str, job: dict, ttl: int) -> dict:
    """Close a running job whose worker no longer renews the lock."""
    if job.get("status") not in ACTIVE_JOB_STATUSES:
        return job
    if cache.get(job_lock_key(job_id)):
        return job
    # The cancel flag also stops a worker that is still alive but lost its
    # lock (e.g. evicted), so it cannot keep subscribing after the close.
    closed = _finish(job_id, ttl, "failed", error=ABANDONED_JOB_MSG, stop_worker=True)
    return closed or job


def create_mq_query_job(user, instance_id, db_name, sql_line) -> dict:
    instance = _get_readable_instance(user, instance_id)
    if instance.db_type != "mqtt":
        raise ValueError(RABBITMQ_ASYNC_UNSUPPORTED_MSG)

    line = (sql_line or "").strip()
    if not line:
        raise ValueError("sql_line 不能为空")

    cmd = parse_mqtt_line(line)
    if cmd.action != "sub":
        raise ValueError("仅 sub 支持异步任务")
    MqttEngine._validate_query_command(cmd)
    requested_count = int(cmd.args.get("count", 10))
    # Mirror MqttEngine.get_all_databases so the privilege check runs
    # against the same database name the engine will use.
    effective_db = db_name or instance.db_name or "default"

    # Pass the requested count so query_priv_check returns the caller's
    # effective row limit; the worker enforces it.
    priv = query_priv_check(user, instance, effective_db, line, requested_count)
    if priv.get("status") != 0:
        raise PermissionError(priv.get("msg") or "无查询权限")
    limit_num = int(priv.get("data", {}).get("limit_num") or 0)

    timeout_sec, ttl = _resolve_timeout_sec()
    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id,
        "user_id": user.id,
        "instance_id": instance.id,
        "db_name": effective_db,
        "sql_line": line,
        "status": "pending",
        "column_list": [],
        "row_count": 0,
        "warning": "",
        "error": "",
        "audit_logged": None,
        "audit_error": "",
        "audit_log_id": None,
        "started_at": None,
        "cancel": False,
        "timeout_sec": timeout_sec,
        "limit_num": limit_num,
    }
    if cache.set(job_cache_key(job_id), job, ttl) is False:
        logger.warning("MQ 任务缓存写入失败：job_id=%s", job_id)
    _touch_watch(job_id)
    _enqueue_mq_query_job(job_id, timeout_sec=timeout_sec)
    return {"job_id": job_id}


def get_mq_query_job(user, job_id: str, since: int = 0) -> dict:
    """Return the job with the rows after index ``since``."""
    job = _load_job(job_id)
    _assert_job_owner(user, job)
    _touch_watch(job_id)
    _, ttl = _resolve_timeout_sec()
    job = dict(_close_if_abandoned(job_id, job, ttl))
    if _is_cancelled(job_id):
        job["cancel"] = True
    row_count = int(job.get("row_count") or 0)
    start = min(max(int(since or 0), 0), row_count)
    job["row_offset"] = start
    rows, missing = _read_rows(job_id, start, row_count)
    job["rows"] = rows
    if missing:
        if job.get("status") in ACTIVE_JOB_STATUSES:
            cache.set(cancel_cache_key(job_id), True, ttl)
        job["status"] = "failed"
        existing_error = job.get("error") or ""
        if not existing_error:
            job["error"] = LOST_ROWS_MSG
        elif LOST_ROWS_MSG not in existing_error:
            job["error"] = f"{existing_error} | {LOST_ROWS_MSG}"
    return job


def cancel_mq_query_job(user, job_id: str) -> dict:
    job = _load_job(job_id)
    _assert_job_owner(user, job)
    _, ttl = _resolve_timeout_sec()
    cache.set(cancel_cache_key(job_id), True, ttl)
    if job.get("status") == "pending":
        # Nothing has touched the broker yet; a worker that picks the job up
        # later sees the terminal status and returns.
        job = _finish(job_id, ttl, "cancelled", only_from=("pending",)) or job
    job = dict(job)
    job["cancel"] = True
    return job


def _start_lock_heartbeat(job_id: str, token: str):
    """Renew the owner lock until the returned release function is called."""
    stop = threading.Event()

    def beat():
        while not stop.wait(JOB_HEARTBEAT_SEC):
            try:
                cache.set(job_lock_key(job_id), token, JOB_LOCK_SEC)
            except Exception as exc:
                logger.warning("MQ 任务锁续期失败：%s %s", job_id, exc)

    thread = threading.Thread(
        target=beat, name=f"mq-job-lock-{job_id[:8]}", daemon=True
    )
    thread.start()

    def release():
        stop.set()
        thread.join(1)
        if cache.get(job_lock_key(job_id)) == token:
            cache.delete(job_lock_key(job_id))

    return release


def _authorize_worker(job: dict, instance: Instance) -> int:
    """Re-check access before touching the broker; return the row limit.

    A job may wait in the queue for hours, until after the user is disabled
    or loses a privilege.
    """
    user = get_user_model().objects.filter(pk=job["user_id"]).first()
    if user is None or not user.is_active:
        raise PermissionError("用户不存在或已停用")
    if not (user.is_superuser or user.has_perm("sql.query_submit")):
        raise PermissionError("无执行查询权限")
    if not user_instances(user, tag_codes=["can_read"]).filter(pk=instance.pk).exists():
        raise PermissionError("已失去该实例的查询权限")
    limit_num = int(job.get("limit_num") or 0)
    recheck = query_priv_check(
        user, instance, job.get("db_name") or "", job["sql_line"], limit_num
    )
    if recheck.get("status") != 0:
        raise PermissionError(recheck.get("msg") or "查询权限已失效")
    # The fresh limit can only tighten since submission.
    return int(recheck.get("data", {}).get("limit_num") or 0) or limit_num


def run_mq_query_job(job_id: str) -> None:
    job = cache.get(job_cache_key(job_id))
    if not job:
        logger.warning("mq query job missing: %s", job_id)
        return
    if job.get("status") in TERMINAL_JOB_STATUSES:
        return
    _, ttl = _resolve_timeout_sec()
    token = uuid.uuid4().hex
    # django-q may redeliver a long-running task. A held lock means a live
    # worker owns the job.
    if not cache.add(job_lock_key(job_id), token, JOB_LOCK_SEC):
        return
    release = _start_lock_heartbeat(job_id, token)
    try:
        _run_owned_job(job_id, ttl)
    except Exception as exc:
        logger.warning("mq query job failed: %s %s", job_id, exc)
        _finish(job_id, ttl, "failed", error=str(exc))
    finally:
        release()


def _run_owned_job(job_id: str, ttl: int) -> None:
    job = cache.get(job_cache_key(job_id))
    if not job or job.get("status") in TERMINAL_JOB_STATUSES:
        return
    if job.get("status") in ACTIVE_JOB_STATUSES:
        # The previous owner died mid-run. Subscribing again would disclose
        # messages a second time under the same audit record.
        _finish(job_id, ttl, "failed", error=ABANDONED_JOB_MSG, stop_worker=True)
        return
    if _should_stop(job_id, ttl):
        _finish(job_id, ttl, "cancelled")
        return

    def start(current):
        if current.get("status") != "pending":
            return False
        current["status"] = "running"

    job = _update_job(job_id, start, ttl)
    if job.get("status") != "running":
        return

    instance = Instance.objects.get(pk=job["instance_id"])
    if instance.db_type != "mqtt":
        raise ValueError(RABBITMQ_ASYNC_UNSUPPORTED_MSG)
    try:
        limit_num = _authorize_worker(job, instance)
    except PermissionError as exc:
        _finish(job_id, ttl, "failed", error=str(exc))
        return
    if _should_stop(job_id, ttl):
        _finish(job_id, ttl, "cancelled")
        return

    log_id = _create_query_log(job, instance)
    if log_id is None:
        _finish(
            job_id,
            ttl,
            "failed",
            error=AUDIT_NOT_PERSISTED_MSG,
            audit_error=AUDIT_NOT_PERSISTED_MSG,
        )
        return
    if _should_stop(job_id, ttl):
        # Stop arrived while the audit record was written.
        QueryLog.objects.filter(pk=log_id).delete()
        _finish(job_id, ttl, "cancelled")
        return

    def record_audit(current):
        current["audit_log_id"] = log_id
        current["started_at"] = time.time()

    job = _update_job(job_id, record_audit, ttl)
    if job.get("audit_log_id") != log_id:
        # Closed while the audit record was written; the broker is untouched.
        QueryLog.objects.filter(pk=log_id).delete()
        return

    cmd = parse_mqtt_line(job["sql_line"])
    max_msgs = min(int(cmd.args.get("count", 10)), MAX_SUBSCRIBE_COUNT)
    if limit_num > 0:
        max_msgs = min(max_msgs, limit_num)
    result = get_engine(instance).run_subscribe(
        topic=cmd.args["topic"],
        qos=cmd.args.get("qos", 0),
        max_msgs=max_msgs,
        timeout_sec=int(job.get("timeout_sec") or DEFAULT_TIMEOUT_SEC),
        cancel_check=lambda: _should_stop(job_id, ttl),
        on_message=lambda row: _append_row(job_id, row, ttl),
        db_name=job.get("db_name") or None,
        full_sql=cmd.raw_line,
    )
    # Rows the engine returned without passing them to on_message.
    stored = int((cache.get(job_cache_key(job_id)) or {}).get("row_count") or 0)
    for row in list(result.rows or [])[stored:]:
        _append_row(job_id, row, ttl)
    _finish(
        job_id,
        ttl,
        "failed" if result.error else "done",
        error=result.error or "",
        warning=result.warning or "",
        column_list=result.column_list,
    )
