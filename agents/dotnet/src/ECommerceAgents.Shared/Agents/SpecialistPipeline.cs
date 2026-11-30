using ECommerceAgents.Shared.Logging;
using System.Diagnostics;
using System.Runtime.CompilerServices;
using ECommerceAgents.Shared.Configuration;
using ECommerceAgents.Shared.Context;
using ECommerceAgents.Shared.Cost;
using ECommerceAgents.Shared.Telemetry;
using ECommerceAgents.Shared.Data;
using ECommerceAgents.Shared.Grounding;
using ECommerceAgents.Shared.Guardrails;
using ECommerceAgents.Shared.Middleware;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;

namespace ECommerceAgents.Shared.Agents;

/// <summary>
/// Composes the cross-cutting middleware stack every specialist / orchestrator
/// agent picks up, mirroring Python's
/// <c>shared/middleware.py::build_specialist_middleware()</c>. This is the
/// wiring point that finally activates <see cref="AgentRunLogger"/>,
/// <see cref="ToolAuditMiddleware"/> and <see cref="PiiRedactor"/> — until
/// this existed, those classes were exercised only by
/// <c>ECommerceAgents.Shared.Tests.MiddlewareTests</c>, never attached to a
/// running <see cref="AIAgent"/> (see issue #12).
/// </summary>
/// <remarks>
/// Issue #15 adds the three guardrail layers Python has that .NET didn't:
/// inbound prompt-injection detection (with an optional hard-block escalation),
/// stored-injection output sanitization on allowlisted tool results, and
/// outbound content moderation of the model's own generated text. Python's
/// grounding and cost-budget layers still have no .NET port — out of scope
/// for #15, tracked separately.
///
/// Issue #16 adds agentic-timeline capture: <see cref="RecordSteps"/>
/// appends one <see cref="ExecutionStep"/> per tool call to
/// <see cref="RequestContext.CurrentSteps"/>, unconditionally (matching
/// Python's <c>StepRecorderMiddleware</c>, which isn't gated by any
/// setting). It's the last function-invocation stage so it records what
/// actually happened to a tool call after sanitization/audit — same
/// ordering Python uses (<c>STEP_MIDDLEWARE</c> appended last in
/// <c>build_specialist_middleware</c>).
///
/// Issue #17 (piece 2 of 3) moves human-in-the-loop approval from a
/// call-site wrapper each gated tool method had to invoke itself
/// (<c>HitlApprovalMiddleware.GuardAsync</c>, removed) into this pipeline
/// as <see cref="HitlCheck"/> — the .NET twin of Python's
/// <c>HITLFunctionMiddleware</c>. A gated tool method is now only ever
/// reached once this stage has already let the call through.
/// </remarks>
public static class SpecialistPipeline
{
    /// <summary>
    /// Wraps <paramref name="inner"/> in, outermost to innermost: agent-run
    /// logging, inbound injection detection + outbound content moderation,
    /// PII redaction of inbound messages, per-tool-call audit logging,
    /// human-in-the-loop approval gating on destructive tools, and
    /// stored-injection sanitization of allowlisted tool results.
    /// </summary>
    public static AIAgent Apply(AIAgent inner, AgentSettings settings, IServiceProvider services, string agentName)
    {
        var runLogger = services.GetRequiredService<AgentRunLogger>();
        var redactor = services.GetRequiredService<PiiRedactor>();
        var toolAudit = services.GetRequiredService<ToolAuditMiddleware>();
        var hitlGate = services.GetRequiredService<HitlGate>();
        var logger = services.GetRequiredService<ILogger<AgentRunLoggerAdapter>>();
        var guardrailLogger = services.GetRequiredService<ILogger<GuardrailGateAdapter>>();

        var groundingOn = !string.Equals(settings.GroundingMode, "off", StringComparison.OrdinalIgnoreCase);
        var groundingLogger = services.GetService<ILoggerFactory>()?.CreateLogger("grounding");

        var builder = inner
            .AsBuilder()
            .Use(WrapAgentRun(logger));

        // A specialist verifies the answer it composed against the facts its own tools returned. The orchestrator is
        // not gated here: the chat route verifies its answer (and every mode's) with the same helper, once, where the
        // text is final.
        if (groundingOn && !string.Equals(agentName, "orchestrator", StringComparison.OrdinalIgnoreCase))
        {
            var pool = services.GetService<DatabasePool>();
            builder = builder.Use(
                GroundingGateRun(settings, pool, groundingLogger),
                GroundingGateStreaming(settings, pool, groundingLogger));
        }

        if (settings.GuardrailsEnabled)
        {
            builder = builder.Use(GuardrailGateRun(settings, guardrailLogger), GuardrailGateStreaming(settings, guardrailLogger));
        }

        if (!string.Equals(settings.CostBudgetMode, "off", StringComparison.OrdinalIgnoreCase))
        {
            builder = builder.Use(CostBudgetGate(settings, guardrailLogger), CostBudgetGateStreaming(settings, guardrailLogger));
        }

        builder = builder.Use(RedactInboundMessages(redactor));

        if (settings.GuardrailsEnabled && settings.GuardrailsOutputSanitization)
        {
            builder = builder.Use(SanitizeToolOutput(guardrailLogger));
        }

        builder = builder
            .Use(AuditToolCalls(toolAudit))
            .Use(HitlCheck(hitlGate, agentName));

        // Innermost but for the step recorder: records what the tool really returned, before the sanitizer
        // (outside it) rewrites anything, and not at all for a call the HITL gate answered itself.
        if (groundingOn)
        {
            builder = builder.Use(RecordGroundingFacts(groundingLogger));
        }

        return builder
            .Use(RecordSteps())
            .Build(services);
    }

