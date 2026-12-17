"""Promotion query -> stored result -> compact personal/Team badges."""

import pytest

from sms_tool.accounts.account_promotion import check_account_promotion
from sms_tool.desktop.read import read_accounts
from sms_tool.storage import mark_promotion_status, upsert_account


def _config(tmp_path):
    return {"chatgpt": {}, "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")}}


@pytest.mark.parametrize("plus_eligible,team_eligible", [(False, False), (False, True), (True, False), (True, True)])
def test_both_coupon_queries_survive_persistence_and_list_refresh(tmp_path, plus_eligible, team_eligible):
    calls = []
    personal_id = "11111111-1111-1111-1111-111111111111"

    def fetch(url, *, headers, **kwargs):
        calls.append(url)
        if "check_coupon" in url:
            team = "coupon=team-1-month-free" in url
            if team:
                assert headers["Chatgpt-Account-Id"] == personal_id
            eligible = team_eligible if team else plus_eligible
            return {
                "status_code": 200,
                "body": {
                    "coupon": "team-1-month-free" if team else "plus-1-month-free",
                    "state": "eligible" if eligible else "not_eligible",
                    "redemption": {"redeemed": False},
                },
            }
        return {
            "status_code": 200,
            "body": {
                "accounts": {
                    "default": {
                        "account": {"account_id": personal_id, "structure": "personal", "plan_type": "free"},
                        "entitlement": {"has_active_subscription": False},
                    }
                }
            },
        }

    account = {"email": "offers@example.test", "access_token": "synthetic-at"}
    config = _config(tmp_path)
    assert upsert_account(account, runtime_config=config)
    result = check_account_promotion(account, browser_fetch=fetch, coupon_probe=True, team_coupon_probe=True)
    assert len(calls) == 3
    assert mark_promotion_status(account["email"], result["promotion_status"], result, runtime_config=config)

    for include_session in (False, True):
        row = read_accounts(config, include_session=include_session)[0]
        personal, team = row["promotion_badges"]
        assert personal["label"] == ("Plus" if plus_eligible else "Free")
        assert personal["state"] == ("trial_eligible" if plus_eligible else "free")
        assert team["label"] == "Team"
        assert team["state"] == ("trial_eligible" if team_eligible else "free")
        assert "无优惠" not in personal["label"] + team["label"]


@pytest.mark.parametrize(
    "team_result, expected",
    [
        ({"ok": False, "error": "team_coupon_transport:synthetic-secret"}, "probe_failed"),
        ({"ok": False, "status_code": 401}, "auth_invalid"),
        ({"ok": False, "error": "personal_account_not_found"}, "probe_failed"),
        ({"ok": True, "coupon_state": "unrecognized"}, "unknown"),
        ({"ok": True, "coupon_state": "eligible", "coupon_redeemed": True}, "free"),
    ],
)
def test_team_failure_or_unknown_is_not_a_negative_offer_verdict(tmp_path, team_result, expected):
    config = _config(tmp_path)
    email = "team-status@example.test"
    assert upsert_account({"email": email}, runtime_config=config)
    probe = {
        "ok": True,
        "current_plan_type": "free",
        "plus_trial_eligible": True,
        "team_trial_eligible": False,
        "team_coupon": team_result,
        "promotion_state": "trial_eligible",
    }
    assert mark_promotion_status(email, "可试用Plus", probe, runtime_config=config)

    badges = read_accounts(config, include_session=False)[0]["promotion_badges"]

    assert badges[0]["state"] == "trial_eligible"
    assert badges[1]["state"] == expected
    assert "synthetic-secret" not in str(badges)


def test_unqueried_team_does_not_inherit_personal_free_verdict(tmp_path):
    config = _config(tmp_path)
    email = "legacy-offer@example.test"
    assert upsert_account({"email": email}, runtime_config=config)
    assert mark_promotion_status(email, "Free·无优惠", {"ok": True, "promotion_state": "free"}, runtime_config=config)

    badges = read_accounts(config, include_session=False)[0]["promotion_badges"]

    assert badges[0]["state"] == "free"
    assert badges[1] == {"label": "Team", "state": "unknown", "detail": "未确定"}


def test_latest_failed_probe_does_not_reuse_older_team_eligibility(tmp_path):
    config = _config(tmp_path)
    email = "latest-offer@example.test"
    assert upsert_account({"email": email}, runtime_config=config)
    assert mark_promotion_status(
        email,
        "可试用Team(5席)",
        {"ok": True, "team_trial_eligible": True, "team_trial_state": "eligible", "promotion_state": "trial_eligible"},
        runtime_config=config,
    )
    assert mark_promotion_status(
        email, "检测失败", {"ok": False, "promotion_state": "probe_failed"}, runtime_config=config
    )

    assert [badge["state"] for badge in read_accounts(config)[0]["promotion_badges"]] == [
        "probe_failed",
        "probe_failed",
    ]


def test_subscribed_personal_account_keeps_separate_team_offer(tmp_path):
    config = _config(tmp_path)
    email = "subscribed-offer@example.test"
    assert upsert_account({"email": email}, runtime_config=config)
    assert mark_promotion_status(
        email,
        "已订阅·Plus·可试用Team(5席)",
        {
            "ok": True,
            "has_active_subscription": True,
            "current_plan_type": "plus",
            "team_trial_eligible": True,
            "promotion_state": "trial_eligible",
        },
        runtime_config=config,
    )

    badges = read_accounts(config)[0]["promotion_badges"]

    assert [(b["label"], b["state"]) for b in badges] == [("Plus", "subscribed"), ("Team", "trial_eligible")]
