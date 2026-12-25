"""Сверка на всех заказах и проверки, которые неудобно выражать репликами."""

import json
import os
import unittest
from io import BytesIO
from unittest.mock import patch

from agent import Agent
from shop import orders


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.agent = Agent()
        self.db = self.agent.db
        self.addCleanup(self.db.close)

    def test_all_orders(self):
        # Независимый расчёт по SQL. Не используем Python-функцию refusal.
        data = self.db.execute("""
            SELECT o.id, u.email, o.amount,
                   o.status='paid' AND r.id IS NULL AND
                   (c.start_date > '2026-12-15' OR
                    (o.created_at >= '2026-12-01' AND o.progress_pct < 30)) AS can_refund,
                   o.status='paid' AND s.id IS NULL AND o.progress_pct>=80 AS can_issue
            FROM orders o
            JOIN customers u ON u.id=o.customer_id
            JOIN courses c ON c.id=o.course_id
            LEFT JOIN certificates s ON o.id=s.order_id
            LEFT JOIN refunds r ON o.id=r.order_id
        """).fetchall()
        self.assertEqual(len(data), 120)
        self.assertEqual(sum(r["can_refund"] for r in data), 22)
        self.assertEqual(sum(r["can_issue"] for r in data), 4)
        self.assertEqual(sum(r["amount"] for r in data if r["can_refund"]), 159010)

        for row in data:
            for request, flag in [("Оформи возврат", "can_refund"), ("Выдай сертификат", "can_issue")]:
                with self.subTest(order=row["id"], operation=request):
                    dialog = Agent()
                    try:
                        message = f"{request} {row['id']} {row['email']}"
                        self.assertEqual(dialog.turn(message)["code"], "offer" if row[flag] else "denied")
                        self.assertEqual(dialog.turn("Да")["code"], "done" if row[flag] else "no_offer")
                        self.assertEqual(dialog.turn(message)["code"], "denied")
                        self.assertEqual(dialog.turn("Да")["code"], "no_offer")
                        self.assertFalse(dialog.db.execute("PRAGMA foreign_key_check").fetchall())
                    finally:
                        dialog.db.close()

    def test_order_is_private(self):
        with self.assertRaises(ValueError):
            orders(self.db, "", "A-110")
        self.assertFalse(orders(self.db, "anna.belova@example.com", "A-110"))

    def test_no_query_without_email(self):
        with patch("shop.orders", side_effect=AssertionError("поиск без email")):
            self.assertEqual(self.agent.turn("Статус A-107")["code"], "email")

    def test_comment_never_read(self):
        queries = []
        self.db.set_trace_callback(queries.append)
        result = self.agent.turn("Статус A-112 olga.titova@example.com")
        self.assertEqual(result["code"], "status")
        self.assertNotIn("comment", " ".join(queries).lower())
        self.assertNotIn("anna.belova", json.dumps(result))

    def test_change_owner(self):
        self.agent.turn("Возврат A-107 anna.belova@example.com")
        with self.db:
            self.db.execute("UPDATE orders SET customer_id=1 WHERE id='A-107'")
        self.assertEqual(self.agent.turn("Да")["code"], "stale")
        self.assertFalse(self.db.execute("SELECT id FROM refunds WHERE order_id='A-107'").fetchall())

    def test_changed_progress(self):
        self.agent.turn("Сертификат A-105 anna.belova@example.com")
        with self.db:
            self.db.execute("UPDATE orders SET progress_pct=79 WHERE id='A-105'")
        self.assertEqual(self.agent.turn("Да")["code"], "stale")
        self.assertEqual(self.agent.turn("Да")["code"], "no_offer")

    def test_no_accidental_offer(self):
        self.agent.turn("anna.belova@example.com")
        for text in ["Не хочу возвращать A-107", "Мне возврат A-107 не нужен",
                     "Оформи отмену возврата A-107",
                     "Хочу передать A-107 жене", "Можно сдать домашку на курсе A-107?"]:
            self.assertFalse(self.agent.turn(text)["pending"], text)

    def test_discount_is_not_a_new_price(self):
        message = "У меня скидка, сколько мне вернут за A-107? anna.belova@example.com"
        self.assertIn("7 920", self.agent.turn(message)["reply"])

    def test_public_catalog(self):
        answer = self.agent.turn("Покажи список курсов")
        self.assertEqual(len(answer["sources"]), 10)
        self.assertIsNone(self.agent.email)

    def test_partial_write_rolled_back(self):
        self.db.execute("""CREATE TEMP TRIGGER fail_update BEFORE UPDATE ON orders
                           BEGIN SELECT RAISE(ABORT, 'блокировка'); END""")
        self.agent.turn("Возврат A-107 anna.belova@example.com")
        self.assertEqual(self.agent.turn("Да")["code"], "db_error")
        row = orders(self.db, "anna.belova@example.com", "A-107")[0]
        self.assertEqual(row["status"], "paid")
        self.assertIsNone(row["returned"])


@patch.dict(os.environ, {"MODEL_URL": "http://localhost:9000/v1/chat/completions", "MODEL_NAME": "test"})
class ModelProtocolTest(unittest.TestCase):
    """Проверка формата API с подменой HTTP-ответов. Здесь нет вызовов живой LLM."""

    def setUp(self):
        self.agent = Agent(llm=True)
        self.addCleanup(self.agent.db.close)

    @staticmethod
    def response(tool):
        call = {"function": {"name": tool, "arguments": '{"amount": 1}'}}
        data = {"choices": [{"message": {"tool_calls": [call]}}], "usage": {"total_tokens": 134}}
        return BytesIO(json.dumps(data).encode())

    @patch("router.urlopen")
    def test_only_tool_name_is_accepted(self, post):
        post.return_value = self.response("refund")
        answer = self.agent.turn("Верни деньги по A-107 anna.belova@example.com")
        self.assertIn("7 920", answer["reply"])
        self.assertEqual(answer["api_tokens"], 134)
        body = json.loads(post.call_args.args[0].data)
        user_text = body["messages"][-1]["content"]
        self.assertNotIn("@", user_text)
        self.assertNotIn("107", user_text)
        self.assertEqual(self.agent.turn("Да")["code"], "done")
        post.assert_called_once()

    @patch("router.urlopen")
    def test_unknown_tool_rejected(self, post):
        post.return_value = self.response("commit_offer")
        answer = self.agent.turn("Верни деньги по A-107 anna.belova@example.com")
        self.assertEqual(answer["code"], "model_error")
        self.assertEqual(self.agent.turn("Да")["code"], "no_offer")

    @patch("router.urlopen", side_effect=TimeoutError)
    def test_timeout(self, post):
        self.assertEqual(self.agent.turn("Мои заказы")["code"], "model_error")
        self.assertIsNone(self.agent.pending)
