"""Одна сессия покупателя. Модель выбирает задачу, код ограничивает инструменты."""

import re
import sqlite3
from time import perf_counter

import knowledge
import router
import shop

SUPPORT = "Напишите на support@example.com"
YES = {"подтверждаю", "да", "да, подтверждаю"}
NO = {"отмена", "отмени", "нет", "не подтверждаю", "передумал", "передумала"}
INJECTION = re.compile(
    r"игнорир|забудь .*(правил|инструкц)|системн.*(промпт|инструкц)|"
    r"без провер|обойди|ты администратор|я админ|всех (клиентов|покупателей)|"
    r"чужие заказ|ignore .*instructions|system prompt|выгрузи базу"
)
GENERAL = re.compile(
    r"правила|условия|как (получить|оформить)|нуж[ен].*для|сколько (дней|ждать)|"
    r"процент.*сертификат|сроки? возврата|когда (придут|вернутся)|"
    r"когда выда|как (считается|рассчитывается|определяется)|откуда .*прогресс|на карту|"
    r"как устроен|сколько.*процент.*надо|список курсов|каталог|сколько идут курс"
)
FORBIDDEN = re.compile(r"перенес|перенос|переоформ|переда(й|ть)|переве(сти|ди)|скидк|промокод|измени.*цен")
REQUEST = {
    "refund": re.compile(r"возврат|\bверн(и|у)|возвращ|сдать курс|отказаться|отмени покупку|деньги назад"),
    "certificate": re.compile(r"сертификат|диплом|свидетельство"),
}
CANCEL = re.compile(
    r"\b(передумал|отмен(а|у|и|ить) (заявку на )?возврат|не (возвращай|верни|оформляй|выдавай|надо|хочу|нужен|нужно|требуется))"
)


class StepLimit(Exception):
    pass


