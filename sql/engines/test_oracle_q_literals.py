import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from sql.engines.oracle import OracleEngine
from sql.utils.sql_utils import get_full_sqlitem_list


class TestOracleAlternativeQuotes(SimpleTestCase):
    def test_literal_text_survives_parsing(self):
        for literal in (
            "q'[SELECT 'Sample' FROM demo]'",
            "Q'{Mixed 'Sample'; Text}'",
            "q'<Sample 'New'>'",
            "q'(Sample 'New')'",
            "q'!Mixed 'Sample'!'",
            "nq'ï Mixed 'Sample' ï'",
            "q'''Mixed text'''",
        ):
            with self.subTest(literal=literal):
                sql = f"UPDATE demo SET text_value = {literal} WHERE id = 1;"
                items = get_full_sqlitem_list(sql, "DEMO")
                self.assertEqual(len(items), 1)
                self.assertIn(literal, items[0].statement)

    def test_two_statements_preserve_their_own_literal(self):
        literals = ("q'[Mixed 'Sample']'", "Q'!Other 'Sample'!'")
        sql = "\n".join(
            f"UPDATE demo SET text_value = {literal} WHERE id = {n};"
            for n, literal in enumerate(literals, 1)
        )
        items = get_full_sqlitem_list(sql, "DEMO")
        self.assertEqual(len(items), 2)
        for item, literal in zip(items, literals):
            self.assertIn(literal, item.statement)

    def test_ordinary_string_still_preserved(self):
        for literal in ("'Sample'", "'q''[text]'''"):
            with self.subTest(literal=literal):
                items = get_full_sqlitem_list(
                    f"UPDATE demo SET text_value = {literal} WHERE id = 1;", "DEMO"
                )
                self.assertEqual(len(items), 1)
                self.assertIn(literal, items[0].statement)

    def test_plsql_block_literal(self):
        literal = "q'[Mixed 'Sample'; Text]'"
        sql = f"BEGIN\n DBMS_OUTPUT.PUT_LINE({literal});\nEND;\n/\n"
        items = get_full_sqlitem_list(sql, "DEMO")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].stmt_type, "PLSQL")
        self.assertIn(literal, items[0].statement)

    def test_reviewed_literal_reaches_driver_unchanged(self):
        for literal in (
            "q'[SELECT 'Sample' FROM demo]'",
            "q'[Text\nCREATE OR REPLACE PROCEDURE demo;\n/\nEnd]'",
        ):
            with self.subTest(literal=literal):
                engine = OracleEngine()
                connection = MagicMock()
                cursor = connection.cursor.return_value
                cursor.fetchone.return_value = (datetime(2026, 1, 1),)
                cursor.rowcount = 1
                sql = f"UPDATE demo SET text_value = {literal} WHERE id = 1;"
                with (
                    patch("sql.engines.oracle.SysConfig", return_value={}),
                    patch.object(
                        engine, "get_sql_first_object_name", return_value="demo"
                    ),
                    patch.object(
                        engine, "check_create_index_table", return_value=False
                    ),
                    patch.object(engine, "get_dml_table", return_value=False),
                    patch.object(
                        engine, "explain_check", return_value={"msg": "", "rows": 1}
                    ) as explain,
                    patch.object(engine, "get_connection", return_value=connection),
                    patch.object(engine, "close"),
                ):
                    review = engine.execute_check(db_name="DEMO", sql=sql)
                    self.assertIsNone(review.error)
                    self.assertEqual(review.error_count, 0)
                    self.assertEqual(len(review.rows), 1)
                    serialized = review.json()
                    saved = json.loads(serialized)[0]["sql"]
                    self.assertIn(literal, saved)
                    self.assertEqual(explain.call_args.kwargs["sql"], saved)
                    workflow = SimpleNamespace(
                        id=1,
                        db_name="DEMO",
                        syntax_type=2,
                        is_backup=False,
                        sqlworkflowcontent=SimpleNamespace(
                            sql_content=sql, review_content=serialized
                        ),
                    )
                    executed = engine.execute_workflow(workflow)
                    self.assertIsNone(executed.error)
                    self.assertEqual(len(executed.rows), 1)
                    self.assertEqual(executed.rows[0].errlevel, 0)
                    self.assertEqual(len(cursor.execute.call_args_list), 3)
                    self.assertEqual(
                        cursor.execute.call_args_list[-1].args[0], saved.rstrip(";")
                    )
                    self.assertIn(literal, cursor.execute.call_args_list[-1].args[0])
