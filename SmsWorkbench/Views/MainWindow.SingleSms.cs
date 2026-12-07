using SmsWorkbench.Localization;

namespace SmsWorkbench.Views
{
    public partial class MainWindow
    {
        private void SingleSms() => RunUiTask(() => SingleSmsAsync(_lifetimeCts.Token));

        private async Task<string?> PromptSingleSmsEmailOtpAsync(int timeoutSeconds, CancellationToken ct)
        {
            return await Dispatcher.InvokeAsync(() =>
            {
                ct.ThrowIfCancellationRequested();
                var dialog = new EmailOtpDialog(this, timeoutSeconds);
                using var registration = ct.Register(() => Dispatcher.BeginInvoke(new Action(() =>
                {
                    if (dialog.IsVisible) dialog.Close();
                })));
                ct.ThrowIfCancellationRequested();
                return dialog.ShowDialog() == true ? dialog.Code : null;
            }, DispatcherPriority.Normal, ct);
        }

        private async Task SingleSmsAsync(CancellationToken ct)
        {
            if (backendTasks.IsRunning)
            {
                ShowThemedInfoDialog(Loc.T("运行中"), Loc.T("已有批次正在运行，请先取消或等待完成。"));
                return;
            }
            var dialog = new SingleSmsDialog(this);
            if (dialog.ShowDialog() != true) return;
            if (!await ShowSmsProviderOneClickDialogAsync(ct)) return;

            var plan = BackendCommandPlanner.CreateSingleSms(
                dialog.CredentialLine,
                GetRegistrationProxyPool(),
                SmsProviderCatalog.Resolve(settingsService.GetString("phone_reuse.source")).Key,
                webLoginFirst: dialog.WebLoginFirst,
                webPasswordLogin: dialog.WebPasswordLogin);
            RunBackend(plan);
        }
    }
}
