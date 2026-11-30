"""Lightweight A2A-compatible host for specialist agents.

Single execution path: every request goes through MAF's native
``agent.run()`` / ``agent.run(..., stream=True)``. The ``Agent`` object
itself owns its tools, system prompt, and context-provider chain, so
this module just threads the A2A request into the right MAF call.

The legacy custom OpenAI chat-completions tool loop that used to live
here (``_run_agent_with_tools`` / ``_run_agent_with_tools_stream``)
was removed once production Azure deployments were confirmed compatible
with MAF native execution — see
``plans/refactor/03-retire-agent-host-custom-loop.md``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from shared.a2a_server import A2AMount, mount_a2a
from shared.context import current_session_id
from shared.log_safe import log_safe
from shared.prompt_loader import load_model_override, validate_model_overrides
from shared.readiness import register_readiness
from shared.replay_client import ReplayFixtureMissingError
from shared.replay_miss import (
    REPLAY_MISS_BODY,
    REPLAY_MISS_EVENT,
    REPLAY_MISS_STATUS,
    begin_miss_tracking,
    raise_if_specialist_missed,
)
from shared.run_usage import served_model, to_wire_usage
from shared.sse import sse_frame

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ─────────────────────── MAF-native execution ───────────────────────


def _history_as_maf_messages(history: list[dict] | None, user_message: str) -> list[Any]:
    """Convert the A2A history payload + current user message into MAF
    :class:`agent_framework.Message` objects. ``agent.run`` handles the
    rest (threading, tool-calling, context providers).
    """
    from agent_framework import Message

    messages: list[Any] = []
    if history:
        for entry in history:
            role = entry.get("role")
            content = entry.get("content")
            if role in ("user", "assistant") and content:
                messages.append(Message(role=role, contents=[content]))
    messages.append(Message(role="user", contents=[user_message]))
    return messages


def _run_options(agent: Any = None) -> dict[str, Any]:
    """Per-run chat options applied to every agent. Pins the sampling
    temperature so the same query yields consistent answers (the provider
    default of ~1.0 makes identical prompts diverge — see LLM_TEMPERATURE). An empty
    LLM_TEMPERATURE omits the option entirely.

    Run-level options win over an ``Agent``'s ``default_options``, so an agent's own
    ``model: {temperature}`` block (config/prompts/<agent>.yaml) is applied here, by the
    agent's name, rather than left to ``default_options``.
    """
    from shared.config import settings

    temperature = settings.LLM_TEMPERATURE
    override = load_model_override(str(getattr(agent, "name", "") or ""))
    if override is not None and override.temperature is not None:
        temperature = override.temperature
    # None (LLM_TEMPERATURE set empty) sends no option: gpt-5.x rejects the parameter outright.
    if temperature is None:
        return {}
    return {"temperature": temperature}


def _note_user_message(user_message: str) -> None:
    """Tell the grounding ledger what the caller typed this turn (not history): an amount or id the answer
    echoes from it is the user's own, not a figure the model made up."""
    from shared.grounding.ledger import current_grounding_ledger

    ledger = current_grounding_ledger.get()
    if ledger is not None:
        ledger.note_user_text(user_message)


async def _run_agent_native(
    agent: Any,
    user_message: str,
    history: list[dict] | None = None,
    metadata_box: dict[str, Any] | None = None,
) -> str:
    """Run an agent via MAF's native execution path and return answer text.

    ``metadata_box``, if given, is filled in place with the response's
    ``additional_properties`` (e.g. the grounding report
    ``GroundingVerificationMiddleware`` attaches) plus its ``usage_details``
    under the reserved ``_maf_usage`` key (``UsageDetails`` is a TypedDict
    with ``input_token_count``/``output_token_count`` — see
    ``evals/harness.py::ProductionRunner`` for the first real consumer). A
    plain ``str`` return can't carry that side-channel data.
    """
    messages = _history_as_maf_messages(history, user_message)
    _note_user_message(user_message)
    begin_miss_tracking()
    response = await agent.run(messages, options=_run_options(agent))
    raise_if_specialist_missed()
    refused: dict[str, str] = {}
    notice = await park_pending_approvals(agent, response, refused, user_message)
    if metadata_box is not None:
        metadata_box.update(getattr(response, "additional_properties", None) or {})
        usage = getattr(response, "usage_details", None)
        if usage:
            metadata_box["_maf_usage"] = dict(usage)
        if model := served_model(response):
            metadata_box["_maf_model"] = model
        if parked := approval_requests(response):
            # A call a pre-park check refused was requested by the model but never parked: say so, so a caller
            # (the eval harness) does not count it as a human-approval request.
            for call in parked:
                if call["tool_name"] in refused:
                    call["refused"] = refused[call["tool_name"]]
            metadata_box["_maf_approval_requests"] = parked
    text = response.text or ""
    if notice:
        text = f"{text}\n\n{notice}" if text else notice
    return text


