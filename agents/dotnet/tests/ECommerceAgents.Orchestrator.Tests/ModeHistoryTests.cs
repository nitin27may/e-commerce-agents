using Dapper;
using ECommerceAgents.Orchestrator.Modes;
using ECommerceAgents.Shared.A2A;
using ECommerceAgents.Shared.Configuration;
using ECommerceAgents.Shared.Context;
using ECommerceAgents.Shared.Data;
using ECommerceAgents.TestFixtures;
using FluentAssertions;
using Microsoft.Extensions.AI;
using Xunit;

namespace ECommerceAgents.Orchestrator.Tests;

/// <summary>
/// Follow-ups outside the tool router: handoff, group chat and the two workflows read the earlier turns
/// (the twin of Python's <c>tests/test_mode_history.py</c>).
/// </summary>
public sealed class ModeHistoryTests
{
    private const string Sony = "11111111-1111-5111-8111-111111111111";
    private const string Dyson = "22222222-2222-5222-8222-222222222222";
    private const string Order = "33333333-3333-5333-8333-333333333333";

    private static HistoryEntry User(string text) => new("user", text);

    private static HistoryEntry Assistant(string text) => new("assistant", text);

    // ───────────────────────────── handoff input ─────────────────────────────

    [Fact]
    public void HandoffInput_WithNoHistory_IsJustTheMessage()
    {
        var input = HandoffMode.ConversationInput([], "hi");

        input.Should().ContainSingle();
        input[0].Role.Should().Be(ChatRole.User);
        input[0].Text.Should().Be("hi");
        RemoteSpecialistChatClient.IsFromHistory(input[0]).Should().BeFalse();
    }

    [Fact]
    public void HandoffInput_GivesTheTriageAgentTheEarlierTurns_Marked()
    {
        var history = new[] { User("the Sony XM5"), Assistant("Here it is."), User("is it in stock?") };

        var input = HandoffMode.ConversationInput(history, "is it in stock?");

        input.Select(m => m.Text).Should().Equal("the Sony XM5", "Here it is.", "is it in stock?");
        input.Select(m => m.Role).Should().Equal(ChatRole.User, ChatRole.Assistant, ChatRole.User);
        input.Select(RemoteSpecialistChatClient.IsFromHistory).Should().Equal(true, true, false);
    }

    [Fact]
    public void HandoffInput_IgnoresOtherRolesAndEmptyTurns()
    {
        var history = new[] { new HistoryEntry("system", "never"), User(""), Assistant("kept") };

        var input = HandoffMode.ConversationInput(history, "next");

        input.Select(m => m.Text).Should().Equal("kept", "next");
    }

    // ───────────────────────────── group chat ────────────────────────────────

    [Fact]
    public void Panelists_SeeABoundedSliceOfTheConversation()
    {
        var history = Enumerable.Range(0, 10).Select(i => User($"turn {i} " + new string('x', 900))).ToList();

        var earlier = GroupChatMode.FormatEarlier(history, "now what?");

        var lines = earlier.Split('\n');
        lines.Should().HaveCount(6);
        earlier.Should().Contain("turn 9").And.NotContain("turn 3");
        lines.Should().OnlyContain(l => l.Length <= "user: ".Length + 500);
    }

    [Fact]
    public void Panelists_SeeOnlyUserAndAssistantTurns_WithoutTheCurrentMessage()
    {
        var history = new[]
        {
            new HistoryEntry("system", "never"),
            User("show me the XM5"),
            Assistant("Here it is."),
            User("is it worth it?"),
        };

        GroupChatMode.FormatEarlier(history, "is it worth it?")
            .Should().Be("user: show me the XM5\nassistant: Here it is.");
        GroupChatMode.FormatEarlier([new HistoryEntry("system", "never")], "hi").Should().BeEmpty();
        GroupChatMode.FormatEarlier(null, "hi").Should().BeEmpty();
    }

    [Fact]
    public void PanelistPrompt_IsPrefixedOnlyWhenThereIsHistory()
    {
        GroupChatMode.WithEarlier("", "Question: q").Should().Be("Question: q");
        GroupChatMode.WithEarlier("user: a", "Question: q")
            .Should().Be("Earlier in this conversation:\nuser: a\n\nQuestion: q");
    }

    // ───────────────────────────── product ───────────────────────────────────

