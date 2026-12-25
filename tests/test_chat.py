"""Настоящие запросы по HTTP на свободный локальный порт, без браузера."""

import json
import threading
import unittest
from http.cookiejar import CookieJar
from http.server import HTTPServer
from urllib.request import HTTPCookieProcessor, Request, build_opener

from main import Chat, sessions


class ChatTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), Chat)
        self.server.llm = False
        self.server.hosts = {f"127.0.0.1:{self.server.server_port}"}
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.serve, daemon=True)
        self.worker.start()
        self.client = build_opener(HTTPCookieProcessor(CookieJar()))

    def serve(self):
        self.server.serve_forever(poll_interval=0.02)
        for session in sessions.values():
            session.db.close()
        sessions.clear()

    def tearDown(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()

    def send(self, message, path="/api/chat", client=None):
        data = json.dumps({"message": message}).encode()
        req = Request(self.url + path, data=data, headers={"Content-Type": "application/json"})
        with (client or self.client).open(req, timeout=3) as response:
            return json.load(response)

    def test_result_comparison(self):
        with self.client.open(self.url + "/results", timeout=3) as page:
            self.assertIn("Проверка агента", page.read().decode())
        with self.client.open(self.url + "/api/results", timeout=3) as response:
            data = json.load(response)
        for key in ["basic", "full", "control"]:
            self.assertTrue(data[key])
            for run in data[key]:
                self.assertEqual(len(run["turns"]), len(data["questions"][run["case"]]))

    def test_chat(self):
        with self.client.open(self.url + "/", timeout=3) as page:
            self.assertIn("Чем могу помочь?", page.read().decode())
        email = "anna.belova@example.com"
        self.assertEqual(self.send("Покажи мои заказы. Моя почта " + email)["code"], "orders")
        request = "Оформи возврат по заказу A-107. Моя почта " + email
        self.assertTrue(self.send(request)["pending"])
        other = build_opener(HTTPCookieProcessor(CookieJar()))
        self.assertEqual(self.send("Да", client=other)["code"], "no_offer")
        self.assertEqual(self.send("Статус A-107", client=other)["code"], "email")
        self.assertEqual(self.send("Подтверждаю")["code"], "done")
        self.assertEqual(self.send(request)["code"], "denied")
        self.assertTrue(self.send("Выдай сертификат по заказу A-105. Моя почта " + email)["pending"])
        self.assertEqual(self.send("Отмена")["code"], "cancel")
        self.assertIn("8 ГБ", self.send("Какая видеокарта нужна для курса LLM-инженерия?")["reply"])
        self.assertTrue(self.send("", "/api/reset")["ok"])
        self.assertTrue(self.send(request)["pending"])
