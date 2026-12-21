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


def _help_block(template, block_id):
    start = template.index(f'id="{block_id}"')
    return template[start : template.index("</div>", start)]


def _checked_radio(template, name):
    for tag in template.split("<input")[1:]:
        if f'name="{name}"' in tag and " checked" in tag:
            return tag.split('value="')[1].split('"')[0]
    return None


def test_query_page_marks_write_commands_as_workflow_only():
    """The query page keeps write-command syntax for reference, but must say
    those commands only run through an approved workflow."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    for block_id, command in (
        ("mqttHelpPub", "pub"),
        ("rabbitmqHelpDeclare", "declare"),
        ("rabbitmqHelpDelete", "delete"),
        ("rabbitmqHelpPublish", "publish"),
        ("rabbitmqHelpPurge", "purge"),
    ):
        block = _help_block(query, block_id)
        assert f"查询页不执行 {command}" in block, block_id
        assert "可复制示例" not in block, block_id
        assert "同步执行" not in block, block_id


def test_help_pages_open_on_a_command_that_page_runs():
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    submit = SUBMIT_TEMPLATE.read_text(encoding="utf-8")
    assert _checked_radio(query, "mqtt_operate") == "sub"
    assert _checked_radio(query, "rabbitmq_operate") == "help"
    assert _checked_radio(submit, "mqtt_operate") == "pub"
    assert _checked_radio(submit, "rabbitmq_operate") == "declare"
    for template, block_id in (
        (query, "mqttHelpSub"),
        (query, "rabbitmqHelpHelp"),
        (submit, "mqttHelpPub"),
        (submit, "rabbitmqHelpDeclare"),
    ):
        start = template.index(f'id="{block_id}"')
        opening_tag = template[start : template.index(">", start)]
        assert 'style="display: block"' in opening_tag, block_id


def test_submit_page_does_not_send_rabbitmq_reads_to_query_page():
    """RabbitMQ get/list are rejected on the query page too; only help runs
    there. The workflow page must not point users at it for reads."""
    submit = SUBMIT_TEMPLATE.read_text(encoding="utf-8")
    assert "<code>get</code>（RabbitMQ）" not in submit
    assert "仅支持 help / sub / pub" not in submit
    for block_id in ("mqttHelpHelp", "mqttHelpSub", "rabbitmqHelpHelp"):
        assert "工单不执行" in _help_block(submit, block_id), block_id


def test_readme_rabbitmq_row_has_no_query_support():
    """Query column: MQTT runs sub; RabbitMQ only runs help, so no query."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    rows = {
        line.split("|")[1].strip(): [c.strip() for c in line.split("|")[2:-1]]
        for line in readme.splitlines()
        if line.startswith("| MQTT") or line.startswith("| RabbitMQ")
    }
    assert rows["MQTT"][0] == "√"
    assert rows["RabbitMQ"][0] == "×"
    assert rows["RabbitMQ"][2] == "√"


def test_mtls_instance_fields_are_translated():
    """The admin instance form shows these labels; English must not fall back
    to the Chinese msgid."""
    from django.utils import translation

    from sql.models import Instance

    expected = {
        "client_cert": "Client certificate",
        "client_key": "Client key",
        "ca_cert": "CA certificate",
    }
    with translation.override("en"):
        for field, label in expected.items():
            assert str(Instance._meta.get_field(field).verbose_name) == label


def test_mq_controller_script_is_loaded_and_wired():
    """MQ parsing and job control live in mq_query.js (tested under Node by
    test_mq_query_js.py); the page only injects DOM and request functions."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    assert "{% static 'sqlquery/mq_query.js' %}" in query
    assert "ArcheryMqQuery.createController(" in query
    start = query.index("function sqlquery(sql) {")
    head = query[start : query.index("var optgroup", start)]
    assert "mqQuery.refuseIfActive()" in head
    assert "mqQuery.runBatch(lines, dbType, selectedQueryTarget())" in query
    assert "mqQuery.stop()" in query
    assert "mqQuery.onPageLeave()" in query
    assert "data: {since: since}" in query
    for removed in (
        "mqJobs",
        "cancelAllMqJobs",
        "pollStoppedMqJob",
        "mqPollIntervalMs",
    ):
        assert removed not in query, removed


def test_sync_results_never_reuse_mq_job_tabs():
    """A synchronous line in an MQ batch must not overwrite the tab that shows
    an async job's received messages."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    assert '.attr("data-mq-job", jobId)' in query
    start = query.index("function display_data(")
    body = query[start : query.index("function getSelectedDbType(")]
    assert body.count("reusableResultTabN(active_li_id)") >= 4
    assert 'n = active_li_id.split("execute_result_tab")[1]' not in body


def test_closing_mq_tab_stops_its_job_and_tab_ids_are_not_reused():
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function tab_remove(")
    tab_remove = query[start : query.index("function sqlquery_validate(")]
    assert "mqQuery.onTabClosed(mqJobId)" in tab_remove
    assert "Number(tab_number) - 1" not in tab_remove
    assert "function nextResultTabId(" in query
    assert 'document.getElementById("execute_result_tab"' in query


def test_failed_and_stopped_mq_jobs_keep_received_rows():
    """The error table replaces the result only when no message was received."""
    query = QUERY_TEMPLATE.read_text(encoding="utf-8")
    start = query.index("function display_mq_job_result(")
    display = query[start : query.index("function mqAjaxErrorMsg(")]
    assert "rows.length === 0" in display
    assert "job.error" in display


def test_system_settings_page_submits_mq_timeout_keys():
    """Saving system settings goes through SysConfig.replace(), which purges
    every key the page does not submit, so each documented MQ timeout needs a
    control on the page."""
    config = CONFIG_TEMPLATE.read_text(encoding="utf-8")
    for key in ("mq_query_timeout_default", "mq_query_timeout_max"):
        assert f'key="{key}"' in config, key