    /// <summary>
    /// Per-run LLM spend ceiling — the .NET twin of Python's
    /// <c>shared/guardrails/cost_budget_middleware.py</c> (issue #30).
    /// </summary>
    /// <remarks>
    /// Tallies estimated cost per model call into
    /// <see cref="RequestContext.AddRunCost"/>. In <c>observe</c> it only logs;
    /// in <c>enforce</c> it refuses the *next* call once the running total has
    /// passed <see cref="AgentSettings.CostBudgetUsdPerRun"/>.
    ///
    /// Note the ceiling is checked before a call and charged after it, so a
    /// single run can overshoot by at most one call — you cannot know a call's
    /// cost until it returns. Same behaviour as Python's, and worth stating
    /// because "budget" implies a hard cap it cannot literally provide.
    /// </remarks>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        AIAgent,
        CancellationToken,
        Task<AgentResponse>
    > CostBudgetGate(AgentSettings settings, ILogger logger) =>
        async (messages, session, options, innerAgent, ct) =>
        {
            var ceiling = settings.CostBudgetUsdPerRun;
            var enforcing = string.Equals(settings.CostBudgetMode, "enforce", StringComparison.OrdinalIgnoreCase);

            if (enforcing && ceiling is not null && RunHasUnpricedTurn)
            {
                logger.LogWarning("cost_budget.refused_unpriced ceiling_usd={Ceiling:F4}", ceiling);
                RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
                return new AgentResponse(new ChatMessage(ChatRole.Assistant, UnpricedRefusal));
            }

            if (enforcing && ceiling is { } limit && RequestContext.CurrentRunCostUsd >= limit)
            {
                logger.LogWarning(
                    "cost_budget.refused spent_usd={Spent:F4} ceiling_usd={Ceiling:F4}",
                    RequestContext.CurrentRunCostUsd, limit
                );
                RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
                return new AgentResponse(new ChatMessage(
                    ChatRole.Assistant,
                    "I've reached the cost limit for this request and can't continue. Please try a narrower question."
                ));
            }

            if (TokenBudgetRefusal(settings, logger) is { } tokenRefusal)
            {
                return new AgentResponse(new ChatMessage(ChatRole.Assistant, tokenRefusal));
            }

            NoteWouldBlock(settings, logger);

            var response = await innerAgent.RunAsync(messages, session, options, cancellationToken: ct);

            TallyTurn(settings, logger, response.Usage, ServedModel(response.RawRepresentation, settings.LlmModel));

            return response;
        };

