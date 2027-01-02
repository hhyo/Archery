"""Display-time localization of system-written workflow log details.

Workflow logs are stored as written. These helpers translate only the fixed
text that Archery itself writes, so remarks, group names and other user content
stay exactly as entered, and unknown or custom text is returned unchanged.
"""

import re

from django.utils.translation import override, pgettext

CONTEXT = "workflow log detail"

_FIXED_TEXT = (
    "系统直接审核不通过",
    "无需审批，系统直接审核通过",
    "工单开始执行",
    "系统定时执行工单",
    "工单执行排队中",
    "确认手工执行结束",
)

# Each pattern matches one format written by Archery; the template is the catalog source.
_PATTERNS = (
    (
        re.compile(r"审批备注[:：] ?(?P<remark>.*), 无下级审批", re.S),
        "审批备注：%(remark)s，无下级审批",
    ),
    (
        re.compile(r"审批备注[:：](?P<remark>.*), 下级审批[:：](?P<group>.*)", re.S),
        "审批备注：%(remark)s，下级审批：%(group)s",
    ),
    (re.compile(r"审批备注[:：](?P<remark>.*)", re.S), "审批备注：%(remark)s"),
    (re.compile(r"取消原因[:：](?P<remark>.*)", re.S), "取消原因：%(remark)s"),
    (
        re.compile(r"等待审批，审批流程[:：](?P<flow>.*)", re.S),
        "等待审批，审批流程：%(flow)s",
    ),
    (re.compile(r"执行结果[:：](?P<result>.*)", re.S), "执行结果：%(result)s"),
)


def _workflow_status_label(label):
    """Translate a stored SQL workflow status label, if it is one."""
    from sql.models import SQL_WORKFLOW_CHOICES

    for _key, lazy_label in SQL_WORKFLOW_CHOICES:
        with override("zh-hans"):
            stored = str(lazy_label)
        if label == stored:
            return str(lazy_label)
    return label


def localize_log_info(text):
    """Return a system-written log detail in the request language."""
    if not text:
        return text
    if text in _FIXED_TEXT:
        return pgettext(CONTEXT, text)
    for pattern, template in _PATTERNS:
        match = pattern.fullmatch(text)
        if not match:
            continue
        translated = pgettext(CONTEXT, template)
        if translated == template:
            # No translation for this language: keep the stored text untouched.
            return text
        values = match.groupdict()
        if "result" in values:
            values["result"] = _workflow_status_label(values["result"])
        return translated % values
    return text


def localize_log_operator(display):
    """Translate the operator name Archery uses for its own log entries."""
    if display == "系统":
        return pgettext(CONTEXT, display)
    return display


# Stage labels Archery itself writes into review and execution results.
_STAGE_STATUS_TEXT = (
    "行数统计完成",
    "执行正常",
    "异常终止",
    "检查未通过！",
)


def localize_stage_status(text):
    """Translate an Archery-written review/execution stage; engine output is kept."""
    if text in _STAGE_STATUS_TEXT:
        return pgettext("workflow result stage", text)
    return text


_SAVED_FILE = re.compile(r"保存文件: (?P<file>.+)", re.S)


def localize_result_message(text):
    """Translate the result message Archery writes after saving an export file."""
    if not isinstance(text, str):
        return text
    match = _SAVED_FILE.fullmatch(text)
    if not match:
        return text
    template = "保存文件：%(file)s"
    translated = pgettext("workflow result stage", template)
    if translated == template:
        return text
    return translated % match.groupdict()
