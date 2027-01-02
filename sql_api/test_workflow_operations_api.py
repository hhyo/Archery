"""Focused workflow REST API tests.

HTTP integration cases in this module cover URL dispatch and session identity, which
cannot be proven by service-level unit tests.
"""

from datetime import datetime

import pytest
from django.utils import timezone
from sql.engines.models import ResultSet
from sql.models import SqlWorkflow, WorkflowLog

from sql_api.serializers import (
    SqlWorkflowDetailSerializer,
    WorkflowActionResultSerializer,
    WorkflowLogListResponseSerializer,
    WorkflowRemarkSerializer,
    WorkflowExecutionSerializer,
    WorkflowExecutionWindowSerializer,
    WorkflowScheduleSerializer,
    WorkflowSerializer,
    WorkflowStatusResponseSerializer,
    WorkflowTerminationSerializer,
)
from sql_api import api_workflow_operations
from sql_api.api_workflow_operations import mutation_response


def test_should_notify_defaults_to_enabled_when_config_is_empty(mocker):
    config = mocker.Mock()
    config.get.return_value = ""

    assert api_workflow_operations.should_notify(config, "Apply") is True


def test_should_notify_checks_configured_phase_list(mocker):
    config = mocker.Mock()
    config.get.return_value = "Apply,Pass"

    assert api_workflow_operations.should_notify(config, "Apply") is True
    assert api_workflow_operations.should_notify(config, "Cancel") is False


@pytest.mark.django_db
def test_mutation_response_uses_workflow_detail_url():
    response = mutation_response(42, "操作成功")

    assert response == {
        "status": 0,
        "msg": "操作成功",
        "data": {"audit_id": None, "workflow_id": 42, "redirect_url": "/detail/42/"},
    }


def test_workflow_mutation_serializers_retain_legacy_field_names():
    execution = WorkflowExecutionSerializer(data={"mode": "auto"})
    termination = WorkflowTerminationSerializer(data={"cancel_remark": "终止原因"})

    assert execution.is_valid(), execution.errors
    assert termination.is_valid(), termination.errors


@pytest.mark.django_db
def test_sql_workflow_detail_serializer_documents_instance_id(workflow_api_data):
    workflow, _, audit = workflow_api_data

    data = SqlWorkflowDetailSerializer(workflow).data

    assert data["instance"] == workflow.instance_id
    assert isinstance(data["instance"], int)
    assert data["audit_id"] == audit.audit_id


def test_workflow_status_response_serializer_shape():
    serializer = WorkflowStatusResponseSerializer(
        data={"status": "workflow_review_pass", "msg": "", "data": ""}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["status"] == "workflow_review_pass"


def test_workflow_action_serializers_use_session_identity_not_engineer():
    approval = WorkflowRemarkSerializer(data={"audit_remark": ""})
    execution = WorkflowExecutionSerializer(data={"mode": "auto", "engineer": "evil"})
    result = WorkflowActionResultSerializer(
        data={
            "status": 0,
            "msg": "审核通过",
            "data": {"audit_id": 1, "workflow_id": 2, "redirect_url": "/detail/2/"},
        }
    )

    assert approval.is_valid(), approval.errors
    assert execution.is_valid(), execution.errors
    assert "engineer" not in execution.validated_data
    assert result.is_valid(), result.errors


def test_workflow_log_response_serializer_shape():
    serializer = WorkflowLogListResponseSerializer(
        data={
            "total": 1,
            "rows": [
                {
                    "operation_type_desc": "审核通过",
                    "operation_info": "同意上线",
                    "operator_display": "审核人",
                    "operation_time": "2030-01-01T10:00:00Z",
                }
            ],
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["rows"][0]["operation_type_desc"] == "审核通过"


@pytest.mark.django_db
def test_approval_endpoint_uses_path_id_and_session_user(
    authenticated_api_client, normal_user, mocker
):
    workflow = mocker.Mock(id=17)
    auditor = mocker.Mock()
    auditor.audit.current_status = api_workflow_operations.WorkflowStatus.PASSED
    auditor.workflow = workflow
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(auditor.audit, workflow),
    )
    get_auditor = mocker.patch.object(
        api_workflow_operations, "get_auditor", return_value=auditor
    )
    mocker.patch.object(api_workflow_operations, "should_notify", return_value=False)
    normal_user.has_perm = mocker.Mock(return_value=True)

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/17/approval/", {"audit_remark": "同意"}, format="json"
    )

    assert response.status_code == 200
    get_auditor.assert_called_once()
    auditor.operate.assert_called_once_with(
        api_workflow_operations.WorkflowAction.PASS, normal_user, "同意"
    )


@pytest.mark.django_db
def test_execution_endpoint_rejects_invalid_mode_before_service_call(
    authenticated_api_client, mocker
):
    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/17/execution/", {"mode": "invalid"}, format="json"
    )

    assert response.status_code == 400


