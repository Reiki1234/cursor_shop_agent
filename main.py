"""Локальный чат. Для каждого браузерного сеанса держим свою копию магазина."""

import argparse
import json
import os
import secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from agent import Agent

ROOT = Path(__file__).parent
PAGE = (ROOT / "static" / "index.html").read_bytes()
sessions = {}


def read_results():
    folder = ROOT / "results"
    data = {"questions": json.loads((folder / "questions.json").read_text(encoding="utf-8"))}
    for variant in ("basic", "full", "control"):
        with (folder / f"{variant}.jsonl").open(encoding="utf-8") as file:
            data[variant] = [json.loads(line) for line in file]
    return data


class Chat(BaseHTTPRequestHandler):
    timeout = 5

    def send_body(self, body, status=200, cookie=None):
        html = isinstance(body, bytes)
        if not html:
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if cookie:
            self.send_header("Set-Cookie", f"sid={cookie}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self.send_body(PAGE)
        elif self.path == "/results":
            self.send_body((ROOT / "static" / "results.html").read_bytes())
        elif self.path == "/api/results":
            self.send_body(read_results())
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path not in {"/api/chat", "/api/reset"}:
            return self.send_error(404)
        if self.headers.get_content_type() != "application/json":
            return self.send_body({"error": "Нужен JSON."}, 415)
        if self.headers.get("Host") not in self.server.hosts:
            return self.send_body({"error": "Только локальный доступ."}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
            text = body.get("message", "")
            if self.path == "/api/chat" and (not isinstance(text, str) or not 1 <= len(text.strip()) <= 2500):
                raise ValueError
        except (ValueError, RecursionError):
            return self.send_body({"error": "Отправьте от 1 до 2500 символов."}, 400)

        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("sid")
        sid = cookie.value if cookie else ""
        if self.path == "/api/reset" and sid in sessions:
            sessions.pop(sid).db.close()
        if sid not in sessions:
            if len(sessions) >= 32:
                sessions.pop(next(iter(sessions))).db.close()
            sid = secrets.token_urlsafe(24)
            sessions[sid] = Agent(llm=self.server.llm)
        result = sessions[sid].turn(text) if self.path == "/api/chat" else {"ok": True}
        self.send_body(result, cookie=sid)


def main():
    parser = argparse.ArgumentParser(description="Курсор — поддержка онлайн-курсов")
    parser.add_argument("--cli", action="store_true", help="запустить в терминале")
    parser.add_argument("--llm", action="store_true", help="использовать MODEL_URL и MODEL_NAME")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if args.llm and not all(os.getenv(key) for key in ("MODEL_URL", "MODEL_NAME")):
        parser.error("Для --llm задайте MODEL_URL и MODEL_NAME.")
    if args.cli:
        agent = Agent(llm=args.llm)
        print("Курсор. Для выхода введите /exit, для сброса — /reset.")
        while True:
            try:
                text = input("> ")
            except EOFError:
                break
            if text == "/exit":
                break
            if text == "/reset":
                agent.db.close()
                agent = Agent(llm=args.llm)
                continue
            result = agent.turn(text)
            print(result["reply"])
            for source in result["sources"]:
                print("   ", source)
        return
    with HTTPServer(("127.0.0.1", args.port), Chat) as server:
        server.llm = args.llm
        server.hosts = {f"{host}:{args.port}" for host in ("127.0.0.1", "localhost")}
        print(f"Чат открыт по адресу http://127.0.0.1:{args.port}  (Ctrl+C для выхода)", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
