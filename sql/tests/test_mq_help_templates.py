from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUERY_TEMPLATE = ROOT / "sql" / "templates" / "sqlquery.html"
SUBMIT_TEMPLATE = ROOT / "sql" / "templates" / "sqlsubmit.html"
CONFIG_TEMPLATE = ROOT / "common" / "templates" / "config.html"

# Spec §6.2 / §6.3 示例下限 + 关键文案锚点（两页都必须出现）
REQUIRED_SNIPPETS = [
    # MQTT examples
    "sub -t demo/test",
    "sub -t demo/test -C 1",
    "sub -t demo/test -C 10",
    "sub -t demo/test -q 0 -C 5",
    "sub -t demo/test -q 1 -C 5",
    "sub -t demo/test -q 2 -C 1",
    "sub --topic demo/test --count 3",
    "mqttx sub -t demo/test -C 1",
    "mqttx -h 127.0.0.1 -p 1883 sub -t demo/test -C 1",
    "查询不支持共享订阅",
    "pub -t demo/test -m hello",
    'pub -t demo/test -m "hello from archery"',
    'pub -t demo/test -m "hello" -q 0',
    'pub -t demo/test -m "hello" -q 1',
    'pub --topic demo/test --message "hello" --qos 1',
    'mqttx pub -t demo/test -m "hello from archery"',
    'mqttx -h 127.0.0.1 -p 1883 pub -t demo/test -m "hi"',
    # RabbitMQ examples (rabbitmqadmin A-tier / official keys)
    "需 Management API",
    "本子集未支持。被动查看队列也会让设置了自动过期的 classic 队列重新计时",
    "本子集不支持 get",
    "declare queue name=demo.q",
    "declare queue name=demo.q durable=true",
    "declare queue name=demo.q durable=false",
    "declare exchange name=demo.ex type=direct",
    "declare exchange name=demo.ex type=topic durable=true",
    "declare binding source=demo.ex destination=demo.q routing_key=demo.q",
    "publish routing_key=demo.q payload=hello",
    'publish routing_key=demo.q payload="hello from archery"',
    'publish routing_key=demo.q payload="hello" exchange=',
    'publish routing_key=demo.rk payload="hello" exchange=demo.ex',
    "purge queue name=demo.q",
    "delete queue name=demo.q",
    "delete exchange name=demo.ex",
    # Timeout / config
    "mq_query_timeout_default",
    "mq_query_timeout_max",
    # DOM anchors
    'id="mqtt_help"',
    'id="rabbitmq_help"',
    'id="mqttHelpSub"',
    'id="rabbitmqHelpGet"',
    "MQTT帮助文档",
    "RabbitMQ帮助文档",
    "本子集未支持",
]


def test_query_and_submit_contain_required_mq_help_snippets():
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    submit = SUBMIT_TEMPLATE.read_text(encoding="utf-8")
    missing = []
    for snippet in REQUIRED_SNIPPETS:
        if snippet not in query:
            missing.append(f"sqlquery.html missing: {snippet!r}")
        if snippet not in submit:
            missing.append(f"sqlsubmit.html missing: {snippet!r}")
    assert not missing, "\n".join(missing)


def test_mq_poll_interval_has_no_ceiling():
    """The per-job poll interval must keep growing with the number of jobs;
    any ceiling lets enough concurrent jobs exceed the shared API throttle and
    starve the cancel POSTs."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function mqPollIntervalMs()")
    body = query[start : query.index("}", start)]
    assert "MQ_POLL_BUDGET_PER_MIN" in body
    assert "Math.min" not in body
    assert "MQ_POLL_MAX_INTERVAL_MS" not in query


def test_sync_results_never_reuse_mq_job_tabs():
    """A synchronous line in an MQ batch must not overwrite the tab that shows
    an async job's received messages."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    assert '.attr("data-mq-job", data.job_id)' in query
    start = query.index("function display_data(")
    body = query[start : query.index("function display_mq_job_result(")]
    assert body.count("reusableResultTabN(active_li_id, active_li_title)") >= 4
    assert 'n = active_li_id.split("execute_result_tab")[1]' not in body


