using SmsWorkbench.Localization;

namespace SmsWorkbench.Services;

internal sealed record SmsProviderOnlineResult(
    IReadOnlyList<SmsProviderCountryChoice>? Countries, string Balance, string CatalogError, string BalanceError);

/// <summary>Country/price and balance reads have independent outcomes.</summary>
internal static class SmsProviderOnlineLookup
{
    public static async Task<SmsProviderOnlineResult> ReadAsync(
        Func<CancellationToken, Task<JsonElement>> readCatalog,
        Func<CancellationToken, Task<JsonElement>> readBalance,
        CancellationToken ct)
    {
        IReadOnlyList<SmsProviderCountryChoice>? countries = null;
        string catalogError = "", balanceError = "", balance = "";
        try
        {
            JsonElement payload = await readCatalog(ct).ConfigureAwait(false);
            var parsed = SmsVendorPayloadMapper.ParseCatalog(payload);
            if (parsed.Count > 0) countries = parsed;
            else catalogError = SmsVendorPayloadMapper.ParseError(payload,
                Loc.T("在线目录没有返回任何可用国家"));
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
        catch (Exception exc)
        {
            catalogError = SensitiveDataSanitizer.Redact(exc.Message);
        }

        ct.ThrowIfCancellationRequested();
        try
        {
            JsonElement payload = await readBalance(ct).ConfigureAwait(false);
            balance = SmsVendorPayloadMapper.ParseBalance(payload);
            if (balance.Length == 0)
                balanceError = SmsVendorPayloadMapper.ParseError(payload, Loc.T("接口未返回余额"));
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
        catch (Exception exc)
        {
            balanceError = SensitiveDataSanitizer.Redact(exc.Message);
        }
        return new(countries, balance, catalogError, balanceError);
    }
}
