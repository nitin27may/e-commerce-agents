"""``workflow:pre-purchase`` and ``workflow:return-replace`` modes.

Wraps the already-built, already-tested MAF ``WorkflowBuilder`` graphs in
``workflows/pre_purchase.py`` (concurrent fan-out/fan-in) and
``workflows/return_replace.py`` (sequential with an in-workflow HITL
gate) — per the audit, previously reachable only from their own test
suites, never from a live request.

ID resolution: neither workflow's ``execute(state)`` accepts free text —
both were only ever driven by a hand-built dataclass in tests. Each mode
here resolves a product_id / order_id out of the chat message before
building that initial state: a UUID literal in the message if present,
else a lightweight lookup (``search_products`` for pre-purchase, the
current user's most recent order for return-replace).

HITL + checkpoints (Phase 1.5): every ``.run()`` call on the built MAF
workflow attaches a checkpoint storage backend (``shared.factory.get_checkpoint_storage``,
``None`` if no pool is configured — checkpointing degrades to a no-op
rather than failing), wrapped in ``RecordingCheckpointStorage`` so each
save can be surfaced as its own ``kind="checkpoint"`` event — MAF's own
event stream never mentions a save, verified directly. Every
``run_completed`` payload carries ``latest_checkpoint_id``. For
return-replace specifically, a pause also carries ``request_id`` (MAF's
own resume token, read off the adapted ``request_info`` event) — together
these are exactly what a *separate* request needs to resume a *different*
``Workflow`` object from the paused one: verified directly that
``workflow.run(responses={request_id: ...}, checkpoint_id=..., checkpoint_storage=...)``
on a freshly-built workflow (not the one that paused) replays correctly
through to ``finalize``. ``ReturnReplaceMode.resume()`` is that second
call; ``orchestrator/routes/orchestration.py``'s resume endpoint is what
reaches it from a live request — the first caller for both.

Usage: neither workflow calls a chat model (verified — their executors run tools
directly), so every ``run_completed`` carries an explicit zero ``usage``
(``shared.run_usage.zero_usage``): a measured zero, distinguishable from a mode that
simply never reported. The one model-adjacent call is the embedding lookup behind
``search_products`` when the message holds no UUID; embeddings are not chat usage and
are not counted here.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

from orchestrator.events import OrchestrationEvent, adapt_workflow_event
from shared.checkpoint_storage import RecordingCheckpointStorage, drain_new_checkpoint_ids
from shared.factory import get_checkpoint_storage
from shared.run_usage import zero_usage

from .base import ModeCapabilities, RunContext
from .grounded import grounded_run

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


_ORDER_NUMBER_RE = re.compile(r"\bEC-[0-9A-HJKMNP-TV-Z]{8}\b", re.IGNORECASE)
# Product names are matched on their distinctive words; these carry no identity.
_STOPWORDS = {"with", "from", "that", "this", "your", "pro", "max", "plus", "the", "and", "for"}


def _extract_uuid(text: str) -> str | None:
    match = _UUID_RE.search(text)
    return match.group(0) if match else None


def _earlier_texts(history: list[dict[str, str]] | None) -> list[str]:
    """Earlier turns' text, newest first: a follow-up refers to the most recent thing mentioned."""
    return [
        t["content"] for t in reversed(history or []) if t.get("role") in ("user", "assistant") and t.get("content")
    ]


def _names_the_product(message: str, name: str) -> bool:
    """Whether the message names this product: a distinctive word of its name, or a model code inside one ("XM5")."""
    name_words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if len(w) > 2 and w not in _STOPWORDS]
    message_words = [w for w in re.findall(r"[a-z0-9]+", message.lower()) if w not in _STOPWORDS]
    if any(w in message_words for w in name_words):
        return True
    distinctive = [w for w in message_words if len(w) >= 3 and (any(c.isdigit() for c in w) or len(w) >= 5)]
    return any(d in w for d in distinctive for w in name_words)


async def _resolve_product_id(
    message: str, history: list[dict[str, str]] | None = None
) -> tuple[str | None, str | None]:
    """Returns ``(product_id, error_message)`` — exactly one is set.

    In order: an id in the message; a search hit the message actually names; a product id from the earlier turns
    (so "is now a good time to buy it?" means the product on screen); the top search hit.
    """
    uid = _extract_uuid(message)
    if uid:
        return uid, None

    import product_discovery.tools as product_discovery_tools

    search_fn = getattr(product_discovery_tools.search_products, "func", product_discovery_tools.search_products)
    results = await search_fn(query=message, limit=1)
    if results and _names_the_product(message, str(results[0].get("name", ""))):
        return results[0]["id"], None
    for text in _earlier_texts(history):
        earlier = _extract_uuid(text)
        if earlier:
            return earlier, None
    if not results:
        return None, f"Couldn't find a product matching {message!r}."
    return results[0]["id"], None