def test_closing_mq_tab_stops_its_job_and_polls_check_ownership():
    """Closing a job's tab stops that job. A later tab must not reuse its id,
    or the still-open job loses data-mq-job and its poll cancels it."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function tab_remove(")
    tab_remove = query[start : query.index("function sqlquery_validate(")]
    assert "discardMqJob(mqJobId)" in tab_remove
    assert "Number(tab_number) - 1" not in tab_remove
    assert "function nextResultTabId(" in query
    assert 'document.getElementById("execute_result_tab"' in query
    start = query.index("function startMqPoll(")
    poll = query[start : query.index("function selectedQueryTarget(")]
    assert "ownsResultTab(jobId, meta.tabN)" in poll


def test_only_mqtt_subscribe_runs_asynchronously():
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function isMqAsyncLine(")
    body = query[start : query.index("function setMqStopMode(")]
    assert "return action === 'sub'" in body
    assert "return false" in body
    assert "=== 'get'" not in body


def test_mq_action_token_uses_shell_words():
    """A quoted connection value must stay one word, or `sub` is not the action."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    assert "function splitMqShellWords(" in query
    start = query.index("function mqActionToken(")
    body = query[start : query.index("function isMqAsyncLine(")]
    assert "splitMqShellWords(line)" in body
    assert "split(/\\s+/)" not in body
    splitter = query[query.index("function splitMqShellWords(") : start]
    assert "inWord" in splitter
    assert "if (current.length)" not in splitter


def test_missing_mq_job_stops_polling():
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function startMqPoll(")
    body = query[start : query.index("function selectedQueryTarget(")]
    assert "xhr.status === 404" in body
    assert "finishMqQuerySession()" in body
    assert "任务不存在或已过期" in body


def test_stop_cancels_a_batch_create_that_returns_late():
    """Stop must cover a create request that has not registered its job yet,
    and the batch must not submit the remaining lines afterwards."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function createAndPollMqJob(")
    create = query[start : query.index("function sqlquerySyncAjax(")]
    assert "mqBatchStopped" in create
    assert "cancelMqJob(data.job_id, false)" in create
    start = query.index("function runMqQueryLines(")
    batch = query[start : query.index("function sqlquery(")]
    assert "mqBatchStopped" in batch
    start = query.index("function cancelAllMqJobs(")
    stop = query[start : query.index("function onPageLeaveCancelMqJobs(")]
    assert "mqBatchStopped = true" in stop
    assert "hasActiveMqJobs()" in stop
    assert "setMqStopMode(true)" in stop


def test_failed_and_stopped_mq_jobs_keep_received_rows():
    """A failed or stopped subscription must not replace messages already
    shown with an empty error or cancellation table."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function display_mq_job_result(")
    display = query[start : query.index("function cancelMqJob(")]
    assert "rows.length === 0" in display
    assert "job.error" in display
    start = query.index("function cancelAllMqJobs(")
    stop = query[start : query.index("function onPageLeaveCancelMqJobs(")]
    assert "rows: []" not in stop
    assert "pollStoppedMqJob" in stop
    assert "renderStoppedMqJob" in query


def test_sync_line_restores_stop_mode_while_jobs_remain():
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function runMqQueryLines(")
    body = query[start : query.index("function sqlquery(")]
    assert "setMqStopMode(true)" in body
    assert "finishMqQuerySession()" in body


def test_system_settings_page_submits_mq_timeout_keys():
    """Saving system settings goes through SysConfig.replace(), which purges
    every key the page does not submit, so each documented MQ timeout needs a
    control on the page."""
    config = CONFIG_TEMPLATE.read_text(encoding="utf-8")
    for key in ("mq_query_timeout_default", "mq_query_timeout_max"):
        assert f'key="{key}"' in config, key
