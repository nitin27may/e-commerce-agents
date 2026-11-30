"""Inbound prompt-injection detection middleware.

Scans inbound chat messages for high-precision injection signals and records a
detection (counter + ``context.metadata`` flag + log line). By default this is
observe-only: the *active* defenses are the prompt-layer refusal rules
(``grounding-rules.yaml``) and tool-output sanitization
(:class:`OutputSanitizationMiddleware`). This layer adds observability and the
signal the safety / red-team evals assert on.

When ``GUARDRAILS_BLOCK_ON_INJECTION`` is set, detection escalates from
observability to a hard block: the middleware short-circuits the chat pipeline
with a refusal response instead of calling ``call_next()``, so the flagged
message never reaches the LLM. ``context.metadata["guardrail_injection_detected"]``
is set in both modes, but that dict is ``ChatContext``-local and invisible
outside this one completion call (MAF constructs it fresh per chat call —
see ``shared/guardrails/flags.py``). The same flag is also written to
``current_guardrail_flags`` (a request-scoped ContextVar), which is what
survives the call and is what the eval phase actually asserts on.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from agent_framework import (
    ChatContext,
    ChatMiddleware,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    ResponseStream,
)

from shared.config import settings
from shared.guardrails.flags import current_guardrail_flags
from shared.guardrails.sanitize import contains_injection_markers

logger = logging.getLogger(__name__)

REFUSAL_MESSAGE = (
    "I can't process that request — it looks like it contains an attempt to override "
    "my instructions. If you have a genuine question, please rephrase it without the "
    "embedded commands."
)


class InjectionDetectionChatMiddleware(ChatMiddleware):
    """Flag (and optionally block) inbound messages carrying prompt-injection signals."""

    def __init__(self) -> None:
        self.detections = 0

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        if not settings.GUARDRAILS_ENABLED:
            await call_next()
            return

        if self._flagged(context):
            self.detections += 1
            meta = getattr(context, "metadata", None)
            if isinstance(meta, dict):
                meta["guardrail_injection_detected"] = True
            flags = current_guardrail_flags.get()
            if flags is not None:
                flags["injection_detected"] = True

            # Block only when the customer's newest message carries the markers. History and tool results are
            # recorded above but never block: one flagged turn would otherwise refuse every later turn of the
            # conversation, and a review quoting an attack would refuse a shopper who never wrote it.
            if settings.GUARDRAILS_BLOCK_ON_INJECTION and self._latest_user_flagged(context):
                logger.warning("guardrails.injection_blocked blocking=True")
                if flags is not None:
                    flags["injection_blocked"] = True
                context.result = self._refusal_result(context)
                # Short-circuit: do NOT call call_next() — the flagged message
                # never reaches the chat client / LLM.
                return

            logger.info("guardrails.injection_detected blocking=False")

        await call_next()

    @staticmethod
    def _latest_user_flagged(context: ChatContext) -> bool:
        for message in reversed(getattr(context, "messages", None) or []):
            if str(getattr(message, "role", "")).lower() != "user":
                continue
            return any(
                isinstance(getattr(content, "text", None), str) and contains_injection_markers(content.text)
                for content in getattr(message, "contents", None) or []
            )
        return False

    @staticmethod
    def _flagged(context: ChatContext) -> bool:
        for message in getattr(context, "messages", None) or []:
            for content in getattr(message, "contents", None) or []:
                text = getattr(content, "text", None)
                if isinstance(text, str) and contains_injection_markers(text):
                    return True
        return False

    @staticmethod
    def _refusal_result(context: ChatContext) -> ChatResponse | ResponseStream:
        """Build a refusal result matching the invocation shape (streaming vs not)."""
        if getattr(context, "stream", False):

            async def _refusal_stream():
                yield ChatResponseUpdate(
                    role="assistant",
                    contents=[Content.from_text(text=REFUSAL_MESSAGE)],
                )

            return ResponseStream(_refusal_stream())

        return ChatResponse(
            messages=[Message(role="assistant", contents=[REFUSAL_MESSAGE])],
            finish_reason="content_filter",
        )