async def park_pending_approvals(
    agent: Any, response: Any, refused: dict[str, str] | None = None, user_message: str | None = None
) -> str:
    """Make a call MAF parked for approval durable, and return the sentence the user reads (``""`` if none).

    ``@tool(approval_mode="always_require")`` stops the run before function middleware, so
    ``HITLFunctionMiddleware`` never sees the call and the response text is empty. The only trace is a
    ``function_approval_request`` in ``response.user_input_requests``. Each one becomes a
    ``tool_approval_requests`` row plus its inbox approval (``shared.hitl.park_gated_call``, idempotent), owned by
    the forwarded user, and the tool is never executed here. Before that, ``shared.park_prechecks`` runs the tool's
    role guard and its cheap preconditions (ownership, status, window): a call that can never succeed gets a
    sentence saying why and no row. Then the customer is asked to confirm the exact action
    (``shared.customer_confirmation``, not an approval): the first request for a call only opens that question, and
    the call parks only when it arrives again after the user's own explicit yes. ``user_message`` is what this
    request was sent as, the fallback when there is no stored conversation to read the user's real words from. No
    identity, or a database error (including in a precheck), fails closed: the user is told nothing was changed.
    """
    from shared import customer_confirmation
    from shared.config import settings
    from shared.context import current_session_id, current_user_email, current_user_role
    from shared.hitl import PARK_FAILED_REPLY, park_gated_call, parked_reply
    from shared.park_prechecks import precheck_gated_call

    sentences: list[str] = []
    for request in getattr(response, "user_input_requests", None) or []:
        if getattr(request, "type", None) != "function_approval_request":
            continue
        call = getattr(request, "function_call", None)
        name = getattr(call, "name", None)
        if not name:
            continue
        try:
            arguments = call.parse_arguments()
        except Exception:
            arguments = None
        tool_input = arguments if isinstance(arguments, dict) else {}
        email = current_user_email.get("")
        if not email:
            logger.warning("hitl.park_refused reason=no_identity tool=%s", log_safe(name))
            sentences.append(PARK_FAILED_REPLY)
            continue
        try:
            if refusal := await precheck_gated_call(
                agent, str(name), tool_input, user_email=email, role=current_user_role.get("")
            ):
                sentences.append(refusal.sentence)
                if refused is not None:
                    refused[str(name)] = refusal.reason
                continue
            confirmation = None
            if settings.CUSTOMER_CONFIRMATION_ENABLED:
                confirmation = await customer_confirmation.evaluate(
                    user_email=email,
                    session_id=current_session_id.get("") or None,
                    tool_name=str(name),
                    tool_input=tool_input,
                    user_message=user_message,
                )
                if confirmation.kind in (customer_confirmation.ASK, customer_confirmation.DECLINED):
                    sentences.append(confirmation.sentence or PARK_FAILED_REPLY)
                    if refused is not None:
                        refused[str(name)] = (
                            "confirmation" if confirmation.kind == customer_confirmation.ASK else "declined"
                        )
                    logger.info("hitl.confirmation tool=%s outcome=%s", log_safe(name), log_safe(confirmation.kind))
                    continue
            try:
                request_id, created = await park_gated_call(
                    user_email=email,
                    session_id=current_session_id.get("") or None,
                    agent_name=str(getattr(agent, "name", "") or "unknown"),
                    tool_name=str(name),
                    tool_input=tool_input,
                )
            except Exception:
                if confirmation is not None and confirmation.confirmation_id is not None:
                    await customer_confirmation.reopen(confirmation.confirmation_id)
                raise
        except Exception:
            logger.exception("hitl.park_failed tool=%s", log_safe(name))
            sentences.append(PARK_FAILED_REPLY)
            continue
        logger.info(
            "hitl.parked tool=%s request_id=%s created=%s", log_safe(name), log_safe(request_id), log_safe(created)
        )
        from shared.order_refs import display_input

        sentences.append(parked_reply(str(name), await display_input(email, tool_input), request_id))
    return " ".join(dict.fromkeys(sentences))


