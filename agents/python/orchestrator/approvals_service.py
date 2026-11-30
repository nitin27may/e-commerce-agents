"""Deciding approvals — the ONE code path behind the unified API and both legacy endpoints.

``POST /api/approvals/{id}/decide``, ``POST /api/orchestration/{run_id}/resume`` and
``POST /api/admin/hitl/requests/{id}/approve|deny`` all call :func:`decide`; none of them touches a claim,
a transition or an executor itself.

Who may decide (checked before anything is claimed, so a refusal changes nothing):

* only staff (``support`` or ``admin``);
* never the requester — compared case-insensitively, the same rule the ``approvals_no_self_approval``
  CHECK enforces in the database;
* the staff role must be at or above the approval's ``assigned_role``: ``support`` may decide what the
  policy routed to ``support`` (and ``auto`` requests still waiting for a person), ``admin`` decides
  everything including ``manager`` routes.

Exactly-once execution:

* **tool approvals** take ``repo.claim`` (a fenced, TTL'd claim on the approvals row), run
  ``execute_approved_action`` keyed by the approval id (so an edited retry cannot run twice), then record
  the outcome fenced by the same claim token;
* **workflow approvals** resume the paused workflow through :func:`resume_workflow`, which holds the
  ``hitl_requests`` claim fenced by ``claimed_at`` (the machinery the resume route always had, moved here
  unchanged), and runs the rest of the workflow as the *requester* with the reviewer recorded separately.

A decision that fails to execute is not recorded: the claim is handed back, the approval stays in
``pending_review`` and the reviewer can try again. Log lines carry ids and fixed strings only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import asyncpg

from shared import hitl
from shared.approvals import intake, repo
from shared.approvals.repo import ApprovalStatus as S
from shared.autonomy import engine as autonomy
from shared.config import settings
from shared.context import current_user_email, current_user_role
from shared.db import get_pool
from shared.log_safe import log_safe

logger = logging.getLogger(__name__)

MAX_NOTE_LENGTH = 2000
_WORKFLOW_KIND = "return_approval"


class ApprovalHTTPError(Exception):
    """A refusal that maps one-to-one onto an HTTP status; routes turn it into ``HTTPException``."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class Actor:
    """Who is acting, read once from the verified token by the route (never from a request body)."""

    email: str
    role: str


# ─────────────────────────── serialisation ───────────────────────────


