"""Context assembly under the 6,000-token input budget (Section F §2.3).

Over budget the rule is: drop the summary first, then the oldest turns, never
the facts and never the current turn. Token counts are the usual rough estimate
(four characters to a token) because a real tokeniser for one model is not worth
the dependency, and the budget is a ceiling rather than a target.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from .config import Budgets
from .db import Database
from .persona import build_system_prompt
from .tools.base import ToolSpec


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def estimate_messages(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        total += 4  # per-message overhead in the chat format
        total += estimate_tokens(str(message.get("content") or ""))
        if message.get("tool_calls"):
            total += estimate_tokens(json.dumps(message["tool_calls"]))
    return total


@dataclass
class ContextBundle:
    messages: list[dict[str, Any]]
    tokens: int
    blocks: dict[str, int] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"tokens": self.tokens, "blocks": self.blocks, "dropped": self.dropped}


def _facts_block(db: Database, query: str, cap: int) -> tuple[str, int]:
    # Pinned facts come first and always: they are who he is, not something that
    # should fall out of the prompt because a turn has a lot of history.
    rows = list(db.pinned_facts(limit=24)) + list(db.facts_for_context(query, limit=20))
    seen: set[int] = set()
    rows = [row for row in rows if not (int(row["id"]) in seen or seen.add(int(row["id"])))]
    if not rows:
        return "", 0
    lines: list[str] = []
    used = 0
    touched: list[int] = []
    for row in rows:
        line = f"- {row['key']}: {row['value']}"
        cost = estimate_tokens(line)
        if used + cost > cap:
            break
        lines.append(line)
        used += cost
        touched.append(int(row["id"]))
    db.touch_facts(touched)
    if not lines:
        return "", 0
    return "WHAT YOU ALREADY KNOW\n" + "\n".join(lines), used


def _tasks_block(db: Database, cap: int) -> tuple[str, int]:
    rows = db.open_tasks(limit=10)
    if not rows:
        return "", 0
    lines = []
    used = 0
    for row in rows:
        line = f"- {row['title']}" + (f" (due {row['due']})" if row["due"] else "")
        cost = estimate_tokens(line)
        if used + cost > cap:
            break
        lines.append(line)
        used += cost
    if not lines:
        return "", 0
    return "OPEN TASKS\n" + "\n".join(lines), used


def _tools_block(specs: list[ToolSpec], cap: int) -> tuple[str, int]:
    if not specs:
        return "", 0
    names = ", ".join(spec.name for spec in specs)
    text = f"TOOLS AVAILABLE THIS TURN: {names}"
    cost = estimate_tokens(text)
    return (text, cost) if cost <= cap else ("", 0)


def _summary_block(db: Database, session_id: str, cap: int) -> tuple[str, int]:
    row = db.one(
        "SELECT text FROM summaries WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,)
    )
    if not row:
        return "", 0
    text = f"EARLIER IN THIS CONVERSATION\n{row['text']}"
    cost = estimate_tokens(text)
    if cost > cap:
        return "", 0
    return text, cost


def build_context(
    db: Database,
    budgets: Budgets,
    session_id: str,
    utterance: str,
    tool_specs: list[ToolSpec],
    extra_system: Optional[str] = None,
    history_limit: int = 8,
) -> ContextBundle:
    # An edited prompt from the Server tab wins over the shipped one, and the
    # timestamp plus the caller's extra_system still get appended to it.
    system = build_system_prompt(override=db.persona_current()) + (extra_system or "")
    system_cost = estimate_tokens(system)

    tools_text, tools_cost = _tools_block(tool_specs, budgets.tools)
    facts_text, facts_cost = _facts_block(db, utterance, budgets.facts)
    tasks_text, tasks_cost = _tasks_block(db, budgets.tasks)
    summary_text, summary_cost = _summary_block(db, session_id, budgets.summary)
    current_cost = estimate_tokens(utterance)

    # Recent turns get whatever is left of their slice, newest first, then reversed.
    history_rows = db.recent_turns(session_id, limit=history_limit)
    history: list[dict[str, Any]] = []
    history_cost = 0
    for row in reversed(history_rows):
        message = {"role": row["role"], "content": row["text"]}
        cost = estimate_tokens(row["text"]) + 4
        if history_cost + cost > budgets.recent_turns:
            break
        history.insert(0, message)
        history_cost += cost

    blocks = {
        "system": system_cost,
        "tools": tools_cost,
        "facts": facts_cost,
        "tasks": tasks_cost,
        "summary": summary_cost,
        "recent_turns": history_cost,
        "current": current_cost,
    }
    dropped: list[str] = []

    def total() -> int:
        return sum(blocks.values())

    # Drop order from the plan: summary first, then oldest turns.
    if total() > budgets.total and summary_text:
        dropped.append("summary")
        summary_text, blocks["summary"] = "", 0
    while total() > budgets.total and len(history) > 1:
        removed = history.pop(0)
        blocks["recent_turns"] -= estimate_tokens(str(removed["content"])) + 4
        if "oldest_turns" not in dropped:
            dropped.append("oldest_turns")

    preamble = "\n\n".join(part for part in (tools_text, facts_text, tasks_text, summary_text) if part)
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    if preamble:
        messages.append({"role": "system", "content": preamble})
    messages.extend(history)
    messages.append({"role": "user", "content": utterance})

    return ContextBundle(
        messages=messages,
        tokens=estimate_messages(messages),
        blocks=blocks,
        dropped=dropped,
    )
