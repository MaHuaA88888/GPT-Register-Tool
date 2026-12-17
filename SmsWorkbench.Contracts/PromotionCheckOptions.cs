using System.Globalization;

namespace SmsWorkbench;

/// <summary>Independent concurrency choice for a manual promotion check.</summary>
public sealed record PromotionCheckOptions(int Workers)
{
    public const int DefaultWorkers = 8;
    // The Python batch enforces the same ceiling; a cross-language contract
    // test compares this value with promotion_batch.PROMOTION_MAX_WORKERS.
    public const int MaximumWorkers = 16;

    public static bool TryParse(string text, out PromotionCheckOptions? options)
    {
        options = null;
        if (!int.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out int workers)
            || workers < 1 || workers > MaximumWorkers)
            return false;
        options = new PromotionCheckOptions(workers);
        return true;
    }

    public int EffectiveWorkers(int accountCount)
        => Math.Max(1, Math.Min(Workers, Math.Min(MaximumWorkers, accountCount)));
}
