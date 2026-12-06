using System.Text.Json;

namespace SmsWorkbench;

/// <summary>Single-account email challenge replies travel only over the child's stdin.</summary>
public static class BackendEmailOtpInput
{
    public static bool IsValidCode(string? code)
        => code is { Length: 6 } && code.All(c => c >= '0' && c <= '9');

    public static async Task<bool> TryHandleAsync(
        string line,
        TextWriter writer,
        Func<int, CancellationToken, Task<string?>> input,
        CancellationToken cancellationToken)
    {
        if (!BackendProgressEventParser.TryParse(line, out var request)
            || request.Domain != "one_click_sms" || request.Stage != "email_otp_input"
            || !Guid.TryParseExact(request.RunId, "N", out _)
            || request.InputTimeoutSeconds is < 1 or > 300)
            return false;

        using var promptTimeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        promptTimeout.CancelAfter(TimeSpan.FromSeconds(request.InputTimeoutSeconds));
        string? code = null;
        string status;
        try
        {
            code = (await input(request.InputTimeoutSeconds, promptTimeout.Token)
                .WaitAsync(promptTimeout.Token).ConfigureAwait(false))?.Trim();
            status = code == null ? "cancelled" : IsValidCode(code) ? "submitted" : "invalid";
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            status = "timeout";
        }
        catch (OperationCanceledException)
        {
            throw;
        }
        catch (Exception)
        {
            // Dialog failures must not echo exception text or leave Python waiting.
            status = "cancelled";
        }
        cancellationToken.ThrowIfCancellationRequested();
        string reply = JsonSerializer.Serialize(new
        {
            request_id = request.RunId,
            status,
            code = status == "submitted" ? code : null,
        });
        await writer.WriteLineAsync(reply.AsMemory(), cancellationToken).ConfigureAwait(false);
        await writer.FlushAsync(cancellationToken).ConfigureAwait(false);
        return true;
    }
}
