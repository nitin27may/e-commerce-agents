using System.Text.RegularExpressions;
using ECommerceAgents.Shared.Context;

namespace ECommerceAgents.Orchestrator.Modes;

/// <summary>A catalog row a product search returned.</summary>
public sealed record ProductHit(string Id, string Name);

/// <summary>
/// How the two workflow modes turn a chat message into the product or order the workflow runs on. The twin of
/// <c>_resolve_product_id</c> and <c>_resolve_order</c> in Python's <c>orchestrator/modes/workflow_mode.py</c>.
/// </summary>
/// <remarks>
/// A follow-up ("is now a good time to buy it?", "return it") names nothing, so the earlier turns decide. Precedence,
/// product: an id in the message; a search hit whose name the message names; a product id from the earlier turns,
/// newest first; the top search hit. Order: an id or EC- number in the message; one from the earlier turns, newest
/// first; the caller's latest order (that last step stays with the mode). The lookups are passed in so the order of
/// precedence is testable without a database.
/// </remarks>
public static partial class WorkflowRefs
{
    [GeneratedRegex(@"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")]
    private static partial Regex UuidPattern();

    [GeneratedRegex(@"\bEC-[0-9A-HJKMNP-TV-Z]{8}\b", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)]
    private static partial Regex OrderNumberPattern();

    [GeneratedRegex(@"[a-z0-9]+")]
    private static partial Regex WordPattern();

    // Product names are matched on their distinctive words; these carry no identity.
    private static readonly HashSet<string> Stopwords =
        ["with", "from", "that", "this", "your", "pro", "max", "plus", "the", "and", "for"];

    /// <summary>The first UUID in <paramref name="text"/>, or null.</summary>
    public static string? ExtractUuid(string text)
    {
        var match = UuidPattern().Match(text);
        return match.Success ? match.Value : null;
    }

    /// <summary>
    /// Whether the message names this product: a distinctive word of its name, or a model code inside one ("XM5" in
    /// "WH-1000XM5").
    /// </summary>
    public static bool NamesTheProduct(string message, string name)
    {
        var nameWords = Words(name).Where(w => w.Length > 2 && !Stopwords.Contains(w)).ToList();
        var messageWords = Words(message).Where(w => !Stopwords.Contains(w)).ToList();

        if (nameWords.Any(w => messageWords.Contains(w)))
        {
            return true;
        }

        var distinctive = messageWords
            .Where(w => w.Length >= 3 && (w.Any(c => char.IsDigit(c)) || w.Length >= 5))
            .ToList();
        return distinctive.Any(d => nameWords.Any(w => w.Contains(d, StringComparison.Ordinal)));
    }

    /// <summary>
    /// The product id for a message, or null when there is nothing to go on. <paramref name="search"/> returns the catalog
    /// hits for the message, best first.
    /// </summary>
    public static async Task<string?> ResolveProductIdAsync(
        string message,
        IReadOnlyList<HistoryEntry>? history,
        Func<string, Task<IReadOnlyList<ProductHit>>> search)
    {
        var literal = ExtractUuid(message);
        if (literal is not null)
        {
            return literal;
        }

        var hits = await search(message);

        var named = hits.FirstOrDefault(h => NamesTheProduct(message, h.Name));
        if (named is not null)
        {
            return named.Id;
        }

        foreach (var text in ConversationHistory.NewestFirstTexts(history, message))
        {
            var earlier = ExtractUuid(text);
            if (earlier is not null)
            {
                return earlier;
            }
        }

        return hits.Count > 0 ? hits[0].Id : null;
    }

    /// <summary>
    /// An order id or EC- number in <paramref name="text"/>, as an order id. <paramref name="idForNumber"/> maps an
    /// upper-cased number to the CALLER's order id, or null (not theirs, or unknown).
    /// </summary>
    public static async Task<string?> OrderRefAsync(string text, Func<string, Task<string?>> idForNumber)
    {
        var uuid = ExtractUuid(text);
        if (uuid is not null)
        {
            return uuid;
        }

        var number = OrderNumberPattern().Match(text);
        return number.Success ? await idForNumber(number.Value.ToUpperInvariant()) : null;
    }

    /// <summary>
    /// The order the message is about: one in the message, else one from the earlier turns (newest first), else null, and
    /// the mode falls back to the latest order.
    /// </summary>
    public static async Task<string?> ResolveOrderRefAsync(
        string message,
        IReadOnlyList<HistoryEntry>? history,
        Func<string, Task<string?>> idForNumber)
    {
        var found = await OrderRefAsync(message, idForNumber);
        if (found is not null)
        {
            return found;
        }

        foreach (var text in ConversationHistory.NewestFirstTexts(history, message))
        {
            found = await OrderRefAsync(text, idForNumber);
            if (found is not null)
            {
                return found;
            }
        }

        return null;
    }

    private static IEnumerable<string> Words(string text) =>
        WordPattern().Matches(text.ToLowerInvariant()).Select(m => m.Value);
}
