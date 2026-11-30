using System.Net;
using System.Text;
using System.Text.Json;
using ECommerceAgents.Shared.A2A;
using ECommerceAgents.Shared.Auth;
using ECommerceAgents.Shared.Configuration;
using ECommerceAgents.Shared.Context;
using FluentAssertions;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging.Abstractions;
using Xunit;

namespace ECommerceAgents.Shared.Tests;

/// <summary>
/// <see cref="RemoteSpecialistChatClient"/> does not send the earlier turns the handoff mode marked
/// (<see cref="RemoteSpecialistChatClient.FromHistoryKey"/>): a specialist rebuilds the conversation from its session,
/// and sending them too would repeat every turn.
/// </summary>
public sealed class RemoteSpecialistHistoryTests
{
    private sealed class CapturingHandler : HttpMessageHandler
    {
        public List<string> Bodies { get; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Bodies.Add(await request.Content!.ReadAsStringAsync(ct));
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("""{"response":"ok"}""", Encoding.UTF8, "application/json"),
            };
        }
    }

    private static AgentSettings Settings() => new()
    {
        AgentSharedSecret = new string('s', 48),
        JwtSecret = new string('j', 48),
        Environment = "test",
    };

    private static (RemoteSpecialistChatClient Client, CapturingHandler Handler) Build()
    {
        var handler = new CapturingHandler();
        var a2a = new A2AClient(
            new HttpClient(handler) { BaseAddress = new Uri("http://localhost") },
            Settings(),
            new AuthServerClient(new HttpClient(), Settings()),
            NullLogger<A2AClient>.Instance);
        return (new RemoteSpecialistChatClient("order-management", "http://localhost", a2a), handler);
    }

    private static ChatMessage Earlier(ChatRole role, string text) => new(role, text)
    {
        AdditionalProperties = new AdditionalPropertiesDictionary { [RemoteSpecialistChatClient.FromHistoryKey] = true },
    };

    [Fact]
    public async Task MarkedEarlierTurns_AreNotSent()
    {
        var (client, handler) = Build();
        using var scope = RequestContext.Scope("u@example.com", "customer", "sess-1");

        await client.GetResponseAsync(
        [
            Earlier(ChatRole.User, "show me order EC-XEZERBWA"),
            Earlier(ChatRole.Assistant, "It shipped yesterday."),
            new ChatMessage(ChatRole.User, "when will it arrive?"),
        ]);

        using var body = JsonDocument.Parse(handler.Bodies.Should().ContainSingle().Subject);
        body.RootElement.GetProperty("message").GetString().Should().Be("when will it arrive?");
        body.RootElement.GetProperty("history").GetArrayLength().Should().Be(0);
    }

    [Fact]
    public async Task UnmarkedEarlierTurns_StillTravelAsHistory()
    {
        var (client, handler) = Build();
        using var scope = RequestContext.Scope("u@example.com", "customer", "sess-1");

        await client.GetResponseAsync(
        [
            Earlier(ChatRole.User, "marked, skipped"),
            new ChatMessage(ChatRole.User, "first"),
            new ChatMessage(ChatRole.Assistant, "triage said this"),
            new ChatMessage(ChatRole.User, "follow up"),
        ]);

        using var body = JsonDocument.Parse(handler.Bodies.Should().ContainSingle().Subject);
        body.RootElement.GetProperty("message").GetString().Should().Be("follow up");
        var history = body.RootElement.GetProperty("history").EnumerateArray()
            .Select(h => h.GetProperty("content").GetString()).ToList();
        history.Should().Equal("first", "triage said this");
    }

    [Fact]
    public void IsFromHistory_OnlyForAMessageMarkedTrue()
    {
        RemoteSpecialistChatClient.IsFromHistory(new ChatMessage(ChatRole.User, "x")).Should().BeFalse();
        RemoteSpecialistChatClient.IsFromHistory(Earlier(ChatRole.User, "x")).Should().BeTrue();
        RemoteSpecialistChatClient.IsFromHistory(new ChatMessage(ChatRole.User, "x")
        {
            AdditionalProperties = new AdditionalPropertiesDictionary { [RemoteSpecialistChatClient.FromHistoryKey] = false },
        }).Should().BeFalse();
    }
}
