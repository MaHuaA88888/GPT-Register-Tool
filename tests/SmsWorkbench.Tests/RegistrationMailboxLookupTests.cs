using System.Text.Json;
using SmsWorkbench;

namespace SmsWorkbench.Tests;

public sealed class RegistrationMailboxLookupTests
{
    private sealed class MissingMailboxBackend : IBackendClient
    {
        public Task<BackendCommandResult> RunAsync(
            BackendCommand command,
            IProgress<BackendOutputLine>? progress = null,
            CancellationToken cancellationToken = default)
        {
            cancellationToken.ThrowIfCancellationRequested();
            var payload = JsonDocument.Parse("""{"ok":false,"error":"account_not_found"}""").RootElement.Clone();
            return Task.FromResult(new BackendCommandResult(0, "", "", payload, false));
        }
    }

    [Theory]
    [InlineData("smailr://reader@example.test---synthetic-mailbox")]
    [InlineData("cfworker://reader@example.test")]
    [InlineData("remail://reader@example.test---synthetic-token---order")]
    [InlineData("gmail://reader@example.test---synthetic-password")]
    [InlineData("reader@example.test----password----client----refresh")]
    public async Task MissingAccountResolvesExactMailboxFromPoolFile(string expected)
    {
        string path = Path.Combine(Path.GetTempPath(), "smswb-mailbox-lookup-" + Guid.NewGuid().ToString("N") + ".txt");
        // The similarly prefixed address must never donate its credentials.
        await File.WriteAllLinesAsync(path,
            [expected.Replace("reader@example.test", "reader@example.test.invalid"), "\ufeff" + expected]);
        var messages = new List<string>();
        using var reader = new DesktopReadClient(new BackendTaskCoordinator(new MissingMailboxBackend()));
        try
        {
            string line = await new RegistrationWorkflowCoordinator().FindMailboxLineForRowAsync(
                reader,
                new PoolRow { Identifier = "READER@example.test", SourcePath = path },
                "", "", _ => "", messages.Add);

            Assert.Equal(expected, line);
            Assert.Contains(messages, message => message.Contains("account_not_found", StringComparison.Ordinal));
            Assert.DoesNotContain(messages, message => message.Contains("synthetic-", StringComparison.Ordinal));
        }
        finally
        {
            File.Delete(path);
        }
    }

    [Fact]
    public async Task CancellingMailboxLookupDoesNotLogFailureOrContinueToFallback()
    {
        using var reader = new DesktopReadClient(new BackendTaskCoordinator(new MissingMailboxBackend()));
        using var cts = new CancellationTokenSource();
        cts.Cancel();
        var messages = new List<string>();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            new RegistrationWorkflowCoordinator().FindMailboxLineForRowAsync(
                reader, new PoolRow { Identifier = "reader@example.test" },
                "", "", _ => "", messages.Add, cts.Token));

        Assert.Empty(messages);
    }
}
