# -*- coding: UTF-8 -*-
"""Cancelable async MQ query jobs backed by Django cache + django-q."""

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

AUDIT_NOT_PERSISTED_MSG = "审计记录写入失败：本次查询未进入查询历史/审计，请联系管理员"
MQTT_COLUMN_LIST = ["topic", "payload", "qos", "retain"]
RABBITMQ_ASYNC_UNSUPPORTED_MSG = "仅 MQTT 支持异步查询任务"
# A redelivery must not subscribe or audit again once the job has finished.
TERMINAL_JOB_STATUSES = ("done", "failed", "cancelled")
# A live worker refreshes this lease while it waits. If the worker dies, the
# lease expires and the next poll or redelivery can close the abandoned job.
JOB_LEASE_SEC = 30
JOB_LEASE_REFRESH_SEC = 5
ABANDONED_JOB_MSG = "查询任务已中断"


def job_cache_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}"


def cancel_cache_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:cancel"


def job_lock_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:lock"


def job_row_key(job_id: str, index: int) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:row:{index}"


def job_lease_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:lease"


def job_closed_key(job_id: str) -> str:
    return f"{CACHE_KEY_PREFIX}{job_id}:closed"


def _touch_job_lease(job_id: str) -> None:
    cache.set(job_lease_key(job_id), True, JOB_LEASE_SEC)


def _start_job_heartbeat(job_id: str):
    """Refresh the lease until the worker finishes, including audit writes.

    The subscribe wait refreshes the lease from cancel_check, but that loop
    has already ended before the query log is written. A blocked metadata
    database must not make a live worker look dead.
    """
    stop = threading.Event()

    def beat():
        while not stop.wait(JOB_LEASE_REFRESH_SEC):
            _touch_job_lease(job_id)

    thread = threading.Thread(
        target=beat, name=f"mq-job-lease-{job_id[:8]}", daemon=True
    )
    thread.start()
    return stop


def _preserved_row_count(job_id: str, result_rows) -> int:
    if result_rows:
        return len(result_rows)
    job = cache.get(job_cache_key(job_id)) or {}
    return len(_rows_for_job(job_id, job))


def _abandon_if_owner_dead(job_id: str, job: dict, ttl: int) -> dict:
    """Close a running job whose worker stopped refreshing its lease.

    A held lock only means some worker once started the job. After that worker
    dies, the lock can outlive it, and a redelivery that merely returns would
    leave the job running until the cache entry expires.
    """
    if job.get("status") not in ("running", "partial"):
        return job
    if cache.get(job_lease_key(job_id)):
        return job

    def mark_abandoned(current):
        if current.get("status") not in ("running", "partial"):
            return
        if cache.get(job_lease_key(job_id)):
            return
        current["rows"] = _rows_for_job(job_id, current)
        current["row_count"] = len(current["rows"])
        if _is_cancelled(job_id, current):
            current["cancel"] = True
            current["status"] = "cancelled"
        else:
            current["status"] = "failed"
            current["error"] = ABANDONED_JOB_MSG
        cache.set(job_closed_key(job_id), True, ttl)

    try:
        return _update_job(job_id, mark_abandoned, ttl)
    except KeyError:
        return job


def _rows_for_job(job_id: str, job: dict) -> list:
    """Assemble rows kept outside the job payload while the job is running.

    Each message is stored under its own key so a poll or the next message
    does not rewrite every payload already received. Terminal snapshots copy
    the assembled rows back onto the job dict.
    """
    stored = list(job.get("rows") or [])
    count = int(job.get("row_count") or 0)
    if count <= len(stored):
        return stored
    rows = list(stored)
    for index in range(len(stored), count):
        row = cache.get(job_row_key(job_id, index))
        if row is None:
            break
        rows.append(row)
    return rows