    private static readonly IReadOnlyList<HistoryEntry> OnScreen =
    [
        User("Show me the Sony WH-1000XM5"),
        Assistant($"Here it is.\n```product\n{{\"id\": \"{Sony}\", \"name\": \"Sony WH-1000XM5\"}}\n```"),
    ];

    private static Func<string, Task<IReadOnlyList<ProductHit>>> Search(params ProductHit[] hits) =>
        _ => Task.FromResult<IReadOnlyList<ProductHit>>(hits);

    [Fact]
    public async Task AFollowUp_ResearchesTheProductOnScreen()
    {
        // Whatever "buy it" happens to match.
        var search = Search(new ProductHit(Dyson, "Dyson V15 Detect"));

        var id = await WorkflowRefs.ResolveProductIdAsync("is now a good time to buy it?", OnScreen, search);

        id.Should().Be(Sony);
    }

    [Fact]
    public async Task AProductTheMessageNames_WinsOverTheHistory()
    {
        var dyson = Search(new ProductHit(Dyson, "Dyson V15 Detect"));
        (await WorkflowRefs.ResolveProductIdAsync("what about the Dyson?", OnScreen, dyson)).Should().Be(Dyson);

        var sony = Search(new ProductHit(Sony, "Sony WH-1000XM5"));
        (await WorkflowRefs.ResolveProductIdAsync("Is now a good time to buy the XM5?", [], sony)).Should().Be(Sony);
    }

    [Fact]
    public async Task AnIdInTheMessage_WinsOverEverything()
    {
        var search = Search(new ProductHit(Dyson, "Dyson V15 Detect"));

        (await WorkflowRefs.ResolveProductIdAsync($"research {Sony}", OnScreen, search)).Should().Be(Sony);
    }

    [Fact]
    public async Task WithNothingToGoOn_ItIsTheTopHit_OrNothing()
    {
        var search = Search(new ProductHit(Dyson, "Dyson V15 Detect"));

        (await WorkflowRefs.ResolveProductIdAsync("is it a good buy?", [], search)).Should().Be(Dyson);
        (await WorkflowRefs.ResolveProductIdAsync("is it a good buy?", [], Search())).Should().BeNull();
    }

    [Fact]
    public async Task TheCurrentMessageIsNotItsOwnEarlierTurn()
    {
        // The chat route stores the message before it reads the history, so the last entry is the question itself.
        var history = new[] { User($"look at {Sony}"), User("is it a good buy?") };

        (await WorkflowRefs.ResolveProductIdAsync("is it a good buy?", history, Search())).Should().Be(Sony);
    }

    [Theory]
    [InlineData("Is now a good time to buy the XM5?", "Sony WH-1000XM5", true)]
    [InlineData("what about the Dyson?", "Dyson V15 Detect", true)]
    [InlineData("is now a good time to buy it?", "Dyson V15 Detect", false)]
    [InlineData("the plus and pro plan", "Acme Pro Max Plus", false)]
    [InlineData("is the Sony good?", "Sony WH-1000XM5", true)]
    public void NamesTheProduct_MatchesOnDistinctiveWordsAndModelCodes(string message, string name, bool expected) =>
        WorkflowRefs.NamesTheProduct(message, name).Should().Be(expected);

    // ───────────────────────────── order ─────────────────────────────────────

    private static Func<string, Task<string?>> Numbers(Dictionary<string, string> known) =>
        number => Task.FromResult<string?>(known.TryGetValue(number, out var id) ? id : null);

    [Fact]
    public async Task ReturnIt_MeansTheOrderJustDiscussed_FromAnEcNumberInTheHistory()
    {
        var history = new[] { Assistant("Order EC-XEZERBWA was delivered on Nov 18.") };
        var numbers = Numbers(new() { ["EC-XEZERBWA"] = Order });

        (await WorkflowRefs.ResolveOrderRefAsync("I want to return it", history, numbers)).Should().Be(Order);
    }

    [Fact]
    public async Task AnOrderNumberInTheMessage_IsUsed_AnyCase()
    {
        var numbers = Numbers(new() { ["EC-XEZERBWA"] = Order });

        (await WorkflowRefs.ResolveOrderRefAsync("return ec-xezerbwa please", [], numbers)).Should().Be(Order);
    }

