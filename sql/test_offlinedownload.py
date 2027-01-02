from unittest.mock import patch, MagicMock, Mock, mock_open
from django.test import TestCase, Client
from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import transaction
from django.http import HttpRequest
from django.utils.translation import override
from datetime import datetime, date
from decimal import Decimal
from io import BytesIO
import tempfile
import os
import shutil
import zipfile
import simplejson as json
import pandas as pd
import csv
import xml.etree.ElementTree as ET

from sql.models import (
    AuditEntry,
    Config,
    DataMaskingColumns,
    DataMaskingRules,
    Instance,
    ResourceGroup,
    SqlWorkflow,
    SqlWorkflowContent,
)
from sql.engines.iotdb import IoTDBEngine
from sql.engines.mongo import MongoEngine
from sql.engines.mssql import MssqlEngine
from sql.engines.mysql import MysqlEngine
from sql.engines.oracle import OracleEngine
from sql.offlinedownload import (
    OffLineDownLoad,
    StorageFileResponse,
    get_single_export_statement,
    save_to_format_file,
    save_csv,
    save_json,
    save_xml,
    save_xlsx,
    save_sql,
    offline_file_download,
)
from sql.engines.models import ReviewSet, ReviewResult, ResultSet
from sql.storage import DynamicStorage
from sql.tests import User