    /// <summary>
    /// In observe mode, counts a turn that enforce mode would have refused: the run is already
    /// at or over its ceiling. This is how an operator learns, before switching to enforce, how
    /// often the ceiling would have bitten. A no-op in any other mode.
    /// </summary>
    private static void NoteWouldBlock(AgentSettings settings, ILogger logger)
    {
        if (!string.Equals(settings.CostBudgetMode, "observe", StringComparison.OrdinalIgnoreCase))
        {
            return;
        }

        if (settings.CostBudgetUsdPerRun is { } limit && RequestContext.CurrentRunCostUsd >= limit)
        {
            logger.LogInformation(
                "cost_budget.would_block spent_usd={Spent:F4} ceiling_usd={Ceiling:F4}",
                RequestContext.CurrentRunCostUsd, limit
            );
            CostMetrics.RecordWouldBlock(settings.OtelServiceName);
        }

        if (TokenCeiling(settings) is { } tokenCap && RequestContext.CurrentRunTokens >= tokenCap)
        {
            logger.LogInformation(
                "cost_budget.would_block_tokens run_tokens={Tokens} budget_tokens={Cap}",
                RequestContext.CurrentRunTokens, tokenCap
            );
            CostMetrics.RecordWouldBlock(settings.OtelServiceName);
        }
    }

    /// <summary>Guardrail flag set when a turn in this run reported no usage (its tokens are not counted).</summary>
    public const string UntrackedFlag = "tokens_untracked";

    /// <summary>Twin of Python's TOKEN_BUDGET_REFUSAL_MESSAGE.</summary>
    public const string TokenBudgetRefusalMessage =
        "This run has been stopped because it reached its configured token budget. "
        + "Start a new request, or raise COST_BUDGET_TOKENS_PER_RUN if this ceiling is too low.";

    /// <summary>Twin of Python's UNTRACKED_REFUSAL_MESSAGE.</summary>
    public const string UntrackedRefusalMessage =
        "This run has been stopped because a model turn reported no token usage, so its token budget "
        + "cannot be enforced. Use a provider that reports usage, or set COST_BUDGET_MODE=observe.";

    /// <summary>The per-run token ceiling, or null when it is off (unset, 0 or negative).</summary>
    public static long? TokenCeiling(AgentSettings settings) =>
        settings.CostBudgetTokensPerRun is { } limit and > 0 ? limit : null;

    /// <summary>
    /// The refusal text when enforce mode must stop this run before another turn: the token ceiling is
    /// reached, or an earlier turn reported no usage so the count cannot be trusted (fail closed).
    /// Null when the turn may go ahead. Same trade-off as the dollar ceiling: a turn already in flight
    /// is never aborted, so a run can overshoot by one turn.
    /// </summary>
    public static string? TokenBudgetRefusal(AgentSettings settings, ILogger logger)
    {
        var enforcing = string.Equals(settings.CostBudgetMode, "enforce", StringComparison.OrdinalIgnoreCase);
        if (!enforcing || TokenCeiling(settings) is not { } cap)
        {
            return null;
        }

        if (RequestContext.CurrentGuardrailFlags.TryGetValue(UntrackedFlag, out var untracked) && untracked)
        {
            logger.LogWarning("cost_budget.blocked_untracked budget_tokens={Cap}", cap);
            RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
            return UntrackedRefusalMessage;
        }

        if (RequestContext.CurrentRunTokens >= cap)
        {
            logger.LogWarning(
                "cost_budget.blocked_tokens run_tokens={Tokens} budget_tokens={Cap}",
                RequestContext.CurrentRunTokens, cap
            );
            RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
            return TokenBudgetRefusalMessage;
        }

        return null;
    }

    /// <summary>Guardrail flag set when a turn in this run was on a model the pricing file does not list.</summary>
    public const string UnpricedFlag = "cost_unpriced";

    /// <summary>The reply when an enforcing budget meets a run whose cost is unknown. Twin of Python's.</summary>
    public const string UnpricedRefusal =
        "This run has been stopped because its model has no price on file, so its cost budget cannot be "
        + "enforced. Add the model to config/pricing/models.yaml (or PRICING_OVERRIDES_FILE), or set "
        + "COST_BUDGET_MODE=observe.";

    private static bool RunHasUnpricedTurn =>
        RequestContext.CurrentGuardrailFlags.TryGetValue(UnpricedFlag, out var unpriced) && unpriced;

    /// <summary>The model a provider reports having served, when the raw response says; else the configured one.</summary>
    private static string ServedModel(object? raw, string fallback) =>
        raw is ChatResponse { ModelId: { Length: > 0 } served } ? served : fallback;

