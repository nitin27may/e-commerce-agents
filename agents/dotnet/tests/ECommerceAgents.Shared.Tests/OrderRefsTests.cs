using System.Text.Json;
using Dapper;
using ECommerceAgents.Shared.Configuration;
using ECommerceAgents.Shared.Data;
using ECommerceAgents.TestFixtures;
using FluentAssertions;
using Xunit;

namespace ECommerceAgents.Shared.Tests;

/// <summary>
/// <see cref="OrderRefs"/>, the twin of Python's <c>shared/order_refs.py</c>: the sentences a customer reads name the order by its
/// EC- number, looked up for the caller only, and a failed lookup never breaks the gate. Real Postgres (testcontainers).
/// </summary>
[Collection(nameof(LocalPostgresCollection))]
public sealed class OrderRefsTests : IAsyncLifetime
{
    private const string Email = "jack.anderson@gmail.com";
    private const string Other = "alice.johnson@gmail.com";
    private const string NumberPattern = "^EC-[0-9A-HJKMNP-TV-Z]{8}$";

    private readonly PostgresFixture _pg;
    private DatabasePool _pool = null!;
    private Guid _order;
    private Guid _otherOrder;
    private string _number = "";
    private string _otherNumber = "";

    public OrderRefsTests(PostgresFixture pg) => _pg = pg;

    public async Task InitializeAsync()
    {
        _pool = new DatabasePool(new AgentSettings { DatabaseUrl = _pg.ConnectionString });
        await ResetAsync();
        _order = await NewOrderAsync(Email);
        _otherOrder = await NewOrderAsync(Other);
        _number = await NumberOfAsync(_order);
        _otherNumber = await NumberOfAsync(_otherOrder);
    }

    public async Task DisposeAsync()
    {
        await ResetAsync();
        await _pool.DisposeAsync();
    }

    private async Task ResetAsync()
    {
        await using var conn = await _pool.OpenAsync();
        await conn.ExecuteAsync("TRUNCATE order_status_history, order_items, orders, users RESTART IDENTITY CASCADE");
    }

    private async Task<Guid> NewOrderAsync(string email)
    {
        await using var conn = await _pool.OpenAsync();
        var userId = await conn.ExecuteScalarAsync<Guid>(
            "INSERT INTO users (email, password_hash, name, role) VALUES (@email, 'x', 'T', 'customer') ON CONFLICT (email) DO UPDATE SET name = 'T' RETURNING id",
            new { email });
        return await conn.ExecuteScalarAsync<Guid>(
            "INSERT INTO orders (user_id, status, total, shipping_address) VALUES (@userId, 'placed', 10, '{}'::jsonb) RETURNING id",
            new { userId });
    }

    private async Task<string> NumberOfAsync(Guid orderId)
    {
        await using var conn = await _pool.OpenAsync();
        return await conn.ExecuteScalarAsync<string>("SELECT order_number FROM orders WHERE id = @id", new { id = orderId })
            ?? throw new InvalidOperationException("order has no order_number");
    }

    private static JsonElement Input(string json) => JsonDocument.Parse(json).RootElement.Clone();

    // ─────────────────────── OrderNumberForAsync ───────────────────────

    [Fact]
    public async Task TheCallersOwnOrder_GivesItsNumber()
    {
        _number.Should().MatchRegex(NumberPattern);

        (await OrderRefs.OrderNumberForAsync(_pool, Email, _order.ToString())).Should().Be(_number);
    }

    [Fact]
    public async Task TheEmailMatchIsCaseInsensitive_AndTheIdMayBeUpperCase()
    {
        (await OrderRefs.OrderNumberForAsync(_pool, Email.ToUpperInvariant(), _order.ToString().ToUpperInvariant())).Should().Be(_number);
    }

    [Fact]
    public async Task AnotherCustomersOrder_GivesNothing()
    {
        (await OrderRefs.OrderNumberForAsync(_pool, Email, _otherOrder.ToString())).Should().BeNull();
        (await OrderRefs.OrderNumberForAsync(_pool, Other, _otherOrder.ToString())).Should().Be(_otherNumber);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("not-a-uuid")]
    [InlineData("EC-ABCDEFGH")]
    [InlineData("00000000-0000-0000-0000-000000000000")]
    public async Task NotAnOrderOfTheirs_GivesNothing(string? orderId)
    {
        (await OrderRefs.OrderNumberForAsync(_pool, Email, orderId)).Should().BeNull();
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    public async Task NoCaller_GivesNothing(string? email)
    {
        (await OrderRefs.OrderNumberForAsync(_pool, email, _order.ToString())).Should().BeNull();
    }

    [Fact]
    public async Task AFailedLookup_IsNotAnError()
    {
        await using var unreachable = new DatabasePool(new AgentSettings { DatabaseUrl = "postgresql://test:test@127.0.0.1:1/none" });

        var number = await OrderRefs.OrderNumberForAsync(unreachable, Email, _order.ToString());

        number.Should().BeNull();
        var input = Input($$"""{"order_id":"{{_order}}"}""");
        (await OrderRefs.DisplayInputAsync(unreachable, Email, input)).GetProperty("order_id").GetString().Should().Be(_order.ToString());
    }

    // ─────────────────────── DisplayInputAsync ───────────────────────

    [Fact]
    public async Task DisplayInput_ReplacesOnlyTheOrderId()
    {
        var input = Input($$"""{"order_id":"{{_order}}","reason":"too slow","refund_method":"store_credit"}""");

        var shown = await OrderRefs.DisplayInputAsync(_pool, Email, input);

        shown.GetProperty("order_id").GetString().Should().Be(_number);
        shown.GetProperty("reason").GetString().Should().Be("too slow");
        shown.GetProperty("refund_method").GetString().Should().Be("store_credit");
        shown.EnumerateObject().Select(p => p.Name).Should().Equal("order_id", "reason", "refund_method");
        input.GetProperty("order_id").GetString().Should().Be(_order.ToString(), "the real input is never changed");
    }

    [Fact]
    public async Task DisplayInput_LeavesANonUuidAlone()
    {
        var input = Input("""{"order_id":"EC-ABCDEFGH","reason":"x"}""");

        (await OrderRefs.DisplayInputAsync(_pool, Email, input)).GetRawText().Should().Be(input.GetRawText());
    }

    [Fact]
    public async Task DisplayInput_NeverShowsAnotherCustomersOrderNumber()
    {
        var input = Input($$"""{"order_id":"{{_otherOrder}}"}""");

        var shown = await OrderRefs.DisplayInputAsync(_pool, Email, input);

        shown.GetProperty("order_id").GetString().Should().Be(_otherOrder.ToString());
        shown.GetRawText().Should().NotContain(_otherNumber);
    }

    [Fact]
    public async Task DisplayInput_WithoutAnOrderId_IsUnchanged()
    {
        var input = Input("""{"return_id":"abc"}""");

        (await OrderRefs.DisplayInputAsync(_pool, Email, input)).GetRawText().Should().Be(input.GetRawText());
    }

    [Fact]
    public async Task DisplayInputJson_ReplacesTheOrderId_AndLeavesBrokenJsonAlone()
    {
        var shown = await OrderRefs.DisplayInputJsonAsync(_pool, Email, $$"""{"order_id":"{{_order}}"}""");
        JsonDocument.Parse(shown).RootElement.GetProperty("order_id").GetString().Should().Be(_number);

        (await OrderRefs.DisplayInputJsonAsync(_pool, Email, "not json")).Should().Be("not json");
    }
}
