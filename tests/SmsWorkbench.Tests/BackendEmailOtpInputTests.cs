using System.Text.Json;
using SmsWorkbench;

namespace SmsWorkbench.Tests;

public sealed class BackendEmailOtpInputTests
{
    private static readonly string RequestId = Guid.NewGuid().ToString("N");

    private static string Request(int seconds = 300, string domain = "one_click_sms")
        => BackendProgressEventParser.Prefix + JsonSerializer.Serialize(new
        {
            version = 2,
            type = "event",
            schema = "smsworkbench.ipc.v2",
            payload = new { domain, stage = "email_otp_input", run_id = RequestId, input_timeout_seconds = seconds },
        });

    [Theory]
    [InlineData("001234", "submitted")]
    [InlineData(" 001234 ", "submitted")]
    [InlineData(null, "cancelled")]
    [InlineData("12345", "invalid")]
    [InlineData("１２３４５６", "invalid")]
    public async Task ReplyContainsOnlyTheMatchingRequestAndValidatedCode(string? code, string status)
    {
        using var writer = new StringWriter();
        Assert.True(await BackendEmailOtpInput.TryHandleAsync(
            Request(), writer, (_, _) => Task.FromResult(code), CancellationToken.None));
        using var reply = JsonDocument.Parse(writer.ToString());
        Assert.Equal(RequestId, reply.RootElement.GetProperty("request_id").GetString());
        Assert.Equal(status, reply.RootElement.GetProperty("status").GetString());
        Assert.Equal(status == "submitted" ? "001234" : null, reply.RootElement.GetProperty("code").GetString());
    }

    [Fact]
    public async Task PromptTimeoutCancelsTheDialogAndRepliesWithoutACode()
    {
        using var writer = new StringWriter();
        CancellationToken dialogToken = default;
        var pending = new TaskCompletionSource<string?>(TaskCreationOptions.RunContinuationsAsynchronously);
        Assert.True(await BackendEmailOtpInput.TryHandleAsync(
            Request(seconds: 1), writer,
            (_, ct) => { dialogToken = ct; return pending.Task; }, CancellationToken.None));
        Assert.True(dialogToken.IsCancellationRequested);
        Assert.Contains("\"status\":\"timeout\"", writer.ToString());
        Assert.Contains("\"code\":null", writer.ToString());
    }

    [Fact]
    public async Task BackendExitCancelsTheDialogWithoutWritingToTheClosedPipe()
    {
        using var writer = new StringWriter();
        using var stop = new CancellationTokenSource();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        CancellationToken dialogToken = default;
        var pending = new TaskCompletionSource<string?>(TaskCreationOptions.RunContinuationsAsynchronously);
        Task<bool> handling = BackendEmailOtpInput.TryHandleAsync(Request(), writer,
            (_, ct) => { dialogToken = ct; started.SetResult(); return pending.Task; }, stop.Token);
        await started.Task;
        stop.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => handling);
        Assert.True(dialogToken.IsCancellationRequested);
        Assert.Empty(writer.ToString());
    }

    [Fact]
    public async Task OtherEventsAndMalformedRequestsNeverOpenADialog()
    {
        using var writer = new StringWriter();
        foreach (string line in new[] { "ordinary log", Request(domain: "registration"), Request(seconds: 0) })
        {
            Assert.False(await BackendEmailOtpInput.TryHandleAsync(line, writer,
                (_, _) => throw new InvalidOperationException("must not prompt"), CancellationToken.None));
        }
        Assert.Empty(writer.ToString());
    }

    [Fact]
    public async Task DialogErrorCancelsWithoutReturningExceptionText()
    {
        using var writer = new StringWriter();
        Assert.True(await BackendEmailOtpInput.TryHandleAsync(Request(), writer,
            (_, _) => throw new InvalidOperationException("private-content"), CancellationToken.None));
        Assert.Contains("\"status\":\"cancelled\"", writer.ToString());
        Assert.DoesNotContain("private-content", writer.ToString());
    }
}