@pytest.mark.django_db
def test_workflow_list_returns_submitters_workflow(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    normal_user.has_perm = mocker.Mock(
        side_effect=lambda permission: permission == "sql.menu_sqlworkflow"
    )

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/list/", {"limit": 20, "offset": 0}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["rows"][0]["id"] == workflow.id
    assert response.json()["rows"][0]["audit_id"] == audit.audit_id


@pytest.mark.django_db
def test_workflow_list_filters_json_syntax_type(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    normal_user.has_perm = mocker.Mock(
        side_effect=lambda permission: permission == "sql.menu_sqlworkflow"
    )
    export_workflow = SqlWorkflow.objects.create(
        workflow_name="export workflow",
        group_id=workflow.group_id,
        group_name=workflow.group_name,
        instance=workflow.instance,
        db_name=workflow.db_name,
        syntax_type=3,
        is_backup=workflow.is_backup,
        engineer=workflow.engineer,
        engineer_display=workflow.engineer_display,
        status=workflow.status,
        audit_auth_groups="",
    )

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/list/",
        {"syntax_type": [3], "limit": 20, "offset": 0},
        format="json",
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["rows"][0]["id"] == export_workflow.id


@pytest.mark.django_db
def test_workflow_audit_list_returns_workflows(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    normal_user.has_perm = mocker.Mock(return_value=True)

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/audit-list/", {"limit": 20, "offset": 0}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["rows"][0]["id"] == workflow.id
    assert response.json()["rows"][0]["audit_id"] == audit.audit_id


@pytest.mark.django_db
def test_sql_workflow_submit_view_returns_audit_id_and_queues_apply_notification(
    authenticated_api_client, mocker
):
    workflow = mocker.Mock(id=88, status="workflow_manreviewing")
    audit = mocker.Mock(audit_id=188)
    workflow.get_audit.return_value = audit
    workflow_content = mocker.Mock(workflow=workflow)
    serializer = mocker.Mock()
    serializer.save.return_value = workflow_content
    serializer_class = mocker.patch.object(
        api_workflow_operations, "WorkflowContentSerializer", return_value=serializer
    )
    mocker.patch.object(api_workflow_operations, "SysConfig")
    mocker.patch.object(api_workflow_operations, "should_notify", return_value=True)
    on_commit = mocker.patch.object(
        api_workflow_operations.transaction,
        "on_commit",
        side_effect=lambda callback: callback(),
    )
    queue_task = mocker.patch.object(api_workflow_operations, "async_task")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/",
        {"workflow": {"workflow_name": "上线"}, "sql_content": "select 1"},
        format="json",
    )

    assert response.status_code == 201
    assert response.json()["data"] == {
        "audit_id": audit.audit_id,
        "workflow_id": workflow.id,
        "redirect_url": f"/detail/{workflow.id}/",
    }
    serializer_class.assert_called_once()
    serializer.is_valid.assert_called_once_with(raise_exception=True)
    serializer.save.assert_called_once_with()
    on_commit.assert_called_once()
    queue_task.assert_called_once_with(
        api_workflow_operations.notify_for_audit,
        workflow_audit=audit,
        timeout=60,
        task_name=f"sqlreview-submit-{workflow.id}",
    )


@pytest.mark.django_db
def test_sql_workflow_submit_view_skips_apply_notification_when_disabled(
    authenticated_api_client, mocker
):
    workflow = mocker.Mock(id=89, status="workflow_manreviewing")
    audit = mocker.Mock(audit_id=189)
    workflow.get_audit.return_value = audit
    serializer = mocker.Mock()
    serializer.save.return_value = mocker.Mock(workflow=workflow)
    mocker.patch.object(
        api_workflow_operations, "WorkflowContentSerializer", return_value=serializer
    )
    mocker.patch.object(api_workflow_operations, "SysConfig")
    mocker.patch.object(api_workflow_operations, "should_notify", return_value=False)
    on_commit = mocker.patch.object(api_workflow_operations.transaction, "on_commit")
    queue_task = mocker.patch.object(api_workflow_operations, "async_task")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/",
        {"workflow": {"workflow_name": "上线"}, "sql_content": "select 1"},
        format="json",
    )

    assert response.status_code == 201
    assert response.json()["data"]["audit_id"] == audit.audit_id
    on_commit.assert_not_called()
    queue_task.assert_not_called()


@pytest.mark.django_db
def test_workflow_detail_returns_saved_fields_for_viewable_workflow(
    authenticated_api_client, workflow_api_data
):
    # HTTP integration verifies URL dispatch, session identity, and response rendering.
    workflow, _, audit = workflow_api_data

    response = authenticated_api_client.get(f"/api/v1/sql-workflows/{audit.audit_id}/")

    assert response.status_code == 200
    workflow_data = response.json()
    assert (
        workflow_data.items()
        >= {
            "id": workflow.id,
            "workflow_name": "workflow api test",
            "instance": workflow.instance_id,
            "instance_name": "some_ins",
            "db_name": "test_db",
            "status": "workflow_review_pass",
        }.items()
    )


@pytest.mark.django_db
def test_workflow_detail_denies_unviewable_workflow(
    authenticated_api_client, workflow_api_data, mocker
):
    # HTTP integration verifies permission failures are mapped by the API boundary.
    workflow, _, audit = workflow_api_data
    mocker.patch.object(api_workflow_operations, "can_view", return_value=False)

    response = authenticated_api_client.get(f"/api/v1/sql-workflows/{audit.audit_id}/")

    assert response.status_code == 403


@pytest.mark.django_db
def test_workflow_detail_returns_not_found_for_unknown_workflow(
    authenticated_api_client,
):
    # HTTP integration verifies path ID lookup and DRF not-found mapping.
    response = authenticated_api_client.get("/api/v1/sql-workflows/999999/")

    assert response.status_code == 404


@pytest.mark.django_db
def test_workflow_content_and_status_return_compatible_responses(
    authenticated_api_client, workflow_api_data
):
    workflow, _, audit = workflow_api_data

    content_response = authenticated_api_client.get(
        f"/api/v1/sql-workflows/{audit.audit_id}/content/"
    )
    status_response = authenticated_api_client.get(
        f"/api/v1/sql-workflows/{audit.audit_id}/status/"
    )

    assert content_response.status_code == 200
    assert content_response.json()["rows"][0]["sql"] == "select 1"
    assert status_response.json() == {
        "status": "workflow_review_pass",
        "msg": "",
        "data": "",
    }


@pytest.mark.django_db
def test_rollback_and_osc_return_engine_results(
    authenticated_api_client, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    mocker.patch.object(api_workflow_operations, "can_rollback", return_value=True)
    engine = mocker.patch.object(api_workflow_operations, "get_engine").return_value
    engine.get_rollback.return_value = [["update t", "update t rollback"]]
    engine.osc_control.return_value = ResultSet(rows=[])

    rollback_response = authenticated_api_client.get(
        f"/api/v1/sql-workflows/{audit.audit_id}/rollback/"
    )
    osc_response = authenticated_api_client.post(
        f"/api/v1/sql-workflows/{audit.audit_id}/osc/",
        {"command": "get", "sqlsha1": "hash"},
        format="json",
    )

    assert rollback_response.json() == {
        "status": 0,
        "msg": "",
        "rows": [["update t", "update t rollback"]],
    }
    assert osc_response.json() == {"total": 0, "rows": [], "msg": None}


@pytest.mark.django_db
def test_osc_progress_get_only_requires_view_permission(
    authenticated_api_client, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    workflow.status = "workflow_executing"
    workflow.save(update_fields=["status"])
    engine = mocker.patch.object(api_workflow_operations, "get_engine").return_value
    engine.osc_control.return_value = ResultSet(rows=[])

    response = authenticated_api_client.post(
        f"/api/v1/sql-workflows/{audit.audit_id}/osc/",
        {"command": "get", "sqlsha1": "hash"},
        format="json",
    )

    assert response.status_code == 200
    engine.osc_control.assert_called_once_with(command="get", sqlsha1="hash")


@pytest.mark.django_db
def test_osc_control_requires_workflow_execution_permission(
    authenticated_api_client, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    workflow.status = "workflow_executing"
    workflow.save(update_fields=["status"])
    engine = mocker.patch.object(api_workflow_operations, "get_engine").return_value

    response = authenticated_api_client.post(
        f"/api/v1/sql-workflows/{audit.audit_id}/osc/",
        {"command": "kill", "sqlsha1": "hash"},
        format="json",
    )

    assert response.status_code == 403
    engine.osc_control.assert_not_called()


@pytest.mark.django_db
def test_osc_control_allows_submitter_with_execution_permission(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    workflow.status = "workflow_executing"
    workflow.save(update_fields=["status"])
    normal_user.has_perm = mocker.Mock(
        side_effect=lambda perm: perm == "sql.sql_execute"
    )
    engine = mocker.patch.object(api_workflow_operations, "get_engine").return_value
    engine.osc_control.return_value = ResultSet(rows=[])

    response = authenticated_api_client.post(
        f"/api/v1/sql-workflows/{audit.audit_id}/osc/",
        {"command": "pause", "sqlsha1": "hash"},
        format="json",
    )

    assert response.status_code == 200
    engine.osc_control.assert_called_once_with(command="pause", sqlsha1="hash")


@pytest.mark.django_db
def test_osc_control_allows_resource_group_execution_permission(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    workflow.status = "workflow_executing"
    workflow.engineer = "submitter"
    workflow.save(update_fields=["status", "engineer"])
    normal_user.has_perm = mocker.Mock(
        side_effect=lambda perm: perm == "sql.sql_execute_for_resource_group"
    )
    mocker.patch.object(api_workflow_operations, "can_view", return_value=True)
    mocker.patch.object(
        api_workflow_operations,
        "user_groups",
        return_value=[mocker.Mock(group_id=workflow.group_id)],
    )
    engine = mocker.patch.object(api_workflow_operations, "get_engine").return_value
    engine.osc_control.return_value = ResultSet(rows=[])

    response = authenticated_api_client.post(
        f"/api/v1/sql-workflows/{audit.audit_id}/osc/",
        {"command": "resume", "sqlsha1": "hash"},
        format="json",
    )

    assert response.status_code == 200
    engine.osc_control.assert_called_once_with(command="resume", sqlsha1="hash")


@pytest.mark.django_db
def test_execution_window_updates_workflow(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    normal_user.has_perm = mocker.Mock(return_value=True)
    mocker.patch.object(api_workflow_operations.Audit, "can_review", return_value=True)

    response = authenticated_api_client.patch(
        f"/api/v1/sql-workflows/{audit.audit_id}/execution-window/",
        {
            "run_date_start": "2030-01-01T10:00:00",
            "run_date_end": "2030-01-01T11:00:00",
        },
        format="json",
    )

    workflow.refresh_from_db()
    assert response.status_code == 200
    assert workflow.run_date_start == datetime(2030, 1, 1, 10)
    assert workflow.run_date_end == datetime(2030, 1, 1, 11)


@pytest.mark.parametrize(
    "value",
    [
        "2030-01-01 10:00",
        "2030-01-01T10:00:00",
        "2030-01-01T10:00:00+08:00",
        "2030-01-01T02:00:00Z",
        "2029-12-31T19:00:00-07:00",
    ],
)
def test_workflow_times_are_read_as_server_time(value):
    expected = datetime(2030, 1, 1, 10)

    schedule = WorkflowScheduleSerializer(data={"run_date": value})
    window = WorkflowExecutionWindowSerializer(
        data={"run_date_start": value, "run_date_end": value}
    )
    # The fields used when a new SQL or export request is submitted.
    request_fields = WorkflowSerializer().fields

    assert schedule.is_valid(), schedule.errors
    assert window.is_valid(), window.errors
    assert schedule.validated_data["run_date"] == expected
    assert window.validated_data == {
        "run_date_start": expected,
        "run_date_end": expected,
    }
    assert request_fields["run_date_start"].run_validation(value) == expected
    assert request_fields["run_date_end"].run_validation(value) == expected


@pytest.mark.parametrize(
    "value", ["2030-01-01", "20300101", "2030-01-01T10", "2030-01-01T10+08:00"]
)
def test_schedule_requires_hours_and_minutes(value):
    serializer = WorkflowScheduleSerializer(data={"run_date": value})

    assert not serializer.is_valid()
    assert "run_date" in serializer.errors


def test_workflow_time_out_of_range_is_a_validation_error():
    serializer = WorkflowScheduleSerializer(
        data={"run_date": "9999-12-31T23:59:00-12:00"}
    )

    assert not serializer.is_valid()
    assert "run_date" in serializer.errors


@pytest.mark.django_db
def test_terminate_scheduled_workflow_removes_schedule_after_commit(
    authenticated_api_client, normal_user, mocker
):
    normal_user.username = "engineer"
    normal_user.has_perm = mocker.Mock(return_value=False)
    workflow = mocker.Mock(id=7, engineer="engineer", status="workflow_timingtask")
    auditor = mocker.Mock()
    auditor.audit = mocker.Mock(audit_id=70)
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(auditor.audit, workflow),
    )
    mocker.patch.object(api_workflow_operations, "can_cancel", return_value=True)
    mocker.patch.object(api_workflow_operations, "get_auditor", return_value=auditor)
    mocker.patch.object(api_workflow_operations, "SysConfig")
    on_commit = mocker.patch.object(
        api_workflow_operations.transaction,
        "on_commit",
        side_effect=lambda callback: callback(),
    )
    delete_schedule = mocker.patch.object(api_workflow_operations, "del_schedule")
    mocker.patch.object(api_workflow_operations, "should_notify", return_value=False)

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/70/cancellation/",
        {"cancel_remark": "取消"},
        format="json",
    )

    assert response.status_code == 200
    assert workflow.status == "workflow_abort"
    delete_schedule.assert_called_once_with("sqlreview-timing-7")
    assert on_commit.call_count >= 1


@pytest.mark.django_db
def test_rejection_view_aborts_workflow_and_removes_schedule_after_commit(
    authenticated_api_client, normal_user, mocker
):
    normal_user.has_perm = mocker.Mock(return_value=True)
    workflow = mocker.Mock(id=71, status="workflow_timingtask")
    audit = mocker.Mock(audit_id=171)
    detail = mocker.Mock()
    auditor = mocker.Mock(audit=audit)
    auditor.operate.return_value = detail
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(audit, workflow),
    )
    mocker.patch.object(api_workflow_operations, "get_auditor", return_value=auditor)
    mocker.patch.object(api_workflow_operations, "SysConfig")
    mocker.patch.object(api_workflow_operations, "should_notify", return_value=True)
    mocker.patch.object(
        api_workflow_operations.transaction,
        "on_commit",
        side_effect=lambda callback: callback(),
    )
    delete_schedule = mocker.patch.object(api_workflow_operations, "del_schedule")
    queue_task = mocker.patch.object(api_workflow_operations, "async_task")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/171/rejection/",
        {"reject_remark": "SQL 风险太高"},
        format="json",
    )

    assert response.status_code == 200
    assert response.json()["data"]["audit_id"] == audit.audit_id
    auditor.operate.assert_called_once_with(
        api_workflow_operations.WorkflowAction.REJECT,
        normal_user,
        "SQL 风险太高",
    )
    assert workflow.status == "workflow_abort"
    workflow.save.assert_called_once_with(update_fields=["status"])
    delete_schedule.assert_called_once_with("sqlreview-timing-71")
    queue_task.assert_called_once_with(
        api_workflow_operations.notify_for_audit,
        workflow_audit=audit,
        workflow_audit_detail=detail,
        timeout=60,
        task_name="sqlreview-reject-71",
    )


@pytest.mark.django_db
def test_rejection_view_requires_reject_remark_before_side_effects(
    authenticated_api_client, normal_user, mocker
):
    normal_user.has_perm = mocker.Mock(return_value=True)
    resolver = mocker.patch.object(
        api_workflow_operations, "get_sql_workflow_by_audit_id"
    )
    get_auditor = mocker.patch.object(api_workflow_operations, "get_auditor")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/171/rejection/", {}, format="json"
    )

    assert response.status_code == 400
    resolver.assert_not_called()
    get_auditor.assert_not_called()


@pytest.mark.django_db
def test_rejection_view_returns_audit_exception_message(
    authenticated_api_client, normal_user, mocker
):
    normal_user.has_perm = mocker.Mock(return_value=True)
    workflow = mocker.Mock(id=72, status="workflow_review_pass")
    audit = mocker.Mock(audit_id=172)
    auditor = mocker.Mock(audit=audit)
    auditor.operate.side_effect = api_workflow_operations.AuditException(
        "internal approval graph detail"
    )
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(audit, workflow),
    )
    mocker.patch.object(api_workflow_operations, "get_auditor", return_value=auditor)
    mocker.patch.object(api_workflow_operations, "SysConfig")
    delete_schedule = mocker.patch.object(api_workflow_operations, "del_schedule")
    queue_task = mocker.patch.object(api_workflow_operations, "async_task")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/172/rejection/",
        {"reject_remark": "不通过"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "拒绝工单失败, 失败原因: internal approval graph detail"
    }
    assert workflow.status == "workflow_review_pass"
    delete_schedule.assert_not_called()
    queue_task.assert_not_called()


@pytest.mark.django_db
def test_retry_failed_workflow(
    authenticated_api_client,
    normal_user,
    workflow_api_data,
    mocker,
    django_capture_on_commit_callbacks,
):
    workflow, _, audit = workflow_api_data
    workflow.status = "workflow_exception"
    workflow.finish_time = timezone.now()
    workflow.save(update_fields=["status", "finish_time"])
    url = f"/api/v1/sql-workflows/{audit.pk}/execution/"
    queue = mocker.patch.object(api_workflow_operations, "submit_auto_execution")

    def execute():
        return authenticated_api_client.post(url, {"mode": "auto"}, format="json")

    assert execute().status_code == 403
    normal_user.has_perm = mocker.Mock(
        side_effect=lambda perm: perm == "sql.sql_execute"
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert execute().status_code == 200
        workflow.refresh_from_db()
        assert workflow.status == "workflow_queuing"
        assert workflow.finish_time is None
        assert execute().status_code == 403
    queue.assert_called_once_with(workflow.pk, normal_user)


@pytest.mark.django_db
def test_auto_execution_queues_task_and_removes_schedule_after_commit(
    authenticated_api_client, normal_user, mocker
):
    normal_user.display = "执行人"
    normal_user.has_perm = mocker.Mock(return_value=True)
    workflow = mocker.Mock(id=8)
    audit = mocker.Mock(audit_id=3)
    mocker.patch.object(
        api_workflow_operations, "AuditV2"
    ).return_value.can_execute.return_value = True
    mocker.patch.object(
        api_workflow_operations, "on_correct_time_period", return_value=True
    )
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(audit, workflow),
    )
    mocker.patch.object(api_workflow_operations.Audit, "add_log")
    mocker.patch.object(
        api_workflow_operations.transaction,
        "on_commit",
        side_effect=lambda callback: callback(),
    )
    delete_schedule = mocker.patch.object(api_workflow_operations, "del_schedule")
    queue_task = mocker.patch.object(api_workflow_operations, "async_task")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/3/execution/", {"mode": "auto"}, format="json"
    )

    assert response.status_code == 200
    assert workflow.status == "workflow_queuing"
    delete_schedule.assert_called_once_with("sqlreview-timing-8")
    queue_task.assert_called_once()


