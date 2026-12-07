namespace SmsWorkbench.Services
{
    /// <summary>Outcome of one batch delete: how many rows the backend could not remove.</summary>
    public sealed record AccountDeleteResult(int Requested, int Failed);

    /// <summary>
    /// Runs the batch-delete backend command and cleans up the plan's temp files.
    /// </summary>
    /// <remarks>
    /// Split from <c>MainWindow.Tasks.cs</c> (2026-11-01). The window keeps what is
    /// genuinely its own -- asking for confirmation, reporting the outcome and
    /// refreshing the pool afterwards -- while the invocation, the failure count and
    /// the temp-file cleanup live here. No WPF reference, so it is unit-testable with
    /// a stub coordinator.
    /// </remarks>
    public sealed class AccountDeleteService
    {
        private readonly IBackendTaskCoordinator tasks;
        private readonly Func<string, bool> deleteFile;
        private readonly Action<string> log;

        /// <param name="deleteFile">
        /// The window's file-delete helper: it logs a sanitized failure and is shared
        /// with the context menu, the inbox and the temp-file cleanup, so it stays in
        /// one place rather than being copied here.
        /// </param>
        public AccountDeleteService(
            IBackendTaskCoordinator tasks,
            Func<string, bool> deleteFile,
            Action<string> log)
        {
            this.tasks = tasks;
            this.deleteFile = deleteFile;
            this.log = log;
        }

        /// <summary>
        /// Delete <paramref name="emails"/>. Returns the backend's failure count; the
        /// caller decides how to report it. Temp files the planner created are removed
        /// here, on every exit path.
        /// </summary>
        public async Task<AccountDeleteResult> DeleteAsync(
            IReadOnlyList<string> emails, CancellationToken ct = default, IReadOnlyList<string>? mailboxFiles = null)
        {
            if (emails.Count == 0) return new AccountDeleteResult(0, 0);

            BackendCommandPlan? plan = null;
            try
            {
                plan = BackendCommandPlanner.CreateBatchDeleteAccounts(
                    emails.ToArray(),
                    workers: Math.Min(8, Math.Max(1, emails.Count)), mailboxFiles: mailboxFiles);
                log($"开始删除 {emails.Count} 条本地记录。");
                BackendCommandResult backend = await tasks.RunAsync(
                    BackendCommand.Create(plan.TaskName, plan.Arguments.ToList(), plan.TimeoutMilliseconds ?? 120000),
                    cancellationToken: ct).ConfigureAwait(true);
                int failed = CountFailures(backend, emails.Count);
                ReportResult(backend, emails.Count, failed);
                return new AccountDeleteResult(emails.Count, failed);
            }
            finally
            {
                if (plan != null)
                {
                    foreach (string path in plan.TempFiles)
                        deleteFile(path);
                }
            }
        }

        /// <summary>
        /// A valid partial-failure count takes precedence over the batch's nonzero
        /// exit code. Missing or malformed results and timeouts fail the batch.
        /// </summary>
        public static int CountFailures(BackendCommandResult backend, int expected)
        {
            if (backend.TimedOut || !backend.Payload.HasValue || backend.Payload.Value.ValueKind != JsonValueKind.Object)
                return expected;
            JsonElement payload = backend.Payload.Value;
            if (payload.TryGetProperty("failed", out JsonElement failed) && failed.ValueKind == JsonValueKind.Number
                && failed.TryGetInt32(out int count) && count > 0)
                return Math.Min(expected, count);
            return backend.ExitCode == 0 && payload.TryGetProperty("ok", out JsonElement ok) && ok.ValueKind == JsonValueKind.True
                ? 0
                : expected;
        }

        private void ReportResult(BackendCommandResult backend, int expected, int failed)
        {
            int mailboxLines = 0, databaseRows = 0, sessions = 0;
            if (backend.Payload is JsonElement payload && payload.ValueKind == JsonValueKind.Object
                && payload.TryGetProperty("results", out JsonElement results) && results.ValueKind == JsonValueKind.Array)
            {
                foreach (JsonElement result in results.EnumerateArray())
                {
                    if (result.ValueKind != JsonValueKind.Object) continue;
                    mailboxLines += NonNegativeCount(result, "removed_mailbox_lines");
                    databaseRows += NonNegativeCount(result, "removed_database_rows");
                    if (result.TryGetProperty("archived_sessions", out JsonElement archived) && archived.ValueKind == JsonValueKind.Array)
                        sessions += archived.GetArrayLength();
                    if (result.TryGetProperty("error", out JsonElement error) && error.ValueKind == JsonValueKind.String)
                        log("删除失败：" + SensitiveDataSanitizer.Redact(error.GetString()));
                }
            }
            else if (failed > 0)
            {
                string reason = backend.TimedOut ? "后端执行超时" : BackendJson.FirstNonEmpty(backend.StandardError, backend.StandardOutput, "后端未返回删除结果");
                log("删除失败：" + SensitiveDataSanitizer.Redact(reason));
            }
            log($"删除处理：完成 {expected - failed}/{expected}，失败 {failed}；清理邮箱池 {mailboxLines} 行、数据库 {databaseRows} 条、归档 session {sessions} 个。");
            if (failed == 0 && mailboxLines == 0 && databaseRows == 0 && sessions == 0)
                log("没有找到匹配的本地数据，请刷新列表并检查邮箱池路径。");
        }

        private static int NonNegativeCount(JsonElement value, string name)
            => value.TryGetProperty(name, out JsonElement count) && count.ValueKind == JsonValueKind.Number && count.TryGetInt32(out int number)
                ? Math.Max(0, number) : 0;
    }
}
