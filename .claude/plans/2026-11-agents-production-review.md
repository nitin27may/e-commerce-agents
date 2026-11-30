# Agents production review (v1.5.0, 2026-11-30)

Four independent read-only reviews of the agent layer, run on Fable at commit `50278df9`, cover hardening and
grounding, evals and red teaming, orchestration and agent features, and production readiness against OWASP, Azure WAF
for AI, Microsoft RAI and NIST AI RMF. Their headline claims were then checked against the code; where a reviewer was
wrong, this page says so. No model, Azure or docker calls were made, except one read-only `az cognitiveservices model
list`.

## Verdict

As a reference project it is strong where it matters most:

- Money-moving actions are gated by code (policy engine, customer confirmation, idempotency), not by prompts.
- Approvals survive restarts through Postgres checkpoints.
- Every mode's final text is grounding-checked.
- Inter-agent calls retry safely and carry a signed identity.
- The replay gate keeps CI keyless.

The gaps fall into three bands:

1. **Defaults that undercut the safety story.** These are cheap, and they come first.
2. **Agent features that are half-built.** History outside the tool router, enforced grounding, live and Foundry evals.
3. **Enterprise operations.** Alerting, erasure, canary, DR. A demo repo should document these as out of scope, not build them.

```mermaid
flowchart LR
    A[Next release: safety defaults and correctness]:::red --> B[Next release: agent features half-built]:::core
    B --> C[Later: evals live and on Foundry, red teaming]:::ext
    C --> D[Enterprise only: document as out of scope]:::infra
    classDef red fill:#b42318,stroke:#7a1a12,color:#ffffff
    classDef core fill:#0b5cab,stroke:#08427a,color:#ffffff
    classDef ext fill:#b54708,stroke:#7a3005,color:#ffffff
    classDef infra fill:#475467,stroke:#344054,color:#ffffff
```

## Verified, and corrected, claims

| Claim | Checked | Result |
|---|---|---|
| Role guard switches off with `GUARDRAILS_ENABLED=false` | `agents/python/shared/guardrails/roles.py:87,112` | **True.** The guardrail kill switch also disables authorization |
| `A2A_IDENTITY` defaults to `both`, which trusts plain identity headers | `.env.example:311`, `shared/auth.py:102-104`, `infra/modules/apps.bicep:52` | **True** |
| Python `enforce` grounding does not correct the streamed or saved tool-mode answer | `orchestrator/routes/chat.py:631-633,862,904` | **True.** The grounding frame arrives after the text and the raw text is saved. .NET corrects the saved text |
| Injection block mode scans the whole history | `shared/guardrails/injection_middleware.py:83-89` | **True.** One flagged turn refuses every later turn |
| Only the tool router passes conversation history | `orchestrator/modes/*.py` (only `tool_router.py:46`) | **True** |
| The A2A wire default is `legacy`, while the README says A2A 1.0 | `shared/config.py:298`, `docker-compose.yml:264`, `apps.bicep:204` | **True** |
| Workflows fall back to top-1 product search and the latest order | `orchestrator/modes/workflow_mode.py:71-95` | **True** |
| .NET replay evals point at a fixtures folder that does not exist | `.github/workflows/evals-dotnet.yml:57` | **True**, and the workflow has no runs |
| `live-evals.sh` needs an Azure key, so it cannot target the keyless Foundry deployment | `scripts/live-evals.sh:63-66` | **True** |
| "Default models are Deprecated, so the Azure preflight fails" | `az cognitiveservices model list` (centralus, eastus2) | **Overstated.** gpt-4.1 and gpt-4.1-mini 2025-04-14 are **Legacy**, which passes the check. They retire **2027-04-14** |
| "Magentic is missing on Python" (in my own brief) | `tutorials/16-magentic-orchestration/python/main.py:25` | **Wrong.** Both SDKs ship it; neither app wires it |
| ".NET return cannot auto-expire" (a known limit) | `agents/dotnet/.../ApprovalTimeoutWorker.cs` | **Stale.** Fixed in 1.5.0 |

## Next release (1.6): safety defaults and correctness

Effort: S is up to a day, M a few days, L a week or more. "Spend" is Azure OpenAI tokens for re-recording.

