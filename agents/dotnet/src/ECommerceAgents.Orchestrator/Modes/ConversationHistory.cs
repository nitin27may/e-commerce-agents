using ECommerceAgents.Shared.Context;

namespace ECommerceAgents.Orchestrator.Modes;

/// <summary>
/// The earlier turns of a conversation, as the non-router modes read them. The twin of what Python's modes get from
/// <c>RunContext.history</c>.
/// </summary>
/// <remarks>
/// <see cref="ECommerceAgents.Shared.Orchestration.RunContext.History"/> is read after the current user message is stored, so its last entry is
/// usually the message being answered. Python's history excludes it. <see cref="Earlier"/> drops that entry, so "earlier"
/// means the same on both stacks and a mode never sees the current question twice.
/// </remarks>
public static class ConversationHistory
{
    /// <summary>
    /// The user and assistant turns with text, oldest first, without the trailing copy of <paramref name="message"/>.
    /// </summary>
    public static List<HistoryEntry> Earlier(IReadOnlyList<HistoryEntry>? history, string message)
    {
        var turns = (history ?? Array.Empty<HistoryEntry>())
            .Where(h => (h.Role is "user" or "assistant") && !string.IsNullOrEmpty(h.Content))
            .ToList();

        if (turns.Count > 0
            && turns[^1].Role == "user"
            && string.Equals(turns[^1].Content.Trim(), message.Trim(), StringComparison.Ordinal))
        {
            turns.RemoveAt(turns.Count - 1);
        }

        return turns;
    }

    /// <summary>The earlier turns' text, newest first: a follow-up refers to the most recent thing mentioned.</summary>
    public static IEnumerable<string> NewestFirstTexts(IReadOnlyList<HistoryEntry>? history, string message)
    {
        var earlier = Earlier(history, message);
        for (var i = earlier.Count - 1; i >= 0; i--)
        {
            yield return earlier[i].Content;
        }
    }
}
