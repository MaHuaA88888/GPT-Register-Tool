using SmsWorkbench.Localization;

namespace SmsWorkbench.Dialogs;

public partial class PromotionOptionsDialog : Window
{
    public PromotionCheckOptions? SelectedOptions { get; private set; }

    public PromotionOptionsDialog(Window owner, int accountCount)
    {
        InitializeComponent();
        WindowThemeService.Attach(this);
        Owner = owner;
        SelectionTextBlock.Text = Loc.F("已选择 {0} 个账号，将查询 Plus 和 Team 优惠。", accountCount);
        WorkerBox.Text = PromotionCheckOptions.DefaultWorkers.ToString(CultureInfo.InvariantCulture);
        HintTextBlock.Text = Loc.F("可填 1–{0}。多个线程可以共用代理，实际并发不超过选中账号数。",
            PromotionCheckOptions.MaximumWorkers);
        Loaded += (_, _) =>
        {
            WorkerBox.Focus();
            WorkerBox.SelectAll();
        };
    }

    private void Ok_Click(object sender, RoutedEventArgs e)
    {
        if (!PromotionCheckOptions.TryParse(WorkerBox.Text, out var options))
        {
            ValidationTextBlock.Text = Loc.F("请输入 1–{0} 之间的整数。", PromotionCheckOptions.MaximumWorkers);
            ValidationTextBlock.Visibility = Visibility.Visible;
            WorkerBox.Focus();
            WorkerBox.SelectAll();
            return;
        }
        SelectedOptions = options;
        DialogResult = true;
        Close();
    }

    private void Cancel_Click(object sender, RoutedEventArgs e)
    {
        DialogResult = false;
        Close();
    }
}