@pytest.mark.django_db
def test_auto_execution_queues_task_when_schedule_cleanup_fails(
    authenticated_api_client, normal_user, mocker
):
    normal_user.display = "执行人"
    normal_user.has_perm = mocker.Mock(return_value=True)
    workflow = mocker.Mock(id=8)
    audit = mocker.Mock(audit_id=3)
    mocker.patch.object(
        api_workflow_operations, "AuditV2"
    ).return_value.can_execute.return_value = True
    mocker.patch.object(
        api_workflow_operations, "on_correct_time_period", return_value=True
    )
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(audit, workflow),
    )
    mocker.patch.object(api_workflow_operations.Audit, "add_log")
    mocker.patch.object(
        api_workflow_operations.transaction,
        "on_commit",
        side_effect=lambda callback: callback(),
    )
    delete_schedule = mocker.patch.object(
        api_workflow_operations, "del_schedule", side_effect=Exception("db error")
    )
    queue_task = mocker.patch.object(api_workflow_operations, "async_task")
    log_exception = mocker.patch.object(api_workflow_operations.logger, "exception")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/3/execution/", {"mode": "auto"}, format="json"
    )

    assert response.status_code == 200
    assert workflow.status == "workflow_queuing"
    delete_schedule.assert_called_once_with("sqlreview-timing-8")
    log_exception.assert_called_once_with(
        "删除SQL定时执行任务失败，workflow_id=%s", workflow.id
    )
    queue_task.assert_called_once()


