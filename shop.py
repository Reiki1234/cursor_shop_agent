"""Доступ к учебному магазину и правила, которые модель не может менять."""

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

TODAY = date(2026, 12, 15)
CUTOFF = date(2026, 12, 1)
DUMP = (Path(__file__).parent / "shop" / "shop.sql").read_text(encoding="utf-8")
WAIT = "Деньги поступят на карту за 5–10 рабочих дней."


def new_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    # В дампе сертификаты идут раньше таблицы orders.
    db.execute("PRAGMA foreign_keys = OFF")
    db.executescript(DUMP)
    db.execute("PRAGMA foreign_keys = ON")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("В исходных данных нарушены связи между таблицами")
    return db


def orders(db, email, number=None):
    if not email:
        raise ValueError("Для поиска нужен email")
    # Комментарий покупателя не нужен ни одному инструменту.
    sql = """
        SELECT o.id, c.title, c.start_date, o.amount, o.status,
               o.created_at, o.progress_pct, r.created_at AS refunded,
               r.amount AS returned, s.created_at AS issued
          FROM orders o
          JOIN customers u ON u.id = o.customer_id
          JOIN courses c ON c.id = o.course_id
          LEFT JOIN refunds r ON r.order_id = o.id
          LEFT JOIN certificates s ON s.order_id = o.id
         WHERE u.email = ?
    """
    args = [email]
    if number:
        sql += " AND o.id = ?"
        args.append(number)
    return db.execute(sql + " ORDER BY o.id", args).fetchall()


def short_date(iso):
    return date.fromisoformat(iso).strftime("%d.%m.%Y")


def rub(amount):
    return f"{amount:,} ₽".replace(",", " ")


def describe(order):
    line = f"{order['id']} · {order['title']} — "
    if order["status"] == "cancelled":
        return line + "отменён, оплаты нет."
    if order["status"] == "refunded":
        return line + f"возврат {rub(order['returned'])} от {short_date(order['refunded'])}."
    line += (f"оплачен {short_date(order['created_at'])}, {rub(order['amount'])}. "
             f"Пройдено {order['progress_pct']}%.")
    if order["issued"]:
        line += f" Сертификат выдан {short_date(order['issued'])}."
    return line


def refusal(order, action):
    """Пустая строка означает, что можно запросить подтверждение."""
    if order["status"] == "cancelled":
        return "Заказ отменён, оплаты не было."
    if order["refunded"]:
        return (f"Возврат уже оформлен {short_date(order['refunded'])} "
                f"на {rub(order['returned'])}. Заказ больше не оплачен.")
    if order["status"] != "paid":
        return "Нужен оплаченный заказ."

    progress = order["progress_pct"]
    if action == "certificate":
        if order["issued"]:
            return f"Сертификат уже выдан {short_date(order['issued'])}."
        if progress < 80:
            return f"Пройдено {progress}%. Для сертификата нужно пройти не менее 80%."
    elif action == "refund":
        if date.fromisoformat(order["start_date"]) > TODAY:
            return ""
        if date.fromisoformat(order["created_at"]) < CUTOFF:
            return "Курс уже начался. Для возврата нужна оплата 01.12.2026 или позже."
        if progress >= 30:
            return f"Курс уже начался. Пройдено {progress}%, а для возврата нужно меньше 30%."
    else:
        raise ValueError("Неизвестная операция")
    return ""


@dataclass(frozen=True)
class Offer:
    action: str
    email: str
    number: str
    amount: int
    title: str

    def question(self):
        if self.action == "refund":
            request = f"Вернуть {rub(self.amount)} на карту?"
        else:
            request = "Выдать сертификат?"
        return (f"{self.number} · {self.title}\n{request}\n"
                "Отправьте «Подтверждаю» или «Отмена» отдельным сообщением.")


class WriteMismatch(Exception):
    """Проверка внутри транзакции не подтвердила ожидаемую запись."""


def commit_offer(db, offer):
    """Все выходы из with либо фиксируют весь результат, либо откатывают его."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = orders(db, offer.email, offer.number)
        if not rows:
            return "stale", "Заказ недоступен. Запросите проверку заново."
        order = rows[0]
        if (order["amount"] != offer.amount or order["title"] != offer.title
                or refusal(order, offer.action)):
            return "stale", "Условия заказа изменились. Запросите проверку заново."

        today = TODAY.isoformat()
        if offer.action == "refund":
            db.execute("INSERT INTO refunds(order_id, amount, created_at, reason) "
                       "VALUES (?, ?, ?, ?)", (offer.number, offer.amount, today, "По запросу"))
            db.execute("UPDATE orders SET status='refunded' WHERE id=? AND status='paid'",
                       (offer.number,))
            message = f"Возврат по {offer.number} оформлен на {rub(offer.amount)}. {WAIT}"
        else:
            db.execute("INSERT INTO certificates(order_id, created_at) VALUES (?, ?)",
                       (offer.number, today))
            message = f"Сертификат по {offer.number} выдан {short_date(today)}."

        saved = orders(db, offer.email, offer.number)[0]
        if offer.action == "refund":
            correct = (saved["status"] == "refunded" and saved["refunded"] == today
                       and saved["returned"] == offer.amount)
        else:
            correct = saved["issued"] == today and saved["status"] == "paid"
        if not correct:
            raise WriteMismatch
    return "done", message