    [Fact]
    public async Task TheMessagesOrder_WinsOverTheHistoryAndTheNewestTurnWinsOverAnOlderOne()
    {
        var numbers = Numbers(new() { ["EC-XEZERBWA"] = Order });
        var history = new[] { Assistant($"Order {Dyson} shipped."), Assistant("Order EC-XEZERBWA arrived.") };

        (await WorkflowRefs.ResolveOrderRefAsync($"return {Sony}", history, numbers)).Should().Be(Sony);
        (await WorkflowRefs.ResolveOrderRefAsync("return it", history, numbers)).Should().Be(Order);
    }

    [Fact]
    public async Task AnotherCustomersNumber_ResolvesToNothing_SoTheModeFallsBackToTheLatestOrder()
    {
        // The lookup is scoped to the caller, so a number that is not theirs is simply not found.
        var numbers = Numbers([]);

        (await WorkflowRefs.ResolveOrderRefAsync("return EC-ZZZZZZZZ", [], numbers)).Should().BeNull();
        (await WorkflowRefs.ResolveOrderRefAsync("return my last order", [], numbers)).Should().BeNull();
    }

    [Theory]
    [InlineData("EC-XEZERBWA", true)]
    [InlineData("xEC-XEZERBWA", false)]
    [InlineData("EC-XEZERBWAA", false)]
    // I, L, O and U are not in the order-number alphabet.
    [InlineData("EC-XEZERBWI", false)]
    public async Task OrderNumbers_UseTheCrockfordAlphabet(string text, bool matches)
    {
        var numbers = Numbers(new() { ["EC-XEZERBWA"] = Order, ["EC-XEZERBWI"] = Order });

        var found = await WorkflowRefs.ResolveOrderRefAsync($"return {text}", [], numbers);

        (found is not null).Should().Be(matches);
    }
}

/// <summary>The EC- number lookup the return workflow uses, against real Postgres: scoped to the caller.</summary>
[Collection(nameof(LocalPostgresCollection))]
public sealed class OrderNumberLookupTests : IAsyncLifetime
{
    private const string Email = "jack.anderson@gmail.com";
    private const string Other = "alice.johnson@gmail.com";

    private readonly PostgresFixture _pg;
    private DatabasePool _pool = null!;
    private Guid _mine;
    private string _myNumber = "";
    private string _theirNumber = "";

    public OrderNumberLookupTests(PostgresFixture pg) => _pg = pg;

    public async Task InitializeAsync()
    {
        _pool = new DatabasePool(new AgentSettings { DatabaseUrl = _pg.ConnectionString });
        await using var conn = await _pool.OpenAsync();
        await conn.ExecuteAsync("TRUNCATE order_status_history, order_items, orders, users RESTART IDENTITY CASCADE");
        _mine = await NewOrderAsync(Email);
        var theirs = await NewOrderAsync(Other);
        _myNumber = await NumberOfAsync(_mine);
        _theirNumber = await NumberOfAsync(theirs);
    }

    public async Task DisposeAsync()
    {
        await using (var conn = await _pool.OpenAsync())
        {
            await conn.ExecuteAsync("TRUNCATE order_status_history, order_items, orders, users RESTART IDENTITY CASCADE");
        }

        await _pool.DisposeAsync();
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

    [Fact]
    public async Task TheCallersOwnNumber_ResolvesToTheOrderId_AnyCase()
    {
        (await ReturnReplaceMode.OrderIdForNumberAsync(_pool, _myNumber.ToLowerInvariant(), Email.ToUpperInvariant()))
            .Should().Be(_mine.ToString());
    }

    [Fact]
    public async Task AnotherCustomersNumber_DoesNotResolve()
    {
        (await ReturnReplaceMode.OrderIdForNumberAsync(_pool, _theirNumber, Email)).Should().BeNull();
    }

    [Fact]
    public async Task AnEcNumberInTheHistory_ResolvesThroughTheCallersScope()
    {
        var history = new[] { new HistoryEntry("assistant", $"Order {_myNumber} was delivered."), new HistoryEntry("user", "return it") };

        var found = await WorkflowRefs.ResolveOrderRefAsync(
            "return it", history, number => ReturnReplaceMode.OrderIdForNumberAsync(_pool, number, Email));
        var theirs = await WorkflowRefs.ResolveOrderRefAsync(
            $"return {_theirNumber}", [], number => ReturnReplaceMode.OrderIdForNumberAsync(_pool, number, Email));

        found.Should().Be(_mine.ToString());
        theirs.Should().BeNull();
    }
}
