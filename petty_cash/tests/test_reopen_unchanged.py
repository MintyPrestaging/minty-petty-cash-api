"""A published report reopened with nothing changed stays Published (owner, 2026-12-29;
``services/reopen_snapshot.py``). Dine at Venus, live 29 Dec 2026: reopened and submitted again
unchanged, the report went back to Submitted, and its republish was refused - Xero had a payment
on its Cash sales invoice - although Xero already held exactly what the report said."""

from __future__ import annotations

import json

import pytest
import requests
from minty_db.models import (
    AccountInfo,
    Attachment,
    Report,
    ReportCashCount,
    ReportExpense,
    ReportExpenseAttachment,
    ReportHistory,
    XeroReportSync,
)

from petty_cash.services import reopen_snapshot
from petty_cash.tests.conftest import headers, make_user, url
from petty_cash.tests.test_close import D3, _submit
from petty_cash.tests.test_report import _post, _set, _submitted

pytestmark = pytest.mark.django_db

ORG = "11111111-2222-3333-4444-555555555555"
INVOICE = "inv-cash-sales"


@pytest.fixture(autouse=True)
def no_xero(monkeypatch):
    """Nothing here may reach Xero: a paid Cash sales invoice refuses any update, so any call is a bug."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"an HTTP call was made: {args[:2]}")

    for verb in ("get", "post", "put", "delete", "request"):
        monkeypatch.setattr(requests, verb, refuse)
    monkeypatch.setattr(requests.Session, "request", refuse)


def _published(client, shop, notes) -> Report:
    """The day submitted, then in Xero: its record names the Cash sales invoice (paid there)."""
    shop.entity.xero_org_id = ORG
    shop.entity.save(update_fields=["xero_org_id"])
    report = _submitted(client, shop, notes)
    _set(report, status="published", xero_integrated=True, publishing_status="completed")
    XeroReportSync.objects.create(report_id=report.id, sync_status="completed", xero_response_text=json.dumps(
        {"version": 1, "org": ORG, "objects": {"invoices": {"type": "INVOICE", "id": INVOICE}}}))
    return Report.objects.get(id=report.id)


def _reopen(client, shop, report):
    resp = _post(client, shop, report.id, "/reopen")
    assert resp.status_code == 200, resp.json()


def _step(client, shop, step, body=None):
    resp = client.put(url(shop.entity.id, f"/reports/{step}"),
                      {"transaction_date": D3.isoformat(), "action": "next", **(body or {})},
                      content_type="application/json", headers=headers(shop.owner.id))
    assert resp.status_code == 200, resp.json()


def _save_every_step(client, shop, notes, counts=None):
    """Expenses, then the Cash Count with its deposit, as they stand (Cash Count is saved again after a reopen)."""
    _step(client, shop, "expenses")
    _step(client, shop, "cash-count", {"bank_deposit": 100,
                                       "counts": {notes[face]: n for face, n in (counts or {50: 1, 5: 1}).items()}})


def _history(report) -> list:
    return list(ReportHistory.objects.filter(report_id=report.id, action__in=("submitted", "reopened"))
                .order_by("created_at").values_list("action", "old_value", "new_value"))


def _record(report) -> dict:
    return json.loads(XeroReportSync.objects.get(report_id=report.id).xero_response_text)


def test_a_published_report_submitted_again_unchanged_stays_published(client, shop, notes):
    report = _published(client, shop, notes)
    before = Report.objects.get(id=report.id)
    _reopen(client, shop, report)
    _save_every_step(client, shop, notes)

    resp = _submit(client, shop)

    assert resp.status_code == 200, resp.json()
    assert resp.json()["status"] == "published"
    row = Report.objects.get(id=report.id)
    assert (row.status, row.xero_integrated, row.publishing_status) == ("published", True, "completed")
    assert row.submitted_at == before.submitted_at and row.created_by == before.created_by
    assert row.completed_sections == before.completed_sections and row.closing_balance == before.closing_balance
    assert _history(report)[-2:] == [("reopened", "published", "draft"), ("submitted", "draft", "published")]
    # the snapshot is gone, the Xero ids stay
    assert _record(report) == {"version": 1, "org": ORG, "objects": {"invoices": {"type": "INVOICE", "id": INVOICE}}}


def test_the_outcome_reads_published_after_an_unchanged_submit(client, shop, notes):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    _save_every_step(client, shop, notes)
    assert _submit(client, shop).status_code == 200

    xero = client.get(url(shop.entity.id, f"/reports/{report.id}/outcome"), headers=headers(shop.owner.id)).json()["xero"]

    assert xero["xero_integrated"] is True and xero["updated_after_publish"] is False


def test_a_changed_expense_account_is_submitted_for_a_republish(client, shop, notes):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    other = AccountInfo.objects.create(entity_id=shop.entity.id, xero_account_id="acc-2", xero_code="420",
                                       name="Cleaning", type="EXPENSE", status="ACTIVE")
    ReportExpense.objects.filter(report_id=report.id).update(account_id=other.id, item="Cleaning")
    _save_every_step(client, shop, notes)

    resp = _submit(client, shop)

    assert resp.status_code == 200 and resp.json()["status"] == "submitted"
    row = Report.objects.get(id=report.id)
    assert (row.status, row.xero_integrated, row.publishing_status) == ("submitted", False, "completed")
    assert _history(report)[-1] == ("submitted", "draft", "submitted")
    assert "reopened" not in _record(report)


def _change_sale(report, notes):
    from minty_db.models import ReportSale, SaleInfo
    sale = SaleInfo.objects.create(value_name="Card", type="electronic")
    ReportSale.objects.create(report_id=report.id, sale_id=sale.id, amount=10)


def _change_receipt(report, notes):
    line = ReportExpense.objects.get(report_id=report.id)
    attachment = Attachment.objects.create(file_path="r/receipt.jpg", original_name="receipt.jpg",
                                           mime_type="image/jpeg")
    ReportExpenseAttachment.objects.create(report_expense_id=line.id, attachment_id=attachment.id)


def _change_line_again(report, notes):
    """The same figures on a new line: Xero's entry is recorded under the old line's id."""
    line = ReportExpense.objects.get(report_id=report.id)
    ReportExpense.objects.filter(id=line.id).delete()
    ReportExpense.objects.create(report_id=report.id, item=line.item, amount=line.amount)


def _change_reason(report, notes):
    Report.objects.filter(id=report.id).update(discrepancy_reason="Changed")


@pytest.mark.parametrize("change", [_change_sale, _change_receipt, _change_line_again, _change_reason])
def test_any_change_takes_the_report_out_of_xero(client, shop, notes, change):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    _save_every_step(client, shop, notes)
    change(report, notes)  # after the saves: an exact count clears the reason

    entry = reopen_snapshot.peek(report.id)

    assert entry is not None and not reopen_snapshot.matches(Report.objects.get(id=report.id), entry)


def test_a_different_count_and_deposit_take_the_report_out_of_xero(client, shop, notes):
    """The count changed (one 20 and three 10s for the 50) and the deposit with it."""
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    _step(client, shop, "expenses")
    _step(client, shop, "cash-count", {"bank_deposit": 95, "counts": {notes[50]: 1, notes[10]: 1}})

    assert _submit(client, shop).json()["status"] == "submitted"
    assert Report.objects.get(id=report.id).xero_integrated is False


def test_a_new_xero_organisation_is_submitted_for_a_publish(client, shop, notes):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    shop.entity.xero_org_id = "99999999-2222-3333-4444-555555555555"
    shop.entity.save(update_fields=["xero_org_id"])
    _save_every_step(client, shop, notes)

    assert _submit(client, shop).json()["status"] == "submitted"


def test_a_report_only_submitted_keeps_no_snapshot(client, shop, notes):
    report = _submitted(client, shop, notes)
    _reopen(client, shop, report)

    assert not XeroReportSync.objects.filter(report_id=report.id).exists()
    _save_every_step(client, shop, notes)
    assert _submit(client, shop).json()["status"] == "submitted"


def test_a_published_report_with_no_record_row_keeps_its_snapshot_on_a_new_row(client, shop, notes):
    report = _published(client, shop, notes)
    XeroReportSync.objects.filter(report_id=report.id).delete()
    _reopen(client, shop, report)
    _save_every_step(client, shop, notes)

    assert _submit(client, shop).json()["status"] == "published"


def test_the_draft_says_it_was_reopened_from_xero(client, shop, notes):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)

    page = client.get(url(shop.entity.id, "/reports/cash-count"), {"transaction_date": D3.isoformat()},
                      headers=headers(shop.owner.id)).json()

    assert page["draft"]["reopened_published"] is True


# --- Cancel edit ---------------------------------------------------------------------------------


def test_cancel_edit_puts_an_unchanged_report_back_to_published(client, shop, notes):
    report = _published(client, shop, notes)
    before = Report.objects.get(id=report.id)
    _reopen(client, shop, report)

    resp = _post(client, shop, report.id, "/cancel-edit")

    assert resp.status_code == 200, resp.json()
    assert resp.json()["status"] == "published"
    row = Report.objects.get(id=report.id)
    assert (row.status, row.xero_integrated, row.publishing_status) == ("published", True, "completed")
    assert row.completed_sections == before.completed_sections and row.current_section == before.current_section
    assert _history(report)[-2:] == [("reopened", "published", "draft"), ("reopened", "draft", "published")]
    assert "reopened" not in _record(report)


def test_cancel_edit_refuses_a_changed_report_and_keeps_the_draft(client, shop, notes):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    ReportCashCount.objects.filter(report_id=report.id).update(quantity=2)

    resp = _post(client, shop, report.id, "/cancel-edit")

    assert resp.status_code == 409
    assert resp.json()["error"] == "You've changed this report. Submit it to keep the changes."
    assert Report.objects.get(id=report.id).status == "draft"
    assert "reopened" in _record(report)  # still there for the submit


def test_cancel_edit_refuses_a_report_that_was_not_published(client, shop, notes):
    report = _submitted(client, shop, notes)
    _reopen(client, shop, report)

    resp = _post(client, shop, report.id, "/cancel-edit")

    assert resp.status_code == 409
    assert Report.objects.get(id=report.id).status == "draft"


def test_cancel_edit_needs_the_edit_right(client, shop, notes):
    from minty_db.enums import EntityRole
    from minty_db.models import UserEntity

    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    cashier = make_user("cashier@test.com")
    UserEntity.objects.create(user_id=cashier.id, entity_id=shop.entity.id, role=EntityRole.CASHIER)

    assert _post(client, shop, report.id, "/cancel-edit", user=cashier).status_code == 403
    assert Report.objects.get(id=report.id).status == "draft"


def test_the_history_says_the_report_stayed_published(client, shop, notes):
    report = _published(client, shop, notes)
    _reopen(client, shop, report)
    _save_every_step(client, shop, notes)
    _submit(client, shop)

    history = client.get(url(shop.entity.id, f"/reports/{report.id}/history"), headers=headers(shop.owner.id)).json()

    # on Postgres the test's one transaction stamps every row alike: found by its details, not its place
    kept = [{"text": "No changes since it was published, so it stays Published.", "resolved": None}]
    assert [h["action"] for h in history["history"] if h["details"] == kept] == ["submitted"]
