"""A start-date or opening-balance change never removes a report that was published to Xero (known
gaps, 2026-12-30; the user: refuse it). A published report reopened from Xero is a draft again, and a
change while only drafts exist removes them (``remove_draft``) - which would delete its Xero publish
record and leave its entries in Xero. Such a draft counts as carried forward: Settings locks the
opening (409 REPORT_EXISTS) and nothing is removed. A draft never in Xero is still removed when told."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from minty_db.models import Report, XeroBankTransaction, XeroReportSync

from petty_cash.services.opening import opening_carried
from petty_cash.tests.conftest import make_report, set_starting_cash
from petty_cash.tests.test_settings import _history, _opening_row, _save_opening, call

pytestmark = pytest.mark.django_db

CARRIED = ("A report has already been submitted, so your opening balance has been carried forward. "
           "The start date and opening balance can't be changed any more.")


def _reopened(shop, xero_record):
    """The company's only report: published, then reopened from Xero - a draft with its Xero record."""
    set_starting_cash(shop.entity, opening=100, start=date(2026, 12, 1))
    report = make_report(shop.entity, date(2026, 12, 1), status="draft")
    if xero_record == "sync":
        XeroReportSync.objects.create(report_id=report.id, sync_status="completed",
                                      xero_response_text=json.dumps({"reopened": True}))
    else:
        XeroBankTransaction.objects.create(sync_report_id=report.id, type="SPEND", xero_contact_id="con-1",
                                           unit_amount=Decimal("10"), quantity=1, xero_account_id="acc-1",
                                           xero_bank_account_id="bank-1", xero_bank_transaction_id="bt-1")
    return report


@pytest.mark.parametrize("xero_record", ["sync", "bank_transaction"])
def test_a_reopened_published_report_locks_the_opening(client, shop, xero_record):
    _reopened(shop, xero_record)

    assert opening_carried(shop.entity.id) is True
    body = call(client, shop, "get", "/settings").json()
    assert (body["opening"]["locked"], body["opening"]["draft_dates"]) == (True, [])
    assert body["permissions"]["edit_opening"] is False


@pytest.mark.parametrize("xero_record", ["sync", "bank_transaction"])
def test_a_change_is_refused_and_the_reopened_report_stays(client, shop, xero_record):
    report = _reopened(shop, xero_record)

    resp = _save_opening(client, shop, {"start_date": "2026-12-03", "opening_balance": 250, "remove_drafts": True})

    assert resp.status_code == 409, resp.json()
    assert (resp.json()["code"], resp.json()["error"]) == ("REPORT_EXISTS", CARRIED)
    assert Report.objects.filter(id=report.id).exists()
    assert XeroReportSync.objects.filter(report_id=report.id).exists() == (xero_record == "sync")
    row = _opening_row(shop)
    assert (row.start_date, row.opening_balance) == (date(2026, 12, 1), Decimal("100.00"))
    assert _history(shop) == []


def test_a_draft_never_in_xero_is_still_removed_when_told(client, shop):
    set_starting_cash(shop.entity, opening=100, start=date(2026, 12, 1))
    draft = make_report(shop.entity, date(2026, 12, 1), status="draft")

    resp = _save_opening(client, shop, {"start_date": "2026-12-03", "opening_balance": 100, "remove_drafts": True})

    assert resp.status_code == 200, resp.json()
    assert not Report.objects.filter(id=draft.id).exists()
