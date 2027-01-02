# -*- coding: UTF-8 -*-
"""
@author: hhyo
@license: Apache Licence
@file: tests.py
@time: 2019/03/14
"""

import datetime
import json
from unittest.mock import patch, MagicMock

from django.conf import settings
from django.contrib.auth.models import Permission, Group
from django.test import TestCase, Client
from django_q.models import Schedule

from common.config import SysConfig
from common.utils.const import WorkflowStatus
from sql.engines.models import ReviewResult, ReviewSet
from sql.models import (
    Users,
    SqlWorkflow,
    SqlWorkflowContent,
    Instance,
    ResourceGroup,
    WorkflowAudit,
    WorkflowLog,
    DataMaskingRules,
    DataMaskingColumns,
    InstanceTag,
)
from sql.utils.resource_group import user_groups, user_instances, auth_group_users
from sql.utils.sql_review import (
    can_timingtask,
    can_cancel,
    on_correct_time_period,
)
from sql.utils.sql_utils import *
from sql.utils.workflow_audit import AuditV2
from sql.utils.execute_sql import execute, execute_callback
from sql.utils.tasks import add_sql_schedule, del_schedule, task_info
from sql.utils.data_masking import (
    brute_mask,
    contains_union,
    data_masking,
    simple_column_mask,
)

User = Users
__author__ = "hhyo"