def _enqueue_mq_query_job(job_id: str, timeout_sec: int | None = None) -> None:
    """Enqueue job without blocking the create HTTP request.

    When Q_CLUSTER sync=True, django-q runs async_task inline in the caller.
    That would hold POST /mq-jobs/ until sub/get finishes (often the full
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
    so bound the configured max by DEFAULT_TIMEOUT_MAX_SEC here too; a mis-set
    value (e.g. 86400) must not let async jobs occupy workers for a day
    (Codex #3).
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
    # The cache entry must survive not only the job's own run but also the
    # worst-case wait in the django-q queue before a worker picks it up. With
    # `workers` workers and a `queue_limit`-deep queue of max-duration jobs,
    # the last queued job can wait ~ceil(queue_limit / workers) full job
    # durations; without this budget its entry expires while still queued and
    # the worker reports it missing while the page keeps polling (Codex review).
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


def _extend_job_lock(job_id: str, ttl: int) -> None:
    """Keep the idempotency lock alive for as long as this payload write.

    The payload TTL is refreshed on every save. A lock set only when the
    worker starts would expire while the payload still exists, and a duplicate
    delivery waiting behind a long django-q queue would subscribe again.
    """
    cache.set(job_lock_key(job_id), True, ttl)


def _save_job(job: dict, ttl: int | None = None, *, extend_lock: bool = False) -> dict:
    if ttl is None:
        _, ttl = _resolve_timeout_sec()
    if not cache.set(job_cache_key(job["job_id"]), job, ttl):
        # A rejected write (e.g. a snapshot exceeding the cache item limit)
        # would otherwise leave polling clients with a stale state (Codex review).
        logger.warning("MQ 任务缓存写入失败：job_id=%s", job.get("job_id"))
    if extend_lock:
        _extend_job_lock(job["job_id"], ttl)
    return job


def _update_job(
    job_id: str, mutator, ttl: int | None = None, *, extend_lock: bool = False
) -> dict:
    """Re-get job from cache, apply mutator in place, then set.

    Reduces lost-update races between cancel and on_message by always
    merging against the latest cached payload before write.
    """
    if ttl is None:
        _, ttl = _resolve_timeout_sec()
    key = job_cache_key(job_id)
    current = cache.get(key)
    if not current:
        raise KeyError(f"job not found: {job_id}")
    mutator(current)
    if not cache.set(key, current, ttl):
        logger.warning("MQ 任务缓存写入失败：job_id=%s", job_id)
    if extend_lock:
        _extend_job_lock(job_id, ttl)
    return current


def _is_cancelled(job_id: str, job: dict | None = None) -> bool:
    # Only the small cancel key is read: this runs every 50 ms in the engines'
    # wait loops, and reloading the job would fetch all accumulated rows.
    if cache.get(cancel_cache_key(job_id)):
        return True
    return bool(job is not None and job.get("cancel"))


def create_mq_query_job(user, instance_id, db_name, sql_line) -> dict:
    instance = _get_readable_instance(user, instance_id)
    if instance.db_type == "rabbitmq":
        raise ValueError(RABBITMQ_ASYNC_UNSUPPORTED_MSG)
    if instance.db_type != "mqtt":
        raise ValueError("仅 MQTT/RabbitMQ 支持异步查询任务")

    line = (sql_line or "").strip()
    if not line:
        raise ValueError("sql_line 不能为空")

    cmd = parse_mqtt_line(line)
    if cmd.action != "sub":
        raise ValueError("仅 sub 支持异步任务")
    MqttEngine._validate_query_command(cmd)
    requested_count = int(cmd.args.get("count", 10))
    # Mirror MqttEngine.get_all_databases so the privilege check runs
    # against the same database name the engine will use (Codex #12).
    effective_db = db_name or instance.db_name or "default"

    # Pass the requested count so query_priv_check returns the caller's
    # effective row limit; the worker enforces it (Codex #5).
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
        "rows": [],
        "row_count": 0,
        "warning": "",
        "error": "",
        "audit_logged": None,
        "audit_error": "",
        "cancel": False,
        "timeout_sec": timeout_sec,
        "limit_num": limit_num,
    }
    _save_job(job, ttl)
    _enqueue_mq_query_job(job_id, timeout_sec=timeout_sec)
    return {"job_id": job_id}


def get_mq_query_job(user, job_id: str) -> dict:
    job = _load_job(job_id)
    _assert_job_owner(user, job)
    if not job.get("cancel") and cache.get(cancel_cache_key(job_id)):
        job["cancel"] = True
    _, ttl = _resolve_timeout_sec()
    job = _abandon_if_owner_dead(job_id, job, ttl)
    job["rows"] = _rows_for_job(job_id, job)
    return job


def cancel_mq_query_job(user, job_id: str) -> dict:
    job = _load_job(job_id)
    _assert_job_owner(user, job)
    _, ttl = _resolve_timeout_sec()
    # Only the dedicated cancel key is written: rewriting the job payload here
    # could overwrite a terminal snapshot the worker publishes concurrently.
    cache.set(cancel_cache_key(job_id), True, ttl)
    job["cancel"] = True
    job["rows"] = _rows_for_job(job_id, job)
    return job


def _discard_stale_db_connection() -> None:
    """Drop the metadata DB connection if it died during the broker wait.

    The worker opens it for re-authorization, then may wait up to
    mq_query_timeout_max with it idle, past MySQL wait_timeout. Unlike
    close_old_connections(), this closes an unusable connection even before
    CONN_MAX_AGE expires, so the next ORM call reconnects.
    """
    if connection.connection is not None and not connection.is_usable():
        connection.close()


def _audit_fields(audit_logged: bool) -> dict:
    return {
        "audit_logged": audit_logged,
        "audit_error": "" if audit_logged else AUDIT_NOT_PERSISTED_MSG,
    }


def _write_query_log(job, instance_name, effect_row, cost_time, db_type=None) -> bool:
    """Mirror the sync path's QueryLog for async MQ reads (Codex #4).

    Without this, sub/get executed through the mq-jobs endpoint never reach
    execute_sql_query, so they are absent from query history/audit. Returns
    whether the record was persisted; a failure must not change the query's
    own outcome, but the caller surfaces it on the job.
    """
    try:
        _discard_stale_db_connection()
        user = get_user_model().objects.filter(pk=job.get("user_id")).first()
        # Redact any password connection flags the user wrote into the command
        # (they are ignored for execution) so broker passwords do not leak into
        # query history / audit views (Codex review).
        sqllog = redact_mq_credentials(job.get("sql_line") or "", db_type)
        QueryLog.objects.create(
            username=user.username if user else str(job.get("user_id")),
            user_display=(getattr(user, "display", "") or "") if user else "",
            db_name=job.get("db_name") or "",
            instance_name=instance_name,
            sqllog=sqllog,
            effect_row=effect_row,
            cost_time=str(cost_time),
            priv_check=True,
            hit_rule=False,
            masking=False,
        )
    except Exception as exc:
        logger.error("MQ 查询日志写入失败：%s", exc)
        return False
    return True


def run_mq_query_job(job_id: str) -> None:
    key = job_cache_key(job_id)
    job = cache.get(key)
    if not job:
        logger.warning("mq query job missing: %s", job_id)
        return
    # Reject before the lock and before any broker access. The payload can
    # outlive a lock that was started with the worker: queue wait is baked
    # into the payload TTL, and every save refreshes that TTL. A duplicate
    # delivered after the old fixed lock expired would otherwise set the job
    # back to running, subscribe again, and write a second audit record.
    if job.get("status") in TERMINAL_JOB_STATUSES:
        return

    _, ttl = _resolve_timeout_sec()
    # Atomic idempotency guard: ensure only one worker executes a given job.
    # A long MQ wait exceeds the short cluster retry we keep for everyone else,
    # so django-q may re-queue the task while it is still running. cache.add
    # succeeds only if the key is absent. The TTL matches the payload lifetime
    # and is refreshed on every worker save (see _extend_job_lock).
    if not cache.add(job_lock_key(job_id), True, ttl):
        held = cache.get(key)
        if held:
            _abandon_if_owner_dead(job_id, held, ttl)
        return
    job = cache.get(key)
    if not job or job.get("status") in TERMINAL_JOB_STATUSES:
        return
    # Honor cancellation requested before the worker started (user hit Stop or
    # left the page between create and enqueue pickup). Without this, the worker
    # would still open a broker connection / subscribe and could append rows to
    # a job the user already cancelled (Codex review).
    if _is_cancelled(job_id, job):

        def mark_cancelled(current):
            current["cancel"] = True
            current["status"] = "cancelled"

        _update_job(job_id, mark_cancelled, ttl, extend_lock=True)
        return

    _touch_job_lease(job_id)
    job["status"] = "running"
    _save_job(job, ttl, extend_lock=True)
    heartbeat_stop = _start_job_heartbeat(job_id)

    instance_name = ""
    db_type = ""
    audit_logged = None
    query_started = time.monotonic()
    try:
        instance = Instance.objects.get(pk=job["instance_id"])
        instance_name = instance.instance_name
        db_type = instance.db_type
        engine = get_engine(instance)
        line = job["sql_line"]
        timeout_sec = int(job.get("timeout_sec") or DEFAULT_TIMEOUT_SEC)
        limit_num = int(job.get("limit_num") or 0)

        # Re-authorize at execution time. A job may wait in the queue (now for
        # hours, given the queue-delay TTL) until after the user's privilege
        # expires or is revoked; re-check the user, readable-instance access and
        # query privilege immediately before touching the broker so a revoked
        # user cannot still receive broker messages (Codex #R).
        user = get_user_model().objects.filter(pk=job["user_id"]).first()
        if user is None or not user.is_active:
            raise PermissionError("用户不存在或已停用")
        if not (user.is_superuser or user.has_perm("sql.query_submit")):
            raise PermissionError("无执行查询权限")
        if (
            not user_instances(user, tag_codes=["can_read"])
            .filter(pk=instance.pk)
            .exists()
        ):
            raise PermissionError("已失去该实例的查询权限")
        recheck = query_priv_check(
            user, instance, job.get("db_name") or "", line, limit_num
        )
        if recheck.get("status") != 0:
            raise PermissionError(recheck.get("msg") or "查询权限已失效")
        # Use the freshly-evaluated limit; it can only tighten since submission.
        limit_num = int(recheck.get("data", {}).get("limit_num") or 0) or limit_num

        last_lease_refresh = {"at": 0.0}

        def cancel_check():
            now = time.monotonic()
            if now - last_lease_refresh["at"] >= JOB_LEASE_REFRESH_SEC:
                _touch_job_lease(job_id)
                last_lease_refresh["at"] = now
            if _is_cancelled(job_id):
                return True
            # A poll may have closed this job after the lease expired. Read only
            # the small closed flag; the wait loop must not reload message rows.
            return bool(cache.get(job_closed_key(job_id)))

        def on_message(row):
            def append_row(current):
                if current.get("status") in TERMINAL_JOB_STATUSES:
                    return
                if not current.get("column_list"):
                    current["column_list"] = list(column_list)
                index = int(current.get("row_count") or 0)
                cache.set(job_row_key(job_id, index), row, ttl)
                current["row_count"] = index + 1
                # Keep the job payload small. The row itself lives in its own key.
                current["rows"] = []
                current["status"] = "partial"

            try:
                _update_job(job_id, append_row, ttl, extend_lock=True)
            except KeyError:
                return

        if instance.db_type == "mqtt":
            cmd = parse_mqtt_line(line)
            max_msgs = min(int(cmd.args.get("count", 10)), MAX_SUBSCRIBE_COUNT)
            # Enforce the caller's query-privilege row limit (Codex #5).
            if limit_num > 0:
                max_msgs = min(max_msgs, limit_num)
            column_list = MQTT_COLUMN_LIST
            result = engine.run_subscribe(
                topic=cmd.args["topic"],
                qos=cmd.args.get("qos", 0),
                max_msgs=max_msgs,
                timeout_sec=timeout_sec,
                cancel_check=cancel_check,
                on_message=on_message,
                db_name=job.get("db_name") or None,
                full_sql=cmd.raw_line,
            )
        else:
            raise ValueError(RABBITMQ_ASYNC_UNSUPPORTED_MSG)

        # Persist the audit record before publishing the terminal status so a
        # client that stops polling at "done" still sees whether it was written.
        audit_logged = _write_query_log(
            job,
            instance_name,
            effect_row=_preserved_row_count(job_id, result.rows),
            cost_time=round(time.monotonic() - query_started, 3),
            db_type=db_type,
        )

        def finalize(current):
            if current.get("status") in TERMINAL_JOB_STATUSES:
                return
            current["column_list"] = list(result.column_list or [])
            # Prefer engine rows as authoritative. On an engine error the
            # ResultSet keeps its default empty list, so fall back to the
            # incremental cached rows instead of wiping partial rows that
            # on_message already stored (Codex #8).
            preserved = _rows_for_job(job_id, current)
            current["rows"] = list(result.rows or preserved or [])
            current["row_count"] = len(current["rows"])
            current["warning"] = result.warning or ""
            current["error"] = result.error or ""
            current.update(_audit_fields(audit_logged))
            if _is_cancelled(job_id, current):
                current["cancel"] = True
                current["status"] = "cancelled"
            elif result.error:
                current["status"] = "failed"
            else:
                current["status"] = "done"

        _update_job(job_id, finalize, ttl, extend_lock=True)
    except Exception as exc:
        logger.warning("mq query job failed: %s %s", job_id, exc)
        if audit_logged is None:
            audit_logged = _write_query_log(
                job,
                instance_name,
                effect_row=_preserved_row_count(job_id, None),
                cost_time=round(time.monotonic() - query_started, 3),
                db_type=db_type,
            )

        def mark_failed(current):
            if current.get("status") in TERMINAL_JOB_STATUSES:
                return
            current["rows"] = _rows_for_job(job_id, current)
            current["row_count"] = len(current["rows"])
            current["error"] = str(exc)
            current.update(_audit_fields(audit_logged))
            if _is_cancelled(job_id, current):
                current["cancel"] = True
                current["status"] = "cancelled"
            else:
                current["status"] = "failed"

        try:
            _update_job(job_id, mark_failed, ttl, extend_lock=True)
        except KeyError:
            pass
    finally:
        heartbeat_stop.set()