@pytest.mark.django_db
def test_schedule_creates_timing_task_for_authorized_executor(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    normal_user.has_perm = mocker.Mock(return_value=True)
    mocker.patch.object(api_workflow_operations, "can_timingtask", return_value=True)
    mocker.patch.object(
        api_workflow_operations, "on_correct_time_period", return_value=True
    )
    mocker.patch.object(
        api_workflow_operations.Audit, "detail_by_workflow_id", return_value=audit
    )
    add_log = mocker.patch.object(api_workflow_operations.Audit, "add_log")
    schedule = mocker.patch.object(api_workflow_operations, "add_sql_schedule")
    mocker.patch.object(
        api_workflow_operations.transaction,
        "on_commit",
        side_effect=lambda callback: callback(),
    )

    response = authenticated_api_client.post(
        f"/api/v1/sql-workflows/{audit.audit_id}/schedule/",
        {"run_date": "2030-01-01 10:00"},
        format="json",
    )

    workflow.refresh_from_db()
    assert response.status_code == 200
    assert response.json()["msg"] == "定时执行已设置"
    assert workflow.status == "workflow_timingtask"
    add_log.assert_called_once()
    schedule.assert_called_once()


def test_schedule_rejects_past_time_before_side_effects(
    authenticated_api_client, mocker
):
    workflow = mocker.Mock(id=9)
    audit = mocker.Mock(audit_id=9)
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(audit, workflow),
    )
    schedule = mocker.patch.object(api_workflow_operations, "add_sql_schedule")

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/9/schedule/",
        {"run_date": "2000-01-01 00:00"},
        format="json",
    )

    assert response.status_code == 400
    schedule.assert_not_called()


