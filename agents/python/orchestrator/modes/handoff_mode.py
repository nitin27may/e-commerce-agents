"""``handoff`` mode: MAF ``HandoffBuilder`` mesh over the same specialists.

Wraps ``orchestrator/handoff.py::build_orchestrator_handoff_workflow`` —
already built, already tested (``tests/test_handoff_orchestration.py``),
never previously reachable from a live request. This is the first thing
that reaches it: ``ORCHESTRATION_MODE=handoff`` or a per-request
``mode="handoff"`` now actually runs the mesh instead of the tool router.

Final-answer and participant-order extraction mirrors
``tutorials/14-handoff-orchestration/python/main.py::ask()`` — that
tutorial is the verified reference for how to read a handoff workflow's
event stream (confirmed against real Azure calls in Phase 0): "output"
events carry incremental ``AgentResponseUpdate`` text per executor id, and
the final answer is the last participant's fully-assembled turn.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from orchestrator import handoff as handoff_module
from orchestrator.events import OrchestrationEvent, adapt_workflow_event
from shared.run_usage import ORCHESTRATOR, begin_run_usage, usage_from_updates

from .base import ModeCapabilities, RunContext
from .grounded import grounded_run


def conversation_input(history: list[dict[str, str]] | None, message: str) -> str | list[Any]:
    """The workflow's input: the earlier turns, then the new message.

    The triage agent decides who answers, so it must see what "it" or "that order" refers to; without the earlier turns
    every follow-up was routed as a brand-new question. Earlier turns are marked ``from_history``: a remote specialist
    rebuilds the conversation from the session itself (``shared/agent_host.py``), so ``shared/remote_agent.py`` does not
    send them to it a second time. No history keeps the plain string input.
    """
    if not history:
        return message
    from shared.agent_host import _history_as_maf_messages

    messages = _history_as_maf_messages(history, message)
    for earlier in messages[:-1]:
        earlier.additional_properties = {**(earlier.additional_properties or {}), "from_history": True}
    return messages


class HandoffMode:
    name = "handoff"
    label = "Handoff Mesh"
    description = (
        "MAF HandoffBuilder mesh: the orchestrator mechanically hands control to a specialist "
        "and back, instead of the LLM deciding per-turn via a tool call."
    )
    capabilities = ModeCapabilities(
        streams=True,
        supports_hitl=False,  # neither shared/hitl.py nor an in-workflow gate is wired into this mesh
        supports_checkpoints=False,
        is_graph=True,
    )

    @grounded_run
    async def run(self, message: str, ctx: RunContext) -> AsyncIterator[OrchestrationEvent]:
        # Forwarded for parity with the tool router — handoff specialists are
        # RemoteSpecialistChatClient instances that don't currently read this
        # ContextVar (they flatten only the current turn's prompt, see
        # shared/remote_agent.py), but setting it costs nothing and keeps
        # both modes' request setup identical.

        # Module-qualified access (not `from orchestrator.handoff import ...`)
        # deliberately — tests monkeypatch orchestrator.handoff._load_registry
        # / .create_orchestrator_agent, which only takes effect on attribute
        # reads through the module object, not on a name bound at import time
        # into this module's own namespace.
        known_participants = {"orchestrator", *handoff_module._load_registry().keys()}
        # Specialist usage lands here from RemoteSpecialistChatClient (the A2A
        # reply's `usage` field); the triage agent's own is read off its streamed
        # updates below. Set before the workflow runs so every task it spawns
        # shares this accumulator.
        run_usage = begin_run_usage()
        workflow = handoff_module.build_orchestrator_handoff_workflow()

        current_speaker: str | None = None
        turns: list[tuple[str, list[str]]] = []

        async for event in workflow.run(conversation_input(ctx.history, message), stream=True):
            etype = getattr(event, "type", None)

            if etype == "output":
                executor_id = getattr(event, "executor_id", None)
                if executor_id in known_participants:
                    if current_speaker != executor_id:
                        current_speaker = executor_id
                        turns.append((executor_id, []))
                    update = getattr(event, "data", None)
                    text = getattr(update, "text", None) if update is not None else None
                    if text:
                        turns[-1][1].append(text)
                    # Only the local (LLM-backed) triage agent reports usage on its
                    # updates; a remote specialist's was recorded off the wire.
                    if executor_id == ORCHESTRATOR:
                        run_usage.add(ORCHESTRATOR, usage_from_updates(update))

            adapted = adapt_workflow_event(event)
            if adapted is not None:
                yield adapted

        assembled = [(eid, "".join(parts).strip()) for eid, parts in turns if any(parts)]
        agents_involved = list(dict.fromkeys(eid for eid, _ in assembled)) or ["orchestrator"]
        final_text = assembled[-1][1] if assembled else ""

        # The grounding report comes from @grounded_run, which verifies final_text (as for the workflow modes
        # and group chat). Specialists run in other processes, so the per-request ledger holds nothing
        # from them here and figures are checked on the DB and consistency tiers; each participant's own
        # middleware still corrects its response before persistence.
        yield OrchestrationEvent(
            kind="run_completed",
            payload={"text": final_text, "agents_involved": agents_involved, "usage": run_usage.snapshot()},
        )

    def graph_mermaid(self) -> str | None:
        return None
