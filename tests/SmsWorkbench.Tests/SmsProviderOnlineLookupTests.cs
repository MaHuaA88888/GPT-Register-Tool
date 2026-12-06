using System.Text.Json;
using SmsWorkbench.Services;

namespace SmsWorkbench.Tests;

public sealed class SmsProviderOnlineLookupTests
{
    private static JsonElement Json(string text) => JsonDocument.Parse(text).RootElement.Clone();

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CatalogFailureStillReadsBalance(bool throws)
    {
        int balanceCalls = 0;
        var result = await SmsProviderOnlineLookup.ReadAsync(
            _ => throws ? throw new IOException("catalog unavailable")
                : Task.FromResult(Json("""{"ok":false,"error":"getPrices:BAD_ACTION"}""")),
            _ => { balanceCalls++; return Task.FromResult(Json("""{"ok":true,"balance":"7.50"}""")); },
            CancellationToken.None);
        Assert.Null(result.Countries);
        Assert.Equal(1, balanceCalls);
        Assert.Equal("7.50", result.Balance);
        Assert.NotEmpty(result.CatalogError);
        Assert.Empty(result.BalanceError);
    }

    [Fact]
    public async Task BalanceFailureDoesNotDiscardValidCountries()
    {
        var result = await SmsProviderOnlineLookup.ReadAsync(
            _ => Task.FromResult(Json("""{"ok":true,"countries":[{"id":"38","name":"Ghana","tiers":[{"price":"0.054","count":7}]}]}""")),
            _ => Task.FromResult(Json("""{"ok":false,"error":"BAD_KEY"}""")), CancellationToken.None);
        Assert.Single(result.Countries!);
        Assert.Empty(result.CatalogError);
        Assert.Empty(result.Balance);
        Assert.Equal("BAD_KEY", result.BalanceError);
    }

    [Fact]
    public async Task CancellationNeverStartsTheNextReadOrFallsBackToSavedConfig()
    {
        using var stop = new CancellationTokenSource();
        int balanceCalls = 0;
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => SmsProviderOnlineLookup.ReadAsync(
            _ => { stop.Cancel(); throw new OperationCanceledException(stop.Token); },
            _ => { balanceCalls++; return Task.FromResult(Json("{}")); }, stop.Token));
        Assert.Equal(0, balanceCalls);
    }
}
