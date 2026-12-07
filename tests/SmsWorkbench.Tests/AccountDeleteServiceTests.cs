using SmsWorkbench;
using System.Text.Json;

namespace SmsWorkbench.Tests;

public sealed class AccountDeleteServiceTests
{
    [Fact]
    public async Task DeletePassesPoolPathsReportsActualCountsAndCleansTemporaryEmailFile()
    {
        BackendCommand? captured = null;
        var log = new List<string>();
        var client = new StubBackendClient
        {
            Handler = command =>
            {
                captured = command;
                return Result("""
                    {"ok":true,"failed":0,"results":[{"ok":true,"removed_mailbox_lines":2,
                    "removed_database_rows":1,"archived_sessions":["archived.json"]}]}
                    """);
            }
        };
        using var tasks = new BackendTaskCoordinator(client);
        var service = new AccountDeleteService(tasks, DeleteFile, log.Add);
        var result = await service.DeleteAsync(new[] { "delete@example.test" },
            mailboxFiles: new[] { "C:\\mail pools\\selected.txt", "C:\\mail pools\\selected.txt", "" });

        Assert.Equal(new AccountDeleteResult(1, 0), result);
        Assert.NotNull(captured);
        string[] args = captured.Arguments.ToArray();
        Assert.Equal(1, args.Count(arg => arg == "--delete-mailbox-file"));
        Assert.Equal("C:\\mail pools\\selected.txt", args[Array.IndexOf(args, "--delete-mailbox-file") + 1]);
        Assert.False(File.Exists(args[Array.IndexOf(args, "--email-file") + 1]));
        Assert.Contains(log, line => line.Contains("清理邮箱池 2 行、数据库 1 条、归档 session 1 个"));
    }

    [Theory]
    [InlineData(3, false, "{\"ok\":false,\"failed\":1}", 1)]
    [InlineData(0, false, "{\"ok\":true,\"failed\":0}", 0)]
    [InlineData(0, true, "{\"ok\":true,\"failed\":0}", 3)]
    [InlineData(0, false, "{\"ok\":false,\"failed\":0}", 3)]
    [InlineData(0, false, "{\"ok\":false,\"failed\":\"bad\"}", 3)]
    [InlineData(0, false, "[]", 3)]
    [InlineData(3, false, "{\"ok\":false,\"failed\":99}", 3)]
    public void PartialFailuresAndMalformedPayloadsAreCounted(int exit, bool timeout, string json, int expected)
        => Assert.Equal(expected, AccountDeleteService.CountFailures(Result(json, exit, timeout), 3));

    [Fact]
    public async Task ErrorAndNoChangeAreVisibleInLogs()
    {
        var log = new List<string>();
        var client = new StubBackendClient
        {
            Handler = _ => Result("{\"ok\":false,\"failed\":1,\"results\":[{\"ok\":false,\"error\":\"PermissionError: file locked\"}]}", 3)
        };
        using var tasks = new BackendTaskCoordinator(client);
        var service = new AccountDeleteService(tasks, DeleteFile, log.Add);
        Assert.Equal(1, (await service.DeleteAsync(new[] { "delete@example.test" })).Failed);
        Assert.Contains(log, line => line.Contains("PermissionError: file locked"));

        client.Handler = _ => Result("{\"ok\":true,\"failed\":0,\"results\":[]}");
        await service.DeleteAsync(new[] { "gone@example.test" });
        Assert.Contains(log, line => line.Contains("没有找到匹配的本地数据"));
    }

    [Fact]
    public async Task BackendFailureStillCleansTemporaryEmailFile()
    {
        string emailFile = "";
        var client = new StubBackendClient
        {
            Handler = command =>
            {
                string[] args = command.Arguments.ToArray();
                emailFile = args[Array.IndexOf(args, "--email-file") + 1];
                Assert.True(File.Exists(emailFile));
                throw new IOException("simulated failure");
            }
        };
        using var tasks = new BackendTaskCoordinator(client);
        var service = new AccountDeleteService(tasks, DeleteFile, _ => { });
        await Assert.ThrowsAsync<IOException>(() => service.DeleteAsync(new[] { "delete@example.test" }));
        Assert.False(File.Exists(emailFile));
    }

    private static BackendCommandResult Result(string json, int exit = 0, bool timeout = false)
    {
        using var document = JsonDocument.Parse(json);
        return new BackendCommandResult(exit, "", "", document.RootElement.Clone(), timeout);
    }

    private static bool DeleteFile(string path)
    {
        File.Delete(path);
        return true;
    }
}