class TestSQLReview(TestCase):
    """
    测试sql review内的方法
    """

    def setUp(self):
        self.superuser = User.objects.create(username="super", is_superuser=True)
        self.user = User.objects.create(username="user")
        # 使用 travis.ci 时实例和测试service保持一致
        self.master = Instance(
            instance_name="test_instance",
            type="master",
            db_type="mysql",
            host=settings.DATABASES["default"]["HOST"],
            port=settings.DATABASES["default"]["PORT"],
            user=settings.DATABASES["default"]["USER"],
            password=settings.DATABASES["default"]["PASSWORD"],
        )
        self.master.save()
        self.sys_config = SysConfig()
        self.client = Client()
        self.group = ResourceGroup.objects.create(group_id=1, group_name="group_name")
        self.wf1 = SqlWorkflow.objects.create(
            workflow_name="workflow_name",
            group_id=self.group.group_id,
            group_name=self.group.group_name,
            engineer=self.superuser.username,
            engineer_display=self.superuser.display,
            audit_auth_groups="audit_auth_groups",
            create_time=datetime.datetime.now(),
            status="workflow_review_pass",
            is_backup=True,
            instance=self.master,
            db_name="db_name",
            syntax_type=1,
        )
        self.audit = WorkflowAudit.objects.create(
            workflow_id=self.wf1.pk,
            workflow_type=self.wf1.workflow_type,
            group_id=self.group.pk,
            current_status=WorkflowStatus.PASSED,
        )
        self.wfc1 = SqlWorkflowContent.objects.create(
            workflow=self.wf1, sql_content="some_sql", execute_result=""
        )

    def tearDown(self):
        self.wf1.delete()
        self.group.delete()
        self.superuser.delete()
        self.user.delete()
        self.master.delete()
        self.sys_config.replace(json.dumps({}))

    def test_can_execute_for_resource_group(
        self,
    ):
        """
        测试是否能执行的判定条件,登录用户有资源组粒度执行权限，并且为组内用户
        :return:
        """
        # 修改工单为workflow_review_pass，登录用户有资源组粒度执行权限，并且为组内用户
        self.wf1.status = "workflow_review_pass"
        self.wf1.save(update_fields=("status",))
        sql_execute_for_resource_group = Permission.objects.get(
            codename="sql_execute_for_resource_group"
        )
        self.user.user_permissions.add(sql_execute_for_resource_group)
        self.user.resource_group.add(self.group)
        r = AuditV2(workflow=self.wf1).can_execute(self.user)
        self.assertTrue(r)

    def test_can_execute_true(
        self,
    ):
        """
        测试是否能执行的判定条件,当前登录用户为提交人，并且有执行权限,工单状态为审核通过
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人，并且有执行权限
        self.wf1.status = "workflow_review_pass"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        sql_execute = Permission.objects.get(codename="sql_execute")
        self.user.user_permissions.add(sql_execute)
        r = AuditV2(workflow=self.wf1).can_execute(self.user)
        self.assertTrue(r)

    def test_can_execute_workflow_timing_task(
        self,
    ):
        """
        测试是否能执行的判定条件,当前登录用户为提交人，并且有执行权限,工单状态为定时执行
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人，并且有执行权限
        self.wf1.status = "workflow_timingtask"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        sql_execute = Permission.objects.get(codename="sql_execute")
        self.user.user_permissions.add(sql_execute)
        r = AuditV2(workflow=self.wf1).can_execute(self.user)
        self.assertTrue(r)

    def test_can_execute_false_no_permission(
        self,
    ):
        """
        当前登录用户为提交人，但是没有执行权限
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人，并且有执行权限
        self.wf1.status = "workflow_timingtask"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        r = AuditV2(workflow=self.wf1).can_execute(self.user)
        self.assertFalse(r)

    def test_can_execute_false_not_in_group(
        self,
    ):
        """
        当前登录用户为提交人，有资源组粒度执行权限，但是不是组内用户
        :return:
        """
        # 修改工单为workflow_review_pass，有资源组粒度执行权限，但是不是组内用户
        self.wf1.status = "workflow_review_pass"
        self.wf1.save(update_fields=("status",))
        sql_execute_for_resource_group = Permission.objects.get(
            codename="sql_execute_for_resource_group"
        )
        self.user.user_permissions.add(sql_execute_for_resource_group)
        r = AuditV2(workflow=self.wf1).can_execute(self.user)
        self.assertFalse(r)

    def test_can_execute_false_wrong_status(
        self,
    ):
        """
        当前登录用户为提交人，前登录用户为提交人，并且有执行权限,但是工单状态为待审核
        :return:
        """
        # 修改工单为workflow_manreviewing，当前登录用户为提交人，并且有执行权限, 但是工单状态为待审核
        self.wf1.status = "workflow_manreviewing"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        sql_execute = Permission.objects.get(codename="sql_execute")
        self.user.user_permissions.add(sql_execute)
        r = AuditV2(workflow=self.wf1).can_execute(self.user)
        self.assertFalse(r)

    def test_can_execute_requires_passed_audit(self):
        handler = AuditV2(workflow=self.wf1)
        self.assertTrue(handler.can_execute(self.superuser))
        for status in (
            WorkflowStatus.WAITING,
            WorkflowStatus.REJECTED,
            WorkflowStatus.ABORTED,
        ):
            handler.audit.current_status = status
            self.assertFalse(handler.can_execute(self.superuser))
        self.audit.delete()
        self.assertFalse(AuditV2(workflow=self.wf1).can_execute(self.superuser))

    def test_can_timingtask_true(
        self,
    ):
        """
        测试是否能定时执行的判定条件,当前登录用户为提交人，并且有执行权限,工单状态为审核通过
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人，并且有执行权限
        self.wf1.status = "workflow_review_pass"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        sql_execute = Permission.objects.get(codename="sql_execute")
        self.user.user_permissions.add(sql_execute)
        r = can_timingtask(user=self.user, workflow_id=self.wfc1.workflow_id)
        self.assertTrue(r)

    def test_can_timingtask_false(
        self,
    ):
        """
        测试是否能定时执行的判定条件,当前登录有执行权限,工单状态为审核通过，但用户不是提交人
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人，并且有执行权限
        self.wf1.status = "workflow_review_pass"
        self.wf1.engineer = self.superuser.username
        self.wf1.save(update_fields=("status", "engineer"))
        sql_execute = Permission.objects.get(codename="sql_execute")
        self.user.user_permissions.add(sql_execute)
        r = can_timingtask(user=self.user, workflow_id=self.wfc1.workflow_id)
        self.assertFalse(r)

    def test_can_cancel_true_for_apply_user(self):
        """
        测试是否能取消，审核中的工单，提交人可终止
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人
        self.wf1.status = "workflow_manreviewing"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        r = can_cancel(user=self.user, workflow_id=self.wfc1.workflow_id)
        self.assertTrue(r)

    def test_can_cancel_follows_reject_permission(self):
        """
        测试是否能取消，非提交人是否可终止与实际终止时的校验一致
        :return:
        """
        self.wf1.engineer = self.superuser.username
        for status in (
            "workflow_manreviewing",
            "workflow_review_pass",
            "workflow_timingtask",
        ):
            self.wf1.status = status
            self.wf1.save(update_fields=("status", "engineer"))
            for allowed in (True, False):
                with self.subTest(status=status, allowed=allowed), patch.object(
                    AuditV2, "can_operate", return_value=allowed
                ):
                    self.assertIs(can_cancel(self.user, self.wf1.id), allowed)

    def test_can_cancel_false_after_execution(self):
        """
        测试是否能取消，已开始执行的工单，任何人都不可终止
        :return:
        """
        self.wf1.engineer = self.user.username
        for status in ("workflow_executing", "workflow_finish", "workflow_exception"):
            self.wf1.status = status
            self.wf1.save(update_fields=("status", "engineer"))
            with self.subTest(status=status):
                self.assertFalse(can_cancel(self.user, self.wf1.id))
                self.assertFalse(can_cancel(self.superuser, self.wf1.id))

    def test_can_cancel_true_for_submit_user(self):
        """
        测试是否能取消，审核通过但未执行的工单，提交人可终止
        :return:
        """
        self.wf1.status = "workflow_review_pass"
        self.wf1.engineer = self.user.username
        self.wf1.save(update_fields=("status", "engineer"))
        r = can_cancel(user=self.user, workflow_id=self.wfc1.workflow_id)
        self.assertTrue(r)

    def test_on_correct_time_period(self):
        """
        测试验证时间在可执行时间内
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人
        self.wf1.run_date_start = "2019-06-15 11:10:00"
        self.wf1.run_date_end = "2019-06-15 11:30:00"
        self.wf1.save(update_fields=("run_date_start", "run_date_end"))
        run_date = datetime.datetime.strptime(
            "2019-06-15 11:15:00", "%Y-%m-%d %H:%M:%S"
        )
        r = on_correct_time_period(self.wf1.id, run_date=run_date)
        self.assertTrue(r)

    def test_not_in_correct_time_period(self):
        """
        测试验证时间不在可执行时间内
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人
        self.wf1.run_date_start = "2019-06-15 11:10:00"
        self.wf1.run_date_end = "2019-06-15 11:30:00"
        self.wf1.save(update_fields=("run_date_start", "run_date_end"))
        run_date = datetime.datetime.strptime(
            "2019-06-15 11:45:00", "%Y-%m-%d %H:%M:%S"
        )
        r = on_correct_time_period(self.wf1.id, run_date=run_date)
        self.assertFalse(r)

    @patch("sql.utils.sql_review.datetime")
    def test_now_on_correct_time_period(self, _datetime):
        """
        测试当前时间在可执行时间内
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人
        self.wf1.run_date_start = "2019-06-15 11:10:00"
        self.wf1.run_date_end = "2019-06-15 11:30:00"
        self.wf1.save(update_fields=("run_date_start", "run_date_end"))
        _datetime.datetime.now.return_value = datetime.datetime.strptime(
            "2019-06-15 11:15:00", "%Y-%m-%d %H:%M:%S"
        )
        r = on_correct_time_period(self.wf1.id)
        self.assertTrue(r)

    @patch("sql.utils.sql_review.datetime")
    def test_now_not_in_correct_time_period(self, _datetime):
        """
        测试当前时间不在可执行时间内
        :return:
        """
        # 修改工单为workflow_review_pass，当前登录用户为提交人
        self.wf1.run_date_start = "2019-06-15 11:10:00"
        self.wf1.run_date_end = "2019-06-15 11:30:00"
        self.wf1.save(update_fields=("run_date_start", "run_date_end"))
        _datetime.datetime.now.return_value = datetime.datetime.strptime(
            "2019-06-15 11:55:00", "%Y-%m-%d %H:%M:%S"
        )
        r = on_correct_time_period(self.wf1.id)
        self.assertFalse(r)


class TestExecuteSql(TestCase):
    def setUp(self):
        self.ins = Instance.objects.create(
            instance_name="some_ins",
            type="slave",
            db_type="mysql",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
        )
        self.wf = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer_display="",
            audit_auth_groups="some_group",
            create_time=datetime.datetime.now(),
            status="workflow_timingtask",
            is_backup=True,
            instance=self.ins,
            db_name="some_db",
            syntax_type=1,
        )
        self.wf_executing = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer_display="",
            audit_auth_groups="some_group",
            create_time=datetime.datetime.now(),
            status="workflow_executing",
            is_backup=True,
            instance=self.ins,
            db_name="some_db",
            syntax_type=1,
        )
        SqlWorkflowContent.objects.create(
            workflow=self.wf,
            sql_content="some_sql",
            execute_result=ReviewSet(
                rows=[
                    ReviewResult(
                        id=0,
                        stage="Execute failed",
                        errlevel=2,
                        stagestatus="异常终止",
                        errormessage="",
                        sql="执行异常信息",
                        affected_rows=0,
                        actual_affected_rows=0,
                        sequence="0_0_0",
                        backup_dbname=None,
                        execute_time=0,
                        sqlsha1="",
                    )
                ]
            ).json(),
        )

    def tearDown(self):
        self.ins.delete()
        SqlWorkflow.objects.all().delete()
        SqlWorkflowContent.objects.all().delete()
        WorkflowLog.objects.all().delete()

    @patch("sql.utils.execute_sql.Audit")
    @patch("sql.engines.mysql.MysqlEngine.execute_workflow")
    @patch("sql.engines.get_engine")
    def test_execute(self, _get_engine, _execute_workflow, _audit):
        _audit.detail_by_workflow_id.return_value.audit_id = 1
        execute(self.wf.id)
        _execute_workflow.assert_called_once()
        _audit.add_log.assert_called_with(
            audit_id=1,
            operation_type=5,
            operation_type_desc="执行工单",
            operation_info="系统定时执行工单",
            operator="",
            operator_display="系统",
        )

    @patch("sql.utils.execute_sql.Audit")
    @patch("sql.engines.mysql.MysqlEngine.execute_workflow")
    @patch("sql.engines.get_engine")
    def test_execute_in_executing(self, _get_engine, _execute_workflow, _audit):
        _audit.detail_by_workflow_id.return_value.audit_id = 1
        result = execute(self.wf_executing.id)
        _audit.add_log.assert_called_with(
            audit_id=1,
            operation_type=5,
            operation_type_desc="执行工单发生异常",
            operation_info="请检查工单执行情况",
            operator="",
            operator_display="系统",
        )
        assert result.error == (
            f"任务[{self.wf_executing.id}]被重试。可能是执行时发生超时，请检查数据库会话及执行状态,或联系管理员",
        )

    @patch("sql.utils.execute_sql.notify_for_execute")
    @patch("sql.utils.execute_sql.Audit")
    def test_execute_callback_success(self, _audit, _notify):
        # 初始化工单执行返回对象
        self.task_result = MagicMock()
        self.task_result.args = [self.wf.id]
        self.task_result.success = True
        self.task_result.stopped = datetime.datetime.now()
        self.task_result.result.json.return_value = json.dumps(
            [{"id": 1, "sql": "some_content"}]
        )
        self.task_result.result.warning = ""
        self.task_result.result.error = ""
        _audit.detail_by_workflow_id.return_value.audit_id = 123
        _audit.add_log.return_value = "any thing"
        # 先处理为执行中
        self.wf.status = "workflow_executing"
        self.wf.save(update_fields=["status"])
        execute_callback(self.task_result)
        _audit.detail_by_workflow_id.assert_called_with(
            workflow_id=self.wf.id, workflow_type=2
        )
        _audit.add_log.assert_called_with(
            audit_id=123,
            operation_type=6,
            operation_type_desc="执行结束",
            operation_info="执行结果：已正常结束",
            operator="",
            operator_display="系统",
        )
        _notify.assert_called_once()

    @patch("sql.utils.execute_sql.notify_for_execute")
    @patch("sql.utils.execute_sql.Audit")
    def test_execute_callback_failure(self, _audit, _notify):
        # 初始化工单执行返回对象
        self.task_result = MagicMock()
        self.task_result.args = [self.wf.id]
        self.task_result.success = False
        self.task_result.stopped = datetime.datetime.now()
        self.task_result.result = "执行异常"
        _audit.detail_by_workflow_id.return_value.audit_id = 123
        _audit.add_log.return_value = "any thing"
        # 处理状态为执行中
        self.wf.status = "workflow_executing"
        self.wf.save(update_fields=["status"])
        execute_callback(self.task_result)
        _audit.detail_by_workflow_id.assert_called_with(
            workflow_id=self.wf.id, workflow_type=2
        )
        _audit.add_log.assert_called_with(
            audit_id=123,
            operation_type=6,
            operation_type_desc="执行结束",
            operation_info="执行结果：执行有异常",
            operator="",
            operator_display="系统",
        )
        _notify.assert_called_once()

    @patch("sql.utils.execute_sql.notify_for_execute")
    @patch("sql.utils.execute_sql.Audit")
    def test_execute_callback_failure_no_execute_result(self, _audit, _notify):
        # 初始化工单执行返回对象
        self.task_result = MagicMock()
        self.task_result.args = [self.wf.id]
        self.task_result.success = False
        self.task_result.stopped = datetime.datetime.now()
        self.task_result.result = "执行异常"
        _audit.detail_by_workflow_id.return_value.audit_id = 123
        _audit.add_log.return_value = "any thing"
        # 删除execute_result、处理为执行中
        self.wf.sqlworkflowcontent.execute_result = ""
        self.wf.sqlworkflowcontent.save()
        self.wf.status = "workflow_executing"
        self.wf.save(update_fields=["status"])
        execute_callback(self.task_result)
        _audit.detail_by_workflow_id.assert_called_with(
            workflow_id=self.wf.id, workflow_type=2
        )
        _audit.add_log.assert_called_with(
            audit_id=123,
            operation_type=6,
            operation_type_desc="执行结束",
            operation_info="执行结果：执行有异常",
            operator="",
            operator_display="系统",
        )
        _notify.assert_called_once()


class TestTasks(TestCase):
    def setUp(self):
        self.Schedule = Schedule.objects.create(name="some_name")

    def tearDown(self):
        Schedule.objects.all().delete()

    @patch("sql.utils.tasks.schedule")
    def test_add_sql_schedule(self, _schedule):
        add_sql_schedule("test", datetime.datetime.now(), 1)
        _schedule.assert_called_once()

    def test_del_schedule(self):
        del_schedule("some_name")
        with self.assertRaises(Schedule.DoesNotExist):
            Schedule.objects.get(name="some_name")

    def test_del_schedule_not_exists(self):
        del_schedule("some_name1")

    def test_task_info(self):
        task_info("some_name")

    def test_task_info_not_exists(self):
        with self.assertRaises(Schedule.DoesNotExist):
            Schedule.objects.get(name="some_name1")


class TestDataMasking(TestCase):
    def setUp(self):
        self.superuser = User.objects.create(username="super", is_superuser=True)
        self.user = User.objects.create(username="user")
        self.ins = Instance.objects.create(
            instance_name="some_ins",
            type="slave",
            db_type="mysql",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
        )
        self.sys_config = SysConfig()
        self.wf1 = SqlWorkflow.objects.create(
            workflow_name="workflow_name",
            group_id=1,
            group_name="group_name",
            engineer=self.superuser.username,
            engineer_display=self.superuser.display,
            audit_auth_groups="audit_auth_groups",
            create_time=datetime.datetime.now(),
            status="workflow_review_pass",
            is_backup=True,
            instance=self.ins,
            db_name="db_name",
            syntax_type=1,
        )
        # 单元测试创建脱敏规则
        DataMaskingRules.objects.create(
            rule_type=1, rule_regex="(.{3})(.*)(.{4})", hide_group=2
        )
        DataMaskingColumns.objects.create(
            rule_type=1,
            active=True,
            instance=self.ins,
            table_schema="archer_test",
            table_name="users",
            column_name="phone",
        )
        # rule_type=100的规则不需要加，会自动创建。只需要加脱敏字段
        DataMaskingColumns.objects.create(
            rule_type=100,
            active=True,
            instance=self.ins,
            table_schema="*",
            table_name="*",
            column_name="mobile",
        )

    def tearDown(self):
        User.objects.all().delete()
        SqlWorkflow.objects.all().delete()
        SqlWorkflowContent.objects.all().delete()
        DataMaskingColumns.objects.all().delete()
        DataMaskingRules.objects.all().delete()

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_not_hit_rules(self, _inception):
        DataMaskingColumns.objects.all().delete()
        DataMaskingRules.objects.all().delete()
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            }
        ]
        sql = """select phone from users;"""
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(column_list=["phone"], rows=rows, full_sql=sql)
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_not_hit_rules:", r.rows)
        self.assertEqual(r, query_result)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_rules_not_exists_star(self, _inception):
        """数据库返回时添加了null结果。"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            }
        ]
        sql = """select phone from users;"""
        rows = (("18888888888",), (None,), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(column_list=["phone"], rows=rows, full_sql=sql)
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_hit_rules_not_exists_star:", r.rows)
        mask_result_rows = [
            [
                "188****8888",
            ],
            [
                None,
            ],
            [
                "188****8889",
            ],
            [
                "188****8810",
            ],
        ]
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_rules_exists_star(self, _inception):
        """[*]"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            }
        ]
        sql = """select * from users;"""
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(column_list=["phone"], rows=rows, full_sql=sql)
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_hit_rules_exists_star:", r.rows)
        mask_result_rows = [
            [
                "188****8888",
            ],
            [
                "188****8889",
            ],
            [
                "188****8810",
            ],
        ]
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_rules_star_and_column(self, _inception):
        """[*,column_a]"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 1,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
        ]
        sql = """select *,phone from users;"""
        rows = (
            (
                "18888888888",
                "18888888888",
            ),
            (
                "18888888889",
                "18888888889",
            ),
        )
        query_result = ReviewSet(
            column_list=["phone", "phone"], rows=rows, full_sql=sql
        )
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_hit_rules_star_and_column", r.rows)
        mask_result_rows = [
            [
                "188****8888",
                "188****8888",
            ],
            [
                "188****8889",
                "188****8889",
            ],
        ]
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_rules_column_and_star(self, _inception):
        """[column_a, *]"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 1,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
        ]
        sql = """select phone,* from users;"""
        rows = (
            (
                "18888888888",
                "18888888888",
            ),
            (
                "18888888889",
                "18888888889",
            ),
        )
        query_result = ReviewSet(
            column_list=["phone", "phone"], rows=rows, full_sql=sql
        )
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_hit_rules_column_and_star", r.rows)
        mask_result_rows = [
            [
                "188****8888",
                "188****8888",
            ],
            [
                "188****8889",
                "188****8889",
            ],
        ]
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_default_rules_column_and_star(self, _inception):
        """命中默认脱敏规则(规则编码100)，查询的SQL存在*和字段的单元测试方法。
        1. 脱敏规则：库名和表名为*，字段名为mobile。
        2. 脱敏规则：库名:archer_test表名:users，字段名为phone。
        """
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "p",
            },
            {
                "index": 1,
                "field": "id",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "id",
            },
            {
                "index": 2,
                "field": "mobile",
                "type": "varchar(80)",
                "table": "users_not_config",
                "schema": "archer_test_not_config",
                "alias": "m",
            },
        ]
        sql = """select phone,id,mobile,* from users;"""
        rows = (
            ("1", "7954597708277300617", "1"),
            ("12", "7954597708277300618", "12"),
            ("123", "7954597708277300621", "123"),
            ("1234", "7954597708277300622", "1234"),
            ("12345", "7954597708277300623", "12345"),
            ("123456", "7955140019084306231", "123456"),
            ("1234567", "7955140019084306241", "1234567"),
            ("12345678", "7955140019084306242", "12345678"),
            ("123456789", "7955140019084306243", "123456789"),
            ("123456789a", "7955140019084306244", "123456789a"),
            ("123456789ab", "7955140019084306245", "123456789ab"),
            ("123456789abc", "7955140019084306246", "123456789abc"),
            ("123456789abcd", "7955140019084306247", "123456789abcd"),
            ("123456789abcde", "7955140019084306248", "123456789abcde"),
        )
        query_result = ReviewSet(
            column_list=["phone", "id", "mobile"], rows=rows, full_sql=sql
        )
        r = data_masking(self.ins, "archery", sql, query_result)
        # 第一列走的脱敏规则1，第二列Id不应该脱敏，第三列走的脱敏规则100。
        mask_result_rows = [
            ["1", "7954597708277300617", "*"],
            ["12", "7954597708277300618", "*2"],
            ["123", "7954597708277300621", "1*3"],
            ["1234", "7954597708277300622", "1**4"],
            ["12345", "7954597708277300623", "1**45"],
            ["123456", "7955140019084306231", "12**56"],
            ["1234567", "7955140019084306241", "12***67"],
            ["123*5678", "7955140019084306242", "12***678"],
            ["123**6789", "7955140019084306243", "123***789"],
            ["123***789a", "7955140019084306244", "123****89a"],
            ["123****89ab", "7955140019084306245", "123****89ab"],
            ["123*****9abc", "7955140019084306246", "1234****9abc"],
            ["123******abcd", "7955140019084306247", "1234*****abcd"],
            ["123*******bcde", "7955140019084306248", "1234*****abcde"],
        ]

        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_rules_column_and_star_and_column(self, _inception):
        """[column_a,a.*,column_b]"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 1,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 2,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
        ]
        sql = """select phone,*,phone from users;"""
        rows = (
            (
                "18888888888",
                "18888888888",
                "18888888888",
            ),
            (
                "18888888889",
                "18888888889",
                "18888888889",
            ),
        )
        query_result = ReviewSet(
            column_list=["phone", "phone", "phone"], rows=rows, full_sql=sql
        )
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_hit_rules_column_and_star_and_column", r.rows)
        mask_result_rows = [
            [
                "188****8888",
                "188****8888",
                "188****8888",
            ],
            [
                "188****8889",
                "188****8889",
                "188****8889",
            ],
        ]
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_hit_rules_star_and_column_and_star(self, _inception):
        """[a.*, column_a, b.*]"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 1,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 2,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
        ]
        sql = """select a.*,phone,a.* from users a;"""
        rows = (
            (
                "18888888888",
                "18888888888",
                "18888888888",
            ),
            (
                "18888888889",
                "18888888889",
                "18888888889",
            ),
        )
        query_result = ReviewSet(
            column_list=["phone", "phone", "phone"], rows=rows, full_sql=sql
        )
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_hit_rules_star_and_column_and_star", r.rows)
        mask_result_rows = [
            [
                "188****8888",
                "188****8888",
                "188****8888",
            ],
            [
                "188****8889",
                "188****8889",
                "188****8889",
            ],
        ]
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_concat_function_support(self, _inception):
        """concat_函数支持"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "concat(phone,1)",
            }
        ]
        sql = """select concat(phone,1) from users;"""
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(
            column_list=["concat(phone,1)"], rows=rows, full_sql=sql
        )
        r = data_masking(self.ins, "archery", sql, query_result)
        mask_result_rows = [
            [
                "188****8888",
            ],
            [
                "188****8889",
            ],
            [
                "188****8810",
            ],
        ]
        print("test_data_masking_concat_function_support", r.rows)
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_max_function_support(self, _inception):
        """max_函数支持"""
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "max(phone+1)",
            }
        ]
        sql = """select max(phone+1) from users;"""
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(column_list=["max(phone+1)"], rows=rows, full_sql=sql)
        mask_result_rows = [
            [
                "188****8888",
            ],
            [
                "188****8889",
            ],
            [
                "188****8810",
            ],
        ]
        r = data_masking(self.ins, "archery", sql, query_result)
        print("test_data_masking_max_function_support", r.rows)
        self.assertEqual(r.rows, mask_result_rows)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_data_masking_union_support_keyword(self, _inception):
        """union关键字"""
        self.sys_config.set("query_check", "true")
        self.sys_config.get_all_config()
        _inception.return_value.query_data_masking.return_value = [
            {
                "index": 0,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
            {
                "index": 1,
                "field": "phone",
                "type": "varchar(80)",
                "table": "users",
                "schema": "archer_test",
                "alias": "phone",
            },
        ]
        sqls = [
            "select phone from users union select phone from users;",
            "select phone from users union all select phone from users;",
        ]
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        mask_result_rows = [
            [
                "188****8888",
            ],
            [
                "188****8889",
            ],
            [
                "188****8810",
            ],
        ]
        for sql in sqls:
            query_result = ReviewSet(column_list=["phone"], rows=rows, full_sql=sql)
            r = data_masking(self.ins, "archery", sql, query_result)
            print("test_data_masking_union_support_keyword", r.rows)
            self.assertEqual(r.rows, mask_result_rows)

    def test_brute_mask(self):
        sql = """select * from users;"""
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(column_list=["phone"], rows=rows, full_sql=sql)
        r = brute_mask(self.ins, query_result)
        mask_result_rows = [("188****8888",), ("188****8889",), ("188****8810",)]
        self.assertEqual(r.rows, mask_result_rows)

    def test_simple_column_mask(self):
        sql = """select * from users;"""
        rows = (("18888888888",), ("18888888889",), ("18888888810",))
        query_result = ReviewSet(column_list=["phone"], rows=rows, full_sql=sql)
        r = simple_column_mask(self.ins, query_result)
        mask_result_rows = [("188****8888",), ("188****8889",), ("188****8810",)]
        self.assertEqual(r.rows, mask_result_rows)

    def test_simple_column_mask_ignores_scalar_subquery_alias_collision(self):
        """标量子查询有自己的外层别名时, 内层同名字段别名不能误脱敏外层普通字段"""
        query_result = ReviewSet(
            column_list=["x", "y"],
            rows=((12345678, None),),
            full_sql=(
                "select u.x, (select phone as x from contacts where 1 = 0) as y "
                "from users u"
            ),
        )
        r = simple_column_mask(self.ins, query_result)
        self.assertIsNone(r.error)
        self.assertEqual(list(r.rows), [(12345678, None)])

    def test_simple_column_mask_duplicate_phone_columns(self):
        """普通重复列: 同名输出列都脱敏"""
        query_result = ReviewSet(
            column_list=["phone", "phone"],
            rows=(("18888888888", "18888888888"),),
            full_sql="select phone, phone from users",
        )
        r = simple_column_mask(self.ins, query_result)
        self.assertIsNone(r.error)
        self.assertEqual(r.rows, [("188****8888", "188****8888")])

    def test_simple_column_mask_duplicate_columns(self):
        """结果里有同名列时, 每一列都要脱敏"""
        phone, masked = "18888888888", "188****8888"
        cases = [
            (
                "select id, phone, phone from users",
                ["id", "phone", "phone"],
                (1, phone, phone),
                (1, masked, masked),
            ),
            (
                "select phone as a, phone as a from users",
                ["A", "A"],
                (phone, phone),
                (masked, masked),
            ),
            # 同一个别名对应不同字段, 敏感字段不在第一个; 无法区分时同名列都脱敏
            (
                "select name as a, phone as a from users",
                ["a", "a"],
                ("synthetic", phone),
                ("syn****etic", masked),
            ),
        ]
        for sql, columns, row, expected in cases:
            with self.subTest(sql=sql):
                query_result = ReviewSet(column_list=columns, rows=(row,), full_sql=sql)
                r = simple_column_mask(self.ins, query_result)
                self.assertIsNone(r.error)
                self.assertEqual(r.rows, [expected])

    def test_simple_column_mask_ignores_table_alias(self):
        """表别名与输出字段同名时, 普通字段保持原值"""
        value = "13800138000"
        cases = [
            ("select id,x from phone x", ["id", "x"], (1, value)),
            ("select x.x from phone as x", ["x"], (value,)),
            ("select u.x from users u join phone x on x.id = u.id", ["x"], (value,)),
            ("select t.x from (select x.x from phone x) t", ["x"], (value,)),
            (
                "select x from users where id in (select id from phone x)",
                ["x"],
                (value,),
            ),
            ("select x from users union select x.x from phone x", ["x"], (value,)),
            # 有同名列时会检查每一处别名, 表别名也不能算进去
            (
                "select a.name x, b.name x from phone x, users b",
                ["x", "x"],
                (value, value),
            ),
        ]
        for sql, columns, row in cases:
            with self.subTest(sql=sql):
                query_result = ReviewSet(column_list=columns, rows=(row,), full_sql=sql)
                r = simple_column_mask(self.ins, query_result)
                self.assertIsNone(r.error)
                self.assertEqual(list(r.rows), [row])

    def test_simple_column_mask_keeps_field_alias(self):
        """只看输出字段后, 原来能识别的字段别名仍要脱敏"""
        phone, masked = "18888888888", "188****8888"
        cases = [
            "select phone as m from users p",
            "SELECT u.phone M FROM users u",
            'select "phone" as "m" from users',
            "with t as (select phone as m from users) select m from t",
            "select t.* from (select phone as m from users) t",
            "select phone m from users union all select name from users",
            # 输出字段里的 FROM 不是 FROM 子句
            "select extract(year from now()) y, phone as m from users",
            "select id is distinct from 1 y, phone as m from users",
            "select id is not distinct /* x */ from 1 y, phone as m from users",
            "select 'a from b' y, phone as m from users",
            "select u.FROM y, phone as m from users u",
            "select q'[it's from b]' y, phone as m from users",
            "select id y, /* from */ phone as m from users",
            "select id y, -- from\n phone as m from users",
            "select (select phone as m from users) as m from dual",
        ]
        for sql in cases:
            with self.subTest(sql=sql):
                columns, row, expected = ["m"], (phone,), (masked,)
                if " y, " in sql:
                    columns, row, expected = ["y", "m"], (1, phone), (1, masked)
                query_result = ReviewSet(column_list=columns, rows=(row,), full_sql=sql)
                r = simple_column_mask(self.ins, query_result)
                self.assertIsNone(r.error)
                self.assertEqual(r.rows, [expected])

    def test_simple_column_mask_ignores_alias_in_condition_subquery(self):
        """条件里的子查询不参与返回结果, 其中的别名不能影响外层普通字段"""
        value = "13800138000"
        subquery = "(select phone as x from contacts)"
        cases = [
            f"select u.x from users u where exists {subquery}",
            f"select u.x from users u where not exists {subquery}",
            f"select u.x from users u where(exists{subquery})",
            f"select u.x from users u join b on(b.id in{subquery})",
            f"select u.x from users u where id in {subquery}",
            f"select u.x from users u where (id = 1 or id = any {subquery})",
            f"select u.x from users u join b on b.id in {subquery}",
            f"select u.x from users u group by u.x having max(id) > {subquery}",
            f"select u.x from users u order by {subquery}",
            f"select t.x from (select u.x from users u where id in {subquery}) t",
            f"select case when exists {subquery} then u.x end from users u",
            f"select u.x from users u start with id = {subquery} connect by prior id = pid",
            "select u.x from users u where exists "
            "(select 1 from (select phone as x from contacts) c)",
        ]
        for sql in cases:
            with self.subTest(sql=sql):
                query_result = ReviewSet(
                    column_list=["x"], rows=((value,),), full_sql=sql
                )
                r = simple_column_mask(self.ins, query_result)
                self.assertIsNone(r.error)
                self.assertEqual(list(r.rows), [(value,)])

        # 有同名列时会检查每一处别名, 条件子查询和字符串里的也不能算进去
        for sql, columns, row in [
            (
                f"select id as x, name as x from customer where exists {subquery}",
                ["x", "x"],
                (12345678, value),
            ),
            (
                "select id as x, name as x, 'select phone as x' as y from customer",
                ["x", "x", "y"],
                (12345678, value, "select phone as x"),
            ),
        ]:
            with self.subTest(sql=sql):
                query_result = ReviewSet(column_list=columns, rows=(row,), full_sql=sql)
                r = simple_column_mask(self.ins, query_result)
                self.assertIsNone(r.error)
                self.assertEqual(list(r.rows), [row])

    def test_simple_column_mask_keeps_result_subquery_alias(self):
        """返回结果来自子查询时, 其中的字段别名仍要脱敏"""
        phone, masked = "18888888888", "188****8888"
        subquery = "(select phone as m from users)"
        cases = [
            f"select {subquery} from dual",
            f"select coalesce({subquery}, '') from dual",
            f"select t.m from a join b on a.id = b.id join {subquery} t on 1 = 1",
            f"select t.m from a join b on a.id = b.id, {subquery} t",
            f"select t.m from a join b on a.id = b.id cross apply {subquery} t",
            f"select t.m from a left join lateral {subquery} t on true",
            f"select t.m from (a join {subquery} t on a.id = t.id)",
            f"select t.m from {subquery} t where exists (select 1 from a)",
            "select a.m from a where id in (select id from b) "
            "union all select phone as m from users",
            f"select name from a where id = 1 union all {subquery}",
            # 关键字和括号之间没有空格
            f"select t.m from a join b on(a.id = b.id) join{subquery} t on(1 = 1)",
            f"select name from a where(id = 1)union{subquery}",
            "select(id), phone as m from users",
            # 标量子查询里的别名可以省略 AS; 后面紧跟的关键字不是外层别名
            "select (select phone m from users) as m from dual",
            "select (select phone as m from users)union(select name from a)",
            "select (select phone as m from users) where(1 = 1)",
            "select distinct on (id) phone as m from users",
            "select count(id) within group (order by id), phone as m from users",
            "select count(*) filter (where id > 1), phone as m from users",
            "select 'a\\', phone as m from users where name = 'b'",
        ]
        for sql in cases:
            with self.subTest(sql=sql):
                query_result = ReviewSet(
                    column_list=["m"], rows=((phone,),), full_sql=sql
                )
                r = simple_column_mask(self.ins, query_result)
                self.assertIsNone(r.error)
                self.assertEqual(r.rows, [(masked,)])

    def test_simple_column_mask_keeps_measures_alias(self):
        """MATCH_RECOGNIZE 的 MEASURES 在 SELECT 之外定义返回字段, 仍要脱敏"""
        query_result = ReviewSet(
            column_list=["x"],
            rows=(("18888888888",),),
            full_sql=(
                "select t.x from users match_recognize (order by id "
                "measures a.phone as x pattern (a) define a as 1 = 1) t"
            ),
        )
        r = simple_column_mask(self.ins, query_result)
        self.assertIsNone(r.error)
        self.assertEqual(r.rows, [("188****8888",)])

    def test_contains_union(self):
        cases = [
            ("select phone from a union select name from b", True),
            ("select phone from a UNION ALL (select name from b)", True),
            ("select t.p from (select phone p from a union select 1) t", True),
            ("select phone from a where company = 'Union Bank'", False),
            ("select phone from a where company = 'it''s union'", False),
            ('select phone as "Union Phone" from a', False),
            ("select phone as `union` from a", False),
            ("select phone as `it's` from a union select name from b", True),
            ("select phone, union_id from a", False),
            ("select 'union' from a union select phone from b", True),
            ("select phone from a where id = 1.union select phone from b", True),
            ("select phone from a where id = 1.0union select phone from b", True),
            ("select phone from a where c = 'd'union(select phone from b)", True),
            # 下面这些写法可能让字符串边界识别错, 出现 union 就按包含处理
            ("select 'a\\' union select phone from b where c = 'd'", True),
            ("select 1 #'\n union select phone from b #'", True),
            ("select 1 /* /* */ ' */ union select phone from b /* ' */", True),
            ("select q'[']' from a union select phone from b where c = 'd'", True),
            ("select $$'$$ union select phone from b where c = 'd'", True),
            ("select array ['] '] union select phone from b where c = 'd'", True),
            ("select 1 /*! union select phone from b */", True),
        ]
        for sql, expected in cases:
            with self.subTest(sql=sql):
                self.assertIs(contains_union(sql), expected)


class TestResourceGroup(TestCase):
    def setUp(self):
        self.sys_config = SysConfig()
        self.user = User.objects.create(
            username="test_user", display="中文显示", is_active=True
        )
        self.su = User.objects.create(
            username="s_user", display="中文显示", is_active=True, is_superuser=True
        )
        self.ins1 = Instance.objects.create(
            instance_name="some_ins1",
            type="slave",
            db_type="mysql",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
        )
        self.ins2 = Instance.objects.create(
            instance_name="some_ins2",
            type="slave",
            db_type="mysql",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
        )
        self.rgp1 = ResourceGroup.objects.create(group_name="group1")
        self.rgp2 = ResourceGroup.objects.create(group_name="group2")
        self.agp = Group.objects.create(name="auth_group")

    def tearDown(self):
        self.sys_config.purge()
        User.objects.all().delete()
        Instance.objects.all().delete()
        ResourceGroup.objects.all().delete()
        Group.objects.all().delete()

    def test_user_groups_super(self):
        """获取用户关联资源组列表，超级管理员"""
        groups = user_groups(self.su)
        self.assertEqual(groups.__len__(), 2)
        self.assertIn(self.rgp1, groups)
        self.assertIn(self.rgp2, groups)

    def test_user_groups(self):
        """获取用户关联资源组列表，普通用户"""
        self.user.resource_group.add(self.rgp1)
        groups = user_groups(self.user)
        self.assertEqual(groups.__len__(), 1)
        self.assertIn(self.rgp1, groups)

    def test_user_instances_super(self):
        """获取用户实例列表，超级管理员"""
        self.ins1.resource_group.add(self.rgp1)
        ins = user_instances(self.su)
        self.assertEqual(ins.__len__(), 2)
        self.assertIn(self.ins1, ins)
        self.assertIn(self.ins2, ins)

    def test_user_instances_associated_group(self):
        """获取用户实例列表，普通用户关联资源组"""
        self.user.resource_group.add(self.rgp1)
        self.ins1.resource_group.add(self.rgp1)
        ins = user_instances(self.user)
        self.assertEqual(ins.__len__(), 1)
        self.assertIn(self.ins1, ins)

    def test_user_instances_unassociated_group(self):
        """获取用户实例列表，普通用户未关联资源组"""
        self.ins1.resource_group.add(self.rgp1)
        ins = user_instances(self.user)
        self.assertEqual(ins.__len__(), 0)

    def test_auth_group_users(self):
        """获取资源组内关联指定权限组的用户"""
        # 用户关联权限组
        self.user.groups.add(self.agp)
        # 用户关联资源组
        self.user.resource_group.add(self.rgp1)
        # 获取资源组内关联指定权限组的用户
        users = auth_group_users(
            auth_group_names=[self.agp.name], group_id=self.rgp1.group_id
        )
        self.assertIn(self.user, users)
