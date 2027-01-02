import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import oracledb
import sqlparse
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase

from common.config import SysConfig
from common.utils.const import WorkflowAction, WorkflowStatus, WorkflowType
from sql.engines.models import ResultSet, ReviewResult, ReviewSet
from sql.engines.oracle import OracleEngine
from sql.models import (
    Instance,
    InstanceTag,
    SqlWorkflow,
    SqlWorkflowContent,
    Users,
    WorkflowAuditSetting,
)
from sql.utils import execute_sql
from sql.utils.workflow_audit import AuditV2


class TestOracleLogMinerBackup(SimpleTestCase):
    # LOB、XML 内部操作和不支持的变更不能还原，须随 DML 一起读出才能提示回滚不可用。
    SCN_CHANGES = "operation_code in (1, 2, 3, 10, 11, 29, 68, 70, 71, 255)"

    def setUp(self):
        self.engine = OracleEngine()
        self.cursor = MagicMock()
        self.cursor.connection.version = "11.2.0.3.0"
        self.cursor.fetchone.return_value = ("NO", "DISABLED")
        self.backup_conn = MagicMock()
        self.backup_cursor = self.backup_conn.cursor.return_value
        self.backup_connection = patch.object(
            self.engine, "get_backup_connection", return_value=self.backup_conn
        )
        self.backup_connection.start()
        self.addCleanup(self.backup_connection.stop)

    def backup(self, syntax_type, sql="update notes set flag=1", affected_rows=0):
        return self.engine.backup(
            SimpleNamespace(id=7, syntax_type=syntax_type),
            self.cursor,
            datetime(2026, 1, 1, 10),
            datetime(2026, 1, 1, 10, 0, 5),
            execute_rows=[ReviewResult(sql=sql, affected_rows=affected_rows)],
        )

    def test_11g_assembles_fragments_and_stores_each_change_in_reverse_order(self):
        for sql in ("update notes set flag=1", "delete from notes"):
            with self.subTest(sql=sql):
                self.cursor.reset_mock()
                self.backup_conn.reset_mock()
                self.cursor.__iter__.return_value = [
                    ("update notes ", "update notes ", 1, 0, 3, "A", 1),
                    ("set text = '甲&乙';", "set text = '旧值';", 0, 0, 3, "A", 1),
                    (
                        "delete from notes;",
                        "insert into notes values (1);",
                        0,
                        0,
                        2,
                        "B",
                        1,
                    ),
                ]
                self.assertTrue(self.backup(2, sql))
                self.assertIn(
                    "sql_redo, sql_undo, csf, status",
                    self.cursor.execute.call_args_list[1].args[0],
                )
                self.assertIn("end_logmnr", self.cursor.execute.call_args.args[0])
                self.backup_cursor.executemany.assert_called_once()
                self.assertEqual(
                    self.backup_cursor.executemany.call_args.args[1],
                    [
                        ("delete from notes;", "insert into notes values (1);", 7),
                        (
                            "update notes set text = '甲&乙';",
                            "update notes set text = '旧值';",
                            7,
                        ),
                    ],
                )
                self.backup_conn.commit.assert_called_once()

    def test_11g_discards_incomplete_results_and_ends_logminer(self):
        for invalid_row in [
            (None, None, 0, 1291, 34, None, None),
            ("unsupported", "undo", 0, 2, 3, "B", 1),
            ("fragment", None, 1, 0, 3, "A", 1),
            ("update", None, 0, 0, 3, "B", 1),
            ("update", "/* No SQL_UNDO for temporary tables */", 0, 0, 3, "B", 1),
        ]:
            with self.subTest(invalid_row=invalid_row):
                self.cursor.__iter__.return_value = [
                    ("redo", "undo", 0, 0, 3, "A", 1),
                    invalid_row,
                ]
                self.assertFalse(self.backup(2))
                self.assertIn("end_logmnr", self.cursor.execute.call_args.args[0])
                self.backup_cursor.executemany.assert_not_called()
                self.backup_conn.commit.assert_not_called()

    def test_11g_rejects_fragments_from_different_changes(self):
        # 即使后面还有完整记录，也不能用它补齐前一条缺失的续片。
        for rs_id, ssn in (("B", 1), ("A", 2)):
            with self.subTest(rs_id=rs_id, ssn=ssn):
                self.cursor.__iter__.return_value = [
                    ("update ", "update ", 1, 0, 3, "A", 1),
                    ("redo", "undo", 0, 0, 3, rs_id, ssn),
                ]
                self.assertFalse(self.backup(2, affected_rows=2))
                self.backup_cursor.executemany.assert_not_called()

    def test_11g_zero_affected_rows_allow_empty_rollback(self):
        self.cursor.__iter__.return_value = []
        self.assertTrue(self.backup(2, affected_rows=0))
        self.backup_cursor.executemany.assert_not_called()

    def test_11g_changed_rows_require_dml_undo(self):
        # 即使读到提交记录，也不能替代实际变更对应的回滚 SQL。
        for records in ([], [("commit;", None, 0, 0, 7, "B", 1)]):
            with self.subTest(records=records):
                self.cursor.__iter__.return_value = records
                self.assertFalse(self.backup(2, affected_rows=1))
                self.backup_cursor.executemany.assert_not_called()

    def test_11g_non_dml_uses_original_backup_query(self):
        for syntax_type, sql in [
            (1, "alter table notes add flag number"),
            (2, "begin null; end;"),
        ]:
            with self.subTest(sql=sql):
                self.cursor.reset_mock()
                self.assertTrue(self.backup(syntax_type, sql))
                self.assertIn("xmlagg", self.cursor.execute.call_args_list[1].args[0])
                self.backup_cursor.executemany.assert_not_called()

    def test_other_versions_use_original_backup_query(self):
        for version in ("12.2.0.1.0", "18.0.0.0.0"):
            with self.subTest(version=version):
                self.cursor.reset_mock()
                self.cursor.connection.version = version
                self.assertTrue(self.backup(2))
                self.assertIn("xmlagg", self.cursor.execute.call_args_list[1].args[0])
                self.backup_cursor.executemany.assert_not_called()

    def run_scn_workflow(
        self,
        version="19.29.0.0.0",
        *,
        start=(420, "YES", 0),
        affected_rows=1,
        is_backup=True,
        sql="update notes set flag=1",
        table=("NO", "DISABLED"),
    ):
        self.cursor.reset_mock()
        self.backup_conn.reset_mock()
        self.cursor.fetchone.side_effect = [start, (435,), table]

        review = ReviewResult(
            sql=sql, stmt_type="SQL", object_owner="", object_type="", object_name=""
        )
        content = SimpleNamespace(
            sql_content=sql, review_content=ReviewSet(rows=[review]).json()
        )
        workflow = SimpleNamespace(
            id=7,
            db_name="APP",
            syntax_type=2,
            is_backup=is_backup,
            sqlworkflowcontent=content,
        )
        conn = self.cursor.connection
        conn.version = version
        conn.cursor.return_value = self.cursor
        self.cursor.rowcount = affected_rows
        with patch.object(self.engine, "get_connection", return_value=conn):
            result = self.engine.execute_workflow(workflow)
        self.assertIsNone(result.error)
        self.assertEqual(result.rows[0].stagestatus, "Execute Successfully")
        conn.commit.assert_called_once()
        content.execute_result = result.json()
        return workflow, result.rows[0]

    def assert_rollback_blocked(self, **kwargs):
        workflow, row = self.run_scn_workflow(**kwargs)
        self.assertTrue(row.oracle_rollback_unavailable)
        self.backup_conn.commit.assert_not_called()
        with self.assertRaisesRegex(ValueError, "回滚不可用"):
            self.engine.get_rollback(workflow)

    def test_19c_and_later_mine_committed_dml_by_scn(self):
        for version, container in (
            ("19.29.0.0.0", 0),
            ("21.0.0.0.0", 1),
            ("23.0.0.0.0", 1),
        ):
            with self.subTest(version=version):
                self.cursor.fetchall.return_value = [
                    ("archive.log", 0),
                    ("online.log", 1),
                ]
                self.cursor.__iter__.return_value = [
                    ("first", "undo", 0, 0, 3, "A", 1, b"X1", "R1", "APP", "NOTES"),
                    (
                        "second",
                        "undo '<&",
                        1,
                        0,
                        3,
                        "B",
                        1,
                        b"X1",
                        "R2",
                        "APP",
                        "NOTES",
                    ),
                    (None, "乙';", 0, 0, 3, "B", 1, b"X1", "R3", "APP", "NOTES"),
                ]
                _, row = self.run_scn_workflow(
                    version, start=(420, "YES", container), affected_rows=2
                )
                self.assertFalse(getattr(row, "oracle_rollback_unavailable", False))
                logs, first, second, start, read, table, end = (
                    self.cursor.execute.call_args_list[-7:]
                )
                self.assertIn("sys.v_$archived_log", logs.args[0])
                self.assertIn("sys.v_$logfile", logs.args[0])
                self.assertIn("next_change# > :end_scn", logs.args[0])
                self.assertIn(".NEW", first.args[0])
                self.assertIn(".ADDFILE", second.args[0])
                self.assertEqual(start.args[1], {"start_scn": 420, "end_scn": 435})
                self.assertIn("committed_data_only", start.args[0])
                self.assertIn("operation_code = 34", read.args[0])
                self.assertIn(self.SCN_CHANGES, read.args[0])
                self.assertIn("xid", read.args[0])
                self.assertIn("thread#", read.args[0])
                self.assertNotIn("thread# = 0", read.args[0])
                self.assertIn("src_con_id", read.args[0])
                self.assertIn("'AUDSYS'", read.args[0])
                # 同一张表只查一次，且不需要额外授权的视图。
                self.assertIn("from all_tables", table.args[0])
                self.assertEqual(table.args[1], {"owner": "APP", "table_name": "NOTES"})
                self.assertIn("end_logmnr", end.args[0])
                self.assertEqual(
                    self.backup_cursor.executemany.call_args.args[1],
                    [("second", "undo '<&乙';", 7), ("first", "undo", 7)],
                )
                self.backup_conn.commit.assert_called_once()

    def test_19c_unavailable_backup_does_not_change_execution_status(self):
        for start in [(420, "NO", 0), (420, "YES", 3), RuntimeError("no privilege")]:
            with self.subTest(start=start):
                self.assert_rollback_blocked(start=start)
                self.engine.get_backup_connection.assert_not_called()

    def test_19c_incomplete_rollback_blocks_download(self):
        valid = ("redo", "undo", 0, 0, 3, "B", 1, b"X1", "R4", "APP", "NOTES")
        for records in [
            [],
            [valid, (None, None, 0, 0, 34, None, None, None, None)],
            [valid, ("redo", None, 0, 0, 3, "C", 1, b"X1", "R5", "APP", "NOTES")],
            [
                valid,
                (
                    "redo",
                    "/* No SQL_UNDO for temporary tables */",
                    0,
                    0,
                    3,
                    "C",
                    1,
                    b"X1",
                    "R0",
                    "APP",
                    "NOTES",
                ),
            ],
            [("fragment", None, 1, 0, 3, "A", 1, b"X1", "R6", "APP", "NOTES"), valid],
            [valid, ("fragment", None, 1, 0, 3, "C", 1, b"X1", "R7", "APP", "NOTES")],
            [
                valid,
                ("unsupported", "undo", 0, 2, 3, "C", 1, b"X1", "R8", "APP", "NOTES"),
            ],
            [valid, (None, None, 0, 2, 255, "C", 1, b"X2", "R9", "APP", "NOTES")],
            [valid, (None, None, 0, 0, 68, "C", 1, b"X2", "R10", "APP", "NOTES")],
            # 先变更后删除同一行，更早的回滚 SQL 会按旧 ROWID 找不到该行。
            [
                ("redo", "undo", 0, 0, 3, "A", 1, b"X1", "SAME", "APP", "NOTES"),
                ("redo", "undo", 0, 0, 2, "B", 1, b"X2", "SAME", "APP", "NOTES"),
            ],
            [
                ("redo", "undo", 0, 0, 1, "A", 1, b"X1", "SAME", "APP", "NOTES"),
                ("redo", "undo", 0, 0, 2, "B", 1, b"X2", "SAME", "APP", "NOTES"),
            ],
            [valid, (None, None, 0, 0, 11, "C", 1, b"X2", "R11", "APP", "NOTES")],
            # DBMS_LOB.ERASE
            [valid, (None, None, 0, 0, 29, "C", 1, b"X2", "R12", "APP", "NOTES")],
        ]:
            with self.subTest(records=records):
                self.cursor.fetchall.return_value = [("online.log", 1)]
                self.cursor.__iter__.return_value = records
                self.assert_rollback_blocked()
                self.assertIn("end_logmnr", self.cursor.execute.call_args.args[0])
                self.backup_cursor.executemany.assert_not_called()

    def test_19c_partition_row_movement_blocks_update_rollback(self):
        self.cursor.fetchall.return_value = [("online.log", 1)]
        for operation_code, table, blocked in [
            (3, ("YES", "ENABLED"), True),
            (3, None, True),
            (1, None, True),
            (3, ("YES", "DISABLED"), False),
            (3, ("NO", "ENABLED"), False),
            # 新增和删除不会让行移动。
            (1, ("YES", "ENABLED"), False),
            (2, ("YES", "ENABLED"), False),
        ]:
            with self.subTest(operation_code=operation_code, table=table):
                self.cursor.__iter__.return_value = [
                    ("redo", "undo", 0, 0, operation_code, "A", 1, b"X1", "R1")
                    + ("APP", "NOTES")
                ]
                if blocked:
                    self.assert_rollback_blocked(table=table)
                    self.backup_cursor.executemany.assert_not_called()
                else:
                    _, row = self.run_scn_workflow(table=table)
                    self.assertFalse(getattr(row, "oracle_rollback_unavailable", False))
                    self.backup_cursor.executemany.assert_called_once()

    def test_19c_missing_last_log_blocks_download_before_registration(self):
        for files in ([], [("archive.log", 0)]):
            with self.subTest(files=files):
                self.cursor.fetchall.return_value = files
                self.assert_rollback_blocked()
                self.assertIn("select filename", self.cursor.execute.call_args.args[0])

    def test_19c_missing_transaction_blocks_partial_rollback(self):
        # 两条语句分别提交，即使第一笔有两条回滚，也不能替代缺失的第二笔。
        self.cursor.connection.version = "19.29.0.0.0"
        self.cursor.fetchall.return_value = [("online.log", 1)]
        self.cursor.__iter__.return_value = [
            ("redo1", "undo1", 0, 0, 3, "A", 1, b"X1", "R12", "APP", "NOTES"),
            ("redo2", "undo2", 0, 0, 3, "B", 1, b"X1", "R13", "APP", "NOTES"),
        ]
        ok = self.engine.backup(
            SimpleNamespace(id=7, syntax_type=2),
            self.cursor,
            None,
            None,
            execute_rows=[
                ReviewResult(sql="update notes set flag=1", affected_rows=2),
                ReviewResult(sql="delete from docs", affected_rows=1),
            ],
            scns={"start_scn": 420, "end_scn": 435},
        )
        self.assertFalse(ok)
        self.backup_cursor.executemany.assert_not_called()

    def test_19c_leading_comments_keep_dml_checks(self):
        self.cursor.fetchall.return_value = [("online.log", 1)]
        for prefix in ("/*+ work */ ", "--+ task\n"):
            with self.subTest(prefix=prefix):
                sql = prefix + "update notes set flag=1"
                self.assert_rollback_blocked(sql=sql)
                self.cursor.execute.assert_any_call(sql)
                self.assertIn("csf", self.cursor.execute.call_args_list[-2].args[0])

    def test_19c_zero_affected_rows_allow_empty_rollback(self):
        self.cursor.fetchall.return_value = [("online.log", 1)]
        _, row = self.run_scn_workflow(affected_rows=0)
        self.assertFalse(getattr(row, "oracle_rollback_unavailable", False))
        self.backup_cursor.executemany.assert_not_called()

    def test_19c_releases_registered_files_on_error(self):
        self.cursor.fetchall.return_value = [("first.log", 0), ("second.log", 1)]
        # 分别在追加第二个日志、启动挖掘和读取结果时模拟失败。
        for step in (".ADDFILE", "start_logmnr", "logmnr_contents"):
            with self.subTest(step=step):

                def fail(sql, *args, **kwargs):
                    if step in sql:
                        raise RuntimeError(step)

                self.cursor.execute.side_effect = fail
                self.assert_rollback_blocked()
                self.assertIn("end_logmnr", self.cursor.execute.call_args.args[0])
                self.backup_cursor.executemany.assert_not_called()

    def test_19c_backup_write_failure_blocks_download(self):
        self.cursor.fetchall.return_value = [("online.log", 1)]
        self.cursor.__iter__.return_value = [
            ("redo", "undo", 0, 0, 3, "A", 1, b"X1", "R14", "APP", "NOTES")
        ]
        self.backup_cursor.executemany.side_effect = RuntimeError("write failed")
        self.assert_rollback_blocked()
        self.backup_cursor.executemany.assert_called_once()

    def test_19c_no_backup_skips_scn(self):
        self.run_scn_workflow(is_backup=False)
        self.assertIn("sysdate", self.cursor.execute.call_args_list[1].args[0])
        self.engine.get_backup_connection.assert_not_called()

    def test_11g_gap_blocks_download_without_changing_execution_status(self):
        self.check_mixed_workflow_gap()

    def test_19c_mixed_workflow_keeps_xml_and_blocks_incomplete_download(self):
        self.cursor.connection.version = "19.29.0.0.0"
        self.cursor.fetchone.side_effect = [(420, "YES", 0), (435,)]
        self.check_mixed_workflow_gap(log_files=[("online.log", 1)])
        precheck = self.cursor.execute.call_args_list[-3].args[0]
        self.assertIn(self.SCN_CHANGES, precheck)
        self.assertIn("thread# = 0 and operation_code = 29", precheck)
        self.assertIn("operation_code = 9", precheck)
        self.assertIn("operation_code = 5", precheck)
        self.assertIn("regexp_like(sql_redo", precheck)
        query = self.cursor.execute.call_args_list[-2].args[0]
        self.assertIn("xmlagg", query)
        self.assertIn("src_con_id", query)
        self.assertNotIn("thread# = 0", query)
        self.backup_cursor.executemany.assert_not_called()

    def test_19c_mixed_workflow_blocks_irreversible_changes(self):
        ddl = ReviewResult(sql="create table docs (id number)")
        dml = ReviewResult(sql="update notes set flag=1", affected_rows=1)
        disable = ReviewResult(sql="alter table notes disable  row movement")
        literal = ReviewResult(sql="update notes set memo='disable row movement'")
        other = ReviewResult(sql="alter table docs disable row movement")
        update = (3, 0, "A", "APP", "NOTES", b"X1", 1)
        disable_log = (5, 0, None, "APP", "NOTES", b"X1", 1)
        other_log = (5, 0, None, "APP", "DOCS", b"X1", 1)
        locator = (9, 0, "B", "APP", "NOTES", b"X2", 1)
        erase = (29, 0, "B", "APP", "NOTES", b"X2", 0)
        disabled = ("YES", "DISABLED")
        plain, moving = ("NO", "DISABLED"), ("YES", "ENABLED")
        self.cursor.connection.version = "19.29.0.0.0"
        for rows, changes, table, expected in [
            ([dml, ddl], [(3, 0, "A"), (1, 0, "B")], plain, True),
            ([dml, ddl], [(3, 0, "A"), (10, 0, "B")], plain, False),
            ([dml, ddl], [(3, 0, "A"), (29, 0, "B")], plain, False),
            # 19.29 的擦除日志可能记录为线程 0，只匹配本线程同一事务、同一张表的定位记录。
            ([dml, ddl], [update, locator, erase], plain, False),
            ([dml, ddl], [erase, locator], plain, False),
            ([dml, ddl], [update, locator], plain, True),
            ([dml, ddl], [update, erase], plain, True),
            ([dml, ddl], [locator, (*erase[:5], b"X3", 0)], plain, True),
            ([dml, ddl], [locator, (*erase[:4], "DOCS", b"X2", 0)], plain, True),
            ([dml, ddl], [(3, 2, "A")], plain, False),
            ([dml, ddl], [(3, 0, "A"), (2, 0, "A")], plain, False),
            ([dml, ddl], [(2, 0, "A"), (1, 0, "A")], plain, True),
            ([dml, ddl], [(3, 0, "A")], moving, False),
            ([dml, ddl], [(1, 0, "A")], moving, True),
            # 只拦截同一张表先更新、再关闭行移动的情况。
            ([dml, disable], [update, disable_log], disabled, False),
            ([disable, dml], [disable_log, update], disabled, True),
            ([ddl, literal], [update], plain, True),
            ([dml, other], [update, other_log], disabled, True),
            ([dml, disable], [(1, 0, "A"), disable_log], disabled, True),
            # 索引组织表的行共用同一个占位 ROWID，回滚 SQL 按主键定位。
            (
                [dml, ddl],
                [(3, 0, "AAASPz" + "A" * 12), (2, 0, "AAASPz" + "A" * 12)],
                plain,
                True,
            ),
            ([ddl], [(255, 0, "A")], plain, True),
        ]:
            with self.subTest(sql=rows[-1].sql, changes=changes, table=table):
                self.cursor.fetchone.return_value = table
                self.cursor.fetchall.side_effect = [[("online.log", 1)], []]
                self.cursor.__iter__.return_value = [
                    (*change, "APP", "NOTES", b"X1", 1) if len(change) == 3 else change
                    for change in changes
                ]
                ok = self.engine.backup(
                    SimpleNamespace(id=7, syntax_type=1),
                    self.cursor,
                    None,
                    None,
                    execute_rows=rows,
                    scns={"start_scn": 420, "end_scn": 435},
                )
                self.assertEqual(ok, expected)
                self.assertIn("end_logmnr", self.cursor.execute.call_args.args[0])

    def check_mixed_workflow_gap(self, log_files=None):
        # 表定义已在 LogMiner 启动前写入，遇到缺口时仍需禁止下载。
        ddl = "alter table notes add flag number"
        dml = "update notes set flag=1"
        review = ReviewSet(
            rows=[
                ReviewResult(
                    sql=sql,
                    stmt_type="SQL",
                    object_owner="",
                    object_type="",
                    object_name="",
                )
                for sql in (ddl, dml)
            ]
        )
        content = SimpleNamespace(
            sql_content=f"{ddl}; {dml}", review_content=review.json()
        )
        workflow = SimpleNamespace(
            id=7,
            db_name="APP",
            syntax_type=1,
            is_backup=True,
            sqlworkflowcontent=content,
        )
        self.cursor.connection.cursor.return_value = self.cursor
        self.cursor.rowcount = 1
        self.cursor.fetchall.side_effect = [
            [('CREATE TABLE "APP"."NOTES" ("ID" NUMBER)',)],
            [],
            *([log_files] if log_files else []),
            [(dml, "undo", 0), (None, None, 1)],
        ]
        with patch.object(
            self.engine, "get_connection", return_value=self.cursor.connection
        ):
            result = self.engine.execute_workflow(workflow)
        self.assertIsNone(result.error)
        self.assertIsNone(result.warning)
        self.assertTrue(
            all(row.stagestatus == "Execute Successfully" for row in result.rows)
        )
        self.assertEqual(result.rows[0].errormessage, "回滚不可用：备份不完整")
        content.execute_result = result.json()
        with self.assertRaisesRegex(ValueError, "回滚不可用"):
            self.engine.get_rollback(workflow)
        self.backup_cursor.fetchall.assert_not_called()

        # 历史工单没有失败标记，继续按原逻辑读取。
        content.execute_result = "[{}]"
        self.backup_cursor.fetchall.return_value = [("redo", "undo")]
        self.assertEqual(self.engine.get_rollback(workflow), [["redo", "undo"]])


