using SmsWorkbench;

namespace SmsWorkbench.Tests;

public sealed class PromotionCheckOptionsTests
{
    [Theory]
    [InlineData("8", 215, 8)]
    [InlineData("10", 215, 10)]
    [InlineData("16", 215, 16)]
    [InlineData("8", 3, 3)]
    [InlineData("8", 1, 1)]
    public void SelectedConcurrencyReachesCommandAndProgressTitleWithOneProxy(
        string entered, int accountCount, int effectiveWorkers)
    {
        Assert.True(PromotionCheckOptions.TryParse(entered, out var options));
        Assert.NotNull(options);
        string[] emails = Enumerable.Range(0, accountCount).Select(i => $"account{i}@example.test").ToArray();
        string temporary = Path.Combine(Path.GetTempPath(), "promotion-options-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(temporary);
        try
        {
            var plan = BackendCommandPlanner.CreatePromotionCheck(
                emails, options.Workers, new[] { "http://proxy.example:8080" }, temporary);

            string[] arguments = plan.Arguments.ToArray();
            Assert.Equal(effectiveWorkers.ToString(), arguments[Array.IndexOf(arguments, "--quota-workers") + 1]);
            Assert.Equal($"账号优惠检测({accountCount}，{effectiveWorkers}线程)", plan.TaskName);
            Assert.Equal(BackendAccountResultKind.Promotion, plan.ResultKind);
            Assert.Contains("http://proxy.example:8080", arguments);
            if (accountCount > 1)
            {
                string emailFile = arguments[Array.IndexOf(arguments, "--email-file") + 1];
                Assert.Equal(emails, File.ReadAllLines(emailFile));
            }
            else
            {
                Assert.Equal(emails[0], arguments[Array.IndexOf(arguments, "--email") + 1]);
            }
        }
        finally
        {
            Directory.Delete(temporary, recursive: true);
        }
    }

    [Theory]
    [InlineData("")]
    [InlineData("abc")]
    [InlineData("0")]
    [InlineData("-1")]
    [InlineData("17")]
    [InlineData("1.5")]
    public void InvalidConcurrencyDoesNotProduceRunnableOptions(string entered)
    {
        Assert.False(PromotionCheckOptions.TryParse(entered, out var options));
        Assert.Null(options);
    }
}