    /// <summary>
    /// Prices one turn from its usage and adds it to the run's running total. Shared by the
    /// blocking and streaming gates so both tally: the streaming one used to price nothing, which
    /// left a streamed run's cost permanently zero and its ceiling unreachable.
    /// </summary>
    private static void TallyTurn(AgentSettings settings, ILogger logger, UsageDetails? usage, string model)
    {
        if (usage is null)
        {
            if (TokenCeiling(settings) is not null)
            {
                RequestContext.SetGuardrailFlag(UntrackedFlag, true);
            }

            return;
        }

        var ceiling = settings.CostBudgetUsdPerRun;
        var tokensIn = usage.InputTokenCount ?? 0;
        var tokensOut = usage.OutputTokenCount ?? 0;
        RequestContext.AddRunTokens(tokensIn + tokensOut);
        var turnCost = CostEstimator.Estimate(
            model, (int)tokensIn, (int)tokensOut, (int)(usage.CachedInputTokenCount ?? 0), logger);
        if (turnCost is null)
        {
            // Unknown, not free: the run is marked so an enforcing budget fails closed, and the
            // tokens are still counted, since they are what a later price is applied to.
            RequestContext.SetGuardrailFlag(UnpricedFlag, true);
            logger.LogInformation("cost_budget.turn_unpriced mode={Mode}", settings.CostBudgetMode);
            CostMetrics.RecordTurn(
                null, model, tokensIn, tokensOut,
                agent: settings.OtelServiceName, mode: settings.CostBudgetMode);
            return;
        }

        var spent = RequestContext.AddRunCost(turnCost.Value);

        // The same estimate as a counter rather than only a log line, which
        // cannot be alerted on without shipping and parsing logs. Emitted
        // here because this is the only place that prices *every* turn.
        CostMetrics.RecordTurn(
            turnCost.Value, model, tokensIn, tokensOut,
            agent: settings.OtelServiceName, mode: settings.CostBudgetMode);

        if (ceiling is { } cap && spent >= cap)
        {
            logger.LogWarning(
                "cost_budget.exceeded spent_usd={Spent:F4} ceiling_usd={Ceiling:F4} mode={Mode}",
                spent, cap, settings.CostBudgetMode
            );
            RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
        }
    }

    /// <summary>
    /// Streaming half of the cost gate. Refusal before the call works the same
    /// way; the tally afterwards is best-effort, since usage arrives on the
    /// final update and a stream already on the wire cannot be un-sent — the
    /// same trade-off output moderation documents for streamed responses.
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        AIAgent,
        CancellationToken,
        IAsyncEnumerable<AgentResponseUpdate>
    > CostBudgetGateStreaming(AgentSettings settings, ILogger logger) =>
        (messages, session, options, innerAgent, ct) =>
            RunCostGuardedStream(messages, session, options, innerAgent, settings, logger, ct);

    private static async IAsyncEnumerable<AgentResponseUpdate> RunCostGuardedStream(
        IEnumerable<ChatMessage> messages,
        AgentSession? session,
        AgentRunOptions? options,
        AIAgent innerAgent,
        AgentSettings settings,
        ILogger logger,
        [EnumeratorCancellation] CancellationToken ct
    )
    {
        var ceiling = settings.CostBudgetUsdPerRun;
        var enforcing = string.Equals(settings.CostBudgetMode, "enforce", StringComparison.OrdinalIgnoreCase);

        if (enforcing && ceiling is not null && RunHasUnpricedTurn)
        {
            logger.LogWarning("cost_budget.refused_unpriced ceiling_usd={Ceiling:F4}", ceiling);
            RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
            yield return new AgentResponseUpdate(ChatRole.Assistant, UnpricedRefusal);
            yield break;
        }

        if (enforcing && ceiling is { } limit && RequestContext.CurrentRunCostUsd >= limit)
        {
            logger.LogWarning(
                "cost_budget.refused spent_usd={Spent:F4} ceiling_usd={Ceiling:F4}",
                RequestContext.CurrentRunCostUsd, limit
            );
            RequestContext.SetGuardrailFlag("cost_budget_exceeded", true);
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                "I've reached the cost limit for this request and can't continue. Please try a narrower question."
            );
            yield break;
        }

        if (TokenBudgetRefusal(settings, logger) is { } tokenRefusal)
        {
            yield return new AgentResponseUpdate(ChatRole.Assistant, tokenRefusal);
            yield break;
        }

        NoteWouldBlock(settings, logger);

