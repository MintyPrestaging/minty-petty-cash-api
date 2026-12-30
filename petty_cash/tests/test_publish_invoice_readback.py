# ruff: noqa: F811 - pytest fixtures imported from the sibling suite are used as parameters
"""The Cash sales invoice Xero refuses to update is read back from Xero, as Payment Request's bill
(the user, 2026-12-29: the two apps work alike; known gaps 2026-12-30). A CHANGED report whose Cash
sales invoice has a payment in Xero failed its republish though the invoice itself was unchanged:

- Xero holds it as Minty would send it (paid or not): it is in Xero already - counted published, the
  same invoice kept, nothing made.
- Xero holds a different one with a payment: ``XERO_HAS_PAYMENT`` (remove the payment in Xero first).
- Xero holds a different one, no payment, "not of valid status": ``XERO_NOT_CHANGEABLE``.
- Gone in Xero (deleted or voided): ``XERO_DELETED`` until Republish all makes it again.
"""

from __future__ import annotations

import copy

import pytest
from minty_db.models import Report

from petty_cash.tests.test_publish import (  # noqa: F401 - fixtures
    _failure_items,
    _full_day,
    _Response,
    _run,
    mapped,
    xero,
)
from petty_cash.xero import publish_record
from petty_cash.xero.errors import XERO_DELETED, XERO_HAS_PAYMENT, XERO_NOT_CHANGEABLE

pytestmark = pytest.mark.django_db

NOT_VALID = {"Elements": [{"ValidationErrors": [{"Message": "Invoice not of valid status for modification"}]}],
             "Message": "A validation exception occurred"}


def _published(mapped, xero):
    """The day published once: the report, its invoice id and the invoice as Minty sent it."""
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    assert report.publishing_status == "completed"
    invoice_id = publish_record.load_record(report.id)["objects"]["invoices"]["id"]
    (sent,) = [b["Invoices"][0] for b in xero.sent("PUT", "Invoices")]
    return report, invoice_id, sent


def _xero_holds(xero, invoice_id, sent, **change):
    """Xero refuses the update and, read back, holds ``sent`` (with ``change``) as that invoice."""
    held = {**copy.deepcopy(sent), "InvoiceID": invoice_id, "Status": "AUTHORISED", **change}
    xero.answers[("POST", f"Invoices/{invoice_id}")] = _Response(400, NOT_VALID)
    xero.answers[("GET", f"Invoices/{invoice_id}")] = _Response(200, {"Invoices": [held]})


def _cash_sales_failure(report):
    return [i for i in _failure_items(report) if i["text"].startswith("Cash sales")]


def test_a_paid_invoice_minty_has_not_changed_counts_as_published(mapped, xero):
    report, invoice_id, sent = _published(mapped, xero)
    _xero_holds(xero, invoice_id, sent, Status="PAID", AmountPaid=200.0)
    Report.objects.filter(id=report.id).update(bank_deposit=140)  # the report changed, not its sales
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert publish_record.load_record(report.id)["objects"]["invoices"]["id"] == invoice_id
    assert xero.sent("PUT", "Invoices") == []


def test_a_paid_invoice_minty_changed_says_remove_the_payment(mapped, xero):
    report, invoice_id, sent = _published(mapped, xero)
    _xero_holds(xero, invoice_id, sent, Status="PAID", AmountPaid=200.0)
    Report.objects.filter(id=report.id).update(cashsale_total=260)
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    (item,) = _cash_sales_failure(report)
    assert item["text"].endswith(XERO_HAS_PAYMENT)
    assert xero.sent("PUT", "Invoices") == []


def test_an_unpaid_invoice_xero_will_not_change_says_check_it_in_xero(mapped, xero):
    report, invoice_id, sent = _published(mapped, xero)
    _xero_holds(xero, invoice_id, sent)
    Report.objects.filter(id=report.id).update(cashsale_total=260)

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    (item,) = _cash_sales_failure(report)
    assert item["text"].endswith(XERO_NOT_CHANGEABLE)


def test_an_invoice_gone_in_xero_waits_for_republish_all(mapped, xero):
    report, invoice_id, sent = _published(mapped, xero)
    _xero_holds(xero, invoice_id, sent, Status="VOIDED")
    Report.objects.filter(id=report.id).update(cashsale_total=260)
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    (item,) = _cash_sales_failure(report)
    assert item["text"].endswith(XERO_DELETED)
    assert xero.sent("PUT", "Invoices") == []


def test_republish_all_makes_an_invoice_gone_in_xero_again(mapped, xero):
    report, invoice_id, sent = _published(mapped, xero)
    _xero_holds(xero, invoice_id, sent, Status="VOIDED")
    Report.objects.filter(id=report.id).update(cashsale_total=260)
    xero.calls.clear()

    report = _run(mapped, report, republish_all=True)

    assert report.publishing_status == "completed"
    (made,) = [b["Invoices"][0] for b in xero.sent("PUT", "Invoices")]
    assert made["LineItems"][0]["LineAmount"] == 260.0 and "InvoiceID" not in made
    assert publish_record.load_record(report.id)["objects"]["invoices"]["id"] != invoice_id


@pytest.mark.parametrize(("paid", "said"), [(True, XERO_HAS_PAYMENT), (False, XERO_NOT_CHANGEABLE)])
def test_a_refusal_for_the_invoice_in_xero_stays_open_until_a_publish_clears_it(mapped, xero, paid, said,
                                                                               monkeypatch):
    """TESTING 2026-12-30: History ticked "has a payment" Fixed and the next Republish showed only the
    general failure, no pop-up. Minty's copies can't see a payment or a lock in Xero: only a publish
    clears them, as a deleted or reconciled entry."""
    from core.xero_tokens import XeroToken
    from petty_cash.services import publish_reasons as pr
    from petty_cash.services.publish_reasons import publish_reasons

    # the re-check can ask Xero (as on dev-*): a failed check would read unresolved for the wrong reason
    monkeypatch.setattr(pr, "xero_token", lambda entity_id: XeroToken(access_token="tok", xero_org_id="org-1"))
    report, invoice_id, sent = _published(mapped, xero)
    _xero_holds(xero, invoice_id, sent, **({"Status": "PAID", "AmountPaid": 200.0} if paid else {}))
    Report.objects.filter(id=report.id).update(cashsale_total=260)

    report = _run(mapped, report)

    (item,) = [r for r in publish_reasons(mapped.entity.id, [report.id])[str(report.id)]
               if r["text"].startswith("Cash sales")]
    assert item["text"].endswith(said)
    assert item["resolved"] is False
