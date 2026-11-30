"""Order numbers (migration 0021) and the caller-scoped lookup behind the customer-facing sentences."""

from __future__ import annotations

import re
import uuid

import asyncpg
import pytest
import pytest_asyncio

import shared.db as shared_db
from shared.order_refs import display_input, order_number_for

ALICE = "alice.refs@example.com"
BOB = "bob.refs@example.com"
NUMBER = re.compile(r"^EC-[0-9A-HJKMNP-TV-Z]{8}$")


@pytest_asyncio.fixture
async def db(clean_db: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> asyncpg.Pool:
    monkeypatch.setattr(shared_db, "_pool", clean_db)
    return clean_db


async def _order(db: asyncpg.Pool, email: str, order_id: str | None = None) -> str:
    user_id = await db.fetchval("SELECT id FROM users WHERE email = $1", email) or await db.fetchval(
        "INSERT INTO users (email, password_hash, name, role) VALUES ($1, 'x', 'T', 'customer') RETURNING id", email
    )
    oid = order_id or str(uuid.uuid4())
    await db.execute(
        "INSERT INTO orders (id, user_id, status, total, shipping_address) VALUES ($1, $2, 'placed', 25, '{}')",
        oid,
        user_id,
    )
    return oid


@pytest.mark.asyncio
@pytest.mark.integration
async def test_every_order_gets_a_readable_number_derived_from_its_id(db: asyncpg.Pool) -> None:
    fixed = "9dee7fee-d86b-5cca-a912-4987f224d562"
    await _order(db, ALICE, fixed)
    number = await db.fetchval("SELECT order_number FROM orders WHERE id = $1", fixed)
    assert NUMBER.match(number)
    # Same id, same number: seeded orders keep their numbers across fresh databases, which recordings rely on.
    assert number == await db.fetchval("SELECT order_number_from_uuid($1::uuid)", fixed)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_lookup_is_scoped_to_the_caller(db: asyncpg.Pool) -> None:
    mine = await _order(db, ALICE)
    theirs = await _order(db, BOB)
    assert NUMBER.match(await order_number_for(ALICE, mine) or "")
    assert await order_number_for(ALICE.upper(), mine) == await order_number_for(ALICE, mine)
    assert await order_number_for(ALICE, theirs) is None
    assert await order_number_for(ALICE, "not-a-uuid") is None
    assert await order_number_for("", mine) is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_display_input_replaces_only_the_order_id_and_never_mutates(db: asyncpg.Pool) -> None:
    mine = await _order(db, ALICE)
    theirs = await _order(db, BOB)
    args = {"order_id": mine, "reason": "changed my mind"}
    shown = await display_input(ALICE, args)
    assert NUMBER.match(shown["order_id"]) and shown["reason"] == "changed my mind"
    assert args["order_id"] == mine
    # Another customer's order is left as it was: a sentence must never reveal someone else's order number.
    assert (await display_input(ALICE, {"order_id": theirs}))["order_id"] == theirs
    assert await display_input(ALICE, None) == {}


@pytest.mark.asyncio
async def test_a_failed_lookup_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken:
        async def fetchval(self, *_: object) -> None:
            raise ConnectionError("database down")

    monkeypatch.setattr(shared_db, "get_pool", lambda: _Broken())
    oid = str(uuid.uuid4())
    assert await order_number_for(ALICE, oid) is None
    assert await display_input(ALICE, {"order_id": oid}) == {"order_id": oid}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_workflow_resolves_an_order_number_only_among_the_callers_orders(db: asyncpg.Pool) -> None:
    from orchestrator.modes.workflow_mode import _order_id_for_number
    from shared.context import current_user_email

    mine = await _order(db, ALICE)
    theirs = await _order(db, BOB)
    my_number = await db.fetchval("SELECT order_number FROM orders WHERE id = $1", mine)
    their_number = await db.fetchval("SELECT order_number FROM orders WHERE id = $1", theirs)
    token = current_user_email.set(ALICE)
    try:
        assert await _order_id_for_number(my_number.lower()) == mine
        assert await _order_id_for_number(their_number) is None
    finally:
        current_user_email.reset(token)