class TestOracle(TestCase):
    """Oracle 测试"""

    def setUp(self):
        self.ins = Instance.objects.create(
            instance_name="some_ins",
            type="slave",
            db_type="oracle",
            host="some_host",
            port=3306,
            user="ins_user",
            password="some_str",
            sid="some_id",
        )
        self.wf = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer_display="",
            audit_auth_groups="some_group",
            create_time=datetime.now() - timedelta(days=1),
            status="workflow_finish",
            is_backup=True,
            instance=self.ins,
            db_name="some_db",
            syntax_type=1,
        )
        SqlWorkflowContent.objects.create(workflow=self.wf)
        self.sys_config = SysConfig()

    def tearDown(self):
        self.ins.delete()
        self.sys_config.purge()
        SqlWorkflow.objects.all().delete()
        SqlWorkflowContent.objects.all().delete()

    @patch("oracledb.makedsn")
    @patch("oracledb.connect")
    def test_get_connection(self, _connect, _makedsn):
        # 填写 sid 测试
        new_engine = OracleEngine(self.ins)
        new_engine.get_connection()
        _connect.assert_called_once()
        _makedsn.assert_called_once()
        # 填写 service_name 测试
        _connect.reset_mock()
        _makedsn.reset_mock()
        self.ins.service_name = "some_service"
        self.ins.sid = ""
        self.ins.save()
        new_engine = OracleEngine(self.ins)
        new_engine.get_connection()
        _connect.assert_called_once()
        _makedsn.assert_called_once()
        # 都不填写, 检测 ValueError
        _connect.reset_mock()
        _makedsn.reset_mock()
        self.ins.service_name = ""
        self.ins.sid = ""
        self.ins.save()
        new_engine = OracleEngine(self.ins)
        with self.assertRaises(ValueError):
            new_engine.get_connection()

    @patch("oracledb.connect")
    def test_engine_base_info(self, _conn):
        new_engine = OracleEngine(instance=self.ins)
        self.assertEqual(new_engine.name, "Oracle")
        self.assertEqual(new_engine.info, "Oracle engine")
        _conn.return_value.version = "12.1.0.2.0"
        self.assertTupleEqual(new_engine.server_version, ("12", "1", "0"))

    @patch("oracledb.connect")
    def test_query(self, _conn):
        _conn.return_value.cursor.return_value.fetchmany.return_value = [(1,)]
        new_engine = OracleEngine(instance=self.ins)
        query_result = new_engine.query(
            db_name="archery", sql="select 1", limit_num=100
        )
        self.assertIsInstance(query_result, ResultSet)
        self.assertListEqual(query_result.rows, [(1,)])

    @patch("oracledb.connect")
    def test_query_not_limit(self, _conn):
        _conn.return_value.cursor.return_value.fetchall.return_value = [(1,)]
        new_engine = OracleEngine(instance=self.ins)
        query_result = new_engine.query(db_name=0, sql="select 1", limit_num=0)
        self.assertIsInstance(query_result, ResultSet)
        self.assertListEqual(query_result.rows, [(1,)])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("AUD_SYS",), ("archery",), ("ANONYMOUS",)]),
    )
    def test_get_all_databases(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        dbs = new_engine.get_all_databases()
        self.assertListEqual(dbs.rows, ["archery"])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("AUD_SYS",), ("archery",), ("ANONYMOUS",)]),
    )
    def test__get_all_databases(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        dbs = new_engine._get_all_databases()
        self.assertListEqual(dbs.rows, ["AUD_SYS", "archery", "ANONYMOUS"])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("archery",)]),
    )
    def test__get_all_instances(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        dbs = new_engine._get_all_instances()
        self.assertListEqual(dbs.rows, ["archery"])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("ANONYMOUS",), ("archery",), ("SYSTEM",)]),
    )
    def test_get_all_schemas(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        schemas = new_engine._get_all_schemas()
        self.assertListEqual(schemas.rows, ["archery"])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("test",), ("test2",)]),
    )
    def test_get_all_tables(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        tables = new_engine.get_all_tables(db_name="archery")
        self.assertListEqual(tables.rows, ["test2"])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("id",), ("name",)]),
    )
    def test_get_all_columns_by_tb(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        columns = new_engine.get_all_columns_by_tb(db_name="archery", tb_name="test2")
        self.assertListEqual(columns.rows, ["id", "name"])

    @patch(
        "sql.engines.oracle.OracleEngine.query",
        return_value=ResultSet(rows=[("archery",), ("template1",), ("template0",)]),
    )
    def test_describe_table(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        describe = new_engine.describe_table(db_name="archery", tb_name="text")
        self.assertIsInstance(describe, ResultSet)

    def test_query_check_disable_sql(self):
        sql = "update xxx set a=1;"
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.query_check(db_name="archery", sql=sql)
        self.assertDictEqual(
            check_result,
            {
                "msg": "不支持语法!",
                "bad_query": True,
                "filtered_sql": sql.strip(";"),
                "has_star": False,
            },
        )

    @patch(
        "sql.engines.oracle.OracleEngine.explain_check",
        return_value={"msg": "", "rows": 0},
    )
    def test_query_check_star_sql(self, _explain_check):
        sql = "select * from xx;"
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.query_check(db_name="archery", sql=sql)
        self.assertDictEqual(
            check_result,
            {
                "msg": "禁止使用 * 关键词\n",
                "bad_query": False,
                "filtered_sql": sql.strip(";"),
                "has_star": True,
            },
        )

    def test_query_check_IndexError(self):
        sql = ""
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.query_check(db_name="archery", sql=sql)
        self.assertDictEqual(
            check_result,
            {
                "msg": "没有有效的SQL语句",
                "bad_query": True,
                "filtered_sql": sql.strip(),
                "has_star": False,
            },
        )

    def test_query_masking(self):
        query_result = ResultSet()
        new_engine = OracleEngine(instance=self.ins)
        masking_result = new_engine.query_masking(
            sql="select 1 from dual", resultset=query_result
        )
        self.assertEqual(masking_result, query_result)

    def test_execute_check_select_sql(self):
        sql = "select * from user;"
        row = ReviewResult(
            id=1,
            errlevel=2,
            stagestatus="驳回不支持语句",
            errormessage="仅支持DML和DDL语句，查询语句请使用SQL查询功能！",
            sql=sqlparse.format(
                sql, strip_comments=True, reindent=True, keyword_case="lower"
            ),
        )
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.execute_check(db_name="archery", sql=sql)
        self.assertIsInstance(check_result, ReviewSet)
        self.assertEqual(check_result.rows[0].__dict__, row.__dict__)

    def test_execute_check_critical_sql(self):
        self.sys_config.set("critical_ddl_regex", "^|update")
        self.sys_config.get_all_config()
        sql = "update user set id=1"
        row = ReviewResult(
            id=1,
            errlevel=2,
            stagestatus="驳回高危SQL",
            errormessage="禁止提交匹配" + "^|update" + "条件的语句！",
            sql=sqlparse.format(
                sql, strip_comments=True, reindent=True, keyword_case="lower"
            ),
        )
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.execute_check(db_name="archery", sql=sql)
        self.assertIsInstance(check_result, ReviewSet)
        self.assertEqual(check_result.rows[0].__dict__, row.__dict__)

    @patch(
        "sql.engines.oracle.OracleEngine.explain_check",
        return_value={"msg": "", "rows": 0},
    )
    @patch(
        "sql.engines.oracle.OracleEngine.get_sql_first_object_name", return_value="tb"
    )
    @patch("sql.engines.oracle.OracleEngine.object_name_check", return_value=True)
    def test_execute_check_normal_sql(
        self, _explain_check, _get_sql_first_object_name, _object_name_check
    ):
        self.sys_config.purge()
        sql = "alter table tb set id=1"
        row = ReviewResult(
            id=1,
            errlevel=1,
            stagestatus="当前平台，此语法不支持审核！",
            errormessage="当前平台，此语法不支持审核！",
            sql=sqlparse.format(
                sql, strip_comments=True, reindent=True, keyword_case="lower"
            ),
            affected_rows=0,
            execute_time=0,
            stmt_type="SQL",
            object_owner="",
            object_type="",
            object_name="",
        )
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.execute_check(db_name="archery", sql=sql)
        self.assertIsInstance(check_result, ReviewSet)
        self.assertEqual(check_result.rows[0].__dict__, row.__dict__)

    def test_get_sql_first_object_name(self):
        """
        测试获取sql文本中的object_name
        :return:
        """
        new_engine = OracleEngine(instance=self.ins)
        sql = """create or replace procedure INSERTUSER
(id IN NUMBER,
name IN VARCHAR2)
is
begin
    insert into user1 values(id,name);
end;"""
        object_name = new_engine.get_sql_first_object_name(sql)
        self.assertEqual(object_name, "INSERTUSER")

    @patch(
        "sql.engines.oracle.OracleEngine.get_sql_first_object_name",
        return_value="INSERTUSER",
    )
    @patch("sql.engines.oracle.OracleEngine.object_name_check", return_value=True)
    def test_execute_check_replace_exist_plsql_object(
        self, _get_sql_first_object_name, _object_name_check
    ):
        sql = """create or replace procedure INSERTUSER
(id IN NUMBER,
name IN VARCHAR2)
is
begin
    insert into user1 values(id,name);
end;"""
        row = ReviewResult(
            id=1,
            errlevel=1,
            stagestatus=""""TRADE".INSERTUSER对象已经存在，请确认是否替换！""",
            errormessage=""""TRADE".INSERTUSER对象已经存在，请确认是否替换！""",
            sql=sqlparse.format(
                sql, strip_comments=True, reindent=True, keyword_case="lower"
            ),
            affected_rows=0,
            execute_time=0,
            stmt_type="SQL",
            object_owner="",
            object_type="",
            object_name="",
        )
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.execute_check(db_name="TRADE", sql=sql)
        self.assertIsInstance(check_result, ReviewSet)
        self.assertEqual(check_result.rows[0].__dict__, row.__dict__)

    @patch(
        "sql.engines.oracle.OracleEngine.get_sql_first_object_name",
        return_value="INSERTUSER",
    )
    @patch("sql.engines.oracle.OracleEngine.object_name_check", return_value=True)
    def test_execute_check_exist_plsql_object(
        self, _get_sql_first_object_name, _object_name_check
    ):
        sql = """create procedure INSERTUSER
(id IN NUMBER,
name IN VARCHAR2)
is
begin
    insert into user1 values(id,name);
end;"""
        row = ReviewResult(
            id=1,
            errlevel=2,
            stagestatus=""""TRADE".INSERTUSER对象已经存在！""",
            errormessage=""""TRADE".INSERTUSER对象已经存在！""",
            sql=sqlparse.format(
                sql, strip_comments=True, reindent=True, keyword_case="lower"
            ),
        )
        new_engine = OracleEngine(instance=self.ins)
        check_result = new_engine.execute_check(db_name="TRADE", sql=sql)
        self.assertIsInstance(check_result, ReviewSet)
        self.assertEqual(check_result.rows[0].__dict__, row.__dict__)

    @patch("oracledb.connect")
    def test_execute_workflow_success(self, _conn):
        sql = "update user set id=1"
        review_row = ReviewResult(
            id=1,
            errlevel=0,
            stagestatus="Execute Successfully",
            errormessage="None",
            sql=sql,
            affected_rows=0,
            execute_time=0,
            stmt_type="SQL",
            object_owner="",
            object_type="",
            object_name="",
        )
        execute_row = ReviewResult(
            id=1,
            errlevel=0,
            stagestatus="Execute Successfully",
            errormessage="None",
            sql=sql,
            affected_rows=0,
            execute_time=0,
        )
        wf = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer_display="",
            audit_auth_groups="some_group",
            create_time=datetime.now() - timedelta(days=1),
            status="workflow_finish",
            is_backup=True,
            instance=self.ins,
            db_name="some_db",
            syntax_type=1,
        )
        SqlWorkflowContent.objects.create(
            workflow=wf,
            sql_content=sql,
            review_content=ReviewSet(rows=[review_row]).json(),
        )
        new_engine = OracleEngine(instance=self.ins)
        execute_result = new_engine.execute_workflow(workflow=wf)
        self.assertIsInstance(execute_result, ReviewSet)
        self.assertEqual(
            execute_result.rows[0].__dict__.keys(), execute_row.__dict__.keys()
        )

    @patch("oracledb.connect", return_value=RuntimeError)
    def test_execute_workflow_exception(self, _conn):
        sql = "update user set id=1"
        row = ReviewResult(
            id=1,
            errlevel=2,
            stagestatus="Execute Failed",
            errormessage=f'异常信息：{f"Oracle命令执行报错，语句：{sql}"}',
            sql=sql,
            affected_rows=0,
            execute_time=0,
            stmt_type="SQL",
            object_owner="",
            object_type="",
            object_name="",
        )
        wf = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer_display="",
            audit_auth_groups="some_group",
            create_time=datetime.now() - timedelta(days=1),
            status="workflow_finish",
            is_backup=True,
            instance=self.ins,
            db_name="some_db",
            syntax_type=1,
        )
        SqlWorkflowContent.objects.create(
            workflow=wf, sql_content=sql, review_content=ReviewSet(rows=[row]).json()
        )
        with self.assertRaises(AttributeError):
            new_engine = OracleEngine(instance=self.ins)
            execute_result = new_engine.execute_workflow(workflow=wf)
            self.assertIsInstance(execute_result, ReviewSet)
            self.assertEqual(
                execute_result.rows[0].__dict__.keys(), row.__dict__.keys()
            )

    @patch("oracledb.connect")
    def test_execute(self, _connect):
        new_engine = OracleEngine(instance=self.ins)
        sql = "update abc set count=1 where id=1;"
        execute_result = new_engine.execute(sql)
        self.assertIsInstance(execute_result, ResultSet)

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_processlist(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        _query.return_value = ResultSet()
        for command_type in ["All", "Active", "Others"]:
            r = new_engine.processlist(command_type)
            self.assertIsInstance(r, ResultSet)

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_get_kill_command(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        _query.return_value.rows = (
            ("alter system kill session '12,123';",),
            ("alter system kill session '34,345';",),
        )
        r = new_engine.get_kill_command([[12, 123], [34, 345]])
        self.assertEqual(
            r, "alter system kill session '12,123';alter system kill session '34,345';"
        )

    @patch("sql.engines.oracle.OracleEngine.query")
    @patch("oracledb.connect")
    def test_kill_session(self, _connect, _query):
        new_engine = OracleEngine(instance=self.ins)
        _query.return_value.rows = (
            ("alter system kill session '12,123';",),
            ("alter system kill session '34,345';",),
        )
        _connect.return_value.cursor.return_value.execute.return_value = ResultSet()
        r = new_engine.kill_session([[12, 123], [34, 345]])
        self.assertIsInstance(r, ResultSet)

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_tablespace(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        _query.return_value = ResultSet()
        r = new_engine.tablespace()
        self.assertIsInstance(r, ResultSet)

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_tablespace_count(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        _query.return_value = ResultSet()
        r = new_engine.tablespace_count()
        self.assertIsInstance(r, ResultSet)

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_lock_info(self, _query):
        new_engine = OracleEngine(instance=self.ins)
        _query.return_value = ResultSet()
        r = new_engine.lock_info()
        self.assertIsInstance(r, ResultSet)

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_get_table_desc_data(self, _query):
        """测试获取表格字段信息方法"""
        new_engine = OracleEngine(instance=self.ins)

        mock_result = ResultSet()
        mock_result.column_list = [
            "列名",
            "列注释",
            "字段类型",
            "字段默认值",
            "是否为空",
            "所属索引",
            "约束类型",
        ]
        mock_result.rows = [
            ("ID", "主键ID", "NUMBER(10)", "1", " NOT NULL", "PK_USER", "P")
        ]
        _query.return_value = mock_result

        result = new_engine.get_table_desc_data(db_name="TEST_SCHEMA", tb_name="USERS")

        self.assertIsInstance(result, dict)
        self.assertIn("column_list", result)
        self.assertIn("rows", result)
        self.assertIsInstance(result["column_list"], list)
        self.assertIsInstance(result["rows"], list)
        _query.assert_called_once()

    @patch("sql.engines.oracle.OracleEngine.query")
    def test_get_table_index_data(self, _query):
        """测试获取表格索引信息方法"""
        new_engine = OracleEngine(instance=self.ins)

        mock_result = ResultSet()
        mock_result.column_list = [
            "索引名称",
            "唯一性",
            "索引类型",
            "压缩属性",
            "表空间",
            "状态",
            "分区",
        ]
        mock_result.rows = [
            ("PK_USERS", "UNIQUE", "NORMAL", "DISABLED", "USERS_TBS", "VALID", "NO")
        ]
        _query.return_value = mock_result

        result = new_engine.get_table_index_data(db_name="TEST_SCHEMA", tb_name="USERS")

        self.assertIsInstance(result, dict)
        self.assertIn("column_list", result)
        self.assertIn("rows", result)
        self.assertIsInstance(result["column_list"], list)
        self.assertIsInstance(result["rows"], list)
        _query.assert_called_once()


class TestOracleRejectedStatement(TestCase):
    """AUTO_REVIEW_WRONG 为 3 时，含驳回语句的工单从检测、审批到执行的过程，只替换数据库驱动"""

    OBJECTS = {"T1", "T2", "IDX_A", "TEST_20240719", "P_CHANNEL_COSTING_RATE"}
    MISSING_COLUMN = "GUARANTEE_RATE"
    AUTO_REVIEW = {
        "auto_review": True,
        "auto_review_db_type": "oracle",
        "auto_review_tag": "can_write",
    }
    AUTO_DML_LEVEL = {"auto_dml_level": 1}

    def setUp(self):
        group = Group.objects.create(name="dba")
        WorkflowAuditSetting.objects.create(
            group_id=1,
            group_name="g1",
            workflow_type=WorkflowType.SQL_REVIEW,
            audit_auth_groups=str(group.id),
        )
        self.reviewer = Users.objects.create(username="reviewer", is_superuser=True)
        self.ins = Instance.objects.create(
            instance_name="some_ins",
            type="master",
            db_type="oracle",
            host="some_host",
            port=1521,
            user="ins_user",
            password="some_str",
            sid="some_id",
        )
        self.ins.instance_tag.add(
            InstanceTag.objects.create(tag_code="can_write", tag_name="支持上线")
        )
        self.sent = []
        self.cursor = MagicMock()
        self.cursor.execute.side_effect = self.fake_execute
        self.cursor.fetchone.return_value = (1,)
        connect = patch("oracledb.connect").start()
        connect.return_value.cursor.return_value = self.cursor
        patch("sql.engines.oracle.OracleEngine.get_backup_connection").start()
        self.addCleanup(patch.stopall)

    def fake_execute(self, sql, parameters=None):
        self.sent.append(" ".join(sql.split()))
        if sql.startswith("explain") and self.MISSING_COLUMN in sql:
            raise oracledb.DatabaseError(
                f'ORA-00904: "{self.MISSING_COLUMN}": invalid identifier\n'
                "Help: https://docs.oracle.com/error-help/db/ora-00904/"
            )
        exists = parameters and parameters.get("object_name") in self.OBJECTS
        self.cursor.fetchall.return_value = [("some_object",)] if exists else []

    def submit(self, sql, config):
        sys_config = SysConfig()
        sys_config.purge()
        for key, value in {
            "auto_review_wrong": "3",
            "critical_ddl_regex": "^grant",
            **config,
        }.items():
            sys_config.set(key, value)
        check_result = OracleEngine(instance=self.ins).execute_check("TRADE", sql)
        workflow = SqlWorkflow.objects.create(
            workflow_name="some_name",
            group_id=1,
            group_name="g1",
            engineer="submitter",
            status="workflow_manreviewing",
            is_backup=False,
            instance=self.ins,
            db_name="TRADE",
            syntax_type=check_result.syntax_type,
        )
        SqlWorkflowContent.objects.create(
            workflow=workflow, sql_content=sql, review_content=check_result.json()
        )
        auditor = AuditV2(workflow=workflow)
        auditor.create_audit()
        return auditor

    def approve_and_execute(self, auditor):
        if auditor.audit.current_status == WorkflowStatus.WAITING:
            auditor.operate(WorkflowAction.PASS, self.reviewer, "ok")
        self.assertEqual(auditor.audit.current_status, WorkflowStatus.PASSED)
        auditor.workflow.status = "workflow_queuing"
        auditor.workflow.save()
        self.sent.clear()
        return execute_sql.execute(auditor.workflow.id)

    def test_statement_resolved_by_earlier_statement_is_executed(self):
        # 影响行数超过 auto_review_max_update_rows 的默认值 50
        self.cursor.fetchone.return_value = (51,)
        auto_review = {**self.AUTO_REVIEW, "auto_review_regex": "^rename"}
        for statements in (
            # issue 2734
            [
                "drop index test_20240719",
                "create index TEST_20240719 on TEST1 (name)",
            ],
            # issue 2676
            [
                'alter table "P_CHANNEL_COSTING_RATE" add ("GUARANTEE_RATE" number(16, 9))',
                "update P_CHANNEL_COSTING_RATE set GUARANTEE_RATE = 0 where ID > 0",
            ],
            # 该字段排在带精度的字段之后
            [
                "alter table t1 add (c2 number(16, 9), GUARANTEE_RATE number)",
                "update t1 set GUARANTEE_RATE = 0 where ID > 0",
            ],
        ):
            for config in ({}, self.AUTO_REVIEW, auto_review, self.AUTO_DML_LEVEL):
                with self.subTest(statements=statements, config=config):
                    auditor = self.submit(";\n".join(statements) + ";", config)
                    review = json.loads(
                        auditor.workflow.sqlworkflowcontent.review_content
                    )
                    self.assertEqual([row["errlevel"] for row in review], [1, 2])
                    # 工单含 DDL 且影响行数超限，开启自动审批后仍需人工审批
                    self.assertEqual(
                        auditor.audit.current_status, WorkflowStatus.WAITING
                    )
                    result = self.approve_and_execute(auditor)
                    self.assertIsNone(result.error)
                    self.assertEqual(
                        [sql for sql in self.sent if sql in statements], statements
                    )

    def test_blocked_statement_is_not_executed(self):
        blocked_dml = [
            "grant dba to u2;",
            "delete t1;",
            "select 1 from dual;",
            "rollback;",
            # 工单中没有新增该字段的语句
            "update t1 set GUARANTEE_RATE = 0 where ID > 0;",
        ]
        blocked_ddl = [
            # 前面的语句处理的是其他索引、其他表或其他字段
            "drop index other.idx_a;\ncreate index idx_a on t1 (a);",
            "alter table t2 add GUARANTEE_RATE number;\n"
            "update t1 set GUARANTEE_RATE = 0 where ID > 0;",
            "alter table t1 add c2 varchar2(20) default 'GUARANTEE_RATE';\n"
            "update t1 set GUARANTEE_RATE = 0 where ID > 0;",
            # 前面的语句在驳回的语句之后才执行，或索引已经重建
            "create index idx_a on t1 (a);\ndrop index idx_a;",
            "drop index idx_a;\ncreate index idx_a on t1 (a);\n"
            "create index idx_a on t1 (b);",
            # 可以执行的驳回语句与禁止的语句混在一起
            "drop index idx_a;\ncreate index idx_a on t1 (a);\ngrant dba to u2;",
        ]
        # 正则只拦截 rename，使以下工单全部自动通过
        auto_review = {**self.AUTO_REVIEW, "auto_review_regex": "^rename"}
        for sqls, config, status in (
            (blocked_dml + blocked_ddl, {}, WorkflowStatus.WAITING),
            (blocked_dml + blocked_ddl, auto_review, WorkflowStatus.PASSED),
            (blocked_dml, self.AUTO_DML_LEVEL, WorkflowStatus.PASSED),
        ):
            for sql in sqls:
                with self.subTest(sql=sql, config=config):
                    auditor = self.submit(sql, config)
                    self.assertEqual(auditor.audit.current_status, status)
                    with self.assertRaisesRegex(Exception, "审核未通过，工单未执行"):
                        self.approve_and_execute(auditor)
                    self.assertEqual(self.sent, [])