| # | Item | Why (failure scenario) | Effort | Stack | Spend |
|---|---|---|---|---|---|
| 1 | Decouple authorization from `GUARDRAILS_ENABLED` | Disabling guardrails to debug a false positive lets a customer call seller-only tools | S | both | none |
| 2 | Default `A2A_IDENTITY=token` with a distinct key; fail startup in production otherwise | A leaked shared secret lets a caller send `x-user-role: admin` to any specialist | S | both | none |
| 3 | Fix the injection history scan (block mode scans only the newest user turn) | One flagged message locks the conversation for good | S | Python | none |
| 4 | Make `enforce` real on the Python streaming path: hold card fences until verified, save the corrected text | A fabricated card or wrong price streams and is saved as-is; the parity matrix calls it Parity | M | Python | small re-record |
| 5 | Cost enforcement for exposed deployments: `enforce` when public access is open, a per-user daily cap, fail-closed rate limiting | A looping or abusive session spends without limit; Azure's budget only emails | M | both (.NET needs row 58) | none |
| 6 | Conversation history in handoff, group chat and the workflows | "And is it in stock?" after a handoff answer has no context | M | both | re-record |
| 7 | Workflow entity resolution with a confirm step | A return can land on the wrong order when no id is given | S-M | both | re-record |
| 8 | Explicit model-call timeout, retry cap and max output tokens; a fallback deployment | A provider stall hangs turns until the 120 s deadline; an outage is total | S-M | both | none |
| 9 | Model migration off gpt-4.1 / 4.1-mini (Legacy, retire 2027-04-14), with `versionUpgradeOption` pinned and a live eval run on the candidate | Azure auto-swaps the model at retirement with no eval | M | infra + evals | ~5-10 USD |
| 10 | Wire format: default `A2A_TRANSPORT=a2a`, or correct the README and parity text | The docs say A2A 1.0; production speaks the legacy wire | S | both | none |
| 11 | Fix the .NET replay eval (record fixtures, or default the manual run to `azure`) | Its CI job cannot pass | S | .NET | ~1.5 USD |
| 12 | Fix the docs that overstate (list below) | Readers trust claims the code does not back | S | docs | none |

## Next release: agent and eval features worth adding

| Item | Why | Effort | Spend |
|---|---|---|---|
| `live-evals.sh` as the one-command live path: `--profile`, identity auth (Foundry), safety, injection and mode suites; refuse a judge run with no `JUDGE_*` | Today a forgotten judge config silently self-grades, and Foundry deployments cannot be evaluated | M | none to build |
| First real Foundry evaluation: project logging plus `IndirectAttackEvaluator`; grant the deployer Azure AI User in Bicep | The adapter has never logged to a project or called the safety service | S | <1 USD plus a deployment |
| Foundry AI Red Teaming Agent (PyRIT, `azure-ai-evaluation[redteam]`) as `evals/foundry/redteam.py`, with the orchestrator http target as the callback; manual CI job with OIDC | Covers content-harm categories at scale. Keep the local suite for this app's real risks (tool abuse, cross-user data, gated actions) and feed those in as custom seeds | M | service plus tokens; check current pricing |
| Second injection layer for tool-result content (Prompt Shields, per the plan in `docs/agent-quality.md`), and sanitize `get_cart`, `find_product_by_name` and specialist prose | The regex catches 52.8% of the corpus | M-L | Content Safety |
| Review the 30 judge-calibration labels; grow `red_team.json` past 8 cases; calibrate the red-team judge | An uncalibrated judge gates nothing it can be trusted for | S-M | a few USD |
| Refresh the live baselines at k=3 on the current datasets | 4 of 6 predate their datasets | S | ~15-20 USD |
| Magentic planner mode, Python first, plus the ch16 .NET port | The one MAF orchestration pattern the app lacks | M | re-record |
| Safety metrics and alerts: injection hits, unverified claims, role denials, budget would-block; App Insights metrics export | Today they are log lines nobody watches | S-M | none |
| `orders.on_hold` read by checkout and fulfilment before autonomy is enabled anywhere | A held order still ships | S-M | none |

## Cheap wins for the repo as a reference project

These came from the production-readiness review:

- An in-chat AI notice with a limitations line.
- A one-page system card.
- A "not included for production" page.
- Map `docs/security-guide.md` to the OWASP agentic list.
- Refresh `SECURITY.md`, which still lists 1.3.x as supported.
- SBOM and provenance attestation on the published GHCR images.
- SHA-pin the actions and digest-pin the base images.
- Stamp the prompt version or hash on spans and `usage_logs`.

## Later

- Extend grounding past cards: prose amounts, tracking numbers, status and stock claims, and specialist ledgers carried over A2A.
- Execute approved actions through the real tool body, not a second implementation.
- Semantic memory recall with dedup and a default `expires_at`.
- Summarizing compaction.
- Structured output for routing and card payloads.
- Card-driven agent discovery.
- Live per-mode evals with a handoff and group-chat quality scorer.
- Capture tool results and the system prompt in eval records.
- Re-measure the mode benchmark with tokens for every mode.
- A .NET MCP client.
- Pre-purchase resume.
- Tool pagination.
- Live-person handoff built on the approvals inbox.
- User feedback (thumbs and a reason) stored per message.
- Foundry hosted agents: run the ADR 0006 spike, then host `review-sentiment`.

## Enterprise only: document as out of scope

The production-readiness review found these absent. Building them makes sense only for a real deployment:

- SLOs and alert rules
- runbooks
- trace sampling
- load testing
- multi-region and DR drills
- conversation erasure, export and a purge job
- data residency (GlobalStandard is not region-bound)
- WAF or Front Door
- the reference profile with private endpoints, which has never been deployed
- canary and multiple-revision traffic splitting
- runtime kill switches per agent or tool
- online evaluation and drift detection
- Entra Agent ID
- audit retention policy
- per-tenant cost allocation

## Not worth it

- Durable Task adoption (the spike rejected it).
- Moving to MAF's Sequential and Concurrent builders (ADR 0007).
- Porting merchant-ops, autonomy or the return lifecycle to .NET.
- DevUI for .NET.
- Voice.
- Agent-to-agent negotiation.
- A third backend.

## Docs that claim more than the code

- `README.md:68,404`: A2A 1.0 as the wire. The default is `legacy`.
- `docs/roadmap.md:218` and `shared/grounding/middleware.py:20-24`: claims are checked before the answer leaves, and enforce corrects the saved record. On the default Python path neither is true.
- `docs/parity-matrix.md` row 17 (grounding "Parity"): the two stacks differ in saved-text correction.
- `docs/parity-matrix.md` intro: "all five orchestration modes" are complete on both stacks. Row 12 is Partial.
- `docs/parity-matrix.md:56`: five .NET datasets are byte-identical. All six differ.
- `.github/workflows/evals-dotnet.yml:9`: replay "costs nothing". It cannot pass without fixtures.
- `docs/agent-quality.md:38-45`: the groundedness definition and score weights do not match `evals/scoring.py:13-15`.
- `docs/agent-quality.md:368`: says `full` runs with the LLM judge. In CI it is self-judged.
- `docs/run-profiles.md:42,111`: says Foundry evals are "not built" and the doctor prints STUB. Both are wrong.
- `docs/adr/0006`: says the Bicep was never deployed. The `small` profile was.
- `.claude/HANDOVER.md` and `.claude/plans/remaining-work.md`: stale (v1.5.0 staged, Azure and .NET 11 pending).
- `orchestrator/modes/handoff_mode.py:40,102`: sets `is_graph=True` but returns no graph.
- `shared/hitl.py`: the module docstring presents a middleware that a later comment calls dead code.

## Method and limits

- Four Fable reviews ran in parallel:
  - hardening and grounding
  - evals, Foundry and red teaming
  - orchestration and agent features
  - production readiness
- The reviewers ran keyless tests: 166, 158, 17 and none, all passing.
- There were no live model, Azure, Foundry or docker runs. .NET rows rest partly on `docs/parity-matrix.md` and spot checks.
- Red-teaming SDK details and pricing came from the reviewer's memory. Check current docs before building.
- The OWASP agentic item titles came partly from a secondary source. Sources:
  - https://genai.owasp.org/llm-top-10/
  - https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/
  - https://learn.microsoft.com/azure/well-architected/ai/
  - https://learn.microsoft.com/azure/foundry/openai/concepts/model-retirement-schedule
  - https://nvlpubs.nist.gov/nistpubs/ai/nist.ai.100-1.pdf