@pytest.mark.django_db
def test_osc_control_does_not_expose_engine_error(authenticated_api_client, mocker):
    workflow = mocker.Mock(id=10)
    audit = mocker.Mock(audit_id=10)
    mocker.patch.object(
        api_workflow_operations,
        "get_sql_workflow_by_audit_id",
        return_value=(audit, workflow),
    )
    mocker.patch.object(api_workflow_operations, "ensure_viewable")
    mocker.patch.object(api_workflow_operations, "get_engine").side_effect = (
        RuntimeError("engine failed")
    )

    response = authenticated_api_client.post(
        "/api/v1/sql-workflows/10/osc/",
        {"command": "get", "sqlsha1": "hash"},
        format="json",
    )

    assert response.json() == {"total": 0, "rows": [], "msg": "OSC 操作失败"}


@pytest.mark.django_db
def test_workflow_log_view_returns_logs_by_audit_id(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    mocker.patch.object(api_workflow_operations, "can_view", return_value=True)
    WorkflowLog.objects.create(
        audit_id=audit.audit_id,
        operation_type=api_workflow_operations.WorkflowAction.PASS,
        operation_type_desc="审核通过",
        operation_info="同意上线",
        operator=normal_user.username,
        operator_display=normal_user.display,
    )
    WorkflowLog.objects.create(
        audit_id=audit.audit_id + 1,
        operation_type=api_workflow_operations.WorkflowAction.REJECT,
        operation_type_desc="审核不通过",
        operation_info="其他工单",
        operator=normal_user.username,
        operator_display=normal_user.display,
    )

    response = authenticated_api_client.get(
        f"/api/v1/sql-workflows/{audit.audit_id}/logs/"
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert (
        response.json()["rows"][0].items()
        >= {
            "operation_type_desc": "审核通过",
            "operation_info": "同意上线",
            "operator_display": normal_user.display,
        }.items()
    )


@pytest.mark.django_db
def test_workflow_log_view_allows_audit_user_when_workflow_is_not_viewable(
    authenticated_api_client, normal_user, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    mocker.patch.object(api_workflow_operations, "can_view", return_value=False)
    normal_user.has_perm = mocker.Mock(
        side_effect=lambda perm: perm == "sql.audit_user"
    )
    WorkflowLog.objects.create(
        audit_id=audit.audit_id,
        operation_type=api_workflow_operations.WorkflowAction.PASS,
        operation_type_desc="审核通过",
        operation_info="同意上线",
        operator=normal_user.username,
        operator_display=normal_user.display,
    )

    response = authenticated_api_client.get(
        f"/api/v1/sql-workflows/{audit.audit_id}/logs/"
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["rows"][0]["operation_info"] == "同意上线"


@pytest.mark.django_db
def test_workflow_log_view_denies_unviewable_workflow(
    authenticated_api_client, workflow_api_data, mocker
):
    workflow, _, audit = workflow_api_data
    mocker.patch.object(api_workflow_operations, "can_view", return_value=False)

    response = authenticated_api_client.get(
        f"/api/v1/sql-workflows/{audit.audit_id}/logs/"
    )

    assert response.status_code == 403