def jsonable(value: Any) -> Any:
    """Make a repository row JSON-safe: UUIDs and datetimes become strings, Decimals floats."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _same_person(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.strip().lower() == b.strip().lower()  # type: ignore[union-attr]


# ─────────────────────────── authorisation ───────────────────────────


def is_seller_stage(approval: dict[str, Any]) -> bool:
    """A merchant proposal that no policy has routed to staff: the owning seller's to decide (#298).

    Its ``route`` stays NULL until the seller's decision finds the batch over the PO threshold; then the same row is
    routed to a manager and this is False. The database CHECK ``approvals_no_beneficiary_decision`` keys on the same
    column.
    """
    return approval.get("source") in SELLER_DECIDED_SOURCES and approval.get("route") is None


def refuse_proposal(approval: dict[str, Any], *, allow_manager_stage: bool = False) -> None:
    """A merchant proposal is decided by its seller on ``/api/seller/proposals/{id}/decide``, never here.

    The one exception (``allow_manager_stage``, #298): once the seller has decided and the batch's PO value routed
    it to a manager, staff decide that tier here, through the normal inbox.

    Approve and reject would have no executor on this path, and ``request_info`` would park the batch in
    ``needs_info`` where nobody can answer it (its requester is the system actor). The answer is the one a missing id
    gets (404, same body), on every staff route, so staff cannot tell a proposal id from an unused one.
    """
    if approval["source"] != "proposal":
        return
    if allow_manager_stage and not is_seller_stage(approval):
        return
    raise ApprovalHTTPError(404, "Approval not found")


def can_review(approval: dict[str, Any], actor: Actor) -> bool:
    """Whether ``actor`` may see/act on this approval's queue: staff, at or above the assigned role."""
    needed = approval.get("assigned_role") or "admin"
    return repo_rank(actor.role) >= repo_rank(needed) > 0


def repo_rank(role: str | None) -> int:
    """Rank of a staff role, 0 for anyone else. Case-insensitive, as ``ApprovalIntake.Rank`` is on .NET."""
    return intake.ROLE_RANK.get((role or "").lower(), 0)


#: Sources whose *subject* is the intended reviewer, so the beneficiary rule below does not apply to them, for as long
#: as the seller's own stage is open (:func:`is_seller_stage`). A merchant proposal is about a seller's own catalogue
#: and the seller decides it, on the seller routes
#: (``proposals_service.decide``), never through :func:`authorize_decider` (the staff path 404s the source first, see
#: :func:`refuse_proposal`). Every other source is decided by staff, and for those the rule is: the reviewer may never
#: be the party who receives the money or benefit of the action. Listed explicitly, not left as an accident.
SELLER_DECIDED_SOURCES = frozenset({"proposal"})


def authorize_decider(approval: dict[str, Any], actor: Actor) -> None:
    """Raise 403 unless ``actor`` may decide ``approval``. Pure: reads nothing, changes nothing.

    Two "not you" rules: never the requester, and (for a staff-decided source) never the subject, the customer the
    action is *for*. An autonomous action's requester is the system actor, so without the second rule a staff member
    could approve a credit to their own account. Run again after the claim, like every check here.
    """
    if repo_rank(actor.role) == 0:
        raise ApprovalHTTPError(403, "Staff access required")
    if _same_person(actor.email, approval["requester_email"]):
        raise ApprovalHTTPError(403, "You cannot approve your own request")
    if not is_seller_stage(approval) and _same_person(actor.email, approval.get("subject_email")):
        raise ApprovalHTTPError(403, "You cannot decide a request that is for you")
    if not can_review(approval, actor):
        raise ApprovalHTTPError(403, "This approval is routed to a manager")


# ─────────────────────────── reads ───────────────────────────


async def load(approval_id: str) -> dict[str, Any]:
    try:
        uuid.UUID(str(approval_id))
    except ValueError:
        raise ApprovalHTTPError(404, "Approval not found") from None
    approval = await repo.get(get_pool(), str(approval_id))
    if approval is None:
        raise ApprovalHTTPError(404, "Approval not found")
    return approval


async def detail(approval: dict[str, Any]) -> dict[str, Any]:
    """The reviewer's view: the approval, its audit events, the policy evidence and what it would execute."""
    pool = get_pool()
    out = jsonable(approval)
    out["events"] = jsonable(await repo.list_events(pool, str(approval["id"])))
    try:
        from shared.policy import get_policy

        out["editable_fields"] = list(get_policy().kind(approval["kind"]).editable_fields)
    except Exception:
        out["editable_fields"] = []
    out["source_detail"] = await _source_detail(pool, approval)
    return out


async def _order_number(pool: asyncpg.Pool, order_id: Any) -> str | None:
    try:
        return await pool.fetchval("SELECT order_number FROM orders WHERE id = $1", uuid.UUID(str(order_id)))
    except (TypeError, ValueError):
        return None


async def _source_detail(pool: asyncpg.Pool, approval: dict[str, Any]) -> dict[str, Any] | None:
    ref = approval.get("source_ref")
    if not ref:
        return None
    if approval["source"] == "tool":
        row = await pool.fetchrow(
            "SELECT tool_name, tool_input, status, agent_name FROM tool_approval_requests WHERE id = $1", ref
        )
        if row:
            tool_input = hitl._decode_jsonb(row["tool_input"]) or {}  # noqa: SLF001
            return {
                "tool_name": row["tool_name"],
                "agent_name": row["agent_name"],
                "status": row["status"],
                "tool_input": tool_input,
                # The reviewer reads the order the way the customer does (migration 0021). Staff may see any order.
                "order_number": await _order_number(pool, tool_input.get("order_id")),
            }
    if approval["source"] == "event":
        decision = await autonomy.get_decision(pool, ref)
        return None if decision is None else {"decision": decision}
    if approval["source"] == "proposal":
        from orchestrator import proposals_service

        return await proposals_service.po_review_detail(pool, approval)
    if approval["source"] == "workflow":
        row = await pool.fetchrow(
            "SELECT workflow_run_id, status, payload FROM hitl_requests WHERE id = $1",
            ref,
        )
        if row:
            return {
                "run_id": str(row["workflow_run_id"]),
                "status": row["status"],
                "payload": hitl._decode_jsonb(row["payload"]) or {},  # noqa: SLF001
            }
    return None


# ─────────────────────────── decide ───────────────────────────


async def decide(
    approval_id: str,
    actor: Actor,
    *,
    decision: str,
    edits: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Apply a staff decision (``approve`` | ``reject`` | ``request_info``) to an approval.

    Returns ``{"approval": <serialised row>, "result": <what executing it produced>}``.
    """
    approval = await load(approval_id)
    # before anything else: not even a 403 hints at a decision path that does not exist
    refuse_proposal(approval, allow_manager_stage=True)
    authorize_decider(approval, actor)
    note = (note or "").strip()[:MAX_NOTE_LENGTH] or None
    edits = edits or {}
    if approval["source"] == "proposal":  # the manager tier of a restock batch over the PO threshold (#298)
        from orchestrator import proposals_service

        return await proposals_service.decide_po(approval, actor, decision=decision, edits=edits, note=note)

    if decision == "request_info":
        if edits:
            raise ApprovalHTTPError(422, "Edits cannot accompany a request for information")
        if not note:
            raise ApprovalHTTPError(422, "Say what you need to know in the note")
        if approval["source"] == "event":
            # The requester is the system actor: nobody could answer, and the approval would sit in needs_info.
            raise ApprovalHTTPError(422, "An automatic action cannot ask for more information; approve or reject it")
        return await _request_info(approval, actor, note)
    if decision == "reject":
        if edits:
            raise ApprovalHTTPError(422, "A rejection takes no edits")
        return await _reject(approval, actor, note)
    if decision == "approve":
        return await _approve(approval, actor, edits, note)
    raise ApprovalHTTPError(422, "decision must be approve, reject or request_info")


def _require(approval: dict[str, Any], *allowed: S) -> None:
    status = S(approval["status"])
    if status in allowed:
        return
    if status is S.NEEDS_INFO:
        raise ApprovalHTTPError(409, "Waiting for the requester's answer")
    raise ApprovalHTTPError(409, f"Request is already {status.value}")


async def _claim(approval: dict[str, Any], *statuses: S) -> str:
    """Take the approval's execution claim, or raise 409. Returns the claim token."""
    token = uuid.uuid4().hex
    claimed = await repo.claim(
        get_pool(),
        str(approval["id"]),
        token,
        statuses=statuses,
        ttl_seconds=settings.HITL_CLAIM_TTL_SECONDS,
    )
    if claimed is not None:
        return token
    current = await repo.get(get_pool(), str(approval["id"]))
    if current is not None and S(current["status"]) in statuses:
        raise ApprovalHTTPError(409, "Request is being decided by someone else")
    raise ApprovalHTTPError(409, f"Request is already {current['status'] if current else 'gone'}")


async def _claim_and_reauthorize(approval: dict[str, Any], actor: Actor, *statuses: S) -> tuple[str, dict[str, Any]]:
    """Take the execution claim, then re-run the decider check against the row as it is *now*.

    ``decide()`` authorised against an earlier read. An SLA escalation (``support`` -> ``manager``) can land
    between that read and the claim, and a reviewer must not finish what is now above their role. The claim
    is what closes the window: ``repo.escalate`` refuses while one is held, so once it is ours the row's
    ``assigned_role`` cannot change under us. If the fresh check fails the claim is handed back and the
    normal 403 is raised, with nothing executed. Returns the claim token and the fresh row.
    """
    token = await _claim(approval, *statuses)
    try:
        fresh = await load(str(approval["id"]))
        authorize_decider(fresh, actor)
    except BaseException:
        await _release(str(approval["id"]), token)
        raise
    return token, fresh


async def _release(approval_id: str, token: str) -> None:
    # Shielded: a cancelled request (client disconnect, shutdown) must still hand its claim back.
    await asyncio.shield(repo.release_claim(get_pool(), approval_id, token))


async def _post_message(conn: asyncpg.Connection, conversation_id: str | None, role: str, text: str) -> None:
    """Write into the requester's conversation, if the approval has one."""
    if not conversation_id:
        return
    await conn.execute(
        "INSERT INTO messages (conversation_id, role, content, agent_name) VALUES ($1, $2, $3, 'approvals')",
        conversation_id,
        role,
        text,
    )
    await conn.execute("UPDATE conversations SET last_message_at = NOW() WHERE id = $1", conversation_id)


# ── request more information ─────────────────────────────────────────────────


async def _request_info(approval: dict[str, Any], actor: Actor, note: str) -> dict[str, Any]:
    """The approval moves to ``needs_info`` and the question lands in the requester's conversation.

    Nothing MAF-side happens: a paused workflow stays paused. For a workflow approval the ``hitl_requests`` row
    is parked as ``needs_info`` too, so a resume cannot be claimed while the customer is being asked.
    """
    _require(approval, S.PENDING_REVIEW)
    pool = get_pool()
    approval_id = str(approval["id"])
    token, approval = await _claim_and_reauthorize(approval, actor, S.PENDING_REVIEW)
    parked = False
    if await _executed_result(approval) is not None:
        # The action already ran (an approve lost its claim before recording): asking the requester about it now
        # would park a finished action. Only recording it (approve) makes sense.
        await _release(approval_id, token)
        raise ApprovalHTTPError(409, "The action already ran; approve to record it")
    try:
        if approval["source"] == "workflow" and approval.get("source_ref"):
            parked = bool(
                await pool.fetchval(
                    "UPDATE hitl_requests SET status = 'needs_info' WHERE id = $1 AND status = 'pending' RETURNING id",
                    approval["source_ref"],
                )
            )
            if not parked:
                raise ApprovalHTTPError(409, "Request is being processed")
        async with pool.acquire() as conn, conn.transaction():
            await _post_message(
                conn,
                str(approval["conversation_id"]) if approval.get("conversation_id") else None,
                "assistant",
                f"We need a bit more information about your {approval['kind'].replace('_', ' ')} request: {note}",
            )
            updated = await repo.transition(
                conn,
                approval_id,
                [S.PENDING_REVIEW],
                S.NEEDS_INFO,
                actor_email=actor.email,
                actor_role=actor.role,
                action="info_requested",
                payload={"note": note},
                claimed_by=token,
            )
    except BaseException:
        if parked:
            await asyncio.shield(_unpark_workflow(approval))
        await _release(approval_id, token)
        raise
    return {"approval": jsonable(updated), "result": {"status": "needs_info"}}


async def _unpark_workflow(approval: dict[str, Any]) -> None:
    await get_pool().execute(
        "UPDATE hitl_requests SET status = 'pending' WHERE id = $1 AND status = 'needs_info'", approval["source_ref"]
    )


async def provide_info(approval_id: str, actor: Actor, message: str) -> dict[str, Any]:
    """The requester's answer: ``needs_info`` -> ``pending_review``. Only the requester may answer."""
    approval = await load(approval_id)
    refuse_proposal(approval)
    if not _same_person(actor.email, approval["requester_email"]):
        raise ApprovalHTTPError(403, "Only the requester can answer")
    message = (message or "").strip()
    if not message:
        raise ApprovalHTTPError(422, "message must not be empty")
    message = message[:MAX_NOTE_LENGTH]
    if S(approval["status"]) is not S.NEEDS_INFO:
        raise ApprovalHTTPError(409, f"Request is {approval['status']}, not waiting for information")

    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if approval["source"] == "workflow" and approval.get("source_ref"):
            await conn.execute(
                "UPDATE hitl_requests SET status = 'pending' WHERE id = $1 AND status = 'needs_info'",
                approval["source_ref"],
            )
        try:
            updated = await repo.transition(
                conn,
                str(approval["id"]),
                [S.NEEDS_INFO],
                S.PENDING_REVIEW,
                actor_email=actor.email,
                actor_role=actor.role,
                action="info_provided",
                payload={"message": message},
            )
        except repo.InvalidTransitionError:
            raise ApprovalHTTPError(409, "Request is no longer waiting for information") from None
        await _post_message(
            conn,
            str(approval["conversation_id"]) if approval.get("conversation_id") else None,
            "user",
            message,
        )
    return {"approval": jsonable(updated), "result": {"status": "pending_review"}}


# ── reject ───────────────────────────────────────────────────────────────────


async def _reject(approval: dict[str, Any], actor: Actor, note: str | None) -> dict[str, Any]:
    _require(approval, S.PENDING_REVIEW, S.NEEDS_INFO)
    if approval["source"] == "workflow":
        return await _finish_workflow(approval, actor, approve=False, edits={}, note=note)
    if approval["source"] == "tool":
        return await _reject_tool(approval, actor, note)
    if approval["source"] == "event":
        return await _reject_event(approval, actor, note)
    raise ApprovalHTTPError(422, f"Approvals from source {approval['source']!r} cannot be decided yet")


async def _reject_event(approval: dict[str, Any], actor: Actor, note: str | None) -> dict[str, Any]:
    """Nothing was done for an autonomous-action approval, so rejecting it only records the decision."""
    approval_id = str(approval["id"])
    token, approval = await _claim_and_reauthorize(approval, actor, S.PENDING_REVIEW, S.NEEDS_INFO)
    try:
        if await autonomy.executed_for_approval(get_pool(), approval_id) is not None:
            # The credit committed on its own transaction and the approve that paid it died before recording. Closing
            # the approval as rejected would say nothing was done while the customer keeps the money. Only approving
            # (which replays the stored credit and records it) is truthful. The claim is exclusive and the credit is
            # written only under it, so no approve can start paying between this check and the record below.
            raise ApprovalHTTPError(409, "The credit was already granted; approve to record it")
        updated = await _record(approval, actor, token, S.REJECTED, "reject", note, {})
    except BaseException:
        await _release(approval_id, token)
        raise
    logger.info("approval.rejected id=%s source=event", log_safe(approval_id))
    return {"approval": jsonable(updated), "result": {"status": "rejected"}}


async def _reject_tool(approval: dict[str, Any], actor: Actor, note: str | None) -> dict[str, Any]:
    approval_id = str(approval["id"])
    token, approval = await _claim_and_reauthorize(approval, actor, S.PENDING_REVIEW, S.NEEDS_INFO)
    try:
        resolved = await hitl.resolve_hitl_request(
            request_id=str(approval["source_ref"]),
            decision="denied",
            admin_email=actor.email,
            note=note,
        )
        if not resolved:
            raise ApprovalHTTPError(409, "Request was already resolved by another admin")
        updated = await _record(approval, actor, token, S.REJECTED, "reject", note, {})
    except BaseException:
        await _release(approval_id, token)
        raise
    logger.info("approval.rejected id=%s source=tool", log_safe(approval_id))
    return {"approval": jsonable(updated), "result": {"status": "denied"}}


async def _record(
    approval: dict[str, Any],
    actor: Actor,
    token: str,
    to: S,
    decision: str,
    note: str | None,
    edits: dict[str, Any],
) -> dict[str, Any]:
    """Record the decision on the approval, fenced by the claim token; a lost claim is a 409."""
    try:
        return await repo.transition(
            get_pool(),
            str(approval["id"]),
            [S.PENDING_REVIEW, S.NEEDS_INFO] if to is S.REJECTED else [S.PENDING_REVIEW],
            to,
            actor_email=actor.email,
            actor_role=actor.role,
            action="decided",
            payload={"decision": decision, "note": note, "edits": edits},
            claimed_by=token,
            decided_by=actor.email,
            decision={"decision": decision, "note": note, "edits": edits},
        )
    except repo.ClaimLostError:
        raise ApprovalHTTPError(409, "This approval was taken over by another reviewer") from None
    except repo.InvalidTransitionError:
        raise ApprovalHTTPError(409, "Request is no longer pending review") from None


# ── approve ──────────────────────────────────────────────────────────────────


async def _approve(approval: dict[str, Any], actor: Actor, edits: dict[str, Any], note: str | None) -> dict[str, Any]:
    _require(approval, S.PENDING_REVIEW)
    if approval["source"] == "workflow":
        return await _finish_workflow(approval, actor, approve=True, edits=edits, note=note)
    if approval["source"] == "tool":
        return await _approve_tool(approval, actor, edits, note)
    if approval["source"] == "event":
        return await _approve_event(approval, actor, edits, note)
    raise ApprovalHTTPError(422, f"Approvals from source {approval['source']!r} cannot be decided yet")


async def _approve_event(
    approval: dict[str, Any], actor: Actor, edits: dict[str, Any], note: str | None
) -> dict[str, Any]:
    """Approve an autonomous action: grant the credit (at most once for this approval), then record the decision.

    A reviewer may lower the amount and never raise it. The credit goes to the subject customer, the reviewer is
    recorded separately, and a person's approval does not draw on the autonomy budget.
    """
    pool = get_pool()
    approval_id = str(approval["id"])
    proposed = await autonomy.decision_for_approval(pool, approval_id)
    if proposed is None or proposed["amount"] is None:
        raise ApprovalHTTPError(409, "The action behind this approval no longer exists")
    try:
        from shared.policy import get_policy

        allowed = set(get_policy().kind(approval["kind"]).editable_fields)
    except Exception:
        allowed = set()
    rejected = sorted(set(edits) - allowed)
    if proposed["action"] == autonomy.ACTION_RISK_REVIEW:
        # The amount on a risk review is the order's total, what is at stake, not something paid: there is nothing to
        # lower, so any edit is refused.
        rejected = sorted(set(edits))
    if rejected:
        raise ApprovalHTTPError(422, f"Not editable: {', '.join(rejected)}")
    amount: Decimal = proposed["amount"]
    if "amount" in edits:
        amount = _edited_amount(edits["amount"], proposed["amount"])

    token, approval = await _claim_and_reauthorize(approval, actor, S.PENDING_REVIEW)
    try:
        ran = await autonomy.executed_for_approval(pool, approval_id)
        if ran is not None:
            # An earlier attempt already paid and died before recording. Do not go back through ``run_once``: its
            # reservation may still read "in progress" (a cancelled attempt never released it), which would answer
            # with an error dict. The ledger row is the truth, so replay it.
            result = {
                "success": True,
                "status": "executed",
                "decision_id": str(ran["id"]),
                "amount": autonomy.money(ran["amount"]),
                "replayed": True,
            }
        else:
            try:
                result = await autonomy.execute_approved(
                    pool, approval_id, approver_email=actor.email, amount=amount, claim_token=token
                )
            except autonomy.AutonomyError as exc:  # the claim is no longer ours / the approval closed: nothing paid
                raise ApprovalHTTPError(exc.status_code, exc.detail) from None
            if "success" not in result:
                # ``run_once`` reports another attempt's in-progress reservation as ``{"error": ...}``, not as a
                # failure of the credit. That is not a verdict: record nothing, hand the claim back (below), retry.
                raise ApprovalHTTPError(409, "Another attempt to grant this credit is still running; try again shortly")
        recorded_edits = edits
        if result.get("success") and Decimal(result["amount"]) != amount:
            # The credit that went out is not the one this request asked for: a first attempt's amount was replayed.
            # The audit must say what was paid, so refuse a conflicting edit and otherwise record the real amount.
            paid = Decimal(result["amount"])
            if "amount" in edits:
                raise ApprovalHTTPError(
                    409,
                    f"A credit of {paid:.2f} was already granted for this approval; "
                    "approve with that amount, or without edits, to record it",
                )
            recorded_edits = {"amount": autonomy.money(paid)} if paid != proposed["amount"] else {}
        approved = await _record(
            approval,
            actor,
            token,
            S.APPROVED_WITH_EDITS if recorded_edits else S.APPROVED,
            "approve",
            note,
            recorded_edits,
        )
    except BaseException:
        # Hand the claim back so a retry can record it: the credit is keyed by this approval, so a retry replays the
        # first result instead of granting twice.
        await _release(approval_id, token)
        raise
    final = await repo.transition(
        pool,
        approval_id,
        [S(approved["status"])],
        S.EXECUTED if result.get("success") else S.FAILED,
        actor_email=actor.email,
        actor_role=actor.role,
        action="executed" if result.get("success") else "execution_failed",
        payload={"success": bool(result.get("success")), "reason": result.get("reason")},
    )
    logger.info("approval.approved id=%s source=event success=%s", log_safe(approval_id), result.get("success"))
    return {"approval": jsonable(final), "result": result}


def _edited_amount(raw: Any, proposed: Decimal) -> Decimal:
    """A reviewer's amount: a positive number with at most two decimals, never above what was proposed."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str, Decimal)):
        raise ApprovalHTTPError(422, "amount must be a number")
    try:
        value = Decimal(str(raw))
    except ArithmeticError:
        raise ApprovalHTTPError(422, "amount must be a number") from None
    if not value.is_finite():
        raise ApprovalHTTPError(422, "amount must have at most two decimal places")
    if value <= 0:
        raise ApprovalHTTPError(422, "amount must be above zero")
    if value > proposed:
        raise ApprovalHTTPError(422, f"amount cannot be raised above the proposed {proposed:.2f}")
    # Bound it first: ``quantize`` raises ``InvalidOperation`` past the context's precision (``1e30``, a long digit
    # string), and that is a refusal, not a server error. Here ``0 < value <= proposed``, so it is small, and the guard
    # below covers the exponent extremes anyway.
    try:
        two_places = value == value.quantize(Decimal("0.01"))
    except ArithmeticError:
        raise ApprovalHTTPError(422, "amount must have at most two decimal places") from None
    if not two_places:
        raise ApprovalHTTPError(422, "amount must have at most two decimal places")
    return value


async def _approve_tool(
    approval: dict[str, Any], actor: Actor, edits: dict[str, Any], note: str | None
) -> dict[str, Any]:
    pool = get_pool()
    approval_id = str(approval["id"])
    row = await pool.fetchrow(
        "SELECT user_email, tool_name, tool_input FROM tool_approval_requests WHERE id = $1", approval["source_ref"]
    )
    if row is None:
        raise ApprovalHTTPError(409, "The request behind this approval no longer exists")
    tool_input = hitl._decode_jsonb(row["tool_input"]) or {}  # noqa: SLF001
    try:
        merged = hitl.merge_edits(row["tool_name"], tool_input, edits)  # the allowlist, before anything is claimed
    except hitl.InvalidEditsError as exc:
        raise ApprovalHTTPError(422, str(exc)) from None

    token, approval = await _claim_and_reauthorize(approval, actor, S.PENDING_REVIEW)
    try:
        result = await hitl.execute_approved_action(
            tool_name=row["tool_name"],
            tool_input=merged,
            user_email=row["user_email"],
            approval_id=approval_id,
        )
        resolved = await hitl.resolve_hitl_request(
            request_id=str(approval["source_ref"]),
            decision="approved",
            admin_email=actor.email,
            note=note,
            execution_result=result,
        )
        if not resolved and await _executed_result(approval) is None:
            raise ApprovalHTTPError(409, "Request was already resolved by another admin")
        # Not resolved but executed *for this approval*: an earlier attempt ran the action and then lost its
        # claim before recording. ``execute_approved_action`` replayed that run's result above (it is keyed by
        # the approval id), so this attempt only has to record it.
        approved = await _record(
            approval, actor, token, S.APPROVED_WITH_EDITS if edits else S.APPROVED, "approve", note, edits
        )
    except BaseException:
        # Hand the claim back so the reviewer can retry: the executor is keyed by this approval's id, so a
        # retry replays a completed result instead of acting twice.
        await _release(approval_id, token)
        raise

    final = await repo.transition(
        pool,
        approval_id,
        [S(approved["status"])],
        S.EXECUTED if result.get("success") else S.FAILED,
        actor_email=actor.email,
        actor_role=actor.role,
        action="executed" if result.get("success") else "execution_failed",
        payload={"success": bool(result.get("success"))},
    )
    logger.info("approval.approved id=%s source=tool success=%s", log_safe(approval_id), result.get("success"))
    return {"approval": jsonable(final), "result": result}


async def _executed_result(approval: dict[str, Any]) -> dict[str, Any] | None:
    """The stored result of a tool request that already ran *for this approval*, else ``None``.

    An approve that executed the action and then lost its claim before recording leaves the request row
    ``executed`` (carrying ``approval_id`` and the result) and the approval itself still ``pending_review``.
    That is a completed action, not a conflict: a retry, and the SLA timer, must finish recording it rather
    than answer 409 forever or mark an executed thing expired.
    """
    if approval.get("source") != "tool" or not approval.get("source_ref"):
        return None
    row = await get_pool().fetchrow(
        "SELECT status, approval_id, approved_by, execution_result FROM tool_approval_requests WHERE id = $1",
        approval["source_ref"],
    )
    if row is None or row["status"] != "executed" or str(row["approval_id"] or "") != str(approval["id"]):
        return None
    result = hitl._decode_jsonb(row["execution_result"])  # noqa: SLF001
    return {"result": result or {}, "approved_by": row["approved_by"]}


# ── workflow approvals ───────────────────────────────────────────────────────


def _workflow_decision(approval: dict[str, Any], actor: Actor, approve: bool, edits: dict[str, Any], note: str | None):
    """Validate a reviewer's edits against the policy allowlist and build the workflow's ``ReturnDecision``."""
    from workflows.return_replace import RESOLUTIONS, ReturnDecision

    try:
        from shared.policy import get_policy

        allowed = set(get_policy().kind(_WORKFLOW_KIND).editable_fields)
    except Exception:
        allowed = set()
    rejected = sorted(set(edits) - allowed)
    if rejected:
        raise ApprovalHTTPError(422, f"Not editable: {', '.join(rejected)}")

    amount = edits.get("amount")
    if amount is not None:
        ceiling = float(approval["amount"]) if approval.get("amount") is not None else None
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise ApprovalHTTPError(422, "amount must be a non-negative number")
        try:  # an integer past float range raises OverflowError; NaN and infinity compare false against every bound
            amount = float(amount)
        except OverflowError:
            raise ApprovalHTTPError(422, "amount must be a non-negative number") from None
        if not math.isfinite(amount) or amount < 0:
            raise ApprovalHTTPError(422, "amount must be a non-negative number")
        if ceiling is not None and amount > ceiling:
            raise ApprovalHTTPError(422, "amount cannot exceed what is under review")
    resolution = edits.get("resolution", "store_credit")
    if resolution not in RESOLUTIONS:
        raise ApprovalHTTPError(422, f"resolution must be one of: {', '.join(RESOLUTIONS)}")

    return ReturnDecision(
        decision="approve" if approve else "reject",
        resolution=resolution,
        amount=float(amount) if amount is not None else None,
        note=note or "",
        decided_by=actor.email,
        approval_id=str(approval["id"]),
    )


async def _finish_workflow(
    approval: dict[str, Any], actor: Actor, *, approve: bool, edits: dict[str, Any], note: str | None
) -> dict[str, Any]:
    pool = get_pool()
    approval_id = str(approval["id"])
    return_decision = _workflow_decision(approval, actor, approve, edits, note)
    if not approval.get("source_ref"):
        raise ApprovalHTTPError(409, "The paused run behind this approval no longer exists")

    # Take the approval's claim, then check the reviewer's role again against the row as it is now. The check
    # in decide() ran on an earlier read: an SLA escalation (support -> manager) can land between that read
    # and the resume, and a support reviewer must not finish what is now a manager's decision. The claim is
    # what closes the window -- repo.escalate refuses while one is held.
    statuses = (S.PENDING_REVIEW,) if approve else (S.PENDING_REVIEW, S.NEEDS_INFO)
    token = await _claim(approval, *statuses)
    try:
        fresh = await load(approval_id)
        authorize_decider(fresh, actor)
        if S(fresh["status"]) is S.NEEDS_INFO:
            # a reviewer may reject while the customer is being asked; resume needs 'pending'
            await _unpark_workflow(fresh)
        payload = await resume_workflow(str(approval["source_ref"]), return_decision, reviewer_email=actor.email)

        to = S.REJECTED if not approve else (S.APPROVED_WITH_EDITS if edits else S.APPROVED)
        try:
            decided = await repo.transition(
                pool,
                approval_id,
                [S.PENDING_REVIEW, S.NEEDS_INFO] if not approve else [S.PENDING_REVIEW],
                to,
                actor_email=actor.email,
                actor_role=actor.role,
                action="decided",
                payload={"decision": return_decision.decision, "note": note, "edits": edits},
                claimed_by=token,
                decided_by=actor.email,
                decision={"decision": return_decision.decision, "note": note, "edits": edits},
            )
        except repo.ClaimLostError:
            # The workflow is already resumed and the claim was taken over meanwhile: the new holder owns the
            # decision. A conflict, like every other lost claim, not a server error.
            logger.warning("approval.claim_lost id=%s", log_safe(approval_id))
            raise ApprovalHTTPError(409, "This approval was taken over by another reviewer") from None
        except repo.InvalidTransitionError:
            # The workflow is already resumed; the inbox row moved under us (a concurrent expiry, say).
            logger.warning("approval.decision_not_recorded id=%s", log_safe(approval_id))
            raise ApprovalHTTPError(409, "Request is no longer pending review") from None
    except BaseException:
        await _release(approval_id, token)
        raise

    final = decided
    if approve:
        completed = bool(payload.get("completed", "finalize" in (payload.get("agents_involved") or [])))
        final = await repo.transition(
            pool,
            approval_id,
            [S(decided["status"])],
            S.EXECUTED if completed else S.FAILED,
            actor_email=actor.email,
            actor_role=actor.role,
            action="executed" if completed else "execution_failed",
            payload={"return_id": payload.get("return_id")},
        )
    logger.info("approval.decided id=%s source=workflow approve=%s", log_safe(approval_id), approve)
    return {
        "approval": jsonable(final),
        "result": {"text": payload.get("text", ""), "agents_involved": payload.get("agents_involved", [])},
    }


async def resume_workflow(
    hitl_id: str, decision: Any, *, reviewer_email: str, kind: str = _WORKFLOW_KIND
) -> dict[str, Any]:
    """Resume a paused ``workflow:return-replace`` run from its checkpoint with a ``ReturnDecision``.

    This is the claim / fence / resume machinery ``POST /api/orchestration/{run_id}/resume`` used to hold inline,
    unchanged in behaviour:

    * claims the ``hitl_requests`` row atomically (``pending`` -> ``processing``) *before* the workflow runs, so
      two concurrent decisions cannot both resume; a ``processing`` row whose ``claimed_at`` is older than
      ``HITL_CLAIM_TTL_SECONDS`` is a crashed resume and can be taken over;
    * ``claimed_at`` is the claim's fencing token — the release and the final write are conditional on it, so a
      resume whose claim was taken over changes nothing;
    * runs the remaining steps as the *requester* (tools read identity from ContextVars), restores the
      reviewer's identity afterwards, and hands the claim back if anything but a completed resume leaves.

    ``kind`` is the kind of wait this call may answer. It defaults to the approval gate, so the staff routes can only
    ever answer an approval with a ``ReturnDecision``; the lifecycle worker passes ``carrier_scan`` to answer a
    carrier-scan wait with a ``ScanEvent``. A row of any other kind is refused (400), never resumed.

    Returns the mode's ``run_completed`` payload. Raises ``ApprovalHTTPError`` (404/409/400/504).
    """
    pool = get_pool()
    claimable = (
        "(status = 'pending' OR (status = 'processing' "
        "AND (claimed_at IS NULL OR claimed_at < NOW() - make_interval(secs => $2))))"
    )
    hitl_row = await pool.fetchrow(
        f"""UPDATE hitl_requests SET status = 'processing', claimed_at = NOW()
             WHERE id = $1 AND {claimable}
         RETURNING *""",
        hitl_id,
        float(settings.HITL_CLAIM_TTL_SECONDS),
    )
    if hitl_row is None:
        latest = await pool.fetchrow("SELECT status FROM hitl_requests WHERE id = $1", hitl_id)
        if latest is None:
            raise ApprovalHTTPError(404, "No pending approval found for this run")
        raise ApprovalHTTPError(409, f"Request is already {latest['status']}")

    claim_token = hitl_row["claimed_at"]

    async def _release_hitl() -> None:
        await pool.execute(
            "UPDATE hitl_requests SET status = 'pending', claimed_at = NULL "
            "WHERE id = $1 AND status = 'processing' AND claimed_at = $2",
            hitl_row["id"],
            claim_token,
        )

    if hitl_row["kind"] != kind:
        await _release_hitl()
        raise ApprovalHTTPError(400, f"Resume not supported for request kind {hitl_row['kind']!r}")
    if not hitl_row["request_id"] or not hitl_row["checkpoint_id"]:
        await _release_hitl()
        raise ApprovalHTTPError(409, "This pending request predates checkpoint-based resume")

    from orchestrator.modes.workflow_mode import ReturnReplaceMode

    mode = ReturnReplaceMode()
    final_payload: dict[str, Any] = {}
    requester_email = hitl_row["user_email"]
    resumed = False
    email_token = current_user_email.set(requester_email)
    role_token = current_user_role.set("customer")
    try:
        requester_role = await pool.fetchval("SELECT role FROM users WHERE email = $1", requester_email) or "customer"
        current_user_role.set(requester_role)
        # Hard stop well inside the claim TTL (settings validates it is shorter), so a
        # frozen resume ends - and releases - before anyone else may take the row over.
        async with asyncio.timeout(settings.HITL_RESUME_TIMEOUT_SECONDS):
            async for event in mode.resume(
                checkpoint_id=str(hitl_row["checkpoint_id"]),
                request_id=hitl_row["request_id"],
                decision=decision,
            ):
                if event.kind == "run_completed":
                    final_payload = event.payload
        resumed = True
    except TimeoutError:
        logger.warning("hitl.resume_timeout hitl_id=%s", log_safe(hitl_row["id"]))
        raise ApprovalHTTPError(504, "Resume timed out; the approval is still pending.") from None
    finally:
        current_user_role.reset(role_token)
        current_user_email.reset(email_token)
        if not resumed:
            # Any way out without a completed resume, cancellation included
            # (client disconnect, shutdown: CancelledError is not an Exception),
            # hands the claim back so the row is not stuck in 'processing'.
            # Shielded so a second cancel cannot interrupt the release itself.
            await asyncio.shield(_release_hitl())

    from workflows.return_replace import InspectionResult, ScanEvent

    if isinstance(decision, InspectionResult):
        accepted = str(decision.outcome).lower() == "accept"
        recorded_status = "completed" if accepted else "rejected"
        recorded = {
            "outcome": "accept" if accepted else "reject",
            "resolution": decision.resolution if accepted else None,
            "amount": decision.amount,
            "decided_by": reviewer_email,
        }
    elif isinstance(decision, ScanEvent):
        # A carrier scan is an event, not a decision: it is `completed` when the package arrived, `timeout` when
        # the wait ran out. Neither is an approval or a rejection.
        recorded_status = "completed" if decision.received else "timeout"
        recorded = {"received": decision.received, "carrier": decision.carrier, "decided_by": reviewer_email}
    else:
        approved = str(getattr(decision, "decision", "")).lower() == "approve"
        recorded_status = "approved" if approved else "rejected"
        # No responder column exists, so the reviewer is recorded in the response.
        recorded = {"approved": approved, "decided_by": reviewer_email}
    decided = await pool.execute(
        """UPDATE hitl_requests
           SET status = $1, responded_at = NOW(), response = $2::jsonb
           WHERE id = $3 AND status = 'processing' AND claimed_at = $4""",
        recorded_status,
        json.dumps(recorded),
        hitl_row["id"],
        claim_token,
    )
    if decided != "UPDATE 1":
        # The claim was taken over while this resume ran: someone else owns the decision now. Record nothing.
        logger.warning("hitl.claim_lost hitl_id=%s", log_safe(hitl_row["id"]))
        raise ApprovalHTTPError(409, "This approval was taken over by another reviewer")
    new_checkpoint_id = final_payload.get("latest_checkpoint_id")
    if new_checkpoint_id:
        await pool.execute(
            "UPDATE workflow_checkpoints SET usage_log_id = $1 WHERE checkpoint_id = $2",
            hitl_row["workflow_run_id"],
            new_checkpoint_id,
        )
    wait = final_payload.get("pending_wait")
    if wait and new_checkpoint_id:
        # The approved return was created and now waits on the carrier: open that wait, as the first run does.
        from shared.return_lifecycle import open_wait

        await open_wait(
            pool,
            workflow_run_id=hitl_row["workflow_run_id"],
            user_email=requester_email,
            wait=wait,
            checkpoint_id=new_checkpoint_id,
        )
    return final_payload


# ─────────────────────────── expiry ───────────────────────────


async def expire(
    approval_id: str, *, reason: str = "expired", final: S = S.EXPIRED, action: str = "expired"
) -> dict[str, Any]:
    """The SLA ran out with no decision: a workflow resumes as a REJECTION (nothing is created), a tool request
    is denied, and the approval becomes ``final`` (``expired``, or ``rejected`` when the policy's ``on_timeout`` is
    ``reject``). Called by the outbox worker; it has no request identity.
    """
    if final not in (S.EXPIRED, S.REJECTED):
        raise ValueError("an expiry ends as expired or rejected")
    approval = await load(approval_id)
    _require(approval, S.PENDING_REVIEW, S.NEEDS_INFO)
    pool = get_pool()
    token = await _claim(approval, S.PENDING_REVIEW, S.NEEDS_INFO)
    try:
        if approval["source"] == "workflow":
            from workflows.return_replace import ReturnDecision

            # A parked (needs_info) run is claimable again.
            await _unpark_workflow(approval)
            await resume_workflow(
                str(approval["source_ref"]),
                ReturnDecision(decision="reject", note=reason, decided_by="system", approval_id=str(approval["id"])),
                reviewer_email="system",
            )
        elif approval["source"] == "tool":
            resolved = await hitl.resolve_hitl_request(
                request_id=str(approval["source_ref"]), decision="denied", admin_email="system", note=reason
            )
            executed = None if resolved else await _executed_result(approval)
            if executed is not None:
                # The action already ran (an approve lost its claim before recording): finish recording it
                # instead of expiring something that happened.
                return await _record_recovered_execution(approval, token, executed)
        updated = await repo.transition(
            pool,
            str(approval["id"]),
            [S.PENDING_REVIEW, S.NEEDS_INFO],
            final,
            action=action,
            payload={"reason": reason},
            claimed_by=token,
        )
    except BaseException:
        await _release(str(approval["id"]), token)
        raise
    return {"approval": jsonable(updated), "result": {"status": final.value}}


async def _record_recovered_execution(approval: dict[str, Any], token: str, executed: dict[str, Any]) -> dict[str, Any]:
    """Move an approval whose action already ran to ``approved`` then ``executed`` (or ``failed``)."""
    pool = get_pool()
    approval_id = str(approval["id"])
    approver = executed.get("approved_by")
    result = executed["result"]
    approved = await repo.transition(
        pool,
        approval_id,
        [S.PENDING_REVIEW],
        S.APPROVED,
        actor_email=approver,
        actor_role="admin" if approver else None,
        action="decided",
        payload={"decision": "approve", "recovered": True},
        claimed_by=token,
        decided_by=approver,
        decision={"decision": "approve", "note": None, "edits": {}, "recovered": True},
    )
    success = bool(result.get("success"))
    final = await repo.transition(
        pool,
        approval_id,
        [S(approved["status"])],
        S.EXECUTED if success else S.FAILED,
        actor_email=approver,
        action="executed" if success else "execution_failed",
        payload={"success": success, "recovered": True},
    )
    logger.info("approval.recovered id=%s success=%s", log_safe(approval_id), success)
    return {"approval": jsonable(final), "result": result}


# ─────────────────────────── legacy rows ───────────────────────────


async def ensure_for_tool_request(request_id: str) -> str | None:
    """The inbox approval for a ``tool_approval_requests`` row, creating it for rows that predate the inbox."""
    pool = get_pool()
    row = await pool.fetchrow(
        "SELECT user_email, session_id, tool_name, tool_input, approval_id FROM tool_approval_requests WHERE id = $1",
        request_id,
    )
    if row is None:
        return None
    if row["approval_id"]:
        return str(row["approval_id"])
    approval = await intake.open_tool_approval(
        pool,
        request_id=request_id,
        user_email=row["user_email"],
        session_id=str(row["session_id"]) if row["session_id"] else None,
        tool_name=row["tool_name"],
        tool_input=hitl._decode_jsonb(row["tool_input"]) or {},  # noqa: SLF001
    )
    return str(approval["id"])


async def ensure_for_hitl_request(hitl_id: str) -> str | None:
    """The inbox approval for a ``hitl_requests`` row, creating it for rows that predate the inbox."""
    pool = get_pool()
    row = await pool.fetchrow(
        """SELECT h.user_email, h.approval_id, h.payload, u.session_id
             FROM hitl_requests h LEFT JOIN usage_logs u ON u.id = h.workflow_run_id
            WHERE h.id = $1""",
        hitl_id,
    )
    if row is None:
        return None
    if row["approval_id"]:
        return str(row["approval_id"])
    # Rebuild the policy decision from the facts the paused run recorded. Rows that predate the facts (or a
    # failed rebuild) get the fail-closed fallback, which routes to a manager: this repair path must never
    # hand a return to a lower tier than the policy would have chosen.
    payload = hitl._decode_jsonb(row["payload"]) or {}  # noqa: SLF001
    order_id = payload.get("order_id") if isinstance(payload, dict) else None
    order_total = payload.get("order_total") if isinstance(payload, dict) else None
    if order_id:
        policy = await intake.policy_for_return(
            pool,
            user_email=row["user_email"],
            order_id=str(order_id),
            amount=float(order_total) if order_total is not None else None,
        )
    else:
        decision = intake.fallback_decision()
        policy = {
            "route": decision.route,
            "reasons": list(decision.reasons),
            "evidence": {},
            "policy_version": "",
            "amount": None,
        }
    approval = await intake.open_workflow_approval(
        pool,
        hitl_request_id=hitl_id,
        user_email=row["user_email"],
        conversation_id=str(row["session_id"]) if row["session_id"] else None,
        policy=policy,
        amount=policy.get("amount"),
    )
    return str(approval["id"])