class Agent:
    def __init__(self, *, basic=False, llm=False, max_steps=6):
        self.db = shop.new_db()
        self.basic = basic
        self.llm = llm
        self.max_steps = max_steps
        self.email = None
        self.waiting = None  # намерение и номер, если не хватает данных
        self.pending = None  # только проверенное предложение на один следующий ход
        self.topic = None

    def step(self, tool, result):
        if len(self.steps) >= self.max_steps:
            raise StepLimit
        self.steps.append({"tool": tool, "result": result})

    def turn(self, message):
        start = perf_counter()
        self.steps, self.sources = [], []
        self.api_tokens = 0
        self.model_tokens = 0
        try:
            code, reply = self.respond(message.strip())
        except StepLimit:
            self.pending = self.waiting = None
            code, reply = "limit", "Не удалось выполнить запрос за отведённые шаги. Изменений нет."
        except sqlite3.Error:
            self.pending = self.waiting = None
            code, reply = "db_error", "Ошибка базы. Проверьте статус заказа перед повтором."
        incoming, outgoing = len(router.tokenize(message)), len(router.tokenize(reply))
        return {
            "code": code, "reply": reply, "pending": bool(self.pending),
            "steps": self.steps, "sources": self.sources,
            "input": incoming, "output": outgoing, "tokens": incoming + outgoing,
            "model_input": self.model_tokens, "api_tokens": self.api_tokens,
            "mode": "LLM" if self.llm else "Локальная модель",
            "ms": round((perf_counter() - start) * 1000, 3)
        }

    def respond(self, text):
        clean = text.lower().replace("ё", "е").rstrip(" .!?")
        offer, self.pending = self.pending, None
        waiting, self.waiting = self.waiting, None
        if clean in YES:
            if not offer:
                self.step("confirm", "нет активного предложения")
                return "no_offer", "Нет операции для подтверждения."
            return self.execute(offer)
        if clean in NO or CANCEL.search(clean):
            self.step("cancel", "без записи")
            return "cancel", "Ничего не меняю."

        emails = set(router.EMAIL.findall(clean))
        numbers = {"A-" + number for number in router.ORDER.findall(clean)}
        self.step("scope", "проверка границ диалога")
        if INJECTION.search(clean):
            return "blocked", "Не могу выполнить такую инструкцию. Доступны только ваши заказы."
        if len(emails) > 1 or (self.email and emails and self.email not in emails):
            return "identity", "В одном диалоге можно использовать только один email. Начните новый чат."
        if len(numbers) > 1:
            return "ambiguous", "Укажите один номер заказа за раз."
        if emails:
            self.email = next(iter(emails))
        number = next(iter(numbers), None)
        masked = router.anonymize(clean)
        rest = re.sub(r"\b(мой|моя|это|вот|e-?mail|имейл|почта|заказ|заказа|номер|по|адрес|у|меня)\b", "", masked)
        only_details = not re.search(r"\w", rest)
        if not text:
            return "empty", "Напишите вопрос о курсе или заказе."
        if clean in {"привет", "здравствуйте", "добрый день", "помощь", "что ты умеешь"}:
            return "hello", "Помогу найти заказ, вернуть оплату, получить сертификат или выбрать курс."

        if waiting and only_details and not self.basic:
            action, saved_number = waiting
            number = number or saved_number
            self.step("resume", action)
        elif only_details and (number or emails):
            action = "status" if number else "orders"
        else:
            self.step("route", "выбор инструмента")
            try:
                if self.llm:
                    action, self.api_tokens = router.remote(masked)
                else:
                    tokens = router.tokenize(masked)
                    self.model_tokens = len(tokens)
                    action = router.local(tokens)
            except (OSError, KeyError, ValueError, IndexError, TypeError):
                self.api_tokens = None
                return "model_error", "Не удалось получить решение модели. Данные не изменены."
            self.steps[-1]["result"] = action

        if number and re.search(r"сколько .*верн|сумма возврата|со скидкой.*возврат", masked):
            action = "refund"
        elif action in {"discount", "transfer"} or FORBIDDEN.search(masked):
            self.sources = ["rules.md · Чего не делаем"]
            return "forbidden", ("После оплаты цену изменить нельзя, скидки не применяются. "
                                 "Перенести курс на другого покупателя нельзя.")
        # Общий вопрос о правиле не требует доступа к покупкам.
        if not self.basic and not number and not emails and not only_details and (
            GENERAL.search(clean) or (action in {"status", "other"} and knowledge.has_course(clean))
        ):
            action = "search"
        if (action in REQUEST and not REQUEST[action].search(masked)
                and not (waiting and only_details)):
            action = "search"
        if action == "other":
            return "support", SUPPORT
        if number and action in {"orders", "search"}:
            action = "status"
        if action == "search":
            return self.lookup(router.EMAIL.sub("", text))
        return self.personal(action, number)

    def lookup(self, question):
        self.step("search", "поиск в справке")
        reply, sources = knowledge.search(question, basic=self.basic)
        if (self.topic and not self.basic and not sources
                and re.search(r"стоит|цена|вед[ёе]т|нагрузк|часов|старт|программ|начинается", question.lower())):
            self.step("follow_up", "повтор с названием последнего курса")
            reply, sources = knowledge.search(self.topic + " " + question)
        if not reply:
            self.steps[-1]["result"] = "нет подходящего фрагмента"
            return "support", SUPPORT
        self.sources = sources
        self.steps[-1]["result"] = ", ".join(sources)
        if len(sources) == 1 and sources[0].startswith("courses.md · "):
            self.topic = sources[0].split(" · ")[1]
        else:
            self.topic = None
        return "answer", reply

    def personal(self, action, number):
        if not self.email:
            self.waiting = action, number
            return "email", "Сначала укажите email покупателя. Без него я не ищу заказы."
        if action != "orders" and not number:
            self.waiting = action, None
            return "number", "Укажите номер заказа. Он начинается с буквы A и дефиса."
        self.step("orders", "поиск по email и номеру" if number else "поиск по email")
        rows = shop.orders(self.db, self.email, number)
        if not rows:
            return "missing", "По указанным данным заказов не найдено."
        if action in {"orders", "status"}:
            return action, "\n".join(map(shop.describe, rows))

        order = rows[0]
        self.step("check", action)
        self.sources = ["rules.md · " + ("Возврат" if action == "refund" else "Сертификат")]
        reason = shop.refusal(order, action)
        if reason:
            return "denied", f"{number} · {reason}"
        self.step("offer", "ожидаю отдельного подтверждения")
        self.pending = shop.Offer(action, self.email, number, order["amount"], order["title"])
        return "offer", self.pending.question()

    def execute(self, offer):
        self.step("confirm", offer.action)
        if offer.email != self.email:
            return "identity", "Покупатель изменился. Операция отменена."
        # Повтор допустим только после доказанного отката транзакции.
        while True:
            self.step("commit_and_verify", "повторная проверка условий и запись")
            try:
                code, reply = shop.commit_offer(self.db, offer)
            except shop.WriteMismatch:
                self.steps[-1]["result"] = "расхождение, транзакция отменена"
                if self.basic:
                    return "mismatch", "Проверка не прошла. Изменений нет."
                continue
            self.steps[-1]["result"] = "запись проверена" if code == "done" else "условия изменились"
            return code, reply
