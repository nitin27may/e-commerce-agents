using System.Text.Json;
using System.Text.Json.Nodes;
using Dapper;
using ECommerceAgents.Shared.Logging;
using Microsoft.Extensions.Logging;

namespace ECommerceAgents.Shared.Data;

/// <summary>
/// Order numbers for people, order ids for code. The .NET twin of Python's <c>shared/order_refs.py</c>.
/// </summary>
/// <remarks>
/// Every order has a UUID (the primary key, used by every tool argument, approval and join) and an <c>order_number</c> such as
/// <c>EC-7K3P9Q2M</c> (migration 0021), which is what a customer reads. The two sentences the customer reads without a model in
/// between (the confirmation question and the parked reply) are built from the tool's arguments, which hold the UUID;
/// <see cref="DisplayInputAsync"/> gives them a copy with the number in its place.
/// The lookup is scoped to the caller, so a sentence can never name another customer's order, and it never throws: a failure
/// leaves the arguments as they were, because a display detail must not break the approval gate.
/// </remarks>
public static class OrderRefs
{
    /// <summary>The caller's own order's number, or <c>null</c> (not a UUID, not theirs, or the lookup failed).</summary>
    public static async Task<string?> OrderNumberForAsync(
        DatabasePool pool, string? userEmail, string? orderId, ILogger? logger = null)
    {
        if (string.IsNullOrEmpty(userEmail) || string.IsNullOrWhiteSpace(orderId) || !Guid.TryParse(orderId.Trim(), out var id))
        {
            return null;
        }

        try
        {
            await using var conn = await pool.OpenAsync();
            return await conn.QueryFirstOrDefaultAsync<string?>(
                @"SELECT o.order_number FROM orders o JOIN users u ON u.id = o.user_id
                   WHERE o.id = @id AND lower(u.email) = lower(@email)",
                new { id, email = userEmail });
        }
        catch (Exception ex)
        {
            logger?.LogWarning(ex, "order_refs.lookup_failed order_id={OrderId}", LogSafe.Clean(id));
            return null;
        }
    }

    /// <summary>A copy of <paramref name="toolInput"/> with <c>order_id</c> replaced by the caller's order number, for sentences people read.</summary>
    public static async Task<JsonElement> DisplayInputAsync(
        DatabasePool pool, string? userEmail, JsonElement toolInput, ILogger? logger = null)
    {
        if (toolInput.ValueKind != JsonValueKind.Object
            || !toolInput.TryGetProperty("order_id", out var orderId)
            || orderId.ValueKind != JsonValueKind.String)
        {
            return toolInput;
        }

        var number = await OrderNumberForAsync(pool, userEmail, orderId.GetString(), logger);
        if (string.IsNullOrEmpty(number))
        {
            return toolInput;
        }

        try
        {
            if (JsonNode.Parse(toolInput.GetRawText()) is not JsonObject shown)
            {
                return toolInput;
            }

            shown["order_id"] = number;
            return JsonSerializer.SerializeToElement(shown);
        }
        catch (Exception ex)
        {
            logger?.LogWarning(ex, "order_refs.display_failed");
            return toolInput;
        }
    }

    /// <summary>
    /// <see cref="DisplayInputAsync"/> for the stored JSON text form of the input
    /// (what the parked reply is built from). Input that is not a JSON object comes back unchanged.
    /// </summary>
    public static async Task<string> DisplayInputJsonAsync(
        DatabasePool pool, string? userEmail, string toolInputJson, ILogger? logger = null)
    {
        try
        {
            using var doc = JsonDocument.Parse(toolInputJson);
            var shown = await DisplayInputAsync(pool, userEmail, doc.RootElement, logger);
            return shown.GetRawText();
        }
        catch (Exception ex)
        {
            logger?.LogWarning(ex, "order_refs.display_failed");
            return toolInputJson;
        }
    }
}