class TestOfflineDownload(TestCase):
    """
    测试离线下载功能
    """

    def setUp(self):
        # 创建测试用户
        self.client = Client()
        self.superuser = User.objects.create(username="super", is_superuser=True)
        # 创建测试实例
        self.instance = Instance.objects.create(
            instance_name="test_instance",
            type="master",
            db_type="mysql",
            host=settings.DATABASES["default"]["HOST"],
            port=settings.DATABASES["default"]["PORT"],
            user=settings.DATABASES["default"]["USER"],
            password=settings.DATABASES["default"]["PASSWORD"],
        )
        # 创建测试工单
        self.workflow = SqlWorkflow.objects.create(
            workflow_name="test_workflow",
            group_id=1,
            group_name="test_group",
            engineer_display="test_user",
            audit_auth_groups="test_group",
            status="workflow_finish",
            is_backup=True,
            instance=self.instance,
            db_name="test_db",
            syntax_type=1,
            is_offline_export=1,
            export_format="csv",
        )
        self.sql_content = SqlWorkflowContent.objects.create(
            workflow=self.workflow,
            sql_content="SELECT * FROM test_table",
            execute_result="",
        )
        # 设置系统配置
        Config.objects.create(item="max_export_rows", value="10000")
        Config.objects.create(item="max_execution_time", value="60")
        Config.objects.create(item="storage_type", value="local")

    def tearDown(self):
        # 清理测试数据
        SqlWorkflowContent.objects.all().delete()
        SqlWorkflow.objects.all().delete()
        Instance.objects.all().delete()
        Config.objects.all().delete()
        AuditEntry.objects.all().delete()

    def test_get_single_export_statement_sql_engine_strips_comments(self):
        """
        测试SQL引擎语句解析 - 去除注释并拆分SQL
        """
        sql_list, normalized_sql = get_single_export_statement(
            "-- comment\nSELECT * FROM test_table; SELECT 1", "mysql"
        )

        self.assertEqual(sql_list, ["SELECT * FROM test_table;", "SELECT 1"])
        self.assertNotIn("comment", normalized_sql)

    def test_get_single_export_statement_line_based_engine(self):
        """
        测试按行执行的引擎语句解析
        """
        sql_list, normalized_sql = get_single_export_statement(
            "\nget key1\n\nset key2 value2\n", "redis"
        )

        self.assertEqual(sql_list, ["get key1", "set key2 value2"])
        self.assertEqual(normalized_sql, "get key1\n\nset key2 value2")

    def test_get_single_export_statement_native_engine(self):
        """
        测试原生命令引擎语句解析
        """
        sql_list, normalized_sql = get_single_export_statement("cmd1; cmd2; ", "mongo")

        self.assertEqual(sql_list, ["cmd1", "cmd2"])
        self.assertEqual(normalized_sql, "cmd1; cmd2")

    def test_get_single_export_statement_empty_native_engine(self):
        """
        测试原生命令引擎空语句
        """
        sql_list, normalized_sql = get_single_export_statement(" ; ", "mongo")

        self.assertEqual(sql_list, [])
        self.assertEqual(normalized_sql, "")

    def test_missing_export_file_error_follows_request_language(self):
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.pk)}
        request.method = "HEAD"
        request.user = self.superuser
        for language, message in [
            ("en", "No download file has been generated for this workflow."),
            ("zh-hans", "该工单未生成下载文件"),
        ]:
            with self.subTest(language=language), override(language):
                response = offline_file_download(request)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(json.loads(response.content)["error"], message)

    @patch("sql.offlinedownload.get_engine")
    def test_export_validation_messages_follow_request_language(self, mock_get_engine):
        for language, messages in [
            (
                "en",
                [
                    "No valid query statement was found.",
                    "Only one export query can be submitted.",
                ],
            ),
            (
                "zh-hans",
                ["没有有效的查询语句", "检测到多个查询语句，只能提交一个导出查询。"],
            ),
        ]:
            for sql, message in zip(["", "select 1; select 2;"], messages):
                with self.subTest(language=language, sql=sql), override(language):
                    self.workflow.sql_content = sql
                    result = OffLineDownLoad().pre_count_check(self.workflow)
                    self.assertEqual(result.error_count, 1)
                    self.assertEqual(result.rows[0].errormessage, message)
        mock_get_engine.return_value.query.assert_not_called()

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_empty_sql(self, mock_get_engine):
        """
        测试pre_count_check方法 - 空SQL
        """
        offline_download = OffLineDownLoad()
        self.workflow.sql_content = "   "

        result = offline_download.pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 1)
        self.assertEqual(result.rows[0].errormessage, "没有有效的查询语句")
        mock_get_engine.assert_called_once()

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_multiple_sql(self, mock_get_engine):
        """
        测试pre_count_check方法 - 多条SQL
        """
        offline_download = OffLineDownLoad()
        self.workflow.sql_content = "select 1; select 2"

        result = offline_download.pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 1)
        self.assertEqual(
            result.rows[0].errormessage, "检测到多个查询语句，只能提交一个导出查询。"
        )
        mock_get_engine.return_value.query_check.assert_not_called()

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_query_check_exception(self, mock_get_engine):
        """
        测试pre_count_check方法 - 查询语法校验异常
        """
        mock_engine = MagicMock()
        mock_engine.query_check.side_effect = Exception("check failed")
        mock_get_engine.return_value = mock_engine
        self.workflow.sql_content = "SELECT * FROM test_table"

        result = OffLineDownLoad().pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 1)
        self.assertEqual(result.rows[0].errormessage, "check failed")
        mock_engine.query.assert_not_called()

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_query_check_none_and_count_error_fallback(
        self, mock_get_engine
    ):
        """
        测试pre_count_check方法 - query_check为空且COUNT失败后降级limit查询
        """
        count_result = MagicMock()
        count_result.error = "count error"
        fallback_result = MagicMock()
        fallback_result.error = None
        fallback_result.rows = [(1,), (2,), (3,)]
        fallback_result.affected_rows = 0

        mock_engine = MagicMock()
        mock_engine.query_check.return_value = None
        mock_engine.filter_sql.return_value = "SELECT * FROM test_table LIMIT 10001"
        mock_engine.query.side_effect = [count_result, fallback_result]
        mock_get_engine.return_value = mock_engine
        self.workflow.sql_content = "SELECT * FROM test_table"

        result = OffLineDownLoad().pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 0)
        self.assertEqual(result.rows[0].affected_rows, 3)
        self.assertEqual(mock_engine.query.call_count, 2)
        mock_engine.filter_sql.assert_called_once_with(
            sql="SELECT * FROM test_table", limit_num=10001
        )

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_count_query_exception(self, mock_get_engine):
        """
        测试pre_count_check方法 - 行数统计查询异常
        """
        mock_engine = MagicMock()
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "SELECT * FROM test_table",
        }
        mock_engine.query.side_effect = Exception("count failed")
        mock_get_engine.return_value = mock_engine
        self.workflow.sql_content = "SELECT * FROM test_table"

        result = OffLineDownLoad().pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 1)
        self.assertEqual(result.rows[0].errormessage, "count failed")

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_result_set_error_after_fallback(self, mock_get_engine):
        """
        测试pre_count_check方法 - 降级查询返回错误
        """
        count_result = MagicMock()
        count_result.error = "count not supported"
        fallback_result = MagicMock()
        fallback_result.error = "query failed"
        fallback_result.rows = []
        fallback_result.affected_rows = 0

        mock_engine = MagicMock()
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "SELECT * FROM test_table",
        }
        mock_engine.filter_sql.return_value = "SELECT * FROM test_table LIMIT 10001"
        mock_engine.query.side_effect = [count_result, fallback_result]
        mock_get_engine.return_value = mock_engine
        self.workflow.sql_content = "SELECT * FROM test_table"

        result = OffLineDownLoad().pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 1)
        self.assertEqual(result.rows[0].errormessage, "query failed")

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_pass(self, mock_get_engine):
        """
        测试pre_count_check方法 - 正常通过
        """

        # 模拟数据库查询结果
        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.rows = [(500,)]
        mock_result_set.error = None
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "SELECT * FROM test_table",
        }
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        # 执行测试
        offline_download = OffLineDownLoad()
        # 修改workflow的sql_content以匹配测试
        self.workflow.sql_content = "SELECT * FROM test_table"
        result = offline_download.pre_count_check(self.workflow)

        # 验证结果
        self.assertEqual(result.error_count, 0)
        self.assertEqual(result.warning_count, 0)
        self.assertEqual(result.rows[0].stagestatus, "行数统计完成")
        self.assertEqual(result.rows[0].affected_rows, 500)
        mock_engine.query.assert_called_once_with(
            db_name="test_db",
            sql="SELECT COUNT(*) FROM (SELECT * FROM test_table) t",
            max_execution_time=60000,
        )

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_over_limit(self, mock_get_engine):
        """
        测试pre_count_check方法 - 超过行数限制
        """

        # 模拟数据库查询结果
        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.rows = [(15000,)]
        mock_result_set.error = None
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "SELECT * FROM test_table",
        }
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        # 执行测试
        offline_download = OffLineDownLoad()
        self.workflow.sql_content = "SELECT * FROM test_table"
        result = offline_download.pre_count_check(self.workflow)

        # 验证结果
        self.assertEqual(result.error_count, 1)
        self.assertEqual(result.warning_count, 0)
        self.assertIn("超过阈值", result.rows[0].errormessage)

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_invalid_sql(self, mock_get_engine):
        """
        测试pre_count_check方法 - 无效SQL语句
        """

        # 模拟get_engine返回值
        mock_engine = MagicMock()
        mock_engine.query_check.return_value = {
            "bad_query": True,
            "msg": "禁止执行该命令！",
            "filtered_sql": "DELETE FROM test_table",
        }
        mock_get_engine.return_value = mock_engine

        offline_download = OffLineDownLoad()
        self.workflow.sql_content = "DELETE FROM test_table"
        result = offline_download.pre_count_check(self.workflow)

        # 验证结果
        self.assertEqual(result.error_count, 1)
        self.assertEqual(result.warning_count, 0)
        self.assertEqual(result.rows[0].errormessage, "禁止执行该命令！")
        mock_engine.query.assert_not_called()

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_non_sql_query_uses_affected_rows(self, mock_get_engine):
        """
        测试pre_count_check方法 - 非SQL引擎使用查询返回行数
        """

        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.rows = [("key1",), ("key2",)]
        mock_result_set.affected_rows = 2
        mock_result_set.error = None
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "scan 0 count 10",
        }
        mock_engine.filter_sql.return_value = "scan 0 count 10"
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        offline_download = OffLineDownLoad()
        self.workflow.db_type = "redis"
        self.workflow.sql_content = "scan 0 count 10"
        result = offline_download.pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 0)
        self.assertEqual(result.rows[0].affected_rows, 2)
        mock_engine.query.assert_called_once_with(
            db_name="test_db",
            sql="scan 0 count 10",
            limit_num=10001,
            max_execution_time=60000,
        )

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_mongo_native_query(self, mock_get_engine):
        """
        测试pre_count_check方法 - Mongo原生命令保持原样校验
        """

        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.rows = ["{}"]
        mock_result_set.affected_rows = 100
        mock_result_set.error = None
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "db.follow.find().limit(100)",
        }
        mock_engine.filter_sql.return_value = "db.follow.find().limit(100)"
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        offline_download = OffLineDownLoad()
        self.workflow.instance.db_type = "mongo"
        self.workflow.sql_content = "db.follow.find().limit(100)"
        result = offline_download.pre_count_check(self.workflow)

        self.assertEqual(result.error_count, 0)
        self.assertEqual(result.rows[0].affected_rows, 100)
        mock_engine.query_check.assert_called_once_with(
            db_name="test_db", sql="db.follow.find().limit(100)"
        )
        mock_engine.query.assert_called_once_with(
            db_name="test_db",
            sql="db.follow.find().limit(100)",
            limit_num=10001,
            max_execution_time=60000,
        )

    @patch("sql.offlinedownload.get_engine")
    def test_pre_count_check_instance_uses_selected_db_without_overwriting_auth_db(
        self, mock_get_engine
    ):
        """
        测试pre_count_check方法 - Instance输入保留认证库并使用选择的业务库
        """

        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.rows = ["{}"]
        mock_result_set.affected_rows = 1
        mock_result_set.error = None
        mock_engine.query_check.return_value = {
            "bad_query": False,
            "filtered_sql": "db.follow.find().limit(100)",
        }
        mock_engine.filter_sql.return_value = "db.follow.find().limit(100)"
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        self.instance.db_type = "mongo"
        self.instance.db_name = "admin"
        self.instance.selected_db_name = "boomplay_follow"
        self.instance.sql_content = "db.follow.find().limit(100)"
        result = OffLineDownLoad().pre_count_check(self.instance)

        self.assertEqual(result.error_count, 0)
        self.assertEqual(self.instance.db_name, "admin")
        mock_engine.query_check.assert_called_once_with(
            db_name="boomplay_follow", sql="db.follow.find().limit(100)"
        )
        mock_engine.query.assert_called_once_with(
            db_name="boomplay_follow",
            sql="db.follow.find().limit(100)",
            limit_num=10001,
            max_execution_time=60000,
        )

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    @patch("sql.offlinedownload.save_to_format_file")
    @patch("builtins.open", new_callable=mock_open)
    def test_execute_offline_download_success(
        self, mock_open_file, mock_save_format, mock_storage, mock_get_engine
    ):
        """
        测试execute_offline_download方法 - 成功执行
        """

        # 模拟依赖
        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.error = None
        mock_result_set.column_list = ["id", "name"]
        mock_result_set.rows = [(1, "test1"), (2, "test2")]
        mock_result_set.affected_rows = 2
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        mock_save_format.return_value = "test_file.zip"

        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance

        # 模拟文件打开
        mock_file = MagicMock()
        mock_open_file.return_value = mock_file

        # 执行测试
        offline_download = OffLineDownLoad()
        result = offline_download.execute_offline_download(self.workflow)

        # 验证结果
        self.assertEqual(result.error, None)
        self.assertEqual(result.rows[0].stagestatus, "执行正常")
        self.assertIn("test_file.zip", result.rows[0].errormessage)

        # 验证workflow已更新
        updated_workflow = SqlWorkflow.objects.get(id=self.workflow.id)
        self.assertEqual(updated_workflow.file_name, "test_file.zip")

    def test_mongo_aggregate_export_checks_current_row_limit(self):
        Config.objects.filter(item="max_export_rows").update(value="2")
        self.instance.db_type = "mongo"
        self.instance.save()
        self.workflow.instance = self.instance
        self.workflow.export_format = "json"
        self.workflow.save()
        self.sql_content.sql_content = (
            "db.test.aggregate([{'$group':{'_id':'$name','total':{'$sum':1}}}])"
        )
        self.sql_content.save()

        for count in (3, 2):
            with self.subTest(count=count):
                engine = MongoEngine(instance=self.instance)
                connection = MagicMock()
                collection = connection["test_db"]["test"]
                collection.aggregate.return_value = [
                    {"_id": str(i), "total": 1} for i in range(count)
                ]
                engine.get_connection = MagicMock(return_value=connection)
                engine.close = MagicMock()
                storage = MagicMock()
                captured = self._capture_zip_save(storage)
                old_file_name = self.workflow.file_name
                with patch(
                    "sql.offlinedownload.get_engine", return_value=engine
                ), patch("sql.offlinedownload.DynamicStorage", return_value=storage):
                    result = OffLineDownLoad().execute_offline_download(self.workflow)
                pipeline = collection.aggregate.call_args.args[0]
                self.assertEqual(pipeline[-1], {"$limit": 3})
                self.workflow.refresh_from_db()
                if count > 2:
                    self.assertIsNotNone(result.error)
                    self.assertIn("超过阈值", str(result.error))
                    storage.save.assert_not_called()
                    self.assertEqual(self.workflow.file_name, old_file_name)
                else:
                    self.assertIsNone(result.error)
                    self.assertEqual(result.rows[0].affected_rows, 2)
                    self.assertEqual(len(json.loads(captured["content"])), 2)
                    storage.save.assert_called_once()

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    def test_execute_offline_download_error(self, mock_storage, mock_get_engine):
        """
        测试execute_offline_download方法 - 执行错误
        """

        # 模拟数据库查询错误
        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.error = "Database error"
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        # 模拟DynamicStorage
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance

        # 执行测试
        offline_download = OffLineDownLoad()
        result = offline_download.execute_offline_download(self.workflow)

        # 验证结果
        self.assertIsNotNone(result.error)
        self.assertEqual(result.rows[0].stagestatus, "异常终止")
        self.assertEqual(result.rows[0].errormessage, "Database error")

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    @patch("sql.offlinedownload.save_to_format_file")
    @patch("builtins.open", new_callable=mock_open)
    def test_execute_offline_download_applies_data_masking(
        self, mock_open_file, mock_save_format, mock_storage, mock_get_engine
    ):
        """
        测试execute_offline_download方法 - 开启数据脱敏时对导出结果集脱敏
        """
        Config.objects.create(item="data_masking", value="true")

        mock_engine = MagicMock()
        mock_engine.support_data_masking = True
        mock_result_set = MagicMock()
        mock_result_set.error = None
        mock_result_set.column_list = ["id", "phone"]
        mock_result_set.rows = [(1, "138****0000"), (2, "139****1111")]
        mock_result_set.affected_rows = 2
        mock_engine.query.return_value = mock_result_set
        # query_masking 返回脱敏后的同一结果集
        mock_engine.query_masking.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        mock_save_format.return_value = "masked_file.csv"
        mock_storage.return_value = MagicMock()
        mock_open_file.return_value = MagicMock()

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertEqual(result.error, None)
        # 脱敏入口必须被调用，且交给语法解析的SQL带分号
        mock_engine.query_masking.assert_called_once_with(
            db_name="test_db",
            sql="SELECT * FROM test_table;",
            resultset=mock_result_set,
        )
        # 落盘保存的是脱敏后的结果集
        saved_rows = mock_save_format.call_args[0][1]
        self.assertEqual(saved_rows, [(1, "138****0000"), (2, "139****1111")])

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    @patch("sql.offlinedownload.save_to_format_file")
    def test_execute_offline_download_blocks_export_when_masking_error(
        self, mock_save_format, mock_storage, mock_get_engine
    ):
        """
        测试execute_offline_download方法 - 脱敏失败时阻断导出（fail-closed）
        """
        Config.objects.create(item="data_masking", value="true")

        mock_engine = MagicMock()
        mock_engine.support_data_masking = True
        mock_result_set = MagicMock()
        mock_result_set.error = None
        mock_engine.query.return_value = mock_result_set
        # 模拟脱敏链路报错（如 goInception 语法解析失败）
        mock_masked_set = MagicMock()
        mock_masked_set.error = "Inception Error: syntax error"
        mock_engine.query_masking.return_value = mock_masked_set
        mock_get_engine.return_value = mock_engine

        storage = MagicMock()
        mock_storage.return_value = storage

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertIsNotNone(result.error)
        self.assertEqual(result.rows[0].stagestatus, "异常终止")
        self.assertIn("数据脱敏失败", result.rows[0].errormessage)
        # 脱敏失败时不得生成/保存任何文件
        mock_save_format.assert_not_called()
        storage.save.assert_not_called()
        updated_workflow = SqlWorkflow.objects.get(id=self.workflow.id)
        self.assertIsNone(updated_workflow.file_name)

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    @patch("sql.offlinedownload.save_to_format_file")
    def test_masking_engine_exception_blocks_export_without_writing_file(
        self, mock_save_format, mock_storage, mock_get_engine
    ):
        """数据脱敏执行抛异常时，不生成也不保存任何下载文件（合成数据）。"""
        Config.objects.create(item="data_masking", value="true")

        mock_engine = MagicMock()
        mock_engine.support_data_masking = True
        synthetic_result = ResultSet(
            full_sql="SELECT id, phone FROM customer",
            rows=[(1, "13800138000"), (2, "13900139000")],
            column_list=["id", "phone"],
            affected_rows=2,
        )
        mock_engine.query.return_value = synthetic_result
        mock_engine.query_masking.side_effect = RuntimeError("mask engine unavailable")
        mock_get_engine.return_value = mock_engine
        storage = MagicMock()
        mock_storage.return_value = storage

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertIsNotNone(result.error)
        self.assertEqual(result.rows[0].stagestatus, "异常终止")
        self.assertIn("数据脱敏失败", result.rows[0].errormessage)
        mock_save_format.assert_not_called()
        storage.save.assert_not_called()
        self.assertIsNone(SqlWorkflow.objects.get(id=self.workflow.id).file_name)

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    @patch("sql.offlinedownload.save_to_format_file")
    def test_engine_without_masking_support_blocks_export(
        self, mock_save_format, mock_storage, mock_get_engine
    ):
        """开启脱敏但当前引擎不支持脱敏时，阻止导出、不写文件。"""
        Config.objects.create(item="data_masking", value="true")

        mock_engine = MagicMock()
        mock_engine.support_data_masking = False
        synthetic_result = ResultSet(
            full_sql="SELECT id, phone FROM customer",
            rows=[(1, "13800138000")],
            column_list=["id", "phone"],
            affected_rows=1,
        )
        mock_engine.query.return_value = synthetic_result
        mock_get_engine.return_value = mock_engine
        storage = MagicMock()
        mock_storage.return_value = storage

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertIsNotNone(result.error)
        self.assertEqual(result.rows[0].stagestatus, "异常终止")
        self.assertIn("不支持数据脱敏", result.rows[0].errormessage)
        mock_engine.query_masking.assert_not_called()
        mock_save_format.assert_not_called()
        storage.save.assert_not_called()
        self.assertIsNone(SqlWorkflow.objects.get(id=self.workflow.id).file_name)

    def _make_mssql_masking_engine(self, rows, columns):
        """构造真实 MssqlEngine 脱敏链路（brute_mask），查询结果用合成数据。"""
        mssql_instance = Instance.objects.create(
            instance_name="test_mssql_masking",
            type="master",
            db_type="mssql",
            host="127.0.0.1",
            port=1433,
            user="sa",
            password="p",
        )
        DataMaskingRules.objects.create(
            rule_type=1,
            rule_regex="^(.{3})(.*)(.{4})$",
            hide_group=2,
        )
        DataMaskingColumns.objects.create(
            rule_type=1,
            active=True,
            instance=mssql_instance,
            table_schema="dbo",
            table_name="customer",
            column_name="phone",
        )
        engine = MssqlEngine(instance=mssql_instance)
        engine.query = MagicMock(
            return_value=ResultSet(
                full_sql="SELECT id, phone, quota FROM customer",
                rows=rows,
                column_list=columns,
                affected_rows=len(rows),
            )
        )
        return engine

    @staticmethod
    def _capture_zip_save(storage):
        captured = {}

        def fake_save(name, fileobj):
            with zipfile.ZipFile(fileobj) as zf:
                inner = zf.namelist()[0]
                captured["name"] = inner
                captured["content"] = zf.read(inner).decode("utf-8")

        storage.save.side_effect = fake_save
        return captured

    def _set_workflow_sql_and_format(self, export_format):
        self.sql_content.sql_content = "SELECT id, phone, quota FROM customer"
        self.sql_content.save()
        self.workflow.export_format = export_format
        self.workflow.save()

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    def test_mssql_masking_preserves_number_and_null_types_in_sql_export(
        self, mock_storage, mock_get_engine
    ):
        """MSSQL 脱敏后，未命中的数字和 NULL 在 SQL 导出中保持原类型。"""
        Config.objects.create(item="data_masking", value="true")
        self._set_workflow_sql_and_format("sql")
        rows = [(1, "13800138000", None), (2, "13900139000", 42)]
        engine = self._make_mssql_masking_engine(rows, ["id", "phone", "quota"])
        mock_get_engine.return_value = engine
        storage = MagicMock()
        mock_storage.return_value = storage
        captured = self._capture_zip_save(storage)

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertIsNone(result.error)
        content = captured["content"]
        self.assertIn(
            "INSERT INTO your_table_name (id, phone, quota) "
            "VALUES (1, '138****8000', NULL);",
            content,
        )
        self.assertIn(
            "INSERT INTO your_table_name (id, phone, quota) "
            "VALUES (2, '139****9000', 42);",
            content,
        )
        self.assertNotIn("'None'", content)
        self.assertNotIn("'42'", content)

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    def test_mssql_masking_preserves_number_and_null_types_in_json_export(
        self, mock_storage, mock_get_engine
    ):
        """MSSQL 脱敏后，未命中的数字和 NULL 在 JSON 导出中保持原类型。"""
        Config.objects.create(item="data_masking", value="true")
        self._set_workflow_sql_and_format("json")
        rows = [(1, "13800138000", None), (2, "13900139000", 42)]
        engine = self._make_mssql_masking_engine(rows, ["id", "phone", "quota"])
        mock_get_engine.return_value = engine
        storage = MagicMock()
        mock_storage.return_value = storage
        captured = self._capture_zip_save(storage)

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertIsNone(result.error)
        data = json.loads(captured["content"])
        self.assertEqual(data[0]["phone"], "138****8000")
        self.assertIsInstance(data[0]["id"], int)
        self.assertEqual(data[0]["id"], 1)
        self.assertIsNone(data[0]["quota"])
        self.assertEqual(data[1]["phone"], "139****9000")
        self.assertIsInstance(data[1]["quota"], int)
        self.assertEqual(data[1]["quota"], 42)

    def _export_with_phone_rule(
        self,
        engine_class,
        db_type,
        sql,
        columns,
        rows,
        table_schema="*",
        table_name="*",
    ):
        """用真实引擎的脱敏逻辑导出合成数据，phone 列配置了脱敏规则。"""
        Config.objects.create(item="data_masking", value="true")
        instance = Instance.objects.create(
            instance_name=f"test_{db_type}_masking",
            type="master",
            db_type=db_type,
            host="127.0.0.1",
            port=1,
            user="u",
            password="p",
        )
        DataMaskingRules.objects.create(
            rule_type=1, rule_regex="^(.{3})(.*)(.{4})$", hide_group=2
        )
        DataMaskingColumns.objects.create(
            rule_type=1,
            active=True,
            instance=instance,
            table_schema=table_schema,
            table_name=table_name,
            column_name="phone",
        )
        self.sql_content.sql_content = sql
        self.sql_content.save()
        self.workflow.instance = instance
        self.workflow.export_format = "json"
        self.workflow.save()
        engine = engine_class(instance=instance)
        engine.query = MagicMock(
            return_value=ResultSet(
                full_sql=sql, rows=rows, column_list=columns, affected_rows=len(rows)
            )
        )
        storage = MagicMock()
        captured = self._capture_zip_save(storage)
        with patch("sql.offlinedownload.get_engine", return_value=engine), patch(
            "sql.offlinedownload.DynamicStorage", return_value=storage
        ):
            result = OffLineDownLoad().execute_offline_download(self.workflow)
        return result, captured.get("content")

    def test_mongo_export_is_blocked_when_masking_is_enabled(self):
        """MongoDB 结果带有完整的原始文档，脱敏不完整，所以不生成文件。"""
        result, content = self._export_with_phone_rule(
            MongoEngine,
            "mongo",
            "db.customer.find({})",
            ["mongodballdata", "phone"],
            [('{"phone":"13800138000"}', "13800138000")],
        )

        self.assertIsNone(content)
        self.assertIn("不支持数据脱敏", result.rows[0].errormessage)

    def test_with_query_export_is_blocked_when_masking_is_enabled(self):
        """Oracle 允许 WITH 查询，但脱敏只处理 SELECT，所以不生成文件。"""
        result, content = self._export_with_phone_rule(
            OracleEngine,
            "oracle",
            "WITH c AS (SELECT phone FROM customer) SELECT phone FROM c",
            ["PHONE"],
            [("13800138000",)],
        )

        self.assertIsNone(content)
        self.assertIn("WITH", result.rows[0].errormessage)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_mysql_union_export_is_blocked_when_masking_is_enabled(self, inception):
        """UNION 两边字段不同时会漏脱敏，所以不生成文件。"""
        inception.return_value.query_data_masking.return_value = [
            {"index": 0, "field": field, "table": "users", "schema": "db"}
            for field in ("phone", "backup_phone")
        ]
        result, content = self._export_with_phone_rule(
            MysqlEngine,
            "mysql",
            "SELECT phone FROM users UNION ALL SELECT backup_phone FROM users",
            ["phone"],
            [("13800138000",), ("13900139000",)],
        )

        self.assertIsNone(content)
        self.assertIn("UNION", result.rows[0].errormessage)

    def test_mssql_union_export_is_still_masked(self):
        """MSSQL 按内容脱敏，UNION 查询可以正常导出。"""
        result, content = self._export_with_phone_rule(
            MssqlEngine,
            "mssql",
            "SELECT phone FROM users UNION ALL SELECT backup_phone FROM users",
            ["phone"],
            [("13800138000",), ("13900139000",)],
        )

        self.assertIsNone(result.error)
        self.assertEqual(
            json.loads(content), [{"phone": "138****8000"}, {"phone": "139****9000"}]
        )

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_column_name_containing_union_is_not_blocked(self, inception):
        inception.return_value.query_data_masking.return_value = [
            {"index": 0, "field": "phone", "table": "users", "schema": "db"},
            {"index": 1, "field": "union_id", "table": "users", "schema": "db"},
        ]
        result, content = self._export_with_phone_rule(
            MysqlEngine,
            "mysql",
            "SELECT phone, union_id FROM users",
            ["phone", "union_id"],
            [("13800138000", "u1")],
        )

        self.assertIsNone(result.error)
        self.assertEqual(
            json.loads(content), [{"phone": "138****8000", "union_id": "u1"}]
        )

    def test_mssql_sp_helptext_export_is_blocked_when_masking_is_enabled(self):
        """脱敏只处理 SELECT，sp_helptext 会原样返回定义内容，所以不生成文件。"""
        result, content = self._export_with_phone_rule(
            MssqlEngine,
            "mssql",
            "sp_helptext 'customer_view'",
            ["Text"],
            [("13800138000",)],
        )

        self.assertIsNone(content)
        self.assertIn("SELECT", result.rows[0].errormessage)

    def test_mysql_show_export_is_blocked_when_masking_is_enabled(self):
        result, content = self._export_with_phone_rule(
            MysqlEngine,
            "mysql",
            "SHOW CREATE VIEW customer_view",
            ["View", "Create View"],
            [("customer_view", "13800138000")],
        )

        self.assertIsNone(content)
        self.assertIn("SELECT", result.rows[0].errormessage)

    @patch("sql.utils.data_masking.GoInceptionEngine")
    def test_union_in_string_is_not_blocked(self, inception):
        """字符串里的 union 不是组合查询，正常脱敏并导出。"""
        inception.return_value.query_data_masking.return_value = [
            {"index": 0, "field": "phone", "table": "users", "schema": "db"},
        ]
        result, content = self._export_with_phone_rule(
            MysqlEngine,
            "mysql",
            "SELECT phone FROM users WHERE company = 'Union Bank'",
            ["phone"],
            [("13800138000",)],
        )

        self.assertIsNone(result.error)
        self.assertEqual(json.loads(content), [{"phone": "138****8000"}])

    def test_oracle_select_export_is_masked(self):
        result, content = self._export_with_phone_rule(
            OracleEngine,
            "oracle",
            "SELECT phone FROM customer",
            ["PHONE"],
            [("13800138000",)],
        )

        self.assertIsNone(result.error)
        self.assertEqual(json.loads(content), [{"PHONE": "138****8000"}])

    def test_iotdb_select_export_is_masked(self):
        """IoTDB 按来源列脱敏，别名和重复列也脱敏；没有配置规则的表和列保持原值。"""
        columns = ["id", "phone", "contact", "quota"]
        rows = [(1, "13800138000", "13800138000", None), (2, None, None, 1.5)]
        for table_name, phone in [
            ("customer", "138****8000"),
            ("other", "13800138000"),
        ]:
            with self.subTest(table_name=table_name), transaction.atomic():
                result, content = self._export_with_phone_rule(
                    IoTDBEngine,
                    "iotdb",
                    "SELECT id, phone, phone AS contact, quota FROM customer",
                    columns,
                    rows,
                    table_schema=self.workflow.db_name,
                    table_name=table_name,
                )

                self.assertIsNone(result.error)
                self.assertEqual(
                    json.loads(content),
                    [
                        dict(zip(columns, (1, phone, phone, None))),
                        dict(zip(columns, (2, None, None, 1.5))),
                    ],
                )
                transaction.set_rollback(True)

    def test_iotdb_wildcard_export_is_masked(self):
        result, content = self._export_with_phone_rule(
            IoTDBEngine,
            "iotdb",
            "SELECT * FROM customer",
            ["id", "phone"],
            [(1, "13800138000")],
        )

        self.assertIsNone(result.error)
        self.assertEqual(json.loads(content), [{"id": 1, "phone": "138****8000"}])

    def test_iotdb_export_is_blocked_when_result_cannot_be_masked(self):
        """无法确定脱敏列位置的查询，以及会返回标签值的 SHOW DEVICES，都不生成文件。"""
        for sql, message in [
            ("SELECT concat(phone, '') AS c FROM customer", "phone"),
            ("SHOW DEVICES FROM customer", "SELECT"),
        ]:
            with self.subTest(sql=sql), transaction.atomic():
                result, content = self._export_with_phone_rule(
                    IoTDBEngine, "iotdb", sql, ["c"], [("13800138000",)]
                )

                self.assertIsNone(content)
                self.assertIn(message, result.rows[0].errormessage)
                transaction.set_rollback(True)

    def test_duplicate_columns_are_all_masked_in_export(self):
        """同名列都要脱敏；JSON 里同名的键以最后一列为准，不能是明文。"""
        result, content = self._export_with_phone_rule(
            OracleEngine,
            "oracle",
            "SELECT phone, phone FROM customer",
            ["PHONE", "PHONE"],
            [("13800138000", "13800138000")],
        )

        self.assertIsNone(result.error)
        self.assertEqual(json.loads(content), [{"PHONE": "138****8000"}])

    @patch("sql.offlinedownload.get_engine")
    @patch("sql.offlinedownload.DynamicStorage")
    @patch("sql.offlinedownload.save_to_format_file")
    @patch("builtins.open", new_callable=mock_open)
    def test_execute_offline_download_skips_masking_when_disabled(
        self, mock_open_file, mock_save_format, mock_storage, mock_get_engine
    ):
        """
        测试execute_offline_download方法 - 未开启脱敏时不调用脱敏链路
        """
        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.error = None
        mock_result_set.column_list = ["id", "name"]
        mock_result_set.rows = [(1, "test1")]
        mock_result_set.affected_rows = 1
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        mock_save_format.return_value = "plain_file.csv"
        mock_storage.return_value = MagicMock()
        mock_open_file.return_value = MagicMock()

        result = OffLineDownLoad().execute_offline_download(self.workflow)

        self.assertEqual(result.error, None)
        mock_engine.query_masking.assert_not_called()

    def test_save_csv(self):
        """
        测试save_csv方法
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        temp_file.close()

        # 测试数据
        result = [(1, "test1"), (2, None)]
        columns = ["id", "name"]

        # 执行测试
        save_csv(temp_file.name, result, columns)

        # 验证结果
        with open(temp_file.name, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            rows = list(reader)
            self.assertEqual(rows[0], columns)
            self.assertEqual(rows[1], ["1", "test1"])
            self.assertEqual(rows[2], ["2", "null"])

        # 清理
        os.unlink(temp_file.name)

    def test_save_decimal_without_scientific_notation(self):
        """
        各种文本格式都按原小数位数导出 Decimal，不出现 0E-8
        """
        values = ["0.00000000", "0.00000012", "12345678901234567.89"]
        result = [tuple(Decimal(value) for value in values)]
        columns = ["a", "b", "c"]

        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "export")

            save_csv(path, result, columns)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(list(csv.reader(f))[1], values)

            save_xml(path, result, columns)
            cells = ET.parse(path).getroot().find("data/row")
            self.assertEqual([cell.text for cell in cells], values)

            save_sql(path, result, columns)
            with open(path) as f:
                self.assertIn(f"VALUES ({', '.join(values)});", f.read())

            path += ".xlsx"
            save_xlsx(path, result, columns)
            row = pd.read_excel(path, dtype=str).iloc[0]
            self.assertEqual(row.tolist(), values)

    def test_save_csv_special_chars(self):
        """
        测试save_csv方法处理特殊字符
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        temp_file.close()

        # 测试数据包含特殊字符
        result = [
            (1, "Normal, value"),
            (2, 'Value with "quotes"'),
            (3, "Line\nbreak"),
            (4, 'Comma, and quote"'),
        ]
        columns = ["id", "text"]

        # 执行测试
        save_csv(temp_file.name, result, columns)

        # 验证结果
        with open(temp_file.name, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertIn('"Normal, value"', content)
            self.assertIn('"Value with ""quotes"""', content)  # CSV标准转义
            self.assertIn('"Line\nbreak"', content)
            self.assertIn('"Comma, and quote"""', content)

        # 清理
        os.unlink(temp_file.name)

    def test_save_json(self):
        """
        测试save_json方法
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        temp_file.close()

        # 测试数据
        result = [(1, "test1"), (2, "2023-01-01T00:00:00")]
        columns = ["id", "name"]

        # 执行测试
        save_json(temp_file.name, result, columns)

        # 验证结果
        with open(temp_file.name, "r", encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(len(data), 2)
            self.assertEqual(data[0]["id"], 1)
            self.assertEqual(data[0]["name"], "test1")
            self.assertEqual(data[1]["id"], 2)
            self.assertEqual(data[1]["name"], "2023-01-01T00:00:00")

        # 清理
        os.unlink(temp_file.name)

    def test_save_xml(self):
        """
        测试save_xml方法
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        temp_file.close()

        # 测试数据
        result = [(1, "test1"), (2, datetime(2023, 1, 1))]
        columns = ["id", "name"]

        # 执行测试
        save_xml(temp_file.name, result, columns)

        # 验证结果
        tree = ET.parse(temp_file.name)
        root = tree.getroot()

        # 验证字段
        fields = root.find("fields")
        self.assertEqual(len(fields), 2)
        self.assertEqual(fields[0].text, "id")
        self.assertEqual(fields[1].text, "name")

        # 验证数据
        data = root.find("data")
        self.assertEqual(len(data), 2)
        row1 = data[0]
        self.assertEqual(row1.get("id"), "1")
        self.assertEqual(row1.find("column-1").text, "1")
        self.assertEqual(row1.find("column-2").text, "test1")

        row2 = data[1]
        self.assertEqual(row2.get("id"), "2")
        self.assertEqual(row2.find("column-1").text, "2")
        self.assertEqual(row2.find("column-2").text, "2023-01-01T00:00:00")

        # 清理
        os.unlink(temp_file.name)

    def test_save_xml_null_and_date_values(self):
        """
        测试save_xml方法处理NULL和date类型
        """
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        temp_file.close()

        result = [(None, date(2023, 1, 2))]
        columns = ["id", "created_at"]

        save_xml(temp_file.name, result, columns)

        tree = ET.parse(temp_file.name)
        row = tree.getroot().find("data")[0]
        self.assertEqual(row.find("column-1").text, "(null)")
        self.assertEqual(row.find("column-2").text, "2023-01-02")

        os.unlink(temp_file.name)

    def test_save_xlsx(self):
        """
        测试save_xlsx方法
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
        temp_file.close()

        # 测试数据
        result = [(1, "test1"), (2, "test2")]
        columns = ["id", "name"]

        # 执行测试
        save_xlsx(temp_file.name, result, columns)

        # 验证结果
        df = pd.read_excel(temp_file.name)
        self.assertEqual(len(df), 2)
        self.assertEqual(list(df.columns), columns)
        self.assertEqual(df.iloc[0]["id"], 1)
        self.assertEqual(df.iloc[0]["name"], "test1")
        self.assertEqual(df.iloc[1]["id"], 2)
        self.assertEqual(df.iloc[1]["name"], "test2")

        # 清理
        os.unlink(temp_file.name)

    def test_save_xlsx_null_like_values(self):
        """
        测试save_xlsx方法处理None和NULL字符串
        """
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
        temp_file.close()

        result = [(1, None), (2, "NULL"), (3, "value")]
        columns = ["id", "name"]

        save_xlsx(temp_file.name, result, columns)

        df = pd.read_excel(temp_file.name)
        self.assertTrue(pd.isna(df.iloc[0]["name"]))
        self.assertTrue(pd.isna(df.iloc[1]["name"]))
        self.assertEqual(df.iloc[2]["name"], "value")

        os.unlink(temp_file.name)

    @patch("sql.offlinedownload.pd.DataFrame")
    def test_save_xlsx_large_file(self, mock_dataframe):
        """
        测试save_xlsx方法处理超过Excel行数限制的情况
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
        temp_file.close()

        # 模拟pd.DataFrame.to_excel抛出异常
        mock_dataframe.return_value.to_excel.side_effect = ValueError(
            "Excel max rows exceeded"
        )

        # 测试数据（不需要实际生成大量数据）
        result = [(1, "test1")]
        columns = ["id", "name"]

        # 执行测试并验证异常
        with self.assertRaises(ValueError) as context:
            save_xlsx(temp_file.name, result, columns)
        self.assertIn("Excel最大支持行数为1048576,已超出!", str(context.exception))

        # 清理
        os.unlink(temp_file.name)

    def test_save_sql(self):
        """
        测试save_sql方法
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".sql")
        temp_file.close()

        # 测试数据
        result = [(1, "test1"), (2, datetime(2023, 1, 1))]
        columns = ["id", "name"]

        # 执行测试
        save_sql(temp_file.name, result, columns)

        # 验证结果
        with open(temp_file.name, "r") as f:
            content = f.read()
            self.assertIn(
                "INSERT INTO your_table_name (id, name) VALUES (1, 'test1');", content
            )
            self.assertIn(
                "INSERT INTO your_table_name (id, name) VALUES (2, '2023-01-01 00:00:00');",
                content,
            )

        # 清理
        os.unlink(temp_file.name)

    def test_save_sql_special_values(self):
        """
        测试save_sql方法处理特殊值
        """

        # 创建临时文件
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".sql")
        temp_file.close()

        # 测试数据
        result = [(1, None), (2, ""), (3, "O'Reilly"), (4, "Special;value")]
        columns = ["id", "name"]

        # 执行测试
        save_sql(temp_file.name, result, columns)

        # 验证结果
        with open(temp_file.name, "r") as f:
            content = f.read()
            self.assertIn("(1, NULL);", content)
            self.assertIn("(2, '');", content)
            self.assertIn("(3, 'O''Reilly');", content)  # 单引号转义
            self.assertIn("(4, 'Special;value');", content)

        # 清理
        os.unlink(temp_file.name)

    def test_save_sql_without_columns(self):
        """
        测试save_sql方法处理无列名场景
        """
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".sql")
        temp_file.close()

        save_sql(temp_file.name, [(1, "test")], [])

        with open(temp_file.name, "r") as f:
            content = f.read()
            self.assertEqual(content, "(1, 'test');\n")

        os.unlink(temp_file.name)

    def test_save_to_format_file(self):
        """
        测试save_to_format_file方法
        """

        # 创建临时目录
        temp_dir = tempfile.mkdtemp()

        # 测试数据
        result = [(1, "test1"), (2, "test2")]
        columns = ["id", "name"]

        # 测试CSV格式
        csv_file_name = save_to_format_file(
            "csv", result, self.workflow, columns, temp_dir
        )
        self.assertTrue(csv_file_name.endswith(".zip"))
        # 验证ZIP文件包含CSV
        zip_file_path = os.path.join(temp_dir, csv_file_name)
        with zipfile.ZipFile(zip_file_path, "r") as zipf:
            file_list = zipf.namelist()
            self.assertEqual(len(file_list), 1)
            self.assertTrue(file_list[0].endswith(".csv"))

        # 清理
        shutil.rmtree(temp_dir)

    def test_save_to_format_file_supported_formats(self):
        """
        测试save_to_format_file方法 - 支持的所有格式分派
        """
        temp_dir = tempfile.mkdtemp()
        result = [(1, "test1"), (2, "test2")]
        columns = ["id", "name"]

        try:
            for format_type in ["json", "xml", "xlsx", "sql"]:
                zip_file_name = save_to_format_file(
                    format_type, result, self.workflow, columns, temp_dir
                )
                self.assertTrue(zip_file_name.endswith(".zip"))
                with zipfile.ZipFile(
                    os.path.join(temp_dir, zip_file_name), "r"
                ) as zipf:
                    file_list = zipf.namelist()
                    self.assertEqual(len(file_list), 1)
                    self.assertTrue(file_list[0].endswith(f".{format_type}"))
        finally:
            shutil.rmtree(temp_dir)

    def test_save_to_format_file_unsupported(self):
        """
        测试save_to_format_file方法 - 不支持的格式
        """
        # 创建临时目录
        temp_dir = tempfile.mkdtemp()

        # 测试数据
        result = [(1, "test1"), (2, "test2")]
        columns = ["id", "name"]

        # 测试不支持的格式
        with self.assertRaises(ValueError) as context:
            save_to_format_file(
                "invalid_format", result, self.workflow, columns, temp_dir
            )

        self.assertIn("Unsupported format type: invalid_format", str(context.exception))

        # 清理
        shutil.rmtree(temp_dir)

    @patch("sql.offlinedownload.get_engine")
    def test_execute_offline_download_empty_result(self, mock_get_engine):
        """
        测试execute_offline_download方法处理空结果集
        """

        # 模拟依赖
        mock_engine = MagicMock()
        mock_result_set = MagicMock()
        mock_result_set.error = None
        mock_result_set.column_list = ["id", "name"]
        mock_result_set.rows = []
        mock_result_set.affected_rows = 0
        mock_engine.query.return_value = mock_result_set
        mock_get_engine.return_value = mock_engine

        # 执行测试
        offline_download = OffLineDownLoad()
        result = offline_download.execute_offline_download(self.workflow)

        # 验证结果
        self.assertEqual(result.error, None)
        self.assertEqual(result.rows[0].stagestatus, "执行正常")
        self.assertIn("保存文件", result.rows[0].errormessage)

    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_error(self, mock_storage):
        """
        测试文件下载时的错误处理
        """

        # 清除已有的审计日志
        AuditEntry.objects.all().delete()

        # 配置mock
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.return_value = False  # 文件不存在

        # 创建请求对象
        self.workflow.file_name = "missing.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "GET"
        request.user = self.superuser

        # 执行测试
        response = offline_file_download(request)

        # 验证响应
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["error"], "文件不存在")

        # 验证审计日志
        audit_entry = AuditEntry.objects.last()
        self.assertIsNotNone(audit_entry)
        self.assertEqual(audit_entry.action, "离线下载")
        self.assertIn(
            f"工单id：{self.workflow.id}，文件：missing.zip，error:文件不存在",
            audit_entry.extra_info,
        )
        self.assertEqual(audit_entry.user_id, self.superuser.id)

    @patch("django.http.response.signals.request_finished.send")
    def test_storage_file_response_close_closes_storage(self, mock_request_finished):
        """
        测试StorageFileResponse关闭时同步关闭storage
        """
        storage = MagicMock()
        response = StorageFileResponse(BytesIO(b"data"), storage=storage)

        response.close()

        storage.close.assert_called_once()
        mock_request_finished.assert_called_once()

    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_local_success(self, mock_storage):
        """
        测试本地文件下载成功
        """
        AuditEntry.objects.all().delete()
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.return_value = True
        mock_storage_instance.open.return_value = BytesIO(b"zip-data")
        mock_storage_instance.size.return_value = 8

        self.workflow.file_name = "export.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "GET"
        request.user = self.superuser

        response = offline_file_download(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="export.zip"'
        )
        self.assertEqual(response["Content-Length"], "8")
        self.assertEqual(response["Content-Encoding"], "identity")
        mock_storage_instance.open.assert_called_once_with("export.zip", "rb")
        self.assertEqual(AuditEntry.objects.count(), 1)

    @patch("sql.offlinedownload.SysConfig")
    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_cloud_success(self, mock_storage, mock_sys_config):
        """
        测试云对象存储下载成功返回重定向信息
        """
        AuditEntry.objects.all().delete()
        mock_sys_config.return_value.get.return_value = "s3c"
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.return_value = True
        mock_storage_instance.url.return_value = "https://example.com/export.zip"

        self.workflow.file_name = "export.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "GET"
        request.user = self.superuser

        response = offline_file_download(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content),
            {"type": "redirect", "url": "https://example.com/export.zip"},
        )
        mock_storage_instance.url.assert_called_once_with("export.zip")
        self.assertEqual(AuditEntry.objects.count(), 1)

    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_local_open_exception(self, mock_storage):
        """
        测试本地文件打开异常
        """
        AuditEntry.objects.all().delete()
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.return_value = True
        mock_storage_instance.open.side_effect = Exception("open failed")

        self.workflow.file_name = "export.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "GET"
        request.user = self.superuser

        response = offline_file_download(request)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            json.loads(response.content)["error"], "文件下载失败：请联系管理员。"
        )
        self.assertIn("open failed", AuditEntry.objects.last().extra_info)

    @patch("sql.offlinedownload.SysConfig")
    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_cloud_url_exception(
        self, mock_storage, mock_sys_config
    ):
        """
        测试云对象存储生成URL异常
        """
        AuditEntry.objects.all().delete()
        mock_sys_config.return_value.get.return_value = "azure"
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.return_value = True
        mock_storage_instance.url.side_effect = Exception("url failed")

        self.workflow.file_name = "export.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "GET"
        request.user = self.superuser

        response = offline_file_download(request)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            json.loads(response.content)["error"], "文件下载失败：请联系管理员。"
        )
        self.assertIn("url failed", AuditEntry.objects.last().extra_info)

    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_outer_exception(self, mock_storage):
        """
        测试文件下载外层异常处理
        """
        AuditEntry.objects.all().delete()
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.side_effect = Exception("exists failed")

        self.workflow.file_name = "export.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "GET"
        request.user = self.superuser

        response = offline_file_download(request)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            json.loads(response.content)["error"], "内部错误，请联系管理员。"
        )
        self.assertIn("exists failed", AuditEntry.objects.last().extra_info)

    @patch("sql.offlinedownload.DynamicStorage")
    def test_offline_file_download_head_skips_audit(self, mock_storage):
        """
        测试HEAD请求不记录审计日志
        """
        AuditEntry.objects.all().delete()
        mock_storage_instance = MagicMock()
        mock_storage.return_value = mock_storage_instance
        mock_storage_instance.exists.return_value = False

        self.workflow.file_name = "missing.zip"
        self.workflow.save()
        request = HttpRequest()
        request.GET = {"workflow_id": str(self.workflow.id)}
        request.method = "HEAD"
        request.user = self.superuser

        response = offline_file_download(request)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(AuditEntry.objects.count(), 0)


class TestOfflineFileDownloadPermission(TestCase):
    """离线下载与工单详情使用相同的查看权限"""

    def setUp(self):
        self.group = ResourceGroup.objects.create(group_name="download_group")
        self.other_group = ResourceGroup.objects.create(group_name="other_group")
        self.submitter = self.create_user("submitter", self.group)
        instance = Instance.objects.create(
            instance_name="download_instance", type="master", db_type="mysql"
        )
        self.workflow = SqlWorkflow.objects.create(
            workflow_name="download_workflow",
            group_id=self.group.group_id,
            group_name=self.group.group_name,
            engineer=self.submitter.username,
            engineer_display="submitter",
            audit_auth_groups="",
            status="workflow_finish",
            is_backup=False,
            instance=instance,
            db_name="test_db",
            syntax_type=3,
            is_offline_export=1,
            export_format="csv",
            file_name="export.zip",
        )
        patcher = patch("sql.offlinedownload.DynamicStorage")
        self.storage = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.storage.exists.return_value = True
        self.storage.open.side_effect = lambda *args: BytesIO(b"zip-data")
        self.storage.size.return_value = 8
        self.storage.url.return_value = "https://example.com/export.zip"

    @staticmethod
    def create_user(username, group, *codenames):
        user = User.objects.create(username=username, display=username)
        user.resource_group.add(group)
        user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        return user

    def download(self, user, method="get", storage_type="local"):
        Config.objects.update_or_create(
            item="storage_type", defaults={"value": storage_type}
        )
        self.client.force_login(user)
        return getattr(self.client, method)(
            "/downloadfile/",
            {"workflow_id": self.workflow.id, "file_name": self.workflow.file_name},
        )

    def test_users_who_can_view_the_workflow_can_download(self):
        users = [
            self.submitter,
            self.create_user("reviewer", self.group, "sql_review"),
            self.create_user("executor", self.group, "sql_execute_for_resource_group"),
            User.objects.create(username="admin", display="admin", is_superuser=True),
        ]
        for user in users:
            with self.subTest(user=user.username):
                response = self.download(user)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(b"".join(response.streaming_content), b"zip-data")

    def test_users_who_cannot_view_the_workflow_cannot_download(self):
        users = [
            self.create_user("same_group", self.group, "offline_download"),
            self.create_user("other_group", self.other_group, "offline_download"),
            self.create_user("other_reviewer", self.other_group, "sql_review"),
            # 审计员能在列表中看到工单，但不能查看工单详情
            self.create_user("auditor", self.group, "audit_user"),
            self.create_user(
                "other_executor", self.other_group, "sql_execute_for_resource_group"
            ),
        ]
        for user in users:
            for method in ["get", "head"]:
                for storage_type in ["local", "s3c"]:
                    with self.subTest(
                        user=user.username, method=method, storage_type=storage_type
                    ):
                        response = self.download(user, method, storage_type)
                        self.assertEqual(response.status_code, 403)
        self.storage.open.assert_not_called()
        self.storage.url.assert_not_called()

    def test_denied_response_does_not_reveal_whether_a_file_exists(self):
        self.workflow.file_name = ""
        self.workflow.save()
        user = self.create_user("other_group", self.other_group)
        response = self.download(user)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "权限错误，您没有权限查看该数据！")

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get("/downloadfile/", {"workflow_id": self.workflow.id})
        self.assertRedirects(response, "/login/", fetch_redirect_response=False)
        self.storage.open.assert_not_called()
