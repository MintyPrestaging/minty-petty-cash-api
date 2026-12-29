# ruff: noqa: F811 - the publish tests' fixtures are imported, and pytest passes them by name
"""A receipt that does not reach Xero is never silent, and the report still publishes.

23 Dec 13:49 HKT, Noodle Town: one publish could not read a receipt from B2 ("Connection was closed
before we received a valid response") and posted the bank transaction without it, while the report
read published and nothing said so. 2026-12-24 failed the line until a republish sent it; since
2026-12-29 Petty Cash works as Payment Request does (the user: "Match Payment Request"):

* a bucket read that fails is read again (3 tries, 1 s then 3 s apart); a file the bucket does not
  have is not asked for again;
* a receipt that still does not reach Xero (the bucket, Xero refusing the file) leaves the report
  published, its transaction recorded, and is written down: a History row naming it, a job_error
  ``XERO_ATTACHMENT_NOT_SENT``, its row with no Xero id - so the report says "Published, but 1
  receipt didn't upload";
* **Upload again** (``POST /reports/{id}/receipts/upload-again``) sends only the missing receipts to
  the same transaction, never a second transaction;
* a line with no receipt publishes as before.
"""

from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from minty_db.enums import EntityRole
from minty_db.models import (
    Report,
    ReportExpenseAttachment,
    ReportHistory,
    UserEntity,
    XeroReportSync,
)

from petty_cash.services import receipt_resend
from petty_cash.tests.conftest import headers, make_user, url
from petty_cash.tests.test_publish import (  # noqa: F401 - fixtures, used by name
    PG,
    _full_day,
    _job_errors,
    _line,
    _no_storm,
    _report,
    _Response,
    _run,
    _status,
    mapped,
    threads,
    xero,
)
from petty_cash.xero import publish_record, receipts

CLOSED = EndpointConnectionError(endpoint_url="https://s3.example/receipt")
NOT_THERE = ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")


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


def _not_sent(report) -> list[str]:
    return list(ReportHistory.objects.filter(report_id=report.id, action="receipt_not_sent")
                .values_list("new_value", flat=True))


def _receipt_job_errors() -> list[tuple]:
    return [(r["job_name"], r["error_class"], r["error_code"], r["error_message"]) for r in _job_errors()]


def _upload_again(client, shop, report_id, user=None):
    return client.post(url(shop.entity.id, f"/reports/{report_id}/receipts/upload-again"),
                       headers=headers((user or shop.owner).id))


def test_a_bucket_read_that_fails_once_is_read_again(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED]

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert bucket["reads"].count("r/coffee.png") == 2 and bucket["slept"] == [1]
    assert _uploads(xero) == 2


def test_a_receipt_the_bucket_never_gives_leaves_the_report_published_and_says_so(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]

    report = _run(mapped, report)

    assert (report.publishing_status, report.status, report.xero_integrated) == ("completed", "published", True)
    assert bucket["reads"].count("r/coffee.png") == 3 and bucket["slept"] == [1, 3]
    recorded = publish_record.load_record(report.id)["objects"]["expenses"]
    assert set(recorded) == {str(first.id), str(second.id)}, "both transactions stand, recorded"
    assert _not_sent(report) == ["COFFEE_RECEIPT.png"]
    assert not ReportHistory.objects.filter(report_id=report.id, action="publish_failed").exists()
    assert not PG or _receipt_job_errors() == [("xero_publish_report", "ReceiptNotSent", "XERO_ATTACHMENT_NOT_SENT",
                                                "receipt not in Xero: no answer")]
    found = receipt_resend.missing(report)
    assert [(m.line_id, m.transaction_id) for m in found] == [(str(first.id), recorded[str(first.id)]["id"])]


def test_upload_again_sends_the_receipt_to_the_same_transaction(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]
    report = _run(mapped, report)
    xero.calls.clear()
    Report.objects.filter(id=report.id).update(publishing_status="publishing")  # as the route claims it

    receipt_resend.run_upload_again(mapped.entity.id, report.id, mapped.owner.id)

    report.refresh_from_db()
    assert (report.publishing_status, report.status) == ("completed", "published")
    assert [p for m, p, _ in xero.calls if m == "POST" and p.startswith("BankTransactions")] == []
    assert _uploads(xero) == 1
    assert receipt_resend.missing(report) == []
    row = ReportExpenseAttachment.objects.get(report_expense_id=first.id)
    assert row.xero_attachment_id.startswith("file")


