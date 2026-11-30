"""``group-chat`` mode: sequential round-table debate over a shared transcript.

Wraps ``workflows/group_chat.py``'s ``GroupChatWorkflow`` — per the audit,
exercised only with synthetic sync responders in its own tests. This is
the first production caller: two agent-backed panelists (a value/pricing
perspective and a quality/reviews perspective), each seeing what the
previous ones said, followed by a moderator that synthesizes a verdict.
Per that module's own docstring, this is a *distinct* MAF pattern from
the others already wired — not a fan-out (``workflow:pre-purchase``) and
not an LLM tool router (``tool``) or mesh (``handoff``) — useful when a
decision benefits from multiple named perspectives rather than one
specialist's answer.

Required a small change to ``workflows/group_chat.py``: ``Responder`` was
strictly synchronous (every existing test only ever passed a plain
function). A real panelist needs an LLM call, which is async —
``_PanelistExecutor.run()`` now awaits the responder's result when it's
awaitable, so this mode can pass a coroutine-returning closure without
``workflows/group_chat.py`` needing to know anything about MAF ``Agent``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from orchestrator.events import OrchestrationEvent, adapt_workflow_event
from shared.grounding.ledger import reset_grounding_ledger
from shared.prompt_loader import load_raw_prompt
from shared.run_usage import begin_run_usage, record_usage

from .base import ModeCapabilities, RunContext
from .grounded import grounded_run

_PANEL_PROMPTS = {
    "value": load_raw_prompt("group-chat-value"),
    "quality": load_raw_prompt("group-chat-quality"),
}


def _format_transcript(transcript: list[dict[str, str]]) -> str:
    if not transcript:
        return "(no prior turns)"
    return "\n".join(f"{turn['speaker']}: {turn['text']}" for turn in transcript)


# How much of the conversation a panelist sees: enough for "is it worth it?" to know what "it" is, bounded so a long
# conversation does not grow every panelist's prompt without limit.
_EARLIER_TURNS = 6
_EARLIER_CHARS = 500


def _format_earlier(history: list[dict[str, str]] | None) -> str:
    turns = [t for t in history or [] if t.get("role") in ("user", "assistant") and t.get("content")]
    lines = [f"{t['role']}: {t['content'][:_EARLIER_CHARS]}" for t in turns[-_EARLIER_TURNS:]]
    return "\n".join(lines)


def _make_agent_responder(
    panel_name: str, instructions: str, history: list[dict[str, str]] | None = None
) -> Callable[[str, list[dict[str, str]]], Awaitable[str]]:
    earlier = _format_earlier(history)

    async def _respond(question: str, transcript: list[dict[str, str]]) -> str:
        from agent_framework import Agent

        from shared.factory import get_chat_client
        from shared.middleware import build_specialist_middleware

        # Panelists are free-form LLM commentary with no tools attached, but
        # they were built with no middleware at all — meaning no PII
        # redaction, no injection detection, and (before this) no grounding
        # check on their own output. Same wiring point every other agent
        # uses; StepRecorderMiddleware/GroundingLedgerMiddleware are no-ops
        # here since there are no tool calls to record.
        agent = Agent(
            client=get_chat_client(),
            instructions=instructions,
            name=panel_name,
            middleware=build_specialist_middleware(),
        )
        prompt = f"Question: {question}\n\nTranscript so far:\n{_format_transcript(transcript)}"
        if earlier:
            prompt = f"Earlier in this conversation:\n{earlier}\n\n{prompt}"
        response = await agent.run(prompt)
        # Accounting only — never part of the panelist's text, which the next
        # panelist and the moderator read.
        record_usage(panel_name, getattr(response, "usage_details", None))
        return response.text or f"({panel_name} had nothing to add)"

    return _respond


class GroupChatMode:
    name = "group-chat"
    label = "Group Chat (round-table debate)"
    description = (
        "MAF sequential workflow: named panelists take turns over a shared "
        "transcript — each sees prior turns before speaking — then a moderator "
        "synthesizes a verdict. Distinct from tool routing (one specialist call) "
        "and handoff (control changes hands); every panelist speaks."
    )
    capabilities = ModeCapabilities(streams=True, supports_hitl=False, supports_checkpoints=False, is_graph=True)

    def __init__(self, panelists: list[tuple[str, Callable]] | None = None) -> None:
        self._panelists = panelists

    def _resolve_panelists(self, history: list[dict[str, str]] | None = None) -> list[tuple[str, Callable]]:
        if self._panelists is not None:
            return self._panelists
        return [
            (name, _make_agent_responder(name, instructions, history)) for name, instructions in _PANEL_PROMPTS.items()
        ]

    @grounded_run
    async def run(self, message: str, ctx: RunContext) -> AsyncIterator[OrchestrationEvent]:
        from workflows.group_chat import GroupChatState, GroupChatWorkflow

        reset_grounding_ledger()
        run_usage = begin_run_usage()

        panelists = self._resolve_panelists(ctx.history)
        maf_workflow = GroupChatWorkflow(panelists=panelists)._build()
        state = GroupChatState(question=message)

        final_state = state
        async for event in maf_workflow.run(state, stream=True):
            adapted = adapt_workflow_event(event)
            if adapted is not None:
                yield adapted
            if getattr(event, "type", None) == "output":
                data = getattr(event, "data", None)
                if isinstance(data, GroupChatState):
                    final_state = data

        # The verdict's grounding report comes from @grounded_run, which checks the final text; each
        # panelist's per-turn middleware report still isn't threaded back through the transcript entries.
        agents_involved = [name for name, _ in panelists] + ["moderator"]
        yield OrchestrationEvent(
            kind="run_completed",
            payload={
                "text": final_state.verdict,
                "agents_involved": agents_involved,
                "transcript": final_state.transcript,
                # The panelists' LLM calls, summed. The moderator is a local
                # synthesizer in workflows/group_chat.py, not a model call.
                "usage": run_usage.snapshot(),
            },
        )

    def graph_mermaid(self) -> str | None:
        names = [name for name, _ in self._resolve_panelists()]
        if not names:
            return None
        node_ids = [f"panelist_{n}[{n}]" for n in names]
        edges = [f"  {a} --> {b}" for a, b in zip(node_ids, node_ids[1:])]
        edges.append(f"  {node_ids[-1]} --> moderator")
        return "graph LR\n" + "\n".join(edges)
