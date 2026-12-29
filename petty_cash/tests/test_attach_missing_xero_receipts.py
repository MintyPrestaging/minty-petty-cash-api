# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""``manage.py attach_missing_xero_receipts`` (2026-12-24): the one-off repair for expense
transactions published without their receipt before the receipt retry (``642e04e``)."""

from __future__ import annotations

import datetime
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from minty_db.models import Entity, Report

from core import xero_tokens
from core.xero_tokens import XeroToken, XeroTokenUnavailable
from petty_cash.tests.test_publish import (  # noqa: F401 - fixtures, used by name
    ORG,
    _full_day,
    _Response,
    _run,
    mapped,
    xero,
)
from petty_cash.xero import publish_record


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(xero_tokens, "xero_token", lambda entity_id: XeroToken(access_token="tok", xero_org_id=ORG))


def _published(mapped):
    report, first, second = _full_day(mapped)
    report = _run(mapped, report)
    assert report.status == "published"
    ids = publish_record.recorded_expense_ids(publish_record.load_record(report.id))
    return report, ids[str(first.id)], ids[str(second.id)]


def _command(*args):
    out = StringIO()
    call_command("attach_missing_xero_receipts", *args, stdout=out)
    return out.getvalue()


def _uploads(xero):
    return [p for m, p, _ in xero.calls if m == "POST" and p == "Files"]


def test_the_list_names_only_transactions_without_a_file_and_sends_nothing(mapped, xero, token):
    report, coffee, taxi = _published(mapped)
    xero.attached[coffee] = [{"FileId": "f-1", "Name": "Coffee.png", "Size": 5}]
    xero.calls.clear()

    out = _command()

    assert f"transaction {taxi}" in out and f"transaction {coffee}" not in out
    assert "1 receipt to attach." in out and "Nothing was sent" in out
    assert _uploads(xero) == []


def test_apply_attaches_the_receipt_and_leaves_a_transaction_with_a_file_alone(mapped, xero, token):
    report, coffee, taxi = _published(mapped)
    xero.attached[coffee] = [{"FileId": "f-1", "Name": "Coffee.png", "Size": 5}]
    xero.calls.clear()

    out = _command("--apply")

    assert "1 receipt now in Xero." in out
    assert len(_uploads(xero)) == 1
    associated = [b for m, p, b in xero.calls if m == "POST" and p.endswith("/Associations")]
    assert associated == [{"ObjectId": taxi, "ObjectGroup": "BankTransaction"}]
    # the transactions themselves are never sent again, and nothing is deleted
    assert not [p for m, p, _ in xero.calls if m == "POST" and p.startswith("BankTransactions")]
    assert not [c for c in xero.calls if c[0] == "DELETE"]


def test_a_company_not_connected_is_skipped_without_asking_xero(mapped, xero, token):
    _published(mapped)
    Entity.objects.filter(id=mapped.entity.id).update(status="disconnected")
    xero.calls.clear()

    out = _command("--apply")

    assert "skipped, not connected to Xero (2 receipts not checked)" in out
    assert xero.calls == []


def test_no_token_skips_the_company(mapped, xero, monkeypatch):
    _published(mapped)

    def refused(entity_id):
        raise XeroTokenUnavailable(reconnect=True)

    monkeypatch.setattr(xero_tokens, "xero_token", refused)
    out = _command()
    assert "its Xero connection needs reconnecting" in out


def test_a_transaction_xero_does_not_answer_for_is_not_checked_and_fails_the_run(mapped, xero, token):
    report, coffee, taxi = _published(mapped)
    xero.attached[coffee] = [{"FileId": "f-1", "Name": "Coffee.png", "Size": 5}]
    xero.answers[("GET", f"Associations/{taxi}")] = _Response(500, {})
    xero.calls.clear()

    with pytest.raises(CommandError, match="still not in Xero or not checked"):
        _command("--apply")
    assert _uploads(xero) == []


def test_a_receipt_that_still_does_not_reach_xero_fails_the_run(mapped, xero, token):
    _published(mapped)
    xero.answers[("POST", "Files")] = [_Response(500, {}), _Response(500, {})]

    with pytest.raises(CommandError, match="2 receipt"):
        _command("--apply")


def test_since_and_entity_narrow_the_reports(mapped, xero, token):
    report, coffee, taxi = _published(mapped)
    day = report.transaction_date

    assert "2 receipts to attach." in _command("--since", day.isoformat())
    assert "0 receipts to attach." in _command("--since", (day + datetime.timedelta(days=1)).isoformat())
    assert "0 receipts to attach." in _command("--entity", "00000000-0000-0000-0000-000000000001")
    with pytest.raises(CommandError):
        _command("--since", "yesterday")


def test_a_report_not_published_is_left_out(mapped, xero, token):
    report, *_ = _published(mapped)
    Report.objects.filter(id=report.id).update(status="submitted")
    assert "0 receipts to attach." in _command()


def test_a_line_with_more_receipts_than_files_in_xero_gets_the_missing_ones_only(mapped, xero, token):
    """Every receipt of a line goes to Xero since 2026-12-29 (Payment Request's rule; before, only the
    first): a transaction holding fewer files than its line has receipts is listed, and --apply sends
    the missing ones only, each in its own name slot - the file Xero holds stays, nothing is deleted."""
    import uuid

    from minty_db.models import Attachment, ReportExpenseAttachment

    report, coffee, taxi = _published(mapped)
    recorded = publish_record.recorded_expense_ids(publish_record.load_record(report.id))
    coffee_line = next(line_id for line_id, xero_id in recorded.items() if xero_id == coffee)
    extra = Attachment.objects.create(id=uuid.uuid4(), original_name="r2.png", stored_name="r2.png",
                                      file_path="r/coffee-2.png", file_extension="png")
    ReportExpenseAttachment.objects.create(report_expense_id=coffee_line, attachment_id=extra.id, sort_order=5)
    size = len(b"receipt-bytes")
    xero.attached[coffee] = [{"FileId": "f-1", "Name": "COFFEE_RECEIPT.png", "Size": size}]
    xero.attached[taxi] = [{"FileId": "f-2", "Name": "TAXI_RECEIPT.png", "Size": size}]
    xero.calls.clear()

    out = _command("--apply")

    assert f"transaction {coffee}  (1 of 2 in Xero)" in out and f"transaction {taxi}" not in out
    assert "1 receipt now in Xero." in out
    assert [name for m, p, body in xero.calls if m == "POST" and p == "Files" for name in body] == [
        "COFFEE_RECEIPT_2.png"]
    assert not [c for c in xero.calls if c[0] == "DELETE"]