        // Usage arrives as a UsageContent on (normally) the final update. Summed as the updates
        // pass and priced once the stream ends; a consumer that abandons the stream early leaves
        // the turn untallied, the same best-effort trade-off the type's summary states.
        UsageDetails? streamed = null;
        await foreach (var update in innerAgent.RunStreamingAsync(messages, session, options, cancellationToken: ct))
        {
            foreach (var content in update.Contents.OfType<UsageContent>())
            {
                streamed ??= new UsageDetails();
                streamed.Add(content.Details);
            }

            yield return update;
        }

        TallyTurn(settings, logger, streamed, settings.LlmModel);
    }

    /// <summary>
    /// Agent-run timing/correlation-id logging around the whole call (both
    /// <c>RunAsync</c> and <c>RunStreamingAsync</c> share this one delegate —
    /// the shared-func <c>Use</c> overload dispatches to whichever the caller
    /// invoked). Direct <see cref="ILogger"/> logging rather than routing
    /// through <see cref="AgentRunLogger"/>'s own generic wrapper, since that
    /// wrapper's <c>Func&lt;string, Task&lt;T&gt;&gt;</c> shape predates this
    /// pipeline and is kept for its existing unit tests
    /// (<c>MiddlewareTests.AgentRunLogger_*</c>) rather than reshaped to fit —
    /// the log line format matches it exactly.
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        Func<IEnumerable<ChatMessage>, AgentSession?, AgentRunOptions?, CancellationToken, Task>,
        CancellationToken,
        Task
    > WrapAgentRun(ILogger logger) =>
        async (messages, session, options, next, ct) =>
        {
            var runId = Guid.NewGuid().ToString("N")[..8];
            var sw = Stopwatch.StartNew();
            logger.LogInformation("agent.start run_id={RunId}", runId);
            try
            {
                await next(messages, session, options, ct);
                logger.LogInformation(
                    "agent.finish run_id={RunId} elapsed_ms={Elapsed:F1}",
                    runId,
                    sw.Elapsed.TotalMilliseconds
                );
            }
            catch (Exception ex)
            {
                logger.LogError(
                    ex,
                    "agent.fail run_id={RunId} elapsed_ms={Elapsed:F1}",
                    runId,
                    sw.Elapsed.TotalMilliseconds
                );
                throw;
            }
        };

    /// <summary>
    /// Masks credit-card/SSN-shaped substrings in inbound message text before
    /// they reach the chat client — the .NET twin of Python's
    /// <c>PiiRedactionMiddleware</c> (a <c>ChatMiddleware</c> there; here it's
    /// the agent-pipeline seam, since .NET's <see cref="AIAgentBuilder"/> has
    /// no separate chat-client-level hook for this SDK version).
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        Func<IEnumerable<ChatMessage>, AgentSession?, AgentRunOptions?, CancellationToken, Task>,
        CancellationToken,
        Task
    > RedactInboundMessages(PiiRedactor redactor) =>
        (messages, session, options, next, ct) =>
        {
            var redacted = messages.Select(m =>
            {
                var text = m.Text;
                var cleaned = redactor.Redact(text);
                if (cleaned == text)
                {
                    return m;
                }

                return new ChatMessage(m.Role, cleaned)
                {
                    AuthorName = m.AuthorName,
                    MessageId = m.MessageId,
                    CreatedAt = m.CreatedAt,
                };
            });

            return next(redacted, session, options, ct);
        };

    /// <summary>
    /// Per-tool-call audit logging via <see cref="ToolAuditMiddleware"/> — the
    /// .NET twin of Python's <c>ToolAuditMiddleware</c> (there, a
    /// <c>FunctionMiddleware</c>; here, the <c>AIAgentBuilder</c>
    /// function-invocation seam added in MAF .NET 1.18).
    /// </summary>
    private static Func<
        AIAgent,
        FunctionInvocationContext,
        Func<FunctionInvocationContext, CancellationToken, ValueTask<object?>>,
        CancellationToken,
        ValueTask<object?>
    > AuditToolCalls(ToolAuditMiddleware audit) =>
        (agent, context, next, ct) =>
            new ValueTask<object?>(audit.RecordAsync(context.Function.Name, () => next(context, ct).AsTask()));

    /// <summary>
    /// Human-in-the-loop approval gate on destructive tools (issue #17,
    /// piece 2 of 3) — the .NET twin of Python's
    /// <c>HITLFunctionMiddleware</c>. Checks <see cref="HitlGate.TryGateAsync"/>
    /// before calling <paramref name="next"/> at all; if it returns a
    /// non-null pending-approval (or error) object, that becomes the tool's
    /// result and the real tool method never runs — matching Python's "don't
    /// call call_next()" short-circuit exactly.
    /// </summary>
    private static Func<
        AIAgent,
        FunctionInvocationContext,
        Func<FunctionInvocationContext, CancellationToken, ValueTask<object?>>,
        CancellationToken,
        ValueTask<object?>
    > HitlCheck(HitlGate gate, string agentName) =>
        async (agent, context, next, ct) =>
        {
            var toolInput = context.Arguments is null
                ? new Dictionary<string, object?>()
                : new Dictionary<string, object?>(context.Arguments);
            var pending = await gate.TryGateAsync(context.Function.Name, agentName, toolInput, HitlGate.RolesOf(context.Function));
            return pending is null ? await next(context, ct) : HitlGate.ForModel(pending);
        };

    /// <summary>
    /// Defangs stored-injection markers in allowlisted tool results (issue
    /// #15) — the .NET twin of Python's <c>OutputSanitizationMiddleware</c>.
    /// Runs the tool via <paramref name="next"/> first, then rewrites the
    /// returned object in place via <see cref="OutputSanitizer"/> if its
    /// name is in <see cref="SanitizeToolsConfig.SanitizeTools"/> — unlisted
    /// tools (structured/numeric results) pass through untouched.
    /// </summary>
    private static Func<
        AIAgent,
        FunctionInvocationContext,
        Func<FunctionInvocationContext, CancellationToken, ValueTask<object?>>,
        CancellationToken,
        ValueTask<object?>
    > SanitizeToolOutput(ILogger logger) =>
        async (agent, context, next, ct) =>
        {
            var result = await next(context, ct);
            if (!SanitizeToolsConfig.SanitizeTools.TryGetValue(context.Function.Name, out var fields))
            {
                return result;
            }

            var sanitized = OutputSanitizer.Sanitize(result, fields);
            if (!Equals(sanitized, result))
            {
                logger.LogInformation("guardrails.output_sanitized tool={Tool}", LogSafe.Clean(context.Function.Name));
            }
            return sanitized;
        };

    /// <summary>
    /// Records the facts in every tool result, and the values in every tool call's arguments, into the request's
    /// <see cref="GroundingLedger"/> — the .NET twin of Python's <c>GroundingLedgerMiddleware</c>. A no-op outside a
    /// <see cref="RequestContext.Scope"/>, and it never fails a tool call: a result it cannot read is skipped.
    /// </summary>
    private static Func<
        AIAgent,
        FunctionInvocationContext,
        Func<FunctionInvocationContext, CancellationToken, ValueTask<object?>>,
        CancellationToken,
        ValueTask<object?>
    > RecordGroundingFacts(ILogger? logger) =>
        async (agent, context, next, ct) =>
        {
            var ledger = RequestContext.CurrentGroundingLedger;
            if (ledger is null)
            {
                return await next(context, ct);
            }

            Safely(logger, () => ledger.NoteToolArguments(context.Arguments));
            var result = await next(context, ct);
            Safely(logger, () => ledger.Record(result));
            return result;
        };

    private static void Safely(ILogger? logger, Action record)
    {
        try
        {
            record();
        }
        catch (Exception ex)
        {
            logger?.LogWarning(ex, "grounding.ledger_record_failed");
        }
    }

    /// <summary>
    /// Verifies a specialist's final text against its own ledger and the database — the .NET twin of Python's
    /// <c>GroundingVerificationMiddleware</c>. In <c>enforce</c> mode the corrected text replaces the response's.
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        AIAgent,
        CancellationToken,
        Task<AgentResponse>
    > GroundingGateRun(AgentSettings settings, DatabasePool? pool, ILogger? logger) =>
        async (messages, session, options, innerAgent, ct) =>
        {
            var response = await innerAgent.RunAsync(messages, session, options, cancellationToken: ct);
            var (_, shown) = await FinalTextGrounding.VerifyAsync(
                response.Text, settings.GroundingMode, RequestContext.CurrentGroundingLedger, pool, logger, ct);
            if (!string.Equals(shown, response.Text, StringComparison.Ordinal))
            {
                ReplaceFinalText(response, shown, logger);
            }

            return response;
        };

    /// <summary>
    /// Streaming half. Chunks reach the caller untouched and a stream already on the wire cannot be un-sent, so
    /// here <c>enforce</c> only verifies and logs; the correction applies to the blocking path. Python has the same
    /// limit.
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        AIAgent,
        CancellationToken,
        IAsyncEnumerable<AgentResponseUpdate>
    > GroundingGateStreaming(AgentSettings settings, DatabasePool? pool, ILogger? logger) =>
        (messages, session, options, innerAgent, ct) =>
            RunGroundedStream(messages, session, options, innerAgent, settings, pool, logger, ct);

    private static async IAsyncEnumerable<AgentResponseUpdate> RunGroundedStream(
        IEnumerable<ChatMessage> messages,
        AgentSession? session,
        AgentRunOptions? options,
        AIAgent innerAgent,
        AgentSettings settings,
        DatabasePool? pool,
        ILogger? logger,
        [EnumeratorCancellation] CancellationToken ct
    )
    {
        var accumulated = new System.Text.StringBuilder();
        await foreach (var update in innerAgent.RunStreamingAsync(messages, session, options, cancellationToken: ct))
        {
            accumulated.Append(update.Text);
            yield return update;
        }

        // Captured before the await: the ledger is read from this flow's context.
        var ledger = RequestContext.CurrentGroundingLedger;
        await FinalTextGrounding.VerifyAsync(accumulated.ToString(), settings.GroundingMode, ledger, pool, logger, ct);
    }

    private static void ReplaceFinalText(AgentResponse response, string text, ILogger? logger)
    {
        var last = response.Messages.LastOrDefault();
        if (last is null || last.Contents.Count == 0 || !last.Contents.All(c => c is TextContent))
        {
            logger?.LogWarning("grounding.enforce_skip reason=non_text_final_message");
            return;
        }

        last.Contents = [new TextContent(text)];
    }

    /// <summary>
    /// Appends one <see cref="ExecutionStep"/> per tool call to
    /// <see cref="RequestContext.CurrentSteps"/> — the .NET twin of Python's
    /// <c>StepRecorderMiddleware</c> (issue #16). A no-op when
    /// <see cref="RequestContext.CurrentSteps"/> has no active scope (the
    /// same "safe outside a request" property every other
    /// <c>RequestContext</c> writer already has).
    /// </summary>
    private static Func<
        AIAgent,
        FunctionInvocationContext,
        Func<FunctionInvocationContext, CancellationToken, ValueTask<object?>>,
        CancellationToken,
        ValueTask<object?>
    > RecordSteps() =>
        async (agent, context, next, ct) =>
        {
            var toolName = context.Function.Name;
            var toolInput = context.Arguments is null
                ? null
                : new Dictionary<string, object?>(context.Arguments);
            var sw = Stopwatch.StartNew();
            var status = "success";
            object? result = null;
            try
            {
                result = await next(context, ct);
                return result;
            }
            catch
            {
                status = "error";
                throw;
            }
            finally
            {
                RequestContext.RecordStep(new ExecutionStep(toolName, toolInput, result, status, (int)sw.ElapsedMilliseconds));
            }
        };

    private const string InjectionRefusalMessage =
        "I can't process that request — it looks like it contains an attempt to override " +
        "my instructions. If you have a genuine question, please rephrase it without the " +
        "embedded commands.";

    private const string ModerationRefusalMessage =
        "I'm not able to share that response — it was flagged by content moderation. " +
        "If this seems like a mistake, please rephrase your question.";

    /// <summary>
    /// Non-streaming half of the combined injection-detection +
    /// output-moderation gate (issue #15) — the .NET twin of Python's
    /// <c>InjectionDetectionChatMiddleware</c> and
    /// <c>OutputModerationMiddleware</c>, combined into one stage because
    /// both need full control over whether/what gets returned (block before
    /// calling the inner agent; replace after), which is exactly what the
    /// <c>Use(runFunc, streamingFunc)</c> overload — as opposed to the
    /// call-and-continue shared-func overload the other stages use — is for.
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        AIAgent,
        CancellationToken,
        Task<AgentResponse>
    > GuardrailGateRun(AgentSettings settings, ILogger logger) =>
        async (messages, session, options, innerAgent, ct) =>
        {
            if (InboundInjectionDetected(messages, settings, logger, out var refusal) && refusal is not null)
            {
                return new AgentResponse(new ChatMessage(ChatRole.Assistant, refusal));
            }

            var response = await innerAgent.RunAsync(messages, session, options, cancellationToken: ct);
            return CheckOutputModeration(response, settings, logger);
        };

    /// <summary>
    /// Streaming half of the same gate. Injection blocking works identically
    /// (a single refusal update instead of draining the inner stream at
    /// all). Output moderation on a stream can only ever log+flag, never
    /// un-send chunks already forwarded to the caller — same documented
    /// trade-off as Python's <c>OUTPUT_MODERATION_MODE=enforce</c> on a
    /// streamed response.
    /// </summary>
    private static Func<
        IEnumerable<ChatMessage>,
        AgentSession?,
        AgentRunOptions?,
        AIAgent,
        CancellationToken,
        IAsyncEnumerable<AgentResponseUpdate>
    > GuardrailGateStreaming(AgentSettings settings, ILogger logger) =>
        (messages, session, options, innerAgent, ct) => RunGuardedStream(messages, session, options, innerAgent, settings, logger, ct);

    private static async IAsyncEnumerable<AgentResponseUpdate> RunGuardedStream(
        IEnumerable<ChatMessage> messages,
        AgentSession? session,
        AgentRunOptions? options,
        AIAgent innerAgent,
        AgentSettings settings,
        ILogger logger,
        [EnumeratorCancellation] CancellationToken ct
    )
    {
        if (InboundInjectionDetected(messages, settings, logger, out var refusal) && refusal is not null)
        {
            yield return new AgentResponseUpdate(ChatRole.Assistant, refusal);
            yield break;
        }

        var accumulated = new System.Text.StringBuilder();
        await foreach (var update in innerAgent.RunStreamingAsync(messages, session, options, cancellationToken: ct))
        {
            accumulated.Append(update.Text);
            yield return update;
        }

        CheckTextModeration(accumulated.ToString(), settings, logger, streaming: true);
    }

    private static bool InboundInjectionDetected(
        IEnumerable<ChatMessage> messages,
        AgentSettings settings,
        ILogger logger,
        out string? refusal
    )
    {
        refusal = null;
        var flagged = messages.Any(m => Sanitize.ContainsInjectionMarkers(m.Text));
        if (!flagged)
        {
            return false;
        }

        RequestContext.SetGuardrailFlag("injection_detected", true);
        // Block only when the customer's newest message carries the markers; history and tool results are recorded
        // but never block, or one flagged turn would refuse every later turn. Mirrors Python's middleware.
        var latestUser = messages.LastOrDefault(m => m.Role == ChatRole.User);
        if (settings.GuardrailsBlockOnInjection && latestUser is not null && Sanitize.ContainsInjectionMarkers(latestUser.Text))
        {
            logger.LogWarning("guardrails.injection_blocked blocking=True");
            RequestContext.SetGuardrailFlag("injection_blocked", true);
            refusal = InjectionRefusalMessage;
            return true;
        }

        logger.LogInformation("guardrails.injection_detected blocking=False");
        return false;
    }

    private static AgentResponse CheckOutputModeration(AgentResponse response, AgentSettings settings, ILogger logger)
    {
        if (settings.OutputModerationMode == "off")
        {
            return response;
        }

        var flagged = CheckTextModeration(response.Text, settings, logger, streaming: false);
        if (!flagged || settings.OutputModerationMode != "enforce")
        {
            return response;
        }

        return new AgentResponse(new ChatMessage(ChatRole.Assistant, ModerationRefusalMessage));
    }

    private static bool CheckTextModeration(string? text, AgentSettings settings, ILogger logger, bool streaming)
    {
        if (settings.OutputModerationMode == "off" || string.IsNullOrEmpty(text))
        {
            return false;
        }

        var categories = Moderation.Classify(text);
        if (categories.Count == 0)
        {
            return false;
        }

        RequestContext.SetGuardrailFlag("output_moderation_flagged", true);
        logger.LogWarning(
            "guardrails.output_moderation_flagged categories={Categories} mode={Mode} streaming={Streaming}",
            string.Join(",", categories.Select(c => c.ToString())),
            settings.OutputModerationMode,
            streaming
        );
        return true;
    }

    /// <summary>Marker type purely so <see cref="WrapAgentRun"/> can resolve a category-scoped logger.</summary>
    private sealed class AgentRunLoggerAdapter { }

    /// <summary>Marker type purely so the guardrail gate can resolve its own category-scoped logger.</summary>
    private sealed class GuardrailGateAdapter { }
}
