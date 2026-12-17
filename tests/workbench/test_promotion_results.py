"""Promotion batches retain abort causes and each Team probe's own verdict."""

import pytest

from sms_tool.accounts import promotion_batch
from sms_tool.accounts.account_promotion import promotion_status_label
from sms_tool.commands.accounts import _print_promotion_summary
from sms_tool.commands.registration import check_registered_promotions


@pytest.mark.parametrize(
    "coupon, expected",
    [
        ({"ok": True, "coupon_state": "not_eligible"}, "Team：无优惠"),
        ({"ok": True, "coupon_state": "eligible"}, "可试用Team(5席)"),
        ({"ok": True, "coupon_state": "unknown"}, "Team：未确定"),
        ({"ok": False, "error": "team_coupon_transport:synthetic-secret"}, "Team：检测失败"),
        ({"ok": False, "status_code": 401}, "Team：AT失效"),
    ],
)
def test_automatic_promotion_log_and_dialog_keep_team_verdict(monkeypatch, capsys, coupon, expected):
    seen = []
    saved = []

    def probe(account, **kwargs):
        seen.append(kwargs)
        result = {
            "ok": True,
            "current_plan_type": "free",
            "plus_trial_eligible": False,
            "team_coupon": coupon,
            "team_trial_eligible": bool(coupon["ok"] and coupon.get("coupon_state") == "eligible"),
        }
        result["promotion_status"] = promotion_status_label(result)
        return result

    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr(promotion_batch, "_promotion_proxy_candidates", lambda *args: [None])
    monkeypatch.setattr(promotion_batch, "check_account_promotion", probe)
    monkeypatch.setattr("sms_tool.storage.get_account_record", lambda email: {"email": email, "access_token": "at"})
    monkeypatch.setattr(
        "sms_tool.storage.mark_promotion_status",
        lambda *args, **kwargs: saved.append(kwargs["promotion_result"]) or True,
    )

    report = check_registered_promotions(["offers@example.test"], workers=1, skip_preflight=True)

    output = capsys.readouterr().out
    assert seen[0]["coupon_probe"] is True
    assert seen[0]["team_coupon_probe"] is True
    assert report["success"] == 1
    assert report["team_trial_eligible"] == int(coupon["ok"] and coupon.get("coupon_state") == "eligible")
    assert expected in report["results"][0]["promotion_display"]
    assert expected in output
    assert "synthetic-secret" not in output
    assert saved[0]["team_coupon"] == coupon


def test_preflight_abort_surfaces_reason_in_manual_and_automatic_logs(monkeypatch, capsys):
    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr("sms_tool.storage.get_account_record", lambda email: {"email": email, "access_token": "at"})
    monkeypatch.setattr(
        promotion_batch, "_preflight_egress", lambda *args, **kwargs: {"ok": False, "checked": 1, "alive": 0}
    )

    def unexpected_probe(*args, **kwargs):
        pytest.fail("A preflight abort must not query account promotions")

    monkeypatch.setattr(promotion_batch, "check_account_promotion", unexpected_probe)
    report = check_registered_promotions(["offers@example.test"], workers=1, emit_batch_events=False)
    automatic = capsys.readouterr().out
    _print_promotion_summary(report)
    manual = capsys.readouterr().out

    assert report["requested"] == 1
    assert report["total"] == 0
    assert report["results"] == []
    assert "Promotion check not completed" in automatic
    assert "success=0/0" not in automatic
    assert "出口池预检失败" in automatic
    assert "优惠检测未完成：请求 1 个账号，已检测 0" in manual
    assert "出口池预检失败" in manual
    assert "优惠检测完成" not in manual
