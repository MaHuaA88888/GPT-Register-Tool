using SmsWorkbench.Models;
using SmsWorkbench.Services;
using Xunit;

namespace SmsWorkbench.Tests;

public sealed class PromotionBadgeTests
{
    [Theory]
    [InlineData("free", "neutral", "trial_eligible", "success")]
    [InlineData("trial_eligible", "success", "free", "neutral")]
    [InlineData("trial_eligible", "success", "probe_failed", "danger")]
    [InlineData("free", "neutral", "unknown", "info")]
    [InlineData("subscribed", "info", "auth_invalid", "danger")]
    public void AccountRowsShowIndependentPersonalAndTeamColors(string personalState, string personalColor, string teamState, string teamColor)
    {
        var data = BackendJson.TextToObject($$"""
            {"email":"offers@example.test","promotion_status":"Free·无优惠","promotion_state":"trial_eligible",
             "promotion_badges":[
               {"label":"Free","state":"{{personalState}}","detail":"无优惠"},
               {"label":"Team","state":"{{teamState}}","detail":"可试用Team(5席)"}]}
            """);

        PoolRow row = AccountRowFactory.BuildBackendAccountRow(data, "accounts.sqlite3", "{}");

        Assert.Equal(2, row.PromotionBadges.Count);
        Assert.Equal("Free", row.PromotionBadges[0].Label);
        Assert.Equal("Team", row.PromotionBadges[1].Label);
        Assert.Equal(personalColor, row.PromotionBadges[0].Severity);
        Assert.Equal(teamColor, row.PromotionBadges[1].Severity);
    }

    [Fact]
    public void LegacyBackendKeepsItsSummaryUntilNewBadgesAreAvailable()
    {
        var data = BackendJson.TextToObject("""{"promotion_status":"Free·无优惠","promotion_state":"free"}""");
        PoolRow row = AccountRowFactory.BuildBackendAccountRow(data, "accounts.sqlite3", "{}");
        PromotionBadge badge = Assert.Single(row.PromotionBadges);
        Assert.Equal(row.PromotionStatus, badge.Label);
        Assert.Equal("neutral", badge.Severity);
    }

    [Fact]
    public void NeverQueriedAccountDoesNotInventEligibility()
    {
        PoolRow row = AccountRowFactory.BuildBackendAccountRow(new(), "accounts.sqlite3", "{}");
        Assert.Empty(row.PromotionBadges);
    }
}
