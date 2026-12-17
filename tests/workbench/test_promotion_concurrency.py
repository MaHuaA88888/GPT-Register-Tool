"""Manual promotion worker choice reaches concurrent queries with a shared proxy."""

import re
import threading
from pathlib import Path
from types import SimpleNamespace

from sms_tool.accounts import promotion_batch
from sms_tool.commands.accounts import AccountCommandContext, check_promotion


def test_desktop_and_backend_promotion_worker_ceiling_agree():
    source = Path(__file__).resolve().parents[2] / "SmsWorkbench.Contracts" / "PromotionCheckOptions.cs"
    match = re.search(r"const int MaximumWorkers\s*=\s*(\d+)", source.read_text(encoding="utf-8"))
    assert match is not None
    assert int(match.group(1)) == promotion_batch.PROMOTION_MAX_WORKERS


def test_selected_accounts_run_with_eight_workers_and_one_proxy(tmp_path, monkeypatch):
    from sms_tool.commands import accounts as command

    emails = [f"account{i}@example.test" for i in range(8)]
    email_file = tmp_path / "emails.txt"
    email_file.write_text("\n".join(emails), encoding="utf-8")
    proxy = "http://proxy.example:8080"
    barrier = threading.Barrier(8, timeout=10)
    seen = []
    reports = []

    def probe(account, **kwargs):
        # All eight accounts must enter the query before any can complete.
        # A single shared proxy must not reduce concurrency to one worker.
        seen.append((account["email"], kwargs))
        barrier.wait()
        return {
            "ok": True,
            "promotion_status": "Free·无优惠",
            "team_trial_state": "not_eligible",
        }

    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr(promotion_batch, "check_account_promotion", probe)
    monkeypatch.setattr(promotion_batch, "_preflight_egress", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr("sms_tool.storage.get_account_record", lambda email: {"email": email, "access_token": "at"})
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    monkeypatch.setattr(command, "emit_result", lambda result, **kwargs: reports.append(result))
    args = SimpleNamespace(
        email="",
        email_file=str(email_file),
        quota_workers=8,
        workers=1,
        proxy=proxy,
        proxy_pool=None,
        refresh_timeout=20,
        desktop_ipc=True,
    )
    ctx = AccountCommandContext(list_paypal_accounts=lambda: [], get_paypal_url=lambda email: "")

    check_promotion(args, ctx)

    assert reports[0]["total"] == reports[0]["success"] == 8
    assert {email for email, _ in seen} == set(emails)
    assert all(kwargs["proxy"] == proxy for _, kwargs in seen)
    assert all(kwargs["coupon_probe"] and kwargs["team_coupon_probe"] for _, kwargs in seen)
