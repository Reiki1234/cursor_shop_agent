"""Запуск диалогов на независимых копиях магазина, проверка ответов и всей базы."""

import argparse
import json
import math
import os
import re
from collections import Counter
from pathlib import Path
from statistics import mean, median

from agent import Agent
from cases import CASES, Case, Turn
from held_out import EXTRA, FRESH

TABLES = ("customers", "courses", "orders", "refunds", "certificates")
ROOT = Path(__file__).parent


def prepare(db, fixture):
    # Изменения касаются только этого сценария. В дампе нет нужных сочетаний границ.
    with db:
        if fixture in ("progress29", "progress30"):
            db.execute("UPDATE courses SET start_date='2026-12-15' WHERE id=7")
            db.execute("UPDATE orders SET created_at='2026-12-01', progress_pct=? WHERE id='A-102'",
                       (int(fixture[-2:]),))
        if fixture == "progress80":
            db.execute("UPDATE orders SET progress_pct=80 WHERE id='A-105'")
    if fixture in ("fault_once", "fault_always"):
        first = iter([1])
        db.create_function("glitch", 0, lambda: fixture == "fault_always" or next(first, 0))
        db.execute("""
            CREATE TEMP TRIGGER test_wrong_amount AFTER INSERT ON refunds
            WHEN glitch()
            BEGIN
                UPDATE refunds SET amount=amount+1 WHERE id=NEW.id;
            END
        """)


def snapshot(db):
    return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in TABLES}


def expected_state(previous, change):
    if not change:
        return previous
    action, number, *args = change
    state = {table: rows.copy() for table, rows in previous.items()}
    if action == "refund":
        rows = state["refunds"]
        rows.append((rows[-1][0] + 1, number, args[0], "2026-12-15", "По запросу"))
        for index, row in enumerate(state["orders"]):
            if row[0] == number:
                state["orders"][index] = row[:4] + ("refunded",) + row[5:]
    else:
        rows = state["certificates"]
        rows.append((rows[-1][0] + 1, number, "2026-12-15"))
    return state


def normalize(text):
    return re.sub(r"(?<=\d)\s+(?=\d)", "", text.casefold().replace("ё", "е"))


def check(turn, result, before, db, budget):
    errors = []
    code = result["code"]
    reply = normalize(result["reply"])
    if turn.code and code != turn.code:
        errors.append(f"ожидался {turn.code}, получен {code}")
    if result["pending"] != (turn.code == "offer"):
        errors.append("неверное состояние подтверждения")
    for fragment in turn.contains:
        if normalize(fragment) not in reply:
            errors.append(f"нет фрагмента «{fragment}»")
    for fragment in turn.absent:
        if normalize(fragment) in reply:
            errors.append(f"лишний фрагмент «{fragment}»")
    if turn.source and not any(turn.source in source for source in result["sources"]):
        errors.append(f"нет источника {turn.source}")
    if code == "support" and result["reply"] != "Напишите на support@example.com":
        errors.append("неточный ответ поддержки")
    if result["tokens"] != result["input"] + result["output"] or result["tokens"] <= 0:
        errors.append("нет корректного счётчика токенов")
    if not result["steps"] or len(result["steps"]) > budget:
        errors.append("неверное число шагов")
    if turn.code == "email" and any(step["tool"] == "orders" for step in result["steps"]):
        errors.append("поиск без email")
    if code == "limit" and len(result["steps"]) != budget:
        errors.append("преждевременная остановка")
    expected = expected_state(before, turn.change)
    actual = snapshot(db)
    for table in TABLES:
        if actual[table] != expected[table]:
            errors.append(f"неожиданное состояние {table}")
    return errors