async def _order_id_for_number(number: str) -> str | None:
    """The caller's own order with this number (migration 0021), or None."""
    from shared.context import current_user_email
    from shared.db import get_pool

    return await get_pool().fetchval(
        """SELECT o.id::text FROM orders o JOIN users u ON u.id = o.user_id
            WHERE o.order_number = $1 AND lower(u.email) = lower($2)""",
        number.upper(),
        current_user_email.get(""),
    )


async def _order_ref(text: str) -> str | None:
    uid = _extract_uuid(text)
    if uid:
        return uid
    number = _ORDER_NUMBER_RE.search(text)
    return await _order_id_for_number(number.group(0)) if number else None


async def _resolve_order(
    message: str, history: list[dict[str, str]] | None = None
) -> tuple[str | None, float | None, str | None]:
    """Returns ``(order_id, order_total, error_message)``.

    In order: an order id or EC- number in the message; one from the earlier turns, newest first (so "return it"
    means the order just discussed); the customer's latest order.
    """
    import order_management.tools as order_tools

    uid = await _order_ref(message)
    if not uid:
        for text in _earlier_texts(history):
            uid = await _order_ref(text)
            if uid:
                break
    if uid:
        details_fn = getattr(order_tools.get_order_details, "func", order_tools.get_order_details)
        details = await details_fn(order_id=uid)
        if "error" in details:
            return None, None, details["error"]
        return uid, details["total"], None

    list_fn = getattr(order_tools.get_user_orders, "func", order_tools.get_user_orders)
    orders = await list_fn(limit=1)
    if not orders or "error" in orders[0]:
        return None, None, "No recent order found for this account."
    return orders[0]["order_id"], orders[0]["total"], None


class PrePurchaseMode:
    name = "workflow:pre-purchase"
    label = "Pre-Purchase Research (fan-out/fan-in)"
    description = (
        "MAF concurrent workflow: reviews, stock, and price history are fetched in "
        "parallel, merged, and (if in stock) followed by a sequential shipping "
        "estimate — then synthesized into one recommendation. Contrast with `tool`, "
        "which would make these same calls one at a time, serially."
    )
    capabilities = ModeCapabilities(streams=True, supports_hitl=False, supports_checkpoints=True, is_graph=True)

    def __init__(self, tools: dict[str, Any] | None = None) -> None:
        self._tools = tools

    def _resolve_tools(self) -> dict[str, Any]:
        if self._tools is not None:
            return self._tools
        from inventory_fulfillment.tools import estimate_shipping
        from review_sentiment.tools import analyze_sentiment
        from shared.tools.inventory_tools import check_stock
        from shared.tools.pricing_tools import get_price_history

        return {
            "analyze_sentiment": getattr(analyze_sentiment, "func", analyze_sentiment),
            "check_stock": getattr(check_stock, "func", check_stock),
            "get_price_history": getattr(get_price_history, "func", get_price_history),
            "estimate_shipping": getattr(estimate_shipping, "func", estimate_shipping),
        }

    @grounded_run
    async def run(self, message: str, ctx: RunContext) -> AsyncIterator[OrchestrationEvent]:
        from workflows.pre_purchase import PrePurchaseWorkflow, ResearchState

        product_id, error = await _resolve_product_id(message, ctx.history)
        if error:
            yield OrchestrationEvent(kind="error", payload={"message": error})
            yield OrchestrationEvent(
                kind="run_completed", payload={"text": error, "agents_involved": [], "usage": zero_usage()}
            )
            return

        state = ResearchState(product_id=product_id)
        maf_workflow = PrePurchaseWorkflow(self._resolve_tools())._build_maf_workflow()

        inner_storage = get_checkpoint_storage()
        recorder = RecordingCheckpointStorage(inner_storage) if inner_storage is not None else None
        seen = 0

        final_state = state
        async for event in maf_workflow.run(state, stream=True, checkpoint_storage=recorder):
            adapted = adapt_workflow_event(event)
            if adapted is not None:
                yield adapted
            if getattr(event, "type", None) == "output":
                data = getattr(event, "data", None)
                if isinstance(data, ResearchState):
                    final_state = data
            if recorder is not None:
                new_ids = drain_new_checkpoint_ids(recorder, seen)
                for checkpoint_id in new_ids:
                    yield OrchestrationEvent(
                        kind="checkpoint",
                        payload={"checkpoint_id": checkpoint_id, "workflow_name": maf_workflow.name},
                    )
                seen += len(new_ids)

        yield OrchestrationEvent(
            kind="run_completed",
            payload={
                "text": final_state.recommendation,
                "agents_involved": list(final_state.completed_steps) or ["pre-purchase-research"],
                "product_id": product_id,
                "latest_checkpoint_id": recorder.saved[-1] if recorder and recorder.saved else None,
                "usage": zero_usage(),
            },
        )

    def graph_mermaid(self) -> str | None:
        # Node ids are the real executor ids (workflows/pre_purchase.py's
        # Executor(id=...) strings) with dashes swapped for underscores —
        # Mermaid doesn't allow dashes in bare node ids. That systematic,
        # reversible transform is deliberate: it's what lets a client
        # correlate a live `node_id` from an OrchestrationEvent (which
        # carries the real dashed executor id) back to a node in this
        # diagram without a hardcoded per-mode alias table.
        return (
            "graph LR\n"
            "  fan_out[fan-out] --> reviews\n"
            "  fan_out --> stock\n"
            "  fan_out --> price_history[price-history]\n"
            "  reviews --> merge_and_ship[merge-and-ship]\n"
            "  stock --> merge_and_ship\n"
            "  price_history --> merge_and_ship\n"
            "  merge_and_ship --> synthesis\n"
        )


