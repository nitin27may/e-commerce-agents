"""Follow-ups outside the tool router: every mode reads the earlier turns.

Before, only the tool router passed ``ctx.history`` on. A follow-up in handoff, group chat or a workflow ("is it in
stock?", "return it") arrived with no context: handoff routed it as a new question, the panel debated nothing in
particular, and a workflow searched for the words "buy it" or took the latest order. Handoff is covered in
``test_handoff_orchestration.py``; group chat and the two workflows here.
"""

from __future__ import annotations

from typing import Any

import pytest

import orchestrator.modes.group_chat_mode as group_chat_mode
import orchestrator.modes.workflow_mode as workflow_mode

SONY = "11111111-1111-5111-8111-111111111111"
DYSON = "22222222-2222-5222-8222-222222222222"
ORDER = "33333333-3333-5333-8333-333333333333"
LATEST = "44444444-4444-5444-8444-444444444444"

HISTORY = [
    {"role": "user", "content": "Show me the Sony WH-1000XM5"},
    {"role": "assistant", "content": f'Here it is.\n```product\n{{"id": "{SONY}", "name": "Sony WH-1000XM5"}}\n```'},
]


# ─────────────────────────────── group chat ────────────────────────────────


def test_panelists_see_a_bounded_slice_of_the_conversation() -> None:
    history = [{"role": "user", "content": f"turn {i} " + "x" * 900} for i in range(10)]
    earlier = group_chat_mode._format_earlier(history)
    assert earlier.count("\n") == group_chat_mode._EARLIER_TURNS - 1
    assert "turn 9" in earlier and "turn 3" not in earlier
    assert all(len(line) <= len("user: ") + group_chat_mode._EARLIER_CHARS for line in earlier.splitlines())
    assert group_chat_mode._format_earlier([{"role": "system", "content": "never"}]) == ""


def test_the_mode_hands_the_history_to_its_panelists(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def factory(name: str, instructions: str, history: Any = None) -> Any:
        seen.append(history)
        return lambda q, t: "ok"

    monkeypatch.setattr(group_chat_mode, "_make_agent_responder", factory)
    group_chat_mode.GroupChatMode()._resolve_panelists(HISTORY)
    assert seen and all(h is HISTORY for h in seen)


# ─────────────────────────────── workflows ─────────────────────────────────


def _search_returning(product_id: str, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import product_discovery.tools as tools

    async def search(query: str, limit: int) -> list[dict[str, str]]:
        return [{"id": product_id, "name": name}]

    monkeypatch.setattr(tools, "search_products", search)


@pytest.mark.asyncio
async def test_a_follow_up_researches_the_product_on_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    _search_returning(DYSON, "Dyson V15 Detect", monkeypatch)  # whatever "buy it" happens to match
    assert await workflow_mode._resolve_product_id("is now a good time to buy it?", HISTORY) == (SONY, None)


@pytest.mark.asyncio
async def test_a_product_the_message_names_wins_over_the_history(monkeypatch: pytest.MonkeyPatch) -> None:
    _search_returning(DYSON, "Dyson V15 Detect", monkeypatch)
    assert await workflow_mode._resolve_product_id("what about the Dyson?", HISTORY) == (DYSON, None)
    _search_returning(SONY, "Sony WH-1000XM5", monkeypatch)
    assert await workflow_mode._resolve_product_id("Is now a good time to buy the XM5?", []) == (SONY, None)


def _orders(monkeypatch: pytest.MonkeyPatch, numbers: dict[str, str]) -> None:
    import order_management.tools as tools

    async def details(order_id: str) -> dict[str, Any]:
        return {"order_id": order_id, "total": 99.0}

    async def latest(limit: int) -> list[dict[str, Any]]:
        return [{"order_id": LATEST, "total": 10.0}]

    async def by_number(number: str) -> str | None:
        return numbers.get(number.upper())

    monkeypatch.setattr(tools, "get_order_details", details)
    monkeypatch.setattr(tools, "get_user_orders", latest)
    monkeypatch.setattr(workflow_mode, "_order_id_for_number", by_number)


@pytest.mark.asyncio
async def test_return_it_means_the_order_just_discussed(monkeypatch: pytest.MonkeyPatch) -> None:
    _orders(monkeypatch, {"EC-XEZERBWA": ORDER})
    history = [{"role": "assistant", "content": "Order EC-XEZERBWA was delivered on Nov 18."}]
    assert await workflow_mode._resolve_order("I want to return it", history) == (ORDER, 99.0, None)


@pytest.mark.asyncio
async def test_an_order_number_in_the_message_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    _orders(monkeypatch, {"EC-XEZERBWA": ORDER})
    assert await workflow_mode._resolve_order("return ec-xezerbwa please", []) == (ORDER, 99.0, None)


@pytest.mark.asyncio
async def test_with_nothing_to_go_on_it_is_still_the_latest_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _orders(monkeypatch, {})
    assert await workflow_mode._resolve_order("I want to return my last order", []) == (LATEST, 10.0, None)
    # Another customer's number resolves to nothing (the lookup is scoped), so it falls back the same way.
    assert await workflow_mode._resolve_order("return EC-ZZZZZZZZ", []) == (LATEST, 10.0, None)
