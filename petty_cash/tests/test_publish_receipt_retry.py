# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""A receipt that does not reach Xero is never silent (2026-12-24).

23 Dec 13:49 HKT, Noodle Town: one publish could not read a receipt from B2 ("Connection was closed
before we received a valid response") and posted the bank transaction without it, while the report
read published. Now:

* a bucket read that fails is read again (3 tries, 1 s then 3 s apart); a file the bucket does not
  have is not asked for again;
* a receipt that still does not reach Xero (the bucket, Xero refusing the file) fails its line with
  a reason - the transaction stays recorded, so publishing again updates the same transaction and
  sends the receipt, never a second transaction;
* a line with no receipt publishes as before.
"""

from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from minty_db.models import ReportHistory

from petty_cash.tests.test_publish import (  # noqa: F401 - fixtures, used by name
    _full_day,
    _line,
    _report,
    _Response,
    _run,
    mapped,
    xero,
)
from petty_cash.xero import publish_record, receipts

CLOSED = EndpointConnectionError(endpoint_url="https://s3.example/receipt")
NOT_THERE = ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
REASON = "the receipt didn't reach Xero, publish again to send it"


@pytest.fixture
def bucket(monkeypatch):
    """``read_receipt`` answering from ``answers[key]`` in turn (an exception is raised), else bytes;
    every read in ``reads``; every pause in ``slept``."""
    state = {"answers": {}, "reads": [], "slept": []}

    def read(key, limit):
        state["reads"].append(key)
        queue = state["answers"].get(key) or []
        answer = queue.pop(0) if queue else b"receipt-bytes"
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(receipts.storage, "read_receipt", read)
    monkeypatch.setattr(receipts, "_pause", state["slept"].append)
    return state


def _uploads(xero) -> int:
    return sum(1 for m, p, _ in xero.calls if m == "POST" and p == "Files")


def _failed_items(report):
    return json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value)


def test_a_bucket_read_that_fails_once_is_read_again(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED]

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert bucket["reads"].count("r/coffee.png") == 2 and bucket["slept"] == [1]
    assert _uploads(xero) == 2


def test_a_receipt_the_bucket_never_gives_fails_its_line_and_keeps_the_transaction(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]

    report = _run(mapped, report)

    assert (report.publishing_status, report.xero_integrated) == ("failed", False)
    assert bucket["reads"].count("r/coffee.png") == 3 and bucket["slept"] == [1, 3]
    items = _failed_items(report)
    assert [(i["expense_id"], i["text"].split(" — ", 1)[1]) for i in items] == [(str(first.id), REASON)]
    recorded = publish_record.load_record(report.id)["objects"]["expenses"]
    assert set(recorded) == {str(first.id), str(second.id)}, "the transaction stands, recorded"


def test_publishing_again_sends_the_receipt_to_the_same_transaction(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]
    _run(mapped, report)
    made = publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"]
    xero.calls.clear()

    report = _run(mapped, report, prior="failed")

    assert report.publishing_status == "completed"
    posted = [p for m, p, _ in xero.calls if m == "POST" and p.startswith("BankTransactions")]
    assert posted == [f"BankTransactions/{made}"], "the same transaction updated, no second one"
    assert _uploads(xero) == 1


def test_a_file_the_bucket_does_not_have_is_not_asked_for_again(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [NOT_THERE]

    report = _run(mapped, report)

    assert bucket["reads"].count("r/coffee.png") == 1 and bucket["slept"] == []
    assert [i["expense_id"] for i in _failed_items(report)] == [str(first.id)]


def test_xero_refusing_the_file_fails_the_line_too(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    xero.answers[("POST", "Files")] = [_Response(500, {})]

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    assert [i["text"].split(" — ", 1)[1] for i in _failed_items(report)] == [REASON]


def test_a_line_with_no_receipt_publishes_as_before(mapped, xero, bucket):
    report = _report(mapped, expense_total=10, bank_deposit=90, closing_balance=0)
    _line(mapped, report, "Stamps", 10)

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert bucket["reads"] == [] and _uploads(xero) == 0


# ---- what the failure records (2026-12-24): the page can tell a reason that is still open --------


def test_a_receipt_failure_records_its_cause_and_the_account_sent(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]

    report = _run(mapped, report)

    [item] = _failed_items(report)
    assert (item["cause"], item["sent_account_code"]) == ("receipt", "429")


def test_a_line_xero_refuses_records_its_cause_and_the_account_sent(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    refusal = {"Elements": [{"ValidationErrors": [{"Message": "Account code '429' is not a valid code."}]}]}
    xero.answers[("POST", "BankTransactions")] = [_Response(400, refusal)]

    report = _run(mapped, report)

    items = [i for i in _failed_items(report) if i.get("expense_id")]
    assert [(i["cause"], i["sent_account_code"]) for i in items] == [("refused", "429")]
    assert items[0]["text"].endswith("account is no longer active in Xero")