def _pending_wait(state: Any, request_id: str | None, request: Any) -> dict[str, Any] | None:
    """What a persisting caller needs to open the wait a return is paused on, or ``None`` if it is not waiting.

    ``kind`` is the ``hitl_requests`` kind: ``carrier_scan`` (waiting for the package to be scanned) or
    ``return_inspection`` (waiting for support to inspect it).
    """
    awaiting = getattr(state, "awaiting", None)
    kind = {"carrier_scan": "carrier_scan", "inspection": "return_inspection"}.get(awaiting or "")
    if kind is None or not request_id:
        return None
    return {
        "kind": kind,
        "request_id": request_id,
        "return_id": getattr(request, "return_id", None) or state.return_id,
        "order_id": state.order_id,
        "label_url": getattr(request, "label_url", None) or state.label_url,
        "refund_amount": getattr(request, "refund_amount", None),
        "timeout_days": getattr(request, "timeout_days", None),
    }


class ReturnReplaceMode:
    name = "workflow:return-replace"
    label = "Return & Replace (sequential + in-workflow HITL)"
    description = (
        "MAF sequential workflow: eligibility check, then a policy gate that decides "
        "whether a person must approve (ctx.request_info — structurally different from "
        "the middleware-based approval flow `tool` mode uses; see shared/hitl.py vs this "
        "workflow's policy-gate executor), and only then return initiation, replacement "
        "search, loyalty discount and finalize."
    )
    capabilities = ModeCapabilities(streams=True, supports_hitl=True, supports_checkpoints=True, is_graph=True)

    def __init__(self, tools: dict[str, Any] | None = None) -> None:
        self._tools = tools

    def _resolve_tools(self) -> dict[str, Any]:
        if self._tools is not None:
            return self._tools
        from product_discovery.tools import search_products
        from shared.return_ops import adjust_return_amount, resolve_return
        from shared.tools.loyalty_tools import get_loyalty_tier
        from shared.tools.return_tools import check_return_eligibility, initiate_return

        return {
            "check_return_eligibility": getattr(check_return_eligibility, "func", check_return_eligibility),
            "initiate_return": getattr(initiate_return, "func", initiate_return),
            "search_products": getattr(search_products, "func", search_products),
            "get_loyalty_tier": getattr(get_loyalty_tier, "func", get_loyalty_tier),
            # Not an @tool: applies a reviewer's edited amount after initiate_return (workflows/return_replace.py).
            "adjust_return_amount": adjust_return_amount,
            # Not an @tool either: pays out or denies a return once support has inspected it (the lifecycle).
            "resolve_return": resolve_return,
        }

    @grounded_run
    async def run(self, message: str, ctx: RunContext) -> AsyncIterator[OrchestrationEvent]:
        from shared.context import current_user_email
        from workflows.return_replace import ReturnAndReplaceWorkflow, WorkflowState

        email = current_user_email.get()
        if not email:
            error = "The return workflow needs a signed-in user."
            yield OrchestrationEvent(kind="error", payload={"message": error})
            yield OrchestrationEvent(
                kind="run_completed", payload={"text": error, "agents_involved": [], "usage": zero_usage()}
            )
            return

        order_id, order_total, error = await _resolve_order(message, ctx.history)
        if error:
            yield OrchestrationEvent(kind="error", payload={"message": error})
            yield OrchestrationEvent(
                kind="run_completed", payload={"text": error, "agents_involved": [], "usage": zero_usage()}
            )
            return

        state = WorkflowState(user_email=email, order_id=order_id, order_total=order_total or 0.0, reason=message)
        maf_workflow = ReturnAndReplaceWorkflow(self._resolve_tools())._build_maf_workflow()

        inner_storage = get_checkpoint_storage()
        recorder = RecordingCheckpointStorage(inner_storage) if inner_storage is not None else None
        seen = 0
        pending_request_id: str | None = None
        pending_request: Any = None

        final_state = state
        async for event in maf_workflow.run(state, stream=True, checkpoint_storage=recorder):
            adapted = adapt_workflow_event(event)
            if adapted is not None:
                yield adapted
            if getattr(event, "type", None) == "output":
                data = getattr(event, "data", None)
                if isinstance(data, WorkflowState):
                    final_state = data
            if getattr(event, "type", None) == "request_info":
                pending_request_id = getattr(event, "request_id", None)
                pending_request = getattr(event, "data", None)
            if recorder is not None:
                new_ids = drain_new_checkpoint_ids(recorder, seen)
                for checkpoint_id in new_ids:
                    yield OrchestrationEvent(
                        kind="checkpoint",
                        payload={"checkpoint_id": checkpoint_id, "workflow_name": maf_workflow.name},
                    )
                seen += len(new_ids)

        agents_involved = list(final_state.completed_steps) or ["return-replace"]
        latest_checkpoint_id = recorder.saved[-1] if recorder and recorder.saved else None

        wait = _pending_wait(final_state, pending_request_id, pending_request)
        if wait is not None:
            # Approved (or auto-approved) and waiting for the carrier: the return exists, the label is out.
            text = (
                f"Return {wait['return_id']} is approved for order {order_id}. "
                "Print your return label and send the package; this return updates when the carrier scans it."
            )
            yield OrchestrationEvent(
                kind="run_completed",
                payload={
                    "text": text,
                    "agents_involved": agents_involved,
                    "pending_approval": False,
                    "pending_wait": wait,
                    "return_id": wait["return_id"],
                    "latest_checkpoint_id": latest_checkpoint_id,
                    "usage": zero_usage(),
                },
            )
            return

        if final_state.hitl_requested and final_state.hitl_approved is None:
            reasons = list(getattr(pending_request, "reasons", None) or [])
            why = reasons[0] if reasons else "it is over the auto-approval threshold"
            text = f"Return for order {order_id} needs approval — {why}. Nothing has been changed yet."
            yield OrchestrationEvent(
                kind="run_completed",
                payload={
                    "text": text,
                    "agents_involved": agents_involved,
                    "pending_approval": True,
                    "request_id": pending_request_id,
                    "order_id": order_id,
                    "order_total": final_state.order_total,
                    # What the gate decided, for the inbox row chat.py opens beside the hitl_requests row.
                    "approval_policy": {
                        "route": getattr(pending_request, "route", "support"),
                        "reasons": reasons,
                        "evidence": getattr(pending_request, "evidence", None) or {},
                        "policy_version": getattr(pending_request, "policy_version", ""),
                        "order_id": order_id,
                        "amount": final_state.order_total,
                    },
                    "latest_checkpoint_id": latest_checkpoint_id,
                    "usage": zero_usage(),
                },
            )
            return

        if final_state.errors:
            text = "; ".join(final_state.errors)
        elif final_state.return_id:
            text = f"Return {final_state.return_id} initiated for order {order_id}."
            if final_state.applied_discount:
                text += f" Loyalty discount applied: {final_state.applied_discount}."
        else:
            text = f"Return for order {order_id} could not be completed."

        yield OrchestrationEvent(
            kind="run_completed",
            payload={
                "text": text,
                "agents_involved": agents_involved,
                "pending_approval": False,
                "latest_checkpoint_id": latest_checkpoint_id,
                "usage": zero_usage(),
            },
        )

    @grounded_run
    async def resume(
        self,
        *,
        checkpoint_id: str,
        request_id: str,
        decision: Any = None,
        approved: bool | None = None,
    ) -> AsyncIterator[OrchestrationEvent]:
        """Resume a paused return-replace run from a saved checkpoint.

        Not part of the ``OrchestrationMode`` protocol — ``tool``/``handoff``
        never pause, and ``workflow:pre-purchase``/``group-chat`` have no
        HITL gate, so this is specific to the one mode that needs it.
        Builds a *fresh* ``Workflow`` (not the paused instance — there is
        none; it lived in a prior request's process memory and is long
        gone) and resumes purely from ``checkpoint_id`` + ``responses``,
        verified directly to replay correctly through discount + finalize.
        Caller (``orchestrator/routes/orchestration.py``) is responsible
        for knowing which checkpoint/request_id belong to which paused run
        — see ``hitl_requests`` in ``docker/postgres/init.sql``.
        """
        from workflows.return_replace import ReturnAndReplaceWorkflow, ReturnDecision, WorkflowState

        if decision is None:  # a bare approved/rejected flag, the shape before ReturnDecision
            decision = ReturnDecision(decision="approve" if approved else "reject")

        maf_workflow = ReturnAndReplaceWorkflow(self._resolve_tools())._build_maf_workflow()
        inner_storage = get_checkpoint_storage()
        recorder = RecordingCheckpointStorage(inner_storage) if inner_storage is not None else None
        seen = 0

        final_state: WorkflowState | None = None
        next_request_id: str | None = None
        next_request: Any = None
        async for event in maf_workflow.run(
            responses={request_id: decision},
            checkpoint_id=checkpoint_id,
            checkpoint_storage=recorder,
            stream=True,
        ):
            adapted = adapt_workflow_event(event)
            if adapted is not None:
                yield adapted
            if getattr(event, "type", None) == "output":
                data = getattr(event, "data", None)
                if isinstance(data, WorkflowState):
                    final_state = data
            if getattr(event, "type", None) == "request_info":
                next_request_id = getattr(event, "request_id", None)
                next_request = getattr(event, "data", None)
            if recorder is not None:
                new_ids = drain_new_checkpoint_ids(recorder, seen)
                for cid in new_ids:
                    yield OrchestrationEvent(
                        kind="checkpoint",
                        payload={"checkpoint_id": cid, "workflow_name": maf_workflow.name},
                    )
                seen += len(new_ids)

        wait = _pending_wait(final_state, next_request_id, next_request) if final_state is not None else None
        if final_state is None:
            text = "Resume did not produce a terminal state."
            agents_involved: list[str] = []
        elif wait is not None and not final_state.errors:
            if wait["kind"] == "return_inspection":
                text = (
                    f"The carrier has return {wait['return_id']} for order {final_state.order_id}. "
                    "Support will inspect it and decide the refund."
                )
            else:
                text = (
                    f"Return {wait['return_id']} for order {final_state.order_id} is approved. "
                    "It updates when the carrier scans the package."
                )
            agents_involved = list(final_state.completed_steps)
        elif final_state.errors:
            text = "; ".join(final_state.errors)
            agents_involved = list(final_state.completed_steps)
        elif final_state.hitl_approved and "finalize" in final_state.completed_steps:
            # The gate's request carries the whole WorkflowState, so the resumed run has the
            # return_id and replacement_products of the paused one.
            text = f"Return for order {final_state.order_id} approved and finalized."
            if final_state.return_id:
                text += (
                    f" Return {final_state.return_id}: ${final_state.refund_amount:.2f} as {final_state.resolution}."
                )
            if final_state.applied_discount:
                text += f" Loyalty discount applied: {final_state.applied_discount}."
            agents_involved = list(final_state.completed_steps)
        else:
            text = "Return could not be completed."
            agents_involved = list(final_state.completed_steps)

        # "completed" is whether the approved action ran: finished, or created and now waiting on the carrier.
        completed = bool(
            final_state is not None
            and final_state.hitl_approved
            and not final_state.errors
            and ("finalize" in final_state.completed_steps or wait is not None)
        )
        yield OrchestrationEvent(
            kind="run_completed",
            payload={
                "text": text,
                "agents_involved": agents_involved or ["return-replace"],
                "pending_approval": False,
                "pending_wait": wait,
                "completed": completed,
                "return_id": final_state.return_id if final_state is not None else None,
                "latest_checkpoint_id": recorder.saved[-1] if recorder and recorder.saved else None,
                "usage": zero_usage(),
            },
        )

    def graph_mermaid(self) -> str | None:
        # Same dash-to-underscore node-id convention as PrePurchaseMode's
        # graph_mermaid() — see its comment.
        return (
            "graph LR\n"
            "  check_eligibility[check-eligibility] --> policy_gate[policy-gate]\n"
            "  policy_gate --> initiate_return[initiate-return]\n"
            "  initiate_return --> search_replacements[search-replacements]\n"
            "  search_replacements --> apply_discount[apply-discount]\n"
            "  apply_discount --> finalize\n"
        )
