from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from rest_framework.test import APITestCase
from rest_framework import status
from common.config import SysConfig
from sql.utils.workflow_audit import AuditSetting
from sql.engines import ReviewSet
from sql.engines.models import ReviewResult
from sql.models import (
    ResourceGroup,
    Instance,
    AliyunRdsConfig,
    CloudAccessKey,
    Tunnel,
    SqlWorkflow,
    SqlWorkflowContent,
    WorkflowAudit,
    WorkflowLog,
    InstanceTag,
    WorkflowAuditSetting,
    TwoFactorAuthConfig,
    QueryPrivilegesApply,
)
import json

User = get_user_model()


class InfoTest(TestCase):
    def setUp(self) -> None:
        self.superuser = User.objects.create(username="super", is_superuser=True)
        self.client.force_login(self.superuser)

    def tearDown(self) -> None:
        self.superuser.delete()

    def test_info_api(self):
        r = self.client.get("/api/info")
        r_json = r.json()
        self.assertIsInstance(r_json["archery"]["version"], str)

    def test_debug_api(self):
        r = self.client.get("/api/debug")
        r_json = r.json()
        self.assertIsInstance(r_json["archery"]["version"], str)


class TestUser(APITestCase):
    """测试用户相关接口"""

    def setUp(self):
        self.user = User(
            username="test_user", display="测试用户", is_active=True, is_superuser=True
        )
        self.user.set_password("test_password")
        self.user.save()
        self.group = Group.objects.create(id=1, name="DBA")
        self.res_group = ResourceGroup.objects.create(group_id=1, group_name="test")
        r = self.client.post(
            "/api/auth/token/",
            {"username": "test_user", "password": "test_password"},
            format="json",
        )
        self.token = r.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + self.token)
        SysConfig().set("api_user_whitelist", self.user.id)

    def tearDown(self):
        self.user.delete()
        self.group.delete()
        self.res_group.delete()
        SysConfig().purge()

    def test_user_not_in_whitelist(self):
        """测试管理员不受api用户白名单参数影响"""
        SysConfig().set("api_user_whitelist", "")
        r = self.client.get("/api/v1/user/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_get_user_list(self):
        """测试获取用户清单"""
        r = self.client.get("/api/v1/user/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_openapi_docs_requires_authentication(self):
        """无凭据访问 OpenAPI 文档应被拒绝，文档不能公开"""
        self.client.credentials()
        self.client.cookies.clear()
        for url in ("/api/schema/", "/api/swagger/", "/api/redoc/"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_jwt_access_openapi_schema_without_cookie(self):
        """测试 JWT 认证可直接访问 OpenAPI schema，无需 Cookie"""
        self.client.cookies.clear()
        r = self.client.get("/api/schema/")
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_session_access_openapi_docs(self):
        """测试浏览器 session 登录仍可访问 OpenAPI 文档"""
        self.client.credentials()
        self.client.force_login(self.user)
        for url in ("/api/schema/", "/api/swagger/", "/api/redoc/"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_create_user(self):
        """测试创建用户"""
        json_data = {
            "username": "test_user2",
            "password": "test_password2",
            "display": "测试用户2",
        }
        r = self.client.post("/api/v1/user/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["username"], "test_user2")

    def test_update_user(self):
        """测试更新用户"""
        json_data = {"display": "更新中文名"}
        r = self.client.put(f"/api/v1/user/{self.user.id}/", json_data, format="json")
        user = User.objects.get(pk=self.user.id)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(user.display, "更新中文名")

    def test_delete_user(self):
        """测试删除用户"""
        json_data = {
            "username": "test_user2",
            "password": "test_password2",
            "display": "测试用户2",
        }
        r1 = self.client.post("/api/v1/user/", json_data, format="json")
        r2 = self.client.delete(f'/api/v1/user/{r1.json()["id"]}/', format="json")
        self.assertEqual(r2.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(User.objects.filter(username="test_user2").count(), 0)

    def test_get_user_group_list(self):
        """测试获取用户组清单"""
        r = self.client.get("/api/v1/user/group/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_create_user_group(self):
        """测试创建用户组"""
        json_data = {"name": "RD"}
        r = self.client.post("/api/v1/user/group/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["name"], "RD")

    def test_update_user_group(self):
        """测试更新用户组"""
        json_data = {"name": "更新用户组名称"}
        r = self.client.put(
            f"/api/v1/user/group/{self.group.id}/", json_data, format="json"
        )
        group = Group.objects.get(pk=self.group.id)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(group.name, "更新用户组名称")

    def test_delete_user_group(self):
        """测试删除用户组"""
        r = self.client.delete(f"/api/v1/user/group/{self.group.id}/", format="json")
        self.assertEqual(r.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Group.objects.filter(name="DBA").count(), 0)

    def test_get_resource_group_list(self):
        """测试获取资源组清单"""
        r = self.client.get("/api/v1/user/resourcegroup/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_create_resource_group(self):
        """测试创建资源组"""
        json_data = {
            "group_name": "prod",
            "ding_webhook": "https://oapi.dingtalk.com/robot/send?access_token=123",
        }
        r = self.client.post("/api/v1/user/resourcegroup/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["group_name"], "prod")

    def test_update_resource_group(self):
        """测试更新资源组"""
        json_data = {"group_name": "更新资源组名称"}
        r = self.client.put(
            f"/api/v1/user/resourcegroup/{self.res_group.group_id}/",
            json_data,
            format="json",
        )
        group = ResourceGroup.objects.get(pk=self.res_group.group_id)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(group.group_name, "更新资源组名称")

    def test_delete_resource_group(self):
        """测试删除资源组"""
        r = self.client.delete(
            f"/api/v1/user/resourcegroup/{self.res_group.group_id}/", format="json"
        )
        self.assertEqual(r.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Group.objects.filter(name="test").count(), 0)

    def test_user_auth(self):
        """测试用户认证校验"""
        json_data = {"engineer": "test_user", "password": "test_password"}
        r = self.client.post(f"/api/v1/user/auth/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json(), {"status": 0, "msg": "认证成功"})

    def test_2fa_config(self):
        """测试用户配置2fa"""
        json_data = {"engineer": "test_user", "auth_type": "totp", "enable": "false"}
        r = self.client.post(f"/api/v1/user/2fa/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(TwoFactorAuthConfig.objects.count(), 0)

    def test_2fa_save(self):
        """测试用户保存2fa配置"""
        json_data = {
            "engineer": "test_user",
            "auth_type": "totp",
            "key": "ZUGRIJZP6H7LIOAL4LH5JA4GSXXT3WOK",
        }
        r = self.client.post(f"/api/v1/user/2fa/save/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(TwoFactorAuthConfig.objects.count(), 1)

    def test_2fa_verify(self):
        """测试2fa验证码校验"""
        json_data = {
            "engineer": "test_user",
            "otp": 123456,
            "key": "ZUGRIJZP6H7LIOAL4LH5JA4GSXXT3WOK",
            "auth_type": "totp",
        }
        r = self.client.post(f"/api/v1/user/2fa/verify/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["status"], 1)


class TestInstance(APITestCase):
    """测试实例相关接口"""

    def setUp(self):
        self.user = User(
            username="test_user", display="测试用户", is_active=True, is_superuser=True
        )
        self.user.set_password("test_password")
        self.user.save()
        self.ins = Instance.objects.create(
            instance_name="some_ins",
            type="slave",
            db_type="mysql",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
        )
        self.ak = CloudAccessKey.objects.create(
            type="aliyun", key_id="abc", key_secret="abc"
        )
        self.rds = AliyunRdsConfig.objects.create(
            rds_dbinstanceid="abc", ak_id=self.ak.id, instance=self.ins
        )
        self.tunnel = Tunnel.objects.create(
            tunnel_name="one_tunnel", host="one_host", port=22
        )
        r = self.client.post(
            "/api/auth/token/",
            {"username": "test_user", "password": "test_password"},
            format="json",
        )
        self.token = r.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + self.token)
        SysConfig().set("api_user_whitelist", self.user.id)

    def tearDown(self):
        self.user.delete()
        Instance.objects.all().delete()
        AliyunRdsConfig.objects.all().delete()
        CloudAccessKey.objects.all().delete()
        Tunnel.objects.all().delete()
        SysConfig().purge()

    def test_get_instance_list(self):
        """测试获取实例清单"""
        r = self.client.get("/api/v1/instance/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_create_instance(self):
        """测试创建实例"""
        json_data = {
            "instance_name": "test_ins",
            "type": "master",
            "db_type": "mysql",
            "host": "some_host",
            "port": 3306,
        }
        r = self.client.post("/api/v1/instance/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["instance_name"], "test_ins")

    def test_update_instance(self):
        """测试更新实例"""
        json_data = {"instance_name": "更新实例名称"}
        r = self.client.put(
            f"/api/v1/instance/{self.ins.id}/", json_data, format="json"
        )
        ins = Instance.objects.get(pk=self.ins.id)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(ins.instance_name, "更新实例名称")

    def test_delete_instance(self):
        """测试删除实例"""
        r = self.client.delete(f"/api/v1/instance/{self.ins.id}/", format="json")
        self.assertEqual(r.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Instance.objects.filter(instance_name="some_ins").count(), 0)

    def test_get_aliyunrds_list(self):
        """测试获取aliyunrds清单"""
        r = self.client.get("/api/v1/instance/rds/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_create_aliyunrds(self):
        """测试创建aliyunrds"""
        ins = Instance.objects.create(
            instance_name="another_ins",
            type="slave",
            db_type="mysql",
            host="another_host",
            port=3306,
        )
        json_data = {
            "rds_dbinstanceid": "bbc",
            "is_enable": True,
            "instance": ins.id,
            "ak": {
                "type": "aliyun",
                "key_id": "bbc",
                "key_secret": "bbc",
                "remark": "bbc",
            },
        }
        r = self.client.post("/api/v1/instance/rds/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["rds_dbinstanceid"], "bbc")

    def test_get_tunnel_list(self):
        """测试获取隧道清单"""
        r = self.client.get("/api/v1/instance/tunnel/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_create_tunnel(self):
        """测试创建隧道"""
        json_data = {"tunnel_name": "tunnel_test", "host": "one_host", "port": 22}
        r = self.client.post("/api/v1/instance/tunnel/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["tunnel_name"], "tunnel_test")

    @patch("sql_api.api_instance.resolve_table_instances")
    def test_lookup_table_instances(self, mock_resolve):
        """测试按表名查询所属实例"""
        mock_resolve.return_value = [
            {
                "id": self.ins.id,
                "name": self.ins.instance_name,
                "db_type": self.ins.db_type,
                "db_name": "archery",
            }
        ]
        r = self.client.post(
            "/api/v1/instance/table-instances/",
            {"table_name": "orders"},
            format="json",
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["status"], 0)
        self.assertEqual(r.json()["msg"], "查询成功")
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(r.json()["data"][0]["name"], "some_ins")

    def test_lookup_table_instances_bad_request(self):
        """测试按表名查询参数错误时固定返回格式"""
        r = self.client.post("/api/v1/instance/table-instances/", {}, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["status"], 1)
        self.assertIn("table_name", r.json()["msg"])
        self.assertEqual(r.json()["count"], 0)
        self.assertListEqual(r.json()["data"], [])

    @patch("sql_api.api_instance.resolve_table_instances")
    def test_lookup_table_instances_error(self, mock_resolve):
        """测试按表名查询异常时固定返回格式"""
        mock_resolve.side_effect = RuntimeError("boom")
        r = self.client.post(
            "/api/v1/instance/table-instances/",
            {"table_name": "orders"},
            format="json",
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["status"], 1)
        self.assertIn("查询失败", r.json()["msg"])
        self.assertEqual(r.json()["count"], 0)
        self.assertListEqual(r.json()["data"], [])


class TestWorkflow(APITestCase):
    """测试工单相关接口"""

    def setUp(self):
        self.now = datetime.now()
        self.group = Group.objects.create(id=1, name="DBA")
        self.res_group = ResourceGroup.objects.create(group_id=1, group_name="test")
        self.ins_tag = InstanceTag.objects.create(tag_code="can_write", active=1)
        self.wfs = WorkflowAuditSetting.objects.create(
            group_id=self.res_group.group_id,
            workflow_type=2,
            audit_auth_groups=self.group.id,
        )
        can_submit = Permission.objects.get(codename="sql_submit")
        can_execute_permission = Permission.objects.get(codename="sql_execute")
        can_execute_resource_permission = Permission.objects.get(
            codename="sql_execute_for_resource_group"
        )
        can_review_permission = Permission.objects.get(codename="sql_review")
        can_query_all_instances = Permission.objects.get(codename="query_all_instances")
        self.user = User(
            username="test_user", display="测试用户", is_active=True, is_superuser=True
        )
        self.user.set_password("test_password")
        self.user.save()
        self.user.user_permissions.add(
            can_submit,
            can_execute_permission,
            can_execute_resource_permission,
            can_review_permission,
            can_query_all_instances,
        )
        self.user.groups.add(self.group)
        self.user.resource_group.add(self.res_group)
        self.ins = Instance.objects.create(
            instance_name="some_ins",
            type="master",
            db_type="mysql",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
        )
        self.ins.resource_group.add(self.res_group)
        self.ins.instance_tag.add(self.ins_tag.id)
        self.wf1 = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer=self.user.username,
            engineer_display=self.user.display,
            audit_auth_groups="1",
            create_time=self.now - timedelta(days=1),
            status="workflow_manreviewing",
            is_backup=False,
            instance=self.ins,
            db_name="some_db",
            syntax_type=1,
        )
        self.wfc1 = SqlWorkflowContent.objects.create(
            workflow=self.wf1,
            sql_content="some_sql",
            execute_result=json.dumps([{"id": 1, "sql": "some_content"}]),
        )
        self.audit1 = WorkflowAudit.objects.create(
            group_id=1,
            group_name="some_group",
            workflow_id=self.wf1.id,
            workflow_type=2,
            workflow_title="申请标题",
            workflow_remark="申请备注",
            audit_auth_groups="1",
            current_audit="1",
            next_audit="-1",
            current_status=0,
            create_user=self.user.username,
            create_user_display=self.user.display,
        )
        self.wl = WorkflowLog.objects.create(
            audit_id=self.audit1.audit_id, operation_type=1
        )
        r = self.client.post(
            "/api/auth/token/",
            {"username": "test_user", "password": "test_password"},
            format="json",
        )
        self.token = r.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + self.token)
        SysConfig().set("api_user_whitelist", self.user.id)
        self.get_engine_patcher = patch("sql_api.serializers.get_engine")
        mock_get_engine = self.get_engine_patcher.start()
        mock_engine = MagicMock()
        mock_engine.auto_backup = False
        mock_engine.execute_check.return_value = ReviewSet(
            warning_count=0,
            error_count=0,
            column_list=["id", "stage"],
            rows=[
                ReviewResult(
                    id=1,
                    stage="CHECKED",
                    errlevel=0,
                    stagestatus="Audit Completed",
                    errormessage="",
                    sql="alter table abc add column note varchar(64);",
                    affected_rows=0,
                    actual_affected_rows=0,
                    sequence="0_0_00000000",
                    backup_dbname="",
                    execute_time="0",
                    sqlsha1="",
                )
            ],
        )
        mock_get_engine.return_value = mock_engine
        self.async_task_patcher = patch("sql_api.api_workflow.async_task")
        self.async_task_patcher.start()
        self.notify_patcher = patch("sql.notify.auto_notify")
        self.notify_patcher.start()

    def tearDown(self):
        self.user.delete()
        self.group.delete()
        self.res_group.delete()
        SqlWorkflowContent.objects.all().delete()
        SqlWorkflow.objects.all().delete()
        WorkflowAudit.objects.all().delete()
        WorkflowLog.objects.all().delete()
        self.get_engine_patcher.stop()
        self.async_task_patcher.stop()
        self.notify_patcher.stop()

    def _create_iotdb_instance(self, instance_name):
        instance = Instance.objects.create(
            instance_name=instance_name,
            type="master",
            db_type="iotdb",
            host="127.0.0.1",
            port=6667,
            user="root",
            password="root",
        )
        instance.resource_group.add(self.res_group)
        instance.instance_tag.add(self.ins_tag.id)
        return instance

    def test_get_sql_workflow_list(self):
        """测试获取SQL上线工单列表"""
        r = self.client.get("/api/v1/workflow/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def _create_group2_workflow(self):
        """创建第二个资源组、第二个提交人及其工单，用于列表权限隔离测试"""
        group2 = Group.objects.create(id=2, name="DBA2")
        res_group2 = ResourceGroup.objects.create(group_id=2, group_name="test2")
        user2 = User(username="test_user2", display="测试用户2", is_active=True)
        user2.set_password("test_password2")
        user2.save()
        wf2 = SqlWorkflow.objects.create(
            workflow_name="other_name",
            group_id=2,
            group_name="g2",
            engineer=user2.username,
            engineer_display=user2.display,
            audit_auth_groups="2",
            create_time=self.now - timedelta(days=1),
            status="workflow_manreviewing",
            is_backup=False,
            instance=self.ins,
            db_name="other_db",
            syntax_type=1,
        )
        SqlWorkflowContent.objects.create(workflow=wf2, sql_content="other_sql")
        self.addCleanup(user2.delete)
        self.addCleanup(res_group2.delete)
        self.addCleanup(group2.delete)
        return wf2

    def test_get_sql_workflow_list_reviewer(self):
        """审核用户只能看到自己资源组内的工单，看不到其它资源组的工单"""
        wf2 = self._create_group2_workflow()
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        r = self.client.get("/api/v1/workflow/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)
        workflow_ids = [item["workflow"]["id"] for item in r.json()["results"]]
        self.assertEqual(workflow_ids, [self.wf1.id])
        self.assertNotIn(wf2.id, workflow_ids)

    def test_get_sql_workflow_list_regular_user(self):
        """普通用户仅能获取自己提交的SQL上线工单"""
        wf2 = self._create_group2_workflow()
        self.user.is_superuser = False
        self.user.user_permissions.clear()
        self.user.save(update_fields=["is_superuser"])
        r = self.client.get("/api/v1/workflow/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)
        workflow_ids = [item["workflow"]["id"] for item in r.json()["results"]]
        self.assertEqual(workflow_ids, [self.wf1.id])
        self.assertNotIn(wf2.id, workflow_ids)
        # 另一个普通用户只能看到自己提交的工单
        r = self.client.post(
            "/api/auth/token/",
            {"username": "test_user2", "password": "test_password2"},
            format="json",
        )
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + r.data["access"])
        r = self.client.get("/api/v1/workflow/", format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(
            [item["workflow"]["id"] for item in r.json()["results"]], [wf2.id]
        )

    def test_get_audit_list(self):
        """测试获取待审核工单列表"""
        json_data = {"engineer": "test_user"}
        r = self.client.post("/api/v1/workflow/auditlist/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_audit_workflow_from_audit_list(self):
        """待审核清单返回的 workflow_id 可以直接用于审核, 它和 audit_id 不一定相同"""
        WorkflowAudit.objects.filter(audit_id=self.audit1.audit_id).update(
            audit_id=self.wf1.id + 100
        )
        r = self.client.post(
            "/api/v1/workflow/auditlist/", {"engineer": "test_user"}, format="json"
        )
        item = r.json()["results"][0]
        self.assertEqual(item["audit_id"], self.wf1.id + 100)
        self.assertEqual(item["workflow_id"], self.wf1.id)
        r = self.client.post(
            "/api/v1/workflow/audit/",
            {
                "engineer": "test_user",
                "workflow_id": item["workflow_id"],
                "workflow_type": item["workflow_type"],
                "audit_remark": "通过",
                "audit_type": "pass",
            },
            format="json",
        )
        self.assertEqual(r.json(), {"msg": "passed"})
        self.wf1.refresh_from_db()
        self.assertEqual(self.wf1.status, "workflow_review_pass")

    def test_get_workflow_log_list(self):
        """测试获工单日志"""
        json_data = {
            "workflow_id": self.wf1.id,
            "workflow_type": self.audit1.workflow_type,
        }
        r = self.client.post("/api/v1/workflow/log/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["count"], 1)

    def test_check_param_is_None(self):
        """测试工单检测，参数内容为空"""
        json_data = {
            "full_sql": "",
            "db_name": "test_db",
            "instance_id": self.ins.id,
        }
        r = self.client.post("/api/v1/workflow/sqlcheck/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("sql_api.api_workflow.get_engine")
    def test_check_inception_Exception(self, _get_engine):
        """测试工单检测，inception报错"""
        json_data = {
            "full_sql": "use mysql",
            "db_name": "test_db",
            "instance_id": self.ins.id,
        }
        _get_engine.side_effect = RuntimeError("RuntimeError")
        r = self.client.post("/api/v1/workflow/sqlcheck/", json_data, format="json")
        print(json.loads(r.content))
        self.assertDictEqual(json.loads(r.content), {"errors": "RuntimeError"})

    def test_check_allows_blank_db_name_for_iotdb(self):
        """全新 IoTDB 实例没有用户库时，CREATE DATABASE 检查不能因 db_name 为空被拦下。"""
        from sql.engines.iotdb import IoTDBEngine
        from sql.engines.models import ResultSet

        iotdb = self._create_iotdb_instance("iotdb_fresh_check")
        json_data = {
            "full_sql": "CREATE DATABASE demo",
            "db_name": "",
            "instance_id": iotdb.id,
        }

        def fake_query(self, db_name=None, sql="", **kwargs):
            if sql == "SHOW DATABASES":
                return ResultSet(rows=[("information_schema",), ("__internal",)])
            raise AssertionError(f"unexpected metadata query: {sql}")

        with patch.object(IoTDBEngine, "query", fake_query):
            r = self.client.post("/api/v1/workflow/sqlcheck/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json()["error_count"], 0)

    @patch("sql_api.api_workflow.get_engine")
    def test_check_requires_db_name_for_non_iotdb(self, mock_get_engine):
        json_data = {
            "full_sql": "alter table abc add column note varchar(64);",
            "db_name": "",
            "instance_id": self.ins.id,
        }

        r = self.client.post("/api/v1/workflow/sqlcheck/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        mock_get_engine.assert_not_called()

    @patch("sql_api.api_workflow.get_engine")
    def test_check(self, _get_engine):
        """测试工单检测，正常返回"""
        json_data = {
            "full_sql": "use mysql",
            "db_name": "test_db",
            "instance_id": self.ins.id,
        }
        column_list = [
            "id",
            "stage",
            "errlevel",
            "stagestatus",
            "errormessage",
            "sql",
            "affected_rows",
            "sequence",
            "backup_dbname",
            "execute_time",
            "sqlsha1",
            "backup_time",
            "actual_affected_rows",
        ]

        rows = [
            ReviewResult(
                id=1,
                stage="CHECKED",
                errlevel=0,
                stagestatus="Audit Completed",
                errormessage="",
                sql="use `archer`",
                affected_rows=0,
                actual_affected_rows=0,
                sequence="0_0_00000000",
                backup_dbname="",
                execute_time="0",
                sqlsha1="",
            )
        ]
        _get_engine.return_value.execute_check.return_value = ReviewSet(
            warning_count=0, error_count=0, column_list=column_list, rows=rows
        )
        r = self.client.post("/api/v1/workflow/sqlcheck/", json_data, format="json")
        self.assertListEqual(
            list(json.loads(r.content).keys()),
            [
                "is_execute",
                "checked",
                "warning",
                "error",
                "warning_count",
                "error_count",
                "is_critical",
                "syntax_type",
                "rows",
                "column_list",
                "status",
                "affected_rows",
            ],
        )
        self.assertListEqual(list(json.loads(r.content)["rows"][0].keys()), column_list)

    def test_submit_workflow(self):
        """测试提交SQL上线工单"""
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "demand_url": "test",
                "group_id": 1,
                "db_name": "test_db",
                "instance": self.ins.id,
                "is_offline_export": 0,
            },
            "sql_content": "alter table abc add column note varchar(64);",
        }
        r = self.client.post("/api/v1/workflow/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["workflow"]["workflow_name"], "上线工单1")
        self.assertEqual(r.json()["workflow"]["engineer"], self.user.username)
        self.assertEqual(r.json()["workflow"]["engineer_display"], self.user.display)

    def test_submit_workflow_allows_blank_db_name_for_iotdb(self):
        iotdb = self._create_iotdb_instance("iotdb_fresh_submit")
        json_data = {
            "workflow": {
                "workflow_name": "创建首个 IoTDB 数据库",
                "group_id": 1,
                "db_name": "",
                "instance": iotdb.id,
                "is_offline_export": 0,
            },
            "sql_content": "CREATE DATABASE demo",
        }

        r = self.client.post("/api/v1/workflow/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        workflow = SqlWorkflow.objects.get(id=r.json()["workflow"]["id"])
        self.assertEqual(workflow.db_name, "")

    @patch("sql_api.api_workflow_operations.async_task")
    def test_submit_sql_workflows_ui_allows_blank_db_name_for_iotdb(
        self, mock_async_task
    ):
        iotdb = self._create_iotdb_instance("iotdb_ui_submit")
        json_data = {
            "workflow": {
                "workflow_name": "创建首个 IoTDB 数据库",
                "group_id": 1,
                "db_name": "",
                "instance": iotdb.id,
                "is_offline_export": 0,
            },
            "sql_content": "CREATE DATABASE demo",
        }

        r = self.client.post("/api/v1/sql-workflows/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        workflow = SqlWorkflow.objects.get(id=r.json()["data"]["workflow_id"])
        self.assertEqual(workflow.db_name, "")

    def test_submit_workflow_requires_db_name_for_non_iotdb(self):
        json_data = {
            "workflow": {
                "workflow_name": "缺少数据库的普通 SQL 工单",
                "group_id": 1,
                "db_name": "",
                "instance": self.ins.id,
                "is_offline_export": 0,
            },
            "sql_content": "alter table abc add column note varchar(64);",
        }

        r = self.client.post("/api/v1/workflow/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_submit_workflow_without_is_offline_export(self):
        """测试不传is_offline_export时按SQL上线工单处理"""
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "group_id": 1,
                "db_name": "test_db",
                "instance": self.ins.id,
            },
            "sql_content": "alter table abc add column note varchar(64);",
        }
        r = self.client.post("/api/v1/workflow/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        workflow = SqlWorkflow.objects.get(id=r.json()["workflow"]["id"])
        self.assertEqual(workflow.is_offline_export, 0)

    @patch("sql_api.serializers.get_engine")
    def test_submit_workflow_without_is_offline_export_forces_backup(
        self, mock_get_engine
    ):
        """测试不传is_offline_export时仍按规则强制备份"""
        check_result = ReviewSet(rows=[ReviewResult(errlevel=0, affected_rows=1)])
        check_result.syntax_type = 1
        mock_get_engine.return_value.auto_backup = True
        mock_get_engine.return_value.execute_check.return_value = check_result
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "group_id": 1,
                "db_name": "test_db",
                "instance": self.ins.id,
                "is_backup": False,
            },
            "sql_content": "alter table abc add column note varchar(64);",
        }
        r = self.client.post("/api/v1/workflow/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        workflow = SqlWorkflow.objects.get(id=r.json()["workflow"]["id"])
        self.assertTrue(workflow.is_backup)

    def test_submit_workflow_super(self):
        """测试管理员提交SQL上线工单，可以指定用户"""
        User.objects.filter(id=self.user.id).update(is_superuser=1)
        user2 = User.objects.create(
            username="test_user2", display="测试用户2", is_active=True
        )
        user2.groups.add(self.group)
        user2.resource_group.add(self.res_group)
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "demand_url": "test",
                "group_id": 1,
                "db_name": "test_db",
                "engineer": "test_user2",
                "instance": self.ins.id,
                "is_offline_export": 0,
            },
            "sql_content": "alter table abc add column note varchar(64);",
        }
        r = self.client.post("/api/v1/workflow/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.json()["workflow"]["workflow_name"], "上线工单1")
        self.assertEqual(r.json()["workflow"]["engineer"], user2.username)
        self.assertEqual(r.json()["workflow"]["engineer_display"], user2.display)

    @patch("sql.utils.workflow_audit.AuditV2.generate_audit_setting")
    def test_submit_workflow_auto_pass(self, mock_generate_settings):
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "demand_url": "test",
                "group_id": 1,
                "db_name": "test_db",
                "instance": self.ins.id,
                "is_offline_export": 0,
            },
            "sql_content": "alter table abc add column note varchar(64);",
        }
        mock_generate_settings.return_value = AuditSetting(auto_pass=True)
        r = self.client.post("/api/v1/workflow/", json_data, format="json")
        return_data = r.json()
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        workflow_in_db = SqlWorkflow.objects.get(id=return_data["workflow"]["id"])
        assert workflow_in_db.status == "workflow_review_pass"

    @patch("sql_api.serializers.OffLineDownLoad.pre_count_check")
    def test_submit_offline_export_uses_can_read_and_disables_backup(
        self, mock_pre_count_check
    ):
        """测试数据导出工单使用can_read权限并强制不备份"""
        can_read = InstanceTag.objects.create(
            tag_code="can_read", tag_name="支持查询", active=1
        )
        read_only_ins = Instance.objects.create(
            instance_name="read_only_ins",
            type="slave",
            db_type="redis",
            host="some_host",
            port=6379,
            user="ins_user",
            password="some_str",
        )
        read_only_ins.resource_group.add(self.res_group.group_id)
        read_only_ins.instance_tag.add(can_read.id)
        check_result = ReviewSet(rows=[ReviewResult(errlevel=0, affected_rows=1)])
        check_result.syntax_type = 3
        mock_pre_count_check.return_value = check_result
        json_data = {
            "workflow": {
                "workflow_name": "导出工单1",
                "group_id": 1,
                "db_name": "0",
                "instance": read_only_ins.id,
                "is_backup": True,
                "is_offline_export": 1,
                "export_format": "csv",
            },
            "sql_content": "get key1",
        }

        r = self.client.post("/api/v1/workflow/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        workflow = SqlWorkflow.objects.get(id=r.json()["workflow"]["id"])
        self.assertEqual(workflow.syntax_type, 3)
        self.assertFalse(workflow.is_backup)

    def test_submit_workflow_still_requires_can_write(self):
        """测试SQL上线工单仍然要求can_write权限"""
        can_read = InstanceTag.objects.create(
            tag_code="can_read", tag_name="支持查询", active=1
        )
        read_only_ins = Instance.objects.create(
            instance_name="read_only_submit_ins",
            type="slave",
            db_type="redis",
            host="some_host",
            port=6379,
            user="ins_user",
            password="some_str",
        )
        read_only_ins.resource_group.add(self.res_group.group_id)
        read_only_ins.instance_tag.add(can_read.id)
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "group_id": 1,
                "db_name": "0",
                "instance": read_only_ins.id,
                "is_offline_export": 0,
            },
            "sql_content": "set key1 value1",
        }

        r = self.client.post("/api/v1/workflow/", json_data, format="json")

        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("你所在组未关联该实例", r.json()["errors"])

    def test_submit_param_is_None(self):
        """测试SQL提交，参数内容为空"""
        json_data = {
            "workflow": {
                "workflow_name": "上线工单1",
                "demand_url": "test",
                "group_id": 1,
                "db_name": "test_db",
                "engineer": self.user.username,
                "instance": self.ins.id,
            },
            "sql_content": "",
        }
        r = self.client.post("/api/v1/workflow/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_audit_workflow(self):
        """测试审核工单"""
        json_data = {
            "engineer": self.user.username,
            "workflow_id": self.wf1.id,
            "audit_remark": "取消",
            "workflow_type": self.audit1.workflow_type,
            "audit_type": "cancel",
        }
        r = self.client.post("/api/v1/workflow/audit/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json(), {"msg": "canceled"})

    def test_cancel_query_privileges_apply(self):
        """查询权限申请人撤销自己的申请"""
        apply = QueryPrivilegesApply.objects.create(
            group_id=self.res_group.group_id,
            group_name="g1",
            title="some_title",
            user_name=self.user.username,
            instance=self.ins,
            db_list="some_db",
            valid_date=self.now.date(),
            status=0,
            audit_auth_groups=str(self.group.id),
        )
        audit = WorkflowAudit.objects.create(
            group_id=self.res_group.group_id,
            group_name="g1",
            workflow_id=apply.apply_id,
            workflow_type=1,
            workflow_title=apply.title,
            audit_auth_groups=str(self.group.id),
            current_audit=str(self.group.id),
            next_audit="-1",
            current_status=0,
            create_user=self.user.username,
        )
        json_data = {
            "engineer": self.user.username,
            "workflow_id": apply.apply_id,
            "audit_remark": "取消",
            "workflow_type": audit.workflow_type,
            "audit_type": "cancel",
        }
        r = self.client.post("/api/v1/workflow/audit/", json_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        apply.refresh_from_db()
        self.assertEqual(apply.status, 3)

    def test_execute_workflow(self):
        """测试执行工单"""
        # 先审核
        audit_data = {
            "engineer": self.user.username,
            "workflow_id": self.wf1.id,
            "audit_remark": "通过",
            "workflow_type": self.audit1.workflow_type,
            "audit_type": "pass",
        }
        self.client.post("/api/v1/workflow/audit/", audit_data, format="json")
        # 再执行
        execute_data = {
            "engineer": self.user.username,
            "workflow_id": self.wf1.id,
            "workflow_type": self.audit1.workflow_type,
            "mode": "manual",
        }
        r = self.client.post("/api/v1/workflow/execute/", execute_data, format="json")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.json(), {"msg": "开始执行，执行结果请到工单详情页查看"})