def approval_requests(response: Any) -> list[dict[str, Any]]:
    """Tool calls MAF parked for approval (``approval_mode="always_require"``) instead of running.

    MAF decides this before any function middleware runs, so ``HITLFunctionMiddleware`` never sees such a call: no
    ``tool_approval_requests`` row is written, no step is recorded, and the response text is empty. The
    ``function_approval_request`` content in ``response.user_input_requests`` is the only trace.
    """
    parked: list[dict[str, Any]] = []
    for request in getattr(response, "user_input_requests", None) or []:
        call = getattr(request, "function_call", None)
        name = getattr(call, "name", None)
        if not name:
            continue
        try:
            arguments = call.parse_arguments()
        except Exception:
            arguments = None
        parked.append({"tool_name": str(name), "tool_input": arguments if isinstance(arguments, dict) else None})
    return parked


async def _run_agent_native_stream(
    agent: Any,
    user_message: str,
    history: list[dict] | None = None,
    metadata_box: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """Streaming variant — yields text chunks as MAF produces them.

    ``metadata_box``, if given, is filled in place once the underlying
    stream is exhausted. A plain ``async for`` loop over ``agent.run(...,
    stream=True)`` already drives MAF's ``ResponseStream`` to call
    ``get_final_response()`` internally on completion (see
    ``shared/grounding/middleware.py``'s docstring), so the finalized
    response — including any grounding report — is available immediately
    after this generator returns; calling ``get_final_response()`` again
    here just returns that cached result.
    """
    messages = _history_as_maf_messages(history, user_message)
    _note_user_message(user_message)
    begin_miss_tracking()
    stream = agent.run(messages, stream=True, options=_run_options(agent))
    streamed = False
    async for update in stream:
        text = getattr(update, "text", None)
        if text:
            streamed = True
            yield text
    raise_if_specialist_missed()
    final: Any = None
    if hasattr(stream, "get_final_response"):
        final = await stream.get_final_response()
        if notice := await park_pending_approvals(agent, final, user_message=user_message):
            yield f"\n\n{notice}" if streamed else notice
    if metadata_box is not None and final is not None:
        metadata_box.update(getattr(final, "additional_properties", None) or {})
        usage = getattr(final, "usage_details", None)
        if usage:
            metadata_box["_maf_usage"] = dict(usage)
        if model := served_model(final):
            metadata_box["_maf_model"] = model


# ─────────────────────── Session rehydration ──────────────────────


# Cap pulled from shared/session.py::PostgresSessionHistoryProvider.max_history.
# Keep in lockstep — the orchestrator and the specialist host both read up to
# this many past messages. Changing it here without updating session.py (or
# vice versa) produces silently-different context windows between code paths.
_SESSION_HISTORY_LIMIT = 50


async def _rehydrate_history_from_session(session_id: str) -> list[dict] | None:
    """Fetch recent messages for ``session_id`` (= conversation UUID) as A2A
    ``{"role", "content"}`` dicts. Returns ``None`` on any failure so the
    caller falls back to a no-history run rather than erroring out.

    Audit fix #14: replaces the ``conv_history[-10:]`` + ``[:500]`` truncation
    that lived in ``orchestrator.agent.call_specialist_agent``. The orchestrator
    now forwards only the session id header; specialists rehydrate here.

    Scoped to the caller's own identity (#9). The session id arrives in a
    header and this query trusts it, so without an ownership predicate anyone
    who knows a conversation UUID could read that conversation — and the id is
    client-supplied on the anonymous path. Every other user-facing query in
    this repo filters by ``user_email``/``user_id``; this one did not.

    Every failure path returns ``None`` and *logs*. The bug this function is
    named for was a silent short-circuit exactly like the one below, so a
    no-history result must never again be indistinguishable from a normal run.
    """
    if not session_id:
        return None

    try:
        from shared.context import current_user_email
        from shared.db import get_pool
    except Exception:
        return None

    caller = current_user_email.get("")
    if not caller:
        # Anonymous callers legitimately land here; so would a future call site
        # that forgot to forward identity. Log either way rather than returning
        # an empty context that reads like "this conversation had no history".
        logger.info("session.rehydrate_skipped reason=no_identity session_id=%s", log_safe(session_id))
        return None

    try:
        pool = get_pool()
    except Exception:
        return None

    try:
        # ORDER BY ... ASC LIMIT $2 on the base table would take the OLDEST
        # _SESSION_HISTORY_LIMIT rows, not the most recent — for any
        # conversation longer than the limit, that silently drops exactly
        # the messages a follow-up question needs (see #9). Take the most
        # recent rows first, then restore chronological order.
        rows = await pool.fetch(
            """
            SELECT role, content FROM (
                SELECT role, content, created_at
                FROM messages
                WHERE conversation_id = $1::uuid
                  AND EXISTS (
                      SELECT 1 FROM conversations c
                        JOIN users u ON u.id = c.user_id
                       WHERE c.id = $1::uuid AND u.email = $3
                  )
                ORDER BY created_at DESC
                LIMIT $2
            ) recent
            ORDER BY created_at ASC
            """,
            session_id,
            _SESSION_HISTORY_LIMIT,
            caller,
        )
    except Exception:
        logger.exception("session.rehydrate_failed session_id=%s", log_safe(session_id))
        return None

    history: list[dict] = []
    for row in rows:
        role = row["role"]
        content = row["content"]
        if role in ("user", "assistant") and content:
            history.append({"role": role, "content": content})
    # B-15: a no-op unless HISTORY_COMPACTION_KEEP_LAST_GROUPS > 0.
    from shared.history_compaction import compact_history_from_settings

    return compact_history_from_settings(history) or history


# ─────────────────────── FastAPI host ───────────────────────


def create_agent_app(
    *,
    agent: Any,
    agent_name: str,
    port: int,
    description: str = "",
    on_startup: Callable | None = None,
    on_shutdown: Callable | None = None,
) -> FastAPI:
    """Create a FastAPI app that hosts an agent with A2A-compatible endpoints.

    Args:
        agent: The MAF Agent instance (owns its tools, instructions, providers).
        agent_name: Agent identifier matching the YAML config filename.
        port: Port number.
        on_startup/on_shutdown: Lifecycle callbacks.
    """

    from shared.config import settings

    a2a_mounts: list[A2AMount] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # A malformed per-agent ``model:`` block fails at startup, naming the file — not on request 1.
        validate_model_overrides()
        if on_startup:
            await on_startup(app)
        logger.info("%s.started port=%d", log_safe(agent_name), port)
        from shared.startup_info import log_startup

        log_startup(agent_name, logger)
        yield
        for mount in a2a_mounts:
            await mount.aclose()
        if on_shutdown:
            await on_shutdown()

    app = FastAPI(title=agent_name, lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok", "agent": agent_name, "port": port}

    register_readiness(app, agent_name)

    # The A2A 1.0 surface (agent card at /.well-known/agent-card.json, JSON-RPC at /a2a/v1) lives in
    # shared/a2a_server.py. The two legacy routes below stay, unchanged, until both stacks default to
    # A2A_TRANSPORT=a2a; the card used to be a four-field stub served from here.
    a2a_mounts.append(
        mount_a2a(
            app,
            agent=agent,
            agent_name=agent_name,
            port=port,
            description=description,
            public_base_url=settings.A2A_PUBLIC_BASE_URL,
        )
    )

    @app.post("/message:send")
    async def message_send(request: Request):
        try:
            body = await request.json()
            message = body.get("message", "")
            if not message:
                return JSONResponse({"error": "No message provided"}, status_code=400)

            # Prefer forwarded history (legacy A2A callers); fall back to
            # Postgres rehydration via the session id header (audit fix #14).
            history = body.get("history", None)
            if not history:
                # The verified session id the auth middleware resolved (the signed token's sid in token mode, where
                # no x-session-id header is sent), falling back to the header for callers outside that middleware.
                session_id = current_session_id.get("") or request.headers.get("x-session-id", "")
                if session_id:
                    history = await _rehydrate_history_from_session(session_id)

            from shared.agent_observability import get_steps, reset_steps
            from shared.grounding.ledger import reset_grounding_ledger
            from shared.telemetry import agent_run_span

            reset_steps()
            reset_grounding_ledger()
            run_metadata: dict[str, Any] = {}
            with agent_run_span(agent_name):
                response_text = await _run_agent_native(agent, message, history=history, metadata_box=run_metadata)
            # Return this specialist's captured tool steps so the orchestrator
            # can merge them into the live agentic timeline.
            steps = get_steps()
            for step in steps:
                step["agent"] = agent_name
            payload: dict[str, Any] = {"response": response_text, "steps": steps}
            # Token usage rides in its own field, never in `response`: the
            # orchestrator's model reads that text (see shared/run_usage.py).
            usage = to_wire_usage(run_metadata.get("_maf_usage"), run_metadata.get("_maf_model"))
            if usage:
                payload["usage"] = usage
            return payload

        except ReplayFixtureMissingError:
            # Replay mode only: tell the caller this is a missing recording, not a failure.
            logger.warning("%s.replay_miss", log_safe(agent_name))
            return JSONResponse(REPLAY_MISS_BODY, status_code=REPLAY_MISS_STATUS)
        except Exception:
            logger.exception("%s.message_error", log_safe(agent_name))
            return JSONResponse(
                {"error": "Agent processing failed"},
                status_code=500,
            )

    @app.post("/message:stream")
    async def message_stream(request: Request) -> StreamingResponse:
        """SSE streaming endpoint — same contract as /message:send but streams
        response tokens as they are generated.  The orchestrator's
        ``call_specialist_agent`` connects here when a streaming SSE context is
        active, forwarding chunks to the browser in real time rather than waiting
        for the full specialist response.
        """
        try:
            body = await request.json()
            message = body.get("message", "")
            if not message:
                return StreamingResponse(
                    iter([sse_frame("[ERROR: no message]")]),
                    media_type="text/event-stream",
                )
            history = body.get("history", None)
            if not history:
                # The verified session id the auth middleware resolved (the signed token's sid in token mode, where
                # no x-session-id header is sent), falling back to the header for callers outside that middleware.
                session_id = current_session_id.get("") or request.headers.get("x-session-id", "")
                if session_id:
                    history = await _rehydrate_history_from_session(session_id)
        except Exception:
            logger.exception("%s.message_stream_parse_error", log_safe(agent_name))
            return StreamingResponse(
                iter([sse_frame("[ERROR: bad request]")]),
                media_type="text/event-stream",
            )

        from shared.agent_observability import reset_steps
        from shared.grounding.ledger import reset_grounding_ledger
        from shared.telemetry import agent_run_span

        async def _generate():
            steps = reset_steps()
            reset_grounding_ledger()
            sent = 0
            run_metadata: dict[str, Any] = {}

            def _drain_new_steps() -> list[str]:
                """Frames for every step recorded since the last drain.

                ``current_steps`` is appended to by ``StepRecorderMiddleware``
                as each tool returns, so its tail is the set of calls that have
                completed but not yet been reported.
                """
                nonlocal sent
                frames = []
                for step in steps[sent:]:
                    step["agent"] = agent_name
                    frames.append(sse_frame(json.dumps(step, default=str), event="step"))
                sent = len(steps)
                return frames

            with agent_run_span(agent_name):
                try:
                    async for chunk in _run_agent_native_stream(
                        agent, message, history=history, metadata_box=run_metadata
                    ):
                        # Flush before the chunk, not after: in a MAF tool loop
                        # the tools resolve first and the prose that describes
                        # them comes second, so a step drained here reaches the
                        # browser ahead of the sentence about it. Draining after
                        # would hold each step back by one chunk for no reason.
                        for frame in _drain_new_steps():
                            yield frame
                        yield sse_frame(chunk)
                except ReplayFixtureMissingError:
                    # The 200 is already sent, so the miss is an explicit frame.
                    logger.warning("%s.replay_miss", log_safe(agent_name))
                    yield sse_frame(json.dumps(REPLAY_MISS_BODY), event=REPLAY_MISS_EVENT)
                    yield sse_frame("[DONE]")
                    return
                except Exception:
                    logger.exception("%s.message_stream_error", log_safe(agent_name))
                    yield sse_frame("[ERROR: agent processing failed]")

            # Anything that completed after the final chunk — a tool whose
            # result the model never got to narrate, or a run that produced no
            # text at all. Previously *every* step went out here, which is why
            # the timeline snapped into place only once the answer had finished
            # writing itself.
            for frame in _drain_new_steps():
                yield frame
            # Terminal usage frame, ahead of [DONE]. A named event, so a reader
            # that only understands text frames can never mistake it for text.
            usage = to_wire_usage(run_metadata.get("_maf_usage"), run_metadata.get("_maf_model"))
            if usage:
                yield sse_frame(json.dumps(usage, separators=(",", ":")), event="usage")
            yield sse_frame("[DONE]")

        return StreamingResponse(_generate(), media_type="text/event-stream")

    return app
