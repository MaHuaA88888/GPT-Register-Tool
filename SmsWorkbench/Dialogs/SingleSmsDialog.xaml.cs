using SmsWorkbench.Localization;

namespace SmsWorkbench.Dialogs
{
    public partial class SingleSmsDialog : Window
    {
        public string CredentialLine { get; private set; } = string.Empty;
        public bool WebLoginFirst => LoginMode.SelectedIndex is 1 or 2;
        public bool WebPasswordLogin => LoginMode.SelectedIndex == 2;

        public SingleSmsDialog(Window owner)
        {
            InitializeComponent();
            WindowThemeService.Attach(this);
            Owner = owner;
            Loaded += (_, _) => CredentialInput.Focus();
            Closed += (_, _) => CredentialInput.Clear();
        }

        private void Continue_Click(object sender, RoutedEventArgs e)
        {
            if (string.IsNullOrWhiteSpace(CredentialInput.Password))
            {
                ErrorText.Text = Loc.T("请填写账号、密码和 2FA 密钥。");
                return;
            }
            CredentialLine = CredentialInput.Password;
            DialogResult = true;
        }
    }
}