def test_a_file_the_bucket_does_not_have_is_not_asked_for_again(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [NOT_THERE]

    report = _run(mapped, report)

    assert bucket["reads"].count("r/coffee.png") == 1 and bucket["slept"] == []
    assert report.status == "published" and _not_sent(report) == ["COFFEE_RECEIPT.png"]


def test_xero_refusing_the_file_is_written_down_with_the_kind_of_answer(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    xero.answers[("POST", "Files")] = [_Response(500, {})]

    report = _run(mapped, report)

    assert report.status == "published" and len(receipt_resend.missing(report)) == 1
    assert not PG or [e[3] for e in _receipt_job_errors()] == ["receipt not in Xero: Xero error"]


def test_a_line_with_no_receipt_publishes_as_before(mapped, xero, bucket):
    report = _report(mapped, expense_total=10, bank_deposit=90, closing_balance=0)
    _line(mapped, report, "Stamps", 10)

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert bucket["reads"] == [] and _uploads(xero) == 0


def test_a_line_xero_refuses_records_its_cause_and_the_account_sent(mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    refusal = {"Elements": [{"ValidationErrors": [{"Message": "Account code '429' is not a valid code."}]}]}
    xero.answers[("POST", "BankTransactions")] = [_Response(400, refusal)]

    report = _run(mapped, report)

    items = json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value)
    items = [i for i in items if i.get("expense_id")]
    assert [(i["cause"], i["sent_account_code"], i["xero_status"]) for i in items] == [("refused", "429", 400)]
    assert items[0]["text"].endswith("account is no longer active in Xero")


# ---- what the report says, and the route -----------------------------------------------------------


def test_the_status_and_the_report_name_the_receipts_that_didnt_upload(client, mapped, xero, bucket):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]
    report = _run(mapped, report)
    attachment_id = str(ReportExpenseAttachment.objects.get(report_expense_id=first.id).attachment_id)

    body = _status(client, mapped, report.id).json()
    assert (body["missing_receipts"], body["missing_receipt_ids"]) == (1, [attachment_id])

    page = client.get(url(mapped.entity.id, f"/reports/{report.id}"), headers=headers(mapped.owner.id)).json()
    assert (page["missing_receipts"], page["missing_receipt_ids"]) == (1, [attachment_id])


def test_a_report_published_before_the_receipt_ids_shows_none_missing(mapped, xero, bucket):
    """Reports published before 2026-12-29 kept no Xero id for their receipts: they show nothing (the
    repair command is theirs), never every receipt as missing."""
    report, *_ = _full_day(mapped)
    report = _run(mapped, report)
    row = XeroReportSync.objects.get(report_id=report.id)
    record = json.loads(row.xero_response_text)
    for entry in record["objects"]["expenses"].values():
        entry.pop("receipts")
    XeroReportSync.objects.filter(id=row.id).update(xero_response_text=json.dumps(record))
    ReportExpenseAttachment.objects.update(xero_attachment_id="")

    assert receipt_resend.missing(report) == []


def test_upload_again_claims_the_report_and_starts_the_send(client, mapped, xero, bucket, threads):
    report, first, second = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]
    report = _run(mapped, report)

    resp = _upload_again(client, mapped, report.id)

    assert resp.status_code == 202, resp.json()
    assert resp.json() == {"publishing_status": "publishing", "missing_receipts": 1,
                           "message": "Sending 1 receipt to Xero."}
    assert Report.objects.get(id=report.id).publishing_status == "publishing" and len(threads) == 1
    again = _upload_again(client, mapped, report.id)
    assert again.status_code == 409 and len(threads) == 1


def test_upload_again_with_nothing_missing_or_an_unpublished_report_is_409(client, mapped, xero, bucket, threads):
    report, *_ = _full_day(mapped)
    assert _upload_again(client, mapped, report.id).json() == {"error": receipt_resend.NOT_PUBLISHED}
    report = _run(mapped, report)

    resp = _upload_again(client, mapped, report.id)

    assert (resp.status_code, resp.json()) == (409, {"error": receipt_resend.NOTHING_MISSING})
    assert threads == []


def test_upload_again_needs_the_publish_right(client, mapped, xero, bucket, threads):
    report, *_ = _full_day(mapped)
    bucket["answers"]["r/coffee.png"] = [CLOSED, CLOSED, CLOSED]
    report = _run(mapped, report)
    cashier = make_user("cashier@test.com")
    UserEntity.objects.create(user_id=cashier.id, entity_id=mapped.entity.id, role=EntityRole.CASHIER, approved=True)

    assert _upload_again(client, mapped, report.id, user=cashier).status_code == 403
    assert threads == []
