"""A2A user identity: token by default, and nothing weaker outside development.

``both`` (headers plus a signed token) used to be the default. A specialist then trusted plain ``x-user-*`` headers
from anyone holding the shared secret, so a leaked secret could act as any user or role. The default is now
``token``, and outside development the settings refuse ``headers`` / ``both`` and a key that is empty or equal to the
shared secret. Development only warns, so a local stack needs no extra configuration.
"""

from __future__ import annotations

import secrets

import pytest
from pydantic import ValidationError

from shared.config import Settings

SHARED = secrets.token_hex(32)
KEY = secrets.token_hex(32)


def _settings(**overrides: str) -> Settings:
    base = {
        "LLM_PROVIDER": "replay",
        "JWT_SECRET": secrets.token_hex(32),
        "AGENT_SHARED_SECRET": SHARED,
        "OTEL_ENABLED": "false",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[arg-type]


def test_the_default_is_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("A2A_IDENTITY", raising=False)
    assert _settings(ENVIRONMENT="development").A2A_IDENTITY == "token"


@pytest.mark.parametrize("mode", ["headers", "both"])
def test_production_refuses_header_identity(mode: str) -> None:
    with pytest.raises(ValidationError, match="trusts plain identity headers"):
        _settings(ENVIRONMENT="production", A2A_IDENTITY=mode, A2A_IDENTITY_KEY=KEY)


@pytest.mark.parametrize("key", ["", SHARED])
def test_production_refuses_a_key_that_is_not_distinct(key: str) -> None:
    with pytest.raises(ValidationError, match="A2A_IDENTITY_KEY must be set, and differ"):
        _settings(ENVIRONMENT="production", A2A_IDENTITY="token", A2A_IDENTITY_KEY=key)


def test_production_accepts_token_with_a_distinct_key() -> None:
    assert _settings(ENVIRONMENT="production", A2A_IDENTITY="token", A2A_IDENTITY_KEY=KEY).A2A_IDENTITY == "token"


def test_development_only_warns(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING")
    assert _settings(ENVIRONMENT="development", A2A_IDENTITY="token", A2A_IDENTITY_KEY="").A2A_IDENTITY == "token"
    assert "a2a_identity_key_not_distinct" in caplog.text
    assert _settings(ENVIRONMENT="development", A2A_IDENTITY="both").A2A_IDENTITY == "both"
