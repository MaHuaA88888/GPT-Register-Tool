using SmsWorkbench.Localization;

namespace SmsWorkbench.Dialogs;

public partial class EmailOtpDialog : Window
{
    public string Code { get; private set; } = string.Empty;

    public EmailOtpDialog(Window owner, int timeoutSeconds)
    {
        InitializeComponent();
        WindowThemeService.Attach(this);
        Owner = owner;
        Instructions.Text = Loc.F(
            "服务端要求邮箱验证。请查看本次账号邮箱，输入最新的六位验证码。等待上限 {0} 秒；取消将结束本次接码。",
            timeoutSeconds);
        Loaded += (_, _) => CodeInput.Focus();
        Closed += (_, _) => CodeInput.Clear();
    }

    private void Submit_Click(object sender, RoutedEventArgs e)
    {
        string code = CodeInput.Password.Trim();
        if (!BackendEmailOtpInput.IsValidCode(code))
        {
            ErrorText.Text = Loc.T("请输入六位数字邮箱验证码。");
            return;
        }
        Code = code;
        DialogResult = true;
    }
}
