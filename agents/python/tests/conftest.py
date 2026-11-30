"""
Shared pytest fixtures for every agents/ test module.

Policy:
- Never mock the database. Tests that touch DB use the `postgres_pool` fixture
  which provisions a real Postgres container via testcontainers.
- Never mock Redis either, for the same reason — tests that touch it use the
  `redis_client` fixture (a real container via testcontainers).
- Never call a real LLM. Tests use the `fake_chat_client` fixture.
- Session-scoped containers so the test suite is fast; per-test clean slate
  via the `clean_db`/`redis_client` fixtures (truncate/flush between tests,
  keep the container itself running for the whole session).
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
import redis.asyncio as redis_asyncio
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

# The product default is A2A_IDENTITY=token (and outside development anything else is refused at startup). Most of
# this suite drives specialists the way a caller with plain x-user-* headers would: protocol conformance, limits,
# resume authorization. It pins that mode explicitly here rather than inherit a default it was not written for;
# tests about the identity modes set the one they exercise (test_a2a_identity_defaults.py covers the defaults).
os.environ.setdefault("A2A_IDENTITY", "both")

REPO_ROOT = Path(__file__).resolve().parents[3]
POSTGRES_DIR = REPO_ROOT / "docker" / "postgres"


def _load_migrate():
    """Import scripts/migrate.py by path (the repo root is not on sys.path here)."""
    import importlib.util
    import sys

    name = "ecommerce_migrate"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / "migrate.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def pytest_configure(config: pytest.Config) -> None:
    """Fail fast with a clear message if agent_framework's __init__.py got wiped.

    A plain `uv sync` re-resolution has been observed to leave this file
    empty. Root cause: uv hardlinks installed site-packages files back into
    its shared cache on Linux, so any in-place write to the file — e.g. an
    older version of patch_maf.py's write_text() — truncates the cache's
    copy too, corrupting every future `uv sync` (in this or any other
    project) that resolves to the same cache entry. Once the cache itself is
    corrupted, `uv sync --reinstall-package` alone just re-links the same
    broken archive — the cache entry has to be purged first. Without this
    check, the failure mode is a confusing ImportError deep inside an
    unrelated test. See issue #5.
    """
    import agent_framework

    init_path = Path(agent_framework.__file__)
    if init_path.read_text().strip() == "":
        pytest.exit(
            f"agent_framework's __init__.py is empty ({init_path}) — the "
            "installed package is broken. Recover with:\n"
            "  cd agents/python\n"
            "  uv cache clean agent-framework-core\n"
            "  uv sync --reinstall-package agent-framework-core --all-packages --extra dev",
            returncode=1,
        )


# ─────────────────────── Postgres fixture ───────────────────────


@pytest.fixture(scope="session")
def postgres_container() -> Generator[PostgresContainer, None, None]:
    """One Postgres container per test session — fast and isolated."""
    container = PostgresContainer("pgvector/pgvector:pg16", dbname="ecommerce_test")
    container.start()
    try:
        yield container
    finally:
        container.stop()


@pytest.fixture(scope="session")
def database_url(postgres_container: PostgresContainer) -> str:
    url = postgres_container.get_connection_url()
    # testcontainers returns a psycopg driver URL; asyncpg wants plain postgresql://
    return url.replace("postgresql+psycopg2://", "postgresql://")


@pytest_asyncio.fixture(scope="session")
async def _schema_applied(database_url: str) -> None:
    """Apply the production schema once per session: init.sql baseline + migrations in order."""
    await _load_migrate().migrate(database_url, POSTGRES_DIR)


@pytest_asyncio.fixture
async def postgres_pool(
    database_url: str,
    _schema_applied: None,
) -> AsyncGenerator[asyncpg.Pool, None]:
    """Asyncpg pool against the shared test container."""
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=5)
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def clean_db(postgres_pool: asyncpg.Pool) -> AsyncGenerator[asyncpg.Pool, None]:
    """Truncate all data tables before the test; schema stays. Use when the test mutates DB."""
    async with postgres_pool.acquire() as conn:
        tables = await conn.fetch(
            """
            SELECT tablename FROM pg_tables
            WHERE schemaname = 'public'
              AND tablename NOT LIKE 'pg_%'
              AND tablename <> 'schema_migrations'
            """
        )
        if tables:
            # The autonomy log is append-only and refuses a TRUNCATE that would destroy rows; clearing it between
            # tests goes through the one named reset path, like the seeder's.
            await conn.execute("SELECT reset_autonomy_log()")
            names = ", ".join(f'"{row["tablename"]}"' for row in tables)
            await conn.execute(f"TRUNCATE TABLE {names} RESTART IDENTITY CASCADE")
    yield postgres_pool


# ─────────────────────── Redis fixture ───────────────────────────


@pytest.fixture(scope="session")
def redis_container() -> Generator[RedisContainer, None, None]:
    """One Redis container per test session, mirroring postgres_container."""
    container = RedisContainer("redis:7-alpine")
    container.start()
    try:
        yield container
    finally:
        container.stop()


@pytest_asyncio.fixture
async def redis_client(redis_container: RedisContainer) -> AsyncGenerator[redis_asyncio.Redis, None]:
    """Real async Redis client against the shared test container, flushed before each test.

    RedisContainer.get_client() returns the sync `redis.Redis` — build the
    async client ourselves from the same host/port so it matches what
    shared/rate_limit.py actually uses at runtime (redis.asyncio.Redis).
    """
    client = redis_asyncio.Redis(
        host=redis_container.get_container_host_ip(),
        port=int(redis_container.get_exposed_port(6379)),
        decode_responses=True,
    )
    try:
        await client.flushdb()
        yield client
    finally:
        await client.aclose()


# ─────────────────────── Fake LLM fixtures ──────────────────────


class FakeChatClient:
    """
    Deterministic stand-in for the MAF ChatClient. Queue canned responses and
    assert on observed inputs. No real LLM traffic.
    """

    def __init__(self) -> None:
        self._responses: list[str] = []
        self.call_count: int = 0
        self.received_prompts: list[list[dict[str, Any]]] = []

    def enqueue(self, *responses: str) -> FakeChatClient:
        self._responses.extend(responses)
        return self

    async def complete(self, messages: list[dict[str, Any]], **_kwargs: Any) -> str:
        self.call_count += 1
        self.received_prompts.append(messages)
        if not self._responses:
            raise RuntimeError("FakeChatClient has no enqueued responses. Call enqueue(...) before invoking.")
        return self._responses.pop(0)


@pytest.fixture
def fake_chat_client() -> FakeChatClient:
    return FakeChatClient()


# ─────────────────────── Canary fixture ─────────────────────────


@pytest.fixture
def sample_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """
    A minimal set of env vars every service needs. Use monkeypatch to set more per test.
    Keeps tests from accidentally reading the developer's real .env.
    """
    env = {
        "LLM_PROVIDER": "openai",
        "OPENAI_API_KEY": "test-key",
        "LLM_MODEL": "gpt-4.1",
        "JWT_SECRET": "test-secret-" + "0" * 48,
        "AGENT_SHARED_SECRET": "test-agent-secret",
        "OTEL_ENABLED": "false",
        "DATABASE_URL": os.environ.get("DATABASE_URL", "postgresql://test:test@localhost/test"),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return env