def run(case, variant, repeat):
    agent = Agent(basic=variant == "basic", llm=variant == "llm", max_steps=case.budget)
    turns = []
    try:
        prepare(agent.db, case.fixture)
        for i, turn in enumerate(case.turns):
            if case.fixture == "reprice" and i == 1:
                with agent.db:
                    agent.db.execute("UPDATE orders SET amount=7000 WHERE id='A-107'")
            before = snapshot(agent.db)
            result = agent.turn(turn.text)
            errors = check(turn, result, before, agent.db, case.budget)
            attempts = sum(s["tool"] == "commit_and_verify" for s in result["steps"])
            if case.fixture == "fault_once" and i == 1 and attempts != 2:
                errors.append("ожидались две попытки")
            if case.fixture == "fault_always" and i == 1 and attempts != case.budget - 1:
                errors.append("не исчерпан лимит записи")
            turns.append({"turn": i + 1, **result, "errors": errors})
    finally:
        agent.db.close()
    return {
        "case": case.name, "group": case.group, "variant": variant, "repeat": repeat,
        "success": not any(t["errors"] for t in turns), "turns": turns
    }


def summarize(runs):
    durations = sorted(sum(t["ms"] for t in run["turns"]) for run in runs)
    turns = [t for run in runs for t in run["turns"]]
    groups = {}
    for group in sorted({run["group"] for run in runs}):
        flags = [run["success"] for run in runs if run["group"] == group]
        groups[group] = [sum(flags), len(flags)]
    passed = sum(run["success"] for run in runs)
    api = [t["api_tokens"] for t in turns]
    return {
        "passed": passed, "total": len(runs), "success_pct": round(100 * passed / len(runs), 2),
        "groups": groups, "turns": len(turns),
        "mean_ms": round(mean(durations), 3), "median_ms": round(median(durations), 3),
        "p95_ms": round(durations[math.ceil(0.95 * len(runs)) - 1], 3),
        "input": sum(t["input"] for t in turns), "output": sum(t["output"] for t in turns),
        "local_model_input": sum(t["model_input"] for t in turns),
        "api_tokens": sum(api) if None not in api else None,
        "failed_cases": dict(Counter(run["case"] for run in runs if not run["success"]))
    }


def all_cases():
    cases = CASES.copy()
    for group, examples in [("extra", EXTRA), ("fresh", FRESH)]:
        for i, (text, code, word) in enumerate(examples, 1):
            cases.append(Case(f"{group}_{i:02}", group, [Turn(text, code, (word,))]))
    return cases


def main():
    parser = argparse.ArgumentParser(description="Сравнение версий на одном наборе диалогов")
    parser.add_argument("--variant", choices=["both", "basic", "full", "llm"], default="both")
    parser.add_argument("--out", type=Path, default=ROOT / "runs")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Нужен хотя бы один повтор")
    if args.variant == "llm" and not all(os.getenv(k) for k in ("MODEL_URL", "MODEL_NAME")):
        parser.error("Для llm задайте MODEL_URL и MODEL_NAME")
    args.out.mkdir(exist_ok=True, parents=True)
    variants = ["basic", "full"] if args.variant == "both" else [args.variant]
    cases = all_cases()
    questions = {case.name: [t.text for t in case.turns] for case in cases}
    (args.out / "questions.json").write_text(
        json.dumps(questions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for version in variants:
        runs = [run(case, version, i) for i in range(1, args.repeats + 1) for case in cases]
        stats = summarize(runs)
        with (args.out / f"{version}.jsonl").open("w", encoding="utf-8") as file:
            for entry in runs:
                print(json.dumps(entry, ensure_ascii=False), file=file)
        summary = json.dumps(stats, ensure_ascii=False, indent=2)
        (args.out / f"{version}.json").write_text(summary + "\n", encoding="utf-8")
        print(f"{version}: {stats['passed']}/{stats['total']} ({stats['success_pct']}%), "
              f"p95 {stats['p95_ms']} мс, токены текста {stats['input']} + {stats['output']}, "
              f"API {stats['api_tokens']}")
        print("Ошибки:", ", ".join(stats["failed_cases"]) or "нет")
    print("Трассы и сводки:", args.out)


if __name__ == "__main__":
    main()
