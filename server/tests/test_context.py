"""The 6k context budget: what gets dropped, in what order, and what never does."""

from __future__ import annotations

from jarvis_v6.config import Budgets
from jarvis_v6.context import build_context, estimate_tokens


def seed(db, session_id: str, turns: int = 220) -> None:
    for index in range(turns):
        db.add_turn(session_id, "dev_ctx", "user" if index % 2 == 0 else "assistant", f"message {index} " * 20)
    db.execute(
        "INSERT INTO summaries(session_id,upto_turn,text,ts) VALUES(?,?,?,?)",
        (session_id, 200, "Earlier: a long summary about breadboards and resistor readings. " * 20, 0.0),
    )
    db.upsert_fact("exam.linear_circuits_b", "2026-12-19", "turn", 0.9)
    db.add_task("finish the problem set", "2026-12-15")


def test_budget_is_respected_and_facts_survive(db) -> None:
    seed(db, "sess_ctx")
    specs = []
    bundle = build_context(db, Budgets(), "sess_ctx", "what about the exam", specs)
    assert bundle.tokens <= Budgets().total * 1.1
    rendered = "\n".join(str(m["content"]) for m in bundle.messages)
    assert "exam.linear_circuits_b" in rendered, "facts must never be dropped"
    assert "what about the exam" in rendered, "the current turn must never be dropped"
    if bundle.dropped:
        assert bundle.dropped[0] == "summary", "the summary goes first"


def test_summary_is_dropped_before_history(db) -> None:
    seed(db, "sess_ctx2")
    tight = Budgets(total=1200, recent_turns=1400)
    bundle = build_context(db, tight, "sess_ctx2", "and then", [])
    assert "summary" in bundle.dropped
    rendered = "\n".join(str(m["content"]) for m in bundle.messages)
    assert "EARLIER IN THIS CONVERSATION" not in rendered


def test_history_is_newest_first_and_ordered(db) -> None:
    for index in range(6):
        db.add_turn("sess_ord", "dev", "user", f"turn {index}")
    bundle = build_context(db, Budgets(), "sess_ord", "now", [])
    contents = [m["content"] for m in bundle.messages if m["role"] == "user"]
    assert contents[-1] == "now"
    assert contents[-2] == "turn 5", "history must be chronological and end at the newest"


def test_token_estimate_is_cheap_and_monotonic() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("hello world") >= 2
    assert estimate_tokens("x" * 400) > estimate_tokens("x" * 40)
