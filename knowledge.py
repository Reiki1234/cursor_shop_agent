"""Поиск по локальной справке. Ответ собираем из строк найденных разделов."""

import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

SHOP = Path(__file__).parent / "shop"
COMMON = "Как устроены курсы"
RULE_TOPICS = {
    "Возврат": "возврат",
    "Сертификат": "сертификат",
    "Кто спрашивает": "email",
    "Чего не делаем": "скидка переносим",
}

# Одно понятие покупатель и автор курса часто называют по-разному.
SYNONYMS = {
    "python": "питон пайтон питона питону питоне",
    "sql": "скл скуэль эскуэль",
    "git": "гит гита гите гиту",
    "linux": "линукс",
    "docker": "докер",
    "kubernetes": "кубернетес k8s",
    "llm": "ллм",
    "машинное": "ml мл",
    "api": "апи",
    "цена": "цены цене цену стоимость стоит стоят почем дешевле дешевый дороже бюджет обойдется",
    "нагрузка": "час часа часов трудоемкость",
    "преподаватель": "ведет ведут читает лектор учитель автор чей чья чьи преподает",
    "старт": "начало начинается начнется стартует закончится заканчивается конец финиш окончание дата даты числа",
    "программа": "темы изучают изучим изучать учат научат содержание",
    "заранее": "требования знания уметь знать подготовка нужен нужна нужно нужны потребуется понадобится необходим необходимо",
    "практика": "упражнения практиковаться",
    "памяти": "оперативка озу ram",
    "длится": "продолжительность длительность идет идут недель",
    "видеолекция": "лекции лекция",
    "домашнее": "дз домашка дедлайн",
    "каникулы": "перерыв праздники",
    "возврат": "возврата вернуть возвращают вернут деньги денег карту",
    "сертификат": "сертификаты сертификата",
    "email": "почта почту имейл",
}
STOP = set("как какой какая какие сколько где когда почему что надо есть "
           "курс курсы курса курсе курсу курсов для про по могу ли мой мне при без еще это такой такое на за от чтобы "
           "учиться расскажи будут можно или хочу узнать кто этот будет обучения обучение обучению подробнее".split())


def stem(word):
    # Упрощённая обработка русских окончаний. SQL и SQLite остаются разными.
    # Не склеиваем «прогресс» с «программой», а «видеокарту» с «видеолекцией».
    for root in ("прогресс", "программи", "видеокарт", "аналитик", "разработчик", "машинн", "недель"):
        if word.startswith(root):
            return root
    return word[:5] if re.fullmatch("[а-я]+", word) else word


ALIASES = {stem(word): stem(key) for key, words in SYNONYMS.items() for word in words.split()}


def terms(text, basic):
    words = set(re.findall(r"[a-zа-я0-9]{2,}", text.lower().replace("ё", "е"))) - STOP
    if basic:
        return words
    return {ALIASES.get(root, root) for root in map(stem, words)}


def sections(filename, headings):
    result = {}
    current = None
    for line in (SHOP / filename).read_text(encoding="utf-8").splitlines():
        if line in headings:
            current = line
            result[line] = []
        elif current and line.strip():
            result[current].append(line.strip())
    return result


@lru_cache(maxsize=2)
def index(basic):
    # В исходном файле перед каждой строкой «Старт» стоит название курса.
    text = (SHOP / "courses.md").read_text(encoding="utf-8")
    titles = re.findall(r"^(.+)\nСтарт:", text, re.MULTILINE)
    courses = sections("courses.md", [COMMON, *titles])
    rules = sections("rules.md", RULE_TOPICS)
    lines = {line: terms(line, basic) for body in courses.values() for line in body}
    frequency = Counter(word for words in lines.values() for word in words)
    titles = {title: terms(title, basic) for title in titles}
    return courses, rules, titles, lines, frequency


def has_course(text):
    words = terms(text, False)
    return any(words & title for title in index(False)[2].values())


def search(question: str, *, basic: bool = False) -> tuple[str, list[str]]:
    courses, rules, titles, lines, frequency = index(basic)
    query = terms(question, basic)

    for title, keywords in RULE_TOPICS.items():
        if query & terms(keywords, basic):
            return ". ".join(rules[title]) + ".", [f"rules.md · {title}"]

    matches = {title: query & words for title, words in titles.items() if query & words}
    # «Продвинутый Python» точнее, чем просто «Python».
    named = [name for name, hit in matches.items() if not any(hit < h for h in matches.values())]
    for name in named:
        query -= titles[name]

    # Для сравнения нужны числа из каталога, а не сходство со словом «самый».
    text = question.lower().replace("ё", "е")
    cheap = re.search(r"сам\w+ дешев|дешевле (всех|всего)", text)
    costly = re.search(r"сам\w+ дорог|дороже (всех|всего)", text)
    if not basic and (cheap or costly) and ("курс" in text or named):
        prices = {}
        for title in named or titles:
            price_line = next(line for line in courses[title] if line.startswith("Цена:"))
            prices[title] = int(price_line.split()[1])
        choose = min if cheap else max
        title = choose(prices, key=prices.get)
        return f"{title} — {prices[title]} ₽.", [f"courses.md · {title}"]

    catalog = r"(какие (есть )?курсы( есть)?|список курсов|каталог)[.?! ]*$"
    if not named and re.search(catalog, question.lower()):
        return "\n".join(titles), [f"courses.md · {name}" for name in titles]

    def score(line):
        # Редкое слово «каникулы» информативнее, чем «доступ».
        return sum(1 / frequency[word] for word in sorted(lines[line] & query))

    fields = terms("Цена Нагрузка Старт Программа Преподаватель Заранее", basic) & query
    common = max(courses[COMMON], key=score)
    best = max(score(line) for name in (named or titles) for line in courses[name])
    if score(common) and not (fields and named) and score(common) > best:
        return common, [f"courses.md · {COMMON}"]

    if not named:
        named = [name for name in titles if any(score(line) == best for line in courses[name])]
        if not best or len(named) > 3:
            return "", []

    answers, sources = [], []
    for title in named:
        body = courses[title]
        best = max(map(score, body))
        picked = [line for line in body if fields & lines[line] or (best and score(line) >= 0.75 * best)]
        if not picked and query:
            continue
        if not picked:
            picked = body[:4]
        answers.append(title + "\n" + "\n".join(picked))
        sources.append(f"courses.md · {title}")
    return "\n\n".join(answers), sources
