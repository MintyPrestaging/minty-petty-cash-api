"""Publishing to Xero (``petty_cash/routes/report.py``, ``services/publish.py``,
``petty_cash/xero/steps.py``), done here since Phase 3 of the Flask retirement.

Restated from Flask's tests:
- ``tests/test_report_publish_state.py`` and the publishing section of
  ``test_petty_cash_api_report.py``: the start, its refusals and the lock;
- ``tests/test_xero_report_republish.py`` and ``test_xero_expense_receipts.py``: the steps, a
  republish updating in place, the sweep and the receipts.

Xero is faked at ``requests`` (every call recorded) and the token service at ``xero_token``. The
worker runs in the test's own thread (``run_publish``); the start's thread is only recorded.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from django.db import connection
from minty_db.enums import EntityRole
from minty_db.models import (
    AccountInfo,
    Attachment,
    CurrencyInfo,
    Entity,
    EntityPettycashSettings,
    Report,
    ReportExpense,
    ReportExpenseAttachment,
    ReportHistory,
    UiEvent,
    UserEntity,
    XeroContactSync,
    XeroReportSync,
)

from core.xero_tokens import XeroToken, XeroTokenUnavailable
from petty_cash.services import publish as pub
from petty_cash.services import receipt_resend
from petty_cash.tests.conftest import headers, make_entity, make_report, make_user, url
from petty_cash.tests.test_close import D3
from petty_cash.xero import publish_record, receipts, steps
from petty_cash.xero.contacts import ARCHIVED_IN_XERO
from petty_cash.xero.errors import XERO_DELETED, XERO_NOT_CHANGEABLE, XERO_RECONCILED

pytestmark = pytest.mark.django_db
ORG = "org-1"
REASON = {"text": "No account code for Fees", "resolved": True}


class _Response:
    def __init__(self, status, body=None, text=None, headers=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body)
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


class FakeXero:
    """Xero's accounting and files APIs. ``answers[(method, path prefix)]`` overrides an answer
    (a ``_Response`` or an exception; a list is answered in turn, then the usual answer); every call
    lands in ``calls`` as ``(method, path, body)``."""

    def __init__(self):
        self.calls: list[tuple[str, str, object]] = []
        self.answers: dict[tuple[str, str], object] = {}
        self.attached: dict[str, list[dict]] = {}  # transaction id -> its files
        self.found: list[dict] = []  # Xero's answer to a contact name search
        self.n = 0
        #: What Xero holds, as a GET answers it: bank transactions and transfers by id. A reconciled
        #: or deleted transaction refuses an update as Xero does ("not of valid status").
        self.held: dict[str, dict] = {}
        #: ``(method, path, headers)`` of every POST and PUT, recorded before Xero answers.
        self.headers_sent: list[tuple[str, str, dict]] = []

    def reconcile(self, xero_id):
        entry = self.held[xero_id]
        entry["IsReconciled" if "BankTransactionID" in entry else "FromIsReconciled"] = True

    def delete_in_xero(self, xero_id):
        self.held[xero_id]["Status"] = "DELETED"

    def _hold_transaction(self, xero_id, sent):
        self.held[xero_id] = {
            "BankTransactionID": xero_id, "Type": sent["type"], "Status": "AUTHORISED", "IsReconciled": False,
            "DateString": f"{sent['Date']}T00:00:00", "BankAccount": {"AccountID": sent["bankAccount"]["accountID"]},
            "Contact": {"ContactID": (sent.get("contact") or {}).get("contactID")},
            "CurrencyCode": sent.get("currencyCode"),
            "LineItems": [{"Description": li.get("description"), "UnitAmount": li["unitAmount"],
                           "Quantity": li.get("quantity", 1), "AccountCode": li.get("accountCode")}
                          for li in sent["lineItems"]],
        }

    def _held(self, method, path, body):
        """Xero's answer from what it holds, or None when it holds nothing at that path."""
        collection, _, xero_id = path.partition("/")
        entry = self.held.get(xero_id)
        if entry is None:
            return None
        gone = entry.get("Status") == "DELETED"
        if collection == "BankTransfers":
            if gone:
                return _Response(404, {})
            if method == "GET":
                return _Response(200, {"BankTransfers": [entry]})
            if body == {"Status": "DELETED"}:
                if entry.get("FromIsReconciled") or entry.get("ToIsReconciled"):
                    return _Response(400, {"Message": "Bank transfer is reconciled and cannot be deleted"})
                entry["Status"] = "DELETED"
                return _Response(200, {})
            return None
        if method == "GET":
            return _Response(200, {"BankTransactions": [entry]})
        if gone or entry["IsReconciled"]:
            return _Response(400, NOT_MODIFIABLE)
        sent = body["bankTransactions"][0]
        if sent.get("status") == "DELETED":
            entry["Status"] = "DELETED"
        else:
            self._hold_transaction(xero_id, sent)
        return _Response(200, {"BankTransactions": [{"BankTransactionID": xero_id}]})

    def _path(self, url):
        for base in ("https://api.xero.com/api.xro/2.0/", "https://api.xero.com/files.xro/1.0/",
                     "https://api.xero.com/"):
            if url.startswith(base):
                return url[len(base):]
        raise AssertionError(f"unexpected URL {url}")

    def _override(self, method, path):
        for (m, prefix), answer in self.answers.items():
            if m == method and path.startswith(prefix):
                if isinstance(answer, list):
                    if not answer:
                        continue
                    answer = answer.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return None

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}-{self.n}"

    def request(self, method, url, body):
        path = self._path(url)
        self.calls.append((method, path, body))
        answer = self._override(method, path)
        if answer is not None:
            return answer
        if method == "GET" and path == "connections":
            return _Response(200, [{"tenantId": ORG}])
        if method == "GET" and path == "Organisation":
            return _Response(200, {"Organisations": [{"OrganisationID": ORG, "Name": "Acme Ltd",
                                                      "BaseCurrency": "HKD"}]})
        if method == "GET" and path.startswith("Associations/"):
            files = self.attached.get(path.split("/", 1)[1])
            return _Response(200, files) if files else _Response(404, [])
        if method == "GET" and path == "Contacts":
            return _Response(200, {"Contacts": self.found})
        if method == "GET" and path.startswith("Contacts/"):
            return _Response(200, {"Contacts": [{"ContactID": path.split("/", 1)[1], "ContactStatus": "ACTIVE"}]})
        if path.startswith(("BankTransactions/", "BankTransfers/")):
            held = self._held(method, path, body)
            if held is not None:
                return held
        if path == "BankTransactions" and method == "POST":
            xero_id = self._id("btx")
            self._hold_transaction(xero_id, body["bankTransactions"][0])
            return _Response(200, {"BankTransactions": [{"BankTransactionID": xero_id}]})
        if path.startswith("BankTransactions"):
            return _Response(200, {"BankTransactions": [{"BankTransactionID": path.split("/", 1)[1] if "/" in path
                                                         else self._id("btx")}]})
        if path.startswith("BankTransfers/"):
            return _Response(200, {})
        if path == "BankTransfers":
            xero_id = self._id("btr")
            sent = body["BankTransfers"][0]
            self.held[xero_id] = {
                "BankTransferID": xero_id, "Amount": sent["Amount"], "DateString": f"{sent['Date']}T00:00:00",
                "FromBankAccount": {"AccountID": sent["FromBankAccount"]["AccountID"]},
                "ToBankAccount": {"AccountID": sent["ToBankAccount"]["AccountID"]},
                "FromIsReconciled": False, "ToIsReconciled": False,
            }
            return _Response(200, {"BankTransfers": [{"BankTransferID": xero_id}]})
        if path.startswith("Invoices"):
            return _Response(200, {"Invoices": [{"InvoiceID": path.split("/", 1)[1] if "/" in path
                                                 else self._id("inv")}]})
        if path == "Contacts":
            return _Response(200, {"Contacts": [{"ContactID": self._id("con"), "Name": body["Contacts"][0]["Name"]}]})
        if path == "Files":
            return _Response(201, {"FileId": self._id("file")})
        if path.endswith("/Associations"):
            return _Response(200, {})
        if method == "DELETE":
            return _Response(204)
        raise AssertionError(f"unhandled {method} {path}")

    def get(self, url, headers=None, params=None, timeout=None, **_):
        return self.request("GET", url, params)

    def post(self, url, data=None, json=None, files=None, headers=None, timeout=None, **_):
        body = json if json is not None else (files and list(files)) or (data and __import__("json").loads(data))
        self.headers_sent.append(("POST", self._path(url), dict(headers or {})))
        return self.request("POST", url, body)

    def put(self, url, data=None, headers=None, timeout=None, **_):
        self.headers_sent.append(("PUT", self._path(url), dict(headers or {})))
        return self.request("PUT", url, __import__("json").loads(data))

    def delete(self, url, headers=None, timeout=None, **_):
        return self.request("DELETE", url, None)

    def sent(self, method, prefix):
        return [b for m, p, b in self.calls if m == method and p.startswith(prefix)]


@pytest.fixture
def xero(monkeypatch) -> FakeXero:
    fake = FakeXero()
    for verb in ("get", "post", "put", "delete"):
        monkeypatch.setattr(requests, verb, getattr(fake, verb))
    monkeypatch.setattr(pub, "xero_token", lambda entity_id: XeroToken(access_token="tok", xero_org_id=ORG))
    monkeypatch.setattr(receipts.storage, "read_receipt", lambda key, limit: b"receipt-bytes")
    monkeypatch.setattr(steps, "BATCH_PAUSE", 0)
    return fake


@pytest.fixture
def threads(monkeypatch) -> list:
    started = []

    class Recorder:
        def __init__(self, target=None, args=(), daemon=None):
            started.append(args)

        def start(self):
            pass

    # the publish's and Upload again's own threads only: the start's Xero checks run on real threads
    # (2026-12-29)
    for module in (pub, receipt_resend):
        monkeypatch.setattr(module, "threading", SimpleNamespace(Thread=Recorder))
    return started


@pytest.fixture
def mapped(shop):
    """A company connected to Xero with all ten Petty Cash slots mapped."""
    Entity.objects.filter(id=shop.entity.id).update(xero_org_id=ORG, status="connected")
    shop.entity.refresh_from_db()

    def account(code, name, kind="BANK"):
        return AccountInfo.objects.create(entity_id=shop.entity.id, xero_account_id=f"acc-{code}", xero_code=code,
                                          name=name, type=kind, status="ACTIVE")

    def contact(xid, name):
        return XeroContactSync.objects.create(entity_id=shop.entity.id, xero_contact_id=xid, name=name)

    EntityPettycashSettings.objects.create(
        entity_id=shop.entity.id,
        pettycash_account_id=account("091", "Petty Cash").id, bank_account_id=account("090", "Deposit Bank").id,
        # cash is added from another bank than the deposit goes to (2026-12-21)
        cash_addition_bank_account_id=account("093", "Cash Withdrawal Bank").id,
        cash_sale_account_id=account("200", "Sales", "REVENUE").id,
        director_account_id=account("880", "Director", "EQUITY").id,
        discrepancy_account_id=account("420", "Cash Over Short", "EXPENSE").id,
        discrepancy_bank_account_id=account("092", "Discrepancy Bank").id,
        cash_sale_contact_id=contact("con-cash", "Cash Sale").id,
        director_contact_id=contact("con-dir", "Olive Director").id,
        discrepancy_contact_id=contact("con-disc", "Discrepancy").id,
    )
    return shop


def _report(shop, **fields) -> Report:
    values = {"opening_balance": 100, "closing_balance": 0, "completed_sections": ["submitted"]}
    values.update(fields)
    return make_report(shop.entity, D3, created_by=shop.owner.id, **values)


def _line(shop, report, item, amount, *, code="429", contact="con-sup", receipt=None):
    account = (AccountInfo.objects.filter(entity_id=shop.entity.id, xero_code=code).first()
               or AccountInfo.objects.create(entity_id=shop.entity.id, xero_account_id=f"acc-{code}", xero_code=code,
                                             name=f"Account {code}", type="EXPENSE", status="ACTIVE"))
    supplier = (XeroContactSync.objects.filter(entity_id=shop.entity.id, xero_contact_id=contact).first()
                or XeroContactSync.objects.create(entity_id=shop.entity.id, xero_contact_id=contact, name="ABC Supplies"))
    line = ReportExpense.objects.create(report_id=report.id, item=item, amount=amount, account_id=account.id,
                                        contact_id=supplier.id, description=f"{item} receipt")
    if receipt:
        attachment = Attachment.objects.create(id=uuid.uuid4(), original_name="r.png", stored_name="r.png",
                                               file_path=receipt, file_extension="png")
        ReportExpenseAttachment.objects.create(report_expense_id=line.id, attachment_id=attachment.id, sort_order=0)
    return line


def _full_day(shop):
    """A day with every step: a company withdrawal, cash sales, two receipted expenses, a deposit
    and a short count."""
    report = _report(shop, cash_addition=50, cash_addition_type="company", cashsale_total=200, expense_total=30,
                     bank_deposit=150, discrepancy_amount=-5, discrepancy_type="short",
                     discrepancy_reason="Short by 5")
    first = _line(shop, report, "Coffee", 10, receipt="r/coffee.png")
    second = _line(shop, report, "Taxi", 20, receipt="r/taxi.png")
    return report, first, second


def _publish(client, shop, report_id, user=None):
    return client.post(url(shop.entity.id, f"/reports/{report_id}/publish"), headers=headers((user or shop.owner).id))


def _status(client, shop, report_id):
    return client.get(url(shop.entity.id, f"/reports/{report_id}/publishing-status"), headers=headers(shop.owner.id))


#: ui_event rows are written with Postgres SQL into the schema: the SQLite run checks none.
PG = connection.vendor == "postgresql"


def _job_errors():
    """The publish's job_error rows in ui_event (the storm counter starts again each time)."""
    return list(UiEvent.objects.filter(event_type="job_error").values(
        "service", "job_name", "error_class", "error_code", "error_message", "entity_id", "user_id"))


@pytest.fixture(autouse=True)
def _no_storm():
    from minty_shared.django import ui_events

    ui_events.storm.reset()


def _run(shop, report, prior=None, republish_all=False):
    pub.run_publish(shop.entity.id, report.id, shop.owner.id, prior, republish_all=republish_all)
    report.refresh_from_db()
    return report


# ---- the start -------------------------------------------------------------------------------


def test_the_start_locks_the_report_and_starts_the_worker(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 202
    assert resp.json() == {"publishing_status": "publishing", "message": "Publishing to Xero. This can take a few minutes.",
                           "restored_contacts": []}
    assert Report.objects.get(id=report.id).publishing_status == "publishing"
    assert [tuple(str(a) for a in args) for args in threads] == [
        (str(mapped.entity.id), str(report.id), str(mapped.owner.id), "unpublished", "False")]
    assert ("GET", "Organisation", None) in xero.calls  # the currencies are compared first


def test_a_xero_organisation_in_another_currency_is_refused_before_anything_is_sent(client, mapped, xero, threads):
    """Minty's currency and the organisation's base currency differ (2026-11-24): nothing goes to
    Xero, and the sentence says what to change - Xero can't change its base currency."""
    xero.answers[("GET", "Organisation")] = _Response(200, {"Organisations": [
        {"OrganisationID": ORG, "Name": "Acme Ltd", "BaseCurrency": "USD"}]})
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409
    assert resp.json() == {"error": "Xero uses USD for Acme Ltd, but this entity uses HKD in Minty, so nothing was "
                                    "sent. Disconnect Xero in Settings, change the entity's currency to USD, then "
                                    "connect again."}
    assert threads == [] and Report.objects.get(id=report.id).publishing_status != "publishing"
    assert [(m, p) for m, p, _ in xero.calls if m != "GET"] == []


@pytest.mark.parametrize("answer", [requests.ConnectionError("down"), _Response(500, {"Message": "busy"}),
                                    _Response(200, {"Organisations": [{"Name": "Acme Ltd"}]})])
def test_an_organisation_xero_cant_tell_the_currency_of_still_publishes(client, mapped, xero, threads, answer):
    """The read failing only logs: every entry carries the company's currency, so Xero itself refuses
    a currency its organisation doesn't use."""
    xero.answers[("GET", "Organisation")] = answer
    report, *_ = _full_day(mapped)
    assert _publish(client, mapped, report.id).status_code == 202


def test_a_failed_publish_starts_again_knowing_it_failed(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)
    Report.objects.filter(id=report.id).update(publishing_status="failed")
    assert _publish(client, mapped, report.id).status_code == 202
    assert threads[0][3] == "failed"


def test_republish_all_is_asked_for_in_the_body(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)
    Report.objects.filter(id=report.id).update(publishing_status="failed")

    resp = client.post(url(mapped.entity.id, f"/reports/{report.id}/publish"), data=json.dumps({"all": True}),
                       content_type="application/json", headers=headers(mapped.owner.id))

    assert resp.status_code == 202
    assert threads[0][3:] == ("failed", True)


@pytest.mark.parametrize("body", [{"all": "yes"}, {"everything": True}, [True], "all"])
def test_a_publish_body_other_than_all_is_refused(client, mapped, xero, threads, body):
    report, *_ = _full_day(mapped)

    resp = client.post(url(mapped.entity.id, f"/reports/{report.id}/publish"), data=json.dumps(body),
                       content_type="application/json", headers=headers(mapped.owner.id))

    assert resp.status_code == 422 and threads == []
    assert Report.objects.get(id=report.id).publishing_status != "publishing"


def test_a_report_already_publishing_is_refused(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)
    Report.objects.filter(id=report.id).update(publishing_status="publishing")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409 and resp.json() == {"error": pub.ALREADY}
    assert threads == []


@pytest.mark.parametrize("reconnect, status, body", [
    (True, 400, {"error": pub.RECONNECT, "reconnect": True}),
    (False, 503, {"error": pub.NO_TOKEN_SERVICE}),
])
def test_no_token_is_refused_before_anything(client, mapped, xero, threads, monkeypatch, reconnect, status, body):
    def refused(entity_id):
        raise XeroTokenUnavailable(reconnect=reconnect)

    monkeypatch.setattr(pub, "xero_token", refused)
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)

    assert (resp.status_code, resp.json()) == (status, body)
    assert Report.objects.get(id=report.id).publishing_status != "publishing" and threads == []


def test_incomplete_xero_settings_are_refused(client, shop, xero, threads):
    Entity.objects.filter(id=shop.entity.id).update(xero_org_id=ORG, status="connected")
    report = _report(shop)
    resp = _publish(client, shop, report.id)
    assert resp.status_code == 400
    assert resp.json() == {
        "error": "Finish Petty Cash Settings before publishing: Main Bank Account, Deposit Bank Account, Cash "
                 "Addition Bank Account, Cash Sale Account, Cash Sales contact, Owners Account, Director / Responsible person, Discrepancy Account, "
                 "Discrepancy Bank Account, Discrepancy contact.",
        "code": "settings_incomplete",
        "missing": ["Main Bank Account", "Deposit Bank Account", "Cash Addition Bank Account", "Cash Sale Account",
                    "Cash Sales contact", "Owners Account", "Director / Responsible person", "Discrepancy Account",
                    "Discrepancy Bank Account", "Discrepancy contact"]}


def test_missing_petty_cash_contacts_are_named_and_nothing_is_sent(client, mapped, xero, threads):
    """The user, 2026-12-11: the three Petty Cash contacts are set in Petty Cash Settings; a publish
    with any of them empty is refused naming them, with a code the app opens its pop-up on."""
    EntityPettycashSettings.objects.filter(entity_id=mapped.entity.id).update(cash_sale_contact_id=None,
                                                                             director_contact_id=None)
    report = _report(mapped)

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 400
    assert resp.json() == {
        "error": "Set the Petty Cash contacts in Petty Cash Settings before publishing: Cash Sales contact, "
                 "Director / Responsible person.",
        "code": "settings_incomplete", "missing": ["Cash Sales contact", "Director / Responsible person"]}
    assert threads == [] and [c for c in xero.calls if c[0] != "GET"] == []


def test_a_draft_is_refused(client, mapped, xero, threads):
    report = _report(mapped, status="draft")
    resp = _publish(client, mapped, report.id)
    assert (resp.status_code, resp.json()) == (409, {"error": pub.DRAFT})


@pytest.mark.parametrize("code", ["497", "498", "499"])
def test_a_system_account_line_is_refused_naming_the_line_and_the_account(client, mapped, xero, threads, code):
    """Xero's system expense accounts (2026-12-24, TESTING on the demo company: Xero refuses 498 and
    takes 499) are refused before anything is sent, and the sentence says which line and account."""
    report = _report(mapped, expense_total=10)
    _line(mapped, report, "Rounding", 10, code=code)
    resp = _publish(client, mapped, report.id)
    assert (resp.status_code, resp.json()) == (400, {"error": (
        f"Expense 'Rounding receipt' is on {code} Account {code}, a Xero system account that can't take an "
        "expense. Choose another account for it, then publish again."), "code": "system_account",
        "lines": [{"expense": "Rounding receipt", "account": f"{code} Account {code}"}]})
    assert threads == [] and [c for c in xero.calls if c[0] != "GET"] == []


def test_several_system_account_lines_are_listed_one_a_line(client, mapped, xero, threads):
    report = _report(mapped, expense_total=30)
    _line(mapped, report, "Rounding", 10, code="497")
    _line(mapped, report, "FX", 10, code="499")
    _line(mapped, report, "Coffee", 10)
    resp = _publish(client, mapped, report.id)
    assert resp.status_code == 400
    assert resp.json()["error"] == (
        "These lines are on Xero system accounts, which can't take an expense:\n"
        "• Expense 'Rounding receipt' - 497 Account 497\n"
        "• Expense 'FX receipt' - 499 Account 499\n\n"
        "Choose another account for each, then publish again.")
    # the page draws them as a pop-up's list, one a line (2026-12-25: a toast lost the line breaks)
    assert resp.json()["code"] == "system_account"
    assert resp.json()["lines"] == [{"expense": "Rounding receipt", "account": "497 Account 497"},
                                    {"expense": "FX receipt", "account": "499 Account 499"}]


def test_a_disconnected_company_is_never_re_connected_and_asked_to_reconnect(client, mapped, xero, threads):
    """Connecting is accounts-api's callback's job (it checks who holds the organisation): the publish's
    re-sync may mark a company disconnected, never connected (2026-12-14)."""
    Entity.objects.filter(id=mapped.entity.id).update(status="disconnected")
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)
    assert (resp.status_code, resp.json()) == (400, {"error": pub.RECONNECT, "reconnect": True})
    assert Entity.objects.get(id=mapped.entity.id).status == "disconnected"
    assert ("GET", "connections", None) not in xero.calls
    assert Report.objects.get(id=report.id).publishing_status != "publishing" and threads == []


def test_a_disconnected_company_whose_organisation_another_company_holds_is_asked_to_reconnect(
        client, mapped, xero, threads):
    Entity.objects.filter(id=mapped.entity.id).update(status="disconnected")
    holder = make_entity(mapped.owner, name="Holder Ltd", status="connected")
    Entity.objects.filter(id=holder.id).update(xero_org_id=ORG)
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)
    assert (resp.status_code, resp.json()) == (400, {"error": pub.RECONNECT, "reconnect": True})
    assert Entity.objects.get(id=mapped.entity.id).status == "disconnected"
    assert Entity.objects.get(id=holder.id).status == "connected" and threads == []


def _limited(seconds, problem="minute"):
    """Xero's rate-limit refusal (429) and the wait it names."""
    return _Response(429, {"Title": "Rate limit"}, headers={"Retry-After": str(seconds), "X-Rate-Limit-Problem": problem})


@pytest.fixture
def slept(monkeypatch) -> list:
    from minty_shared import ratelimit

    waits = []
    monkeypatch.setattr(ratelimit, "sleep", waits.append)
    return waits


def test_a_connection_removed_on_xeros_side_is_marked_disconnected_and_asked_to_reconnect(
        client, mapped, xero, threads):
    """2026-12-21: ten companies still read `connected` after Minty was removed under Xero's Connected
    Apps; Xero answered 403 and the publish said "try again" (503). The start asks Xero's connections
    every time: the organisation gone, the company is disconnected and the person asked to reconnect.
    The start's other Xero questions are asked at the same time (2026-12-29), so they may have gone
    out - but nothing is written to Xero."""
    xero.answers[("GET", "connections")] = _Response(200, [{"tenantId": "another-org"}])
    xero.answers[("GET", "Organisation")] = _Response(403, {"Title": "Forbidden"})
    xero.answers[("GET", "Contacts")] = _Response(403, {"Title": "Forbidden"})
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)

    assert (resp.status_code, resp.json()) == (400, {"error": pub.RECONNECT, "reconnect": True})
    assert Entity.objects.get(id=mapped.entity.id).status == "disconnected"
    assert Report.objects.get(id=report.id).publishing_status != "publishing" and threads == []
    assert [(m, p) for m, p, _ in xero.calls if m != "GET"] == []  # nothing written to Xero


def test_a_connected_company_still_listed_by_xero_publishes(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)

    assert _publish(client, mapped, report.id).status_code == 202
    assert ("GET", "connections", None) in xero.calls
    assert Entity.objects.get(id=mapped.entity.id).status == "connected"


def test_xero_not_answering_its_connections_keeps_the_status_and_publishes(client, mapped, xero, threads):
    xero.answers[("GET", "connections")] = requests.ConnectionError("down")
    report, *_ = _full_day(mapped)

    assert _publish(client, mapped, report.id).status_code == 202
    assert Entity.objects.get(id=mapped.entity.id).status == "connected"


def test_a_short_rate_limit_at_the_start_is_waited_out(client, mapped, xero, threads, slept):
    xero.answers[("GET", "Contacts/")] = [_limited(2)]
    report, *_ = _full_day(mapped)

    assert _publish(client, mapped, report.id).status_code == 202
    assert slept == [2.0]


def test_a_busy_xero_at_the_start_still_starts_and_the_worker_checks_the_contacts(client, mapped, xero, threads,
                                                                                  slept):
    """28 Dec 2026 (4 companies publishing several days in a row): the next day's start was refused 503
    while the day before was still publishing - its contact check met Xero's rate limit. A person is
    waiting, so a long rate limit is still not waited out at the start, but it no longer refuses the
    start: the worker checks each contact as it sends it."""
    xero.answers[("GET", "Contacts/")] = _limited(40)
    report, *_ = _full_day(mapped)

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 202, resp.json()
    assert slept == [] and len(threads) == 1
    assert Report.objects.get(id=report.id).publishing_status == "publishing"


def _slow(xero, monkeypatch, seconds, *prefixes):
    """Xero answering the GETs under ``prefixes`` only after ``seconds`` (each call)."""
    answer = xero.request

    def request(method, url, body):
        if method == "GET" and xero._path(url).startswith(prefixes):
            time.sleep(seconds)
        return answer(method, url, body)

    monkeypatch.setattr(xero, "request", request)


def test_the_starts_xero_checks_are_asked_at_once(client, mapped, xero, threads, monkeypatch):
    """TESTING 2026-12-29: after the 2 s cap the 202 still took 2.9-4.6 s - the connection list, the
    organisation's currency and each contact were asked of Xero one after another. They are asked at
    once now (``START_CALLS_AT_ONCE``), and their answers are still read in the old order."""
    report, *_ = _full_day(mapped)
    _slow(xero, monkeypatch, 0.4, "connections", "Organisation", "Contacts/")
    asked = 2 + len({c.contact_id for c in ReportExpense.objects.filter(report_id=report.id)}) + 2

    started = time.monotonic()
    resp = _publish(client, mapped, report.id)
    took = time.monotonic() - started

    assert resp.status_code == 202, resp.json()
    assert took < 0.4 * asked * 0.6, took  # one after another it is 0.4 s a call


def test_the_start_stops_waiting_for_contact_checks_after_the_cap(client, mapped, xero, threads, monkeypatch):
    """TESTING 2026-12-29: Publish answered only after 5.6-9.9 s - each linked contact's check waited
    its turn at the shared Xero budget while the person waited on the button. The start waits for
    contact answers for at most ``CONTACT_CHECK_SECONDS``; the rest are the worker's, which checks each
    contact as it sends it."""
    report, *_ = _full_day(mapped)
    monkeypatch.setattr(pub, "CONTACT_CHECK_SECONDS", 0.3)
    _slow(xero, monkeypatch, 1.5, "Contacts/")

    started = time.monotonic()
    resp = _publish(client, mapped, report.id)
    took = time.monotonic() - started

    assert resp.status_code == 202, resp.json()
    assert took < 1.2, took
    assert len(threads) == 1


def test_an_unknown_or_another_companys_report_is_404(client, mapped, xero, threads):
    stranger = make_user("stranger@test.com")
    theirs = make_report(make_entity(stranger, name="Their Shop"), D3, created_by=stranger.id)
    for report_id in (uuid.uuid4(), theirs.id, "not-a-uuid"):
        assert _publish(client, mapped, report_id).status_code == 404
    assert xero.calls == [] and threads == []


def test_a_person_without_the_publish_right_is_403(client, mapped, xero, threads):
    cashier = make_user("cashier@test.com")
    UserEntity.objects.create(user_id=cashier.id, entity_id=mapped.entity.id, role=EntityRole.CASHIER, approved=True)
    report, *_ = _full_day(mapped)
    resp = _publish(client, mapped, report.id, user=cashier)
    assert resp.status_code == 403
    assert resp.json() == {"error": "You don't have permission to publish reports for this entity."}
    assert xero.calls == [] and threads == []


# ---- the worker: a whole day -----------------------------------------------------------------


def test_a_whole_day_goes_into_xero_and_the_report_reads_published(mapped, xero):
    report, first, second = _full_day(mapped)
    Report.objects.filter(id=report.id).update(publishing_status="publishing")

    report = _run(mapped, report)

    assert (report.publishing_status, report.status, report.xero_integrated) == ("completed", "published", True)
    assert report.published_at is not None
    assert list(ReportHistory.objects.filter(report_id=report.id).values_list("action", "user_id")) == [
        ("published", mapped.owner.id)]

    withdrawal, deposit = xero.sent("POST", "BankTransfers")
    # a company cash addition comes from the cash addition bank; the deposit goes to the deposit bank
    assert withdrawal == {"BankTransfers": [{
        "FromBankAccount": {"AccountID": "acc-093", "CurrencyCode": "HKD"},
        "ToBankAccount": {"AccountID": "acc-091", "CurrencyCode": "HKD"},
        "Date": D3.isoformat(), "Amount": 50.0, "Reference": f"MT{D3:%Y%m%d}Withdrawal"}]}
    assert deposit["BankTransfers"][0]["Reference"] == f"MT{D3:%Y%m%d}Deposit"
    assert (deposit["BankTransfers"][0]["FromBankAccount"]["AccountID"], deposit["BankTransfers"][0]["Amount"]) == (
        "acc-091", 150.0)
    assert deposit["BankTransfers"][0]["ToBankAccount"]["AccountID"] == "acc-090"

    invoice, = xero.sent("PUT", "Invoices")
    assert invoice["Invoices"][0]["Contact"] == {"ContactID": "con-cash"}
    assert invoice["Invoices"][0]["CurrencyCode"] == "HKD"
    assert invoice["Invoices"][0]["LineItems"] == [{"Description": f"MT{D3:%Y%m%d}Cash Sales", "Quantity": 1,
                                                    "UnitAmount": 200.0, "AccountCode": "200", "TaxType": "NONE",
                                                    "LineAmount": 200.0}]

    # Each expense line's description in Xero is what the person typed, not the account name.
    by_item = {b["bankTransactions"][0]["lineItems"][0]["description"]: b for b in xero.sent("POST", "BankTransactions")}
    coffee, taxi, short = by_item["Coffee receipt"], by_item["Taxi receipt"], by_item["Short by 5"]
    assert coffee["bankTransactions"][0] == {
        "type": "SPEND", "Date": D3.isoformat(), "bankAccount": {"accountID": "acc-091"},
        "Reference": f"MT{D3:%Y%m%d}Expense", "contact": {"contactID": "con-sup"}, "currencyCode": "HKD",
        "lineItems": [{"description": "Coffee receipt", "unitAmount": 10.0, "accountCode": "429", "taxType": "NONE"}]}
    assert taxi["bankTransactions"][0]["lineItems"][0]["unitAmount"] == 20.0
    assert short["bankTransactions"][0]["type"] == "SPEND"
    assert short["bankTransactions"][0]["currencyCode"] == "HKD"
    assert short["bankTransactions"][0]["Reference"] == f"MT{D3:%Y%m%d}Discrepancy"
    assert short["bankTransactions"][0]["lineItems"] == [{"description": "Short by 5", "unitAmount": 5.0,
                                                           "accountCode": "420", "taxType": "NONE"}]
    record = publish_record.load_record(report.id)
    record_ids = record["objects"]
    assert set(record["objects"]) == {"withdrawal_from", "invoices", "expenses", "deposit", "discrepancy"}
    assert set(record["objects"]["expenses"]) == {str(first.id), str(second.id)}
    assert record["org"] == ORG
    # Each line's receipt, named after its description (``safe_stem``, as Flask names it), on its own transaction.
    assert sorted(b[0] for m, p, b in xero.calls if (m, p) == ("POST", "Files")) == ["COFFEE_RECEIPT.png",
                                                                                    "TAXI_RECEIPT.png"]
    assert sorted(b["ObjectId"] for m, p, b in xero.calls if m == "POST" and p.endswith("/Associations")) == sorted(
        [record_ids["expenses"][str(first.id)]["id"], record_ids["expenses"][str(second.id)]["id"]])


@pytest.mark.parametrize("description", ["", None, "   ", "No description", "-"])
def test_a_line_with_no_description_goes_into_xero_under_its_account_name(mapped, xero, description):
    """Its account's name NOW (the user's rule, 2026-11-24): renamed since the line was saved, the new one."""
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Staff Meals", 10)
    AccountInfo.objects.filter(id=line.account_id).update(name="Staff Welfare")
    ReportExpense.objects.filter(id=line.id).update(description=description)
    Report.objects.filter(id=report.id).update(publishing_status="publishing")

    _run(mapped, report)

    sent, = xero.sent("POST", "BankTransactions")
    assert sent["bankTransactions"][0]["lineItems"][0]["description"] == "Staff Welfare"


def test_an_over_count_receives_and_a_personal_withdrawal_names_the_director(mapped, xero):
    report = _report(mapped, cash_addition=40, cash_addition_type="personal", discrepancy_amount=3,
                     discrepancy_type="over", discrepancy_reason="Over by 3")

    _run(mapped, report)

    personal, over = xero.sent("POST", "BankTransactions")
    assert personal["bankTransactions"][0]["type"] == "RECEIVE"
    assert personal["bankTransactions"][0]["contact"] == {"contactID": "con-dir"}
    assert personal["bankTransactions"][0]["lineItems"] == [{"description": "Amount due to Olive Director",
                                                              "quantity": 1, "unitAmount": 40.0,
                                                              "accountCode": "880", "taxType": "NONE"}]
    assert over["bankTransactions"][0]["type"] == "RECEIVE"


def test_the_transfers_are_in_the_companys_currency(mapped, xero):
    sgd = CurrencyInfo.objects.create(id=uuid.uuid4(), currency_code="SGD", currency_name="SGD", symbol="$",
                                      decimal_places=2)
    Entity.objects.filter(id=mapped.entity.id).update(currency_id=sgd.id)
    report = _run(mapped, _report(mapped, bank_deposit=150))
    assert xero.sent("POST", "BankTransfers")[0]["BankTransfers"][0]["ToBankAccount"]["CurrencyCode"] == "SGD"
    assert report.publishing_status == "completed"


def test_every_entry_is_in_the_companys_currency(mapped, xero):
    """Expenses, the counted difference and cash sales name the currency too (2026-11-24): without
    it Xero books the amount in the bank account's or the organisation's own currency, silently."""
    sgd = CurrencyInfo.objects.create(id=uuid.uuid4(), currency_code="SGD", currency_name="SGD", symbol="$",
                                      decimal_places=2)
    Entity.objects.filter(id=mapped.entity.id).update(currency_id=sgd.id)
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    assert {b["bankTransactions"][0]["currencyCode"] for b in xero.sent("POST", "BankTransactions")} == {"SGD"}
    assert [b["Invoices"][0]["CurrencyCode"] for b in xero.sent("PUT", "Invoices")] == ["SGD"]


def test_no_currency_fails_the_transfers_with_a_reason_never_a_silent_hkd(mapped, xero):
    Entity.objects.filter(id=mapped.entity.id).update(currency_id=None)
    report = _run(mapped, _report(mapped, bank_deposit=150))
    assert report.publishing_status == "failed" and xero.sent("POST", "BankTransfers") == []
    failure = ReportHistory.objects.get(report_id=report.id, action="publish_failed")
    assert [i["text"] for i in json.loads(failure.new_value)] == ["Deposit 150.00 — the entity's currency is not chosen"]


def test_no_currency_sends_no_expense_or_sales_either(mapped, xero):
    Entity.objects.filter(id=mapped.entity.id).update(currency_id=None)
    report = _report(mapped, cashsale_total=200, expense_total=10)
    _line(mapped, report, "Coffee", 10)
    report = _run(mapped, report)
    assert report.publishing_status == "failed"
    assert xero.sent("POST", "BankTransactions") == [] and xero.sent("PUT", "Invoices") == []
    failure = ReportHistory.objects.get(report_id=report.id, action="publish_failed")
    texts = [i["text"] for i in json.loads(failure.new_value)]
    assert len(texts) == 2 and all(t.endswith("the entity's currency is not chosen") for t in texts)


def _currency_refusal(message="The currency code HKD is not valid for bank account 33333"):
    return _Response(400, {"Elements": [{"ValidationErrors": [{"Message": message}]}]})


def _failure_texts(report):
    failure = ReportHistory.objects.get(report_id=report.id, action="publish_failed")
    return [i["text"] for i in json.loads(failure.new_value)]


def test_a_currency_refusal_when_xero_uses_the_entitys_currency_names_the_bank_account(mapped, xero):
    """2026-12-22: the organisation already uses the entity's currency (the start compared them), so a
    currency refusal is a mapped bank account in another currency - not "change the entity's currency"."""
    from petty_cash.xero.errors import XERO_ACCOUNT_CURRENCY

    xero.answers[("POST", "BankTransfers")] = _currency_refusal()
    report = _run(mapped, _report(mapped, bank_deposit=150))
    assert report.publishing_status == "failed"
    assert _failure_texts(report) == [f"Deposit HKD\u00a0150.00 — {XERO_ACCOUNT_CURRENCY.format(currency='HKD')}"]


@pytest.mark.parametrize("organisation", [
    _Response(200, {"Organisations": [{"OrganisationID": ORG, "Name": "Acme Ltd", "BaseCurrency": "USD"}]}),
    _Response(200, {"Organisations": [{"OrganisationID": ORG, "Name": "Acme Ltd"}]}),
    _Response(503, {}),
])
def test_a_currency_refusal_keeps_change_the_entitys_currency_unless_xero_matches(mapped, xero, organisation):
    """Another base currency, or none Xero will tell: the sentence stays the entity's currency one."""
    from petty_cash.xero.errors import XERO_CURRENCY

    xero.answers[("POST", "BankTransfers")] = _currency_refusal("Organisation is not subscribed to currency HKD")
    xero.answers[("GET", "Organisation")] = organisation
    report = _run(mapped, _report(mapped, bank_deposit=150))
    assert _failure_texts(report) == [f"Deposit HKD\u00a0150.00 — {XERO_CURRENCY}"]


def test_a_clean_run_never_reads_the_organisations_currency(mapped, xero):
    report, *_ = _full_day(mapped)
    assert _run(mapped, report).publishing_status == "completed"
    assert [c for c in xero.calls if c[1] == "Organisation"] == []


def test_the_organisations_currency_is_read_once_per_run(mapped, xero):
    from petty_cash.xero.errors import XERO_ACCOUNT_CURRENCY

    xero.answers[("POST", "BankTransfers")] = _currency_refusal()
    xero.answers[("POST", "BankTransactions")] = _currency_refusal()
    report, *_ = _full_day(mapped)
    report = _run(mapped, report)
    texts = _failure_texts(report)
    assert len(texts) > 1 and all(t.endswith(XERO_ACCOUNT_CURRENCY.format(currency="HKD")) for t in texts)
    assert len([c for c in xero.calls if c[1] == "Organisation"]) == 1


# ---- failures --------------------------------------------------------------------------------


def test_a_refused_line_fails_the_publish_with_its_reason_and_the_rest_is_recorded(mapped, xero):
    report, first, second = _full_day(mapped)
    calls = {"n": 0}

    def second_refused(method, url, body, real=xero.request):
        path = xero._path(url)
        if path == "BankTransactions" and body["bankTransactions"][0]["lineItems"][0]["description"] == "Taxi receipt":
            xero.calls.append((method, path, body))
            calls["n"] += 1
            return _Response(400, {"Elements": [{"ValidationErrors": [{"Message": "The contact is archived"}]}]})
        return real(method, url, body)

    xero.request = second_refused
    report = _run(mapped, report)

    assert (report.publishing_status, report.xero_integrated) == ("failed", False)
    items = json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value)
    # the line's account as the chart names it now (the user's rule, 2026-11-24), not its saved item
    # the contact named, as the start's pop-up names it (TESTING 2026-12-29: the account alone didn't say which)
    assert items == [{"text": f"Expense 'Account 429' HKD\u00a020.00 — {ARCHIVED_IN_XERO.format(name='ABC Supplies')}",
                      "scope": "expense",
                      "expense_id": str(second.id), "deps": [], "failed_contact_id": "con-sup",
                      "module": "expenses", "sent_account_code": "429", "xero_status": 400}]
    assert set(publish_record.load_record(report.id)["objects"]["expenses"]) == {str(first.id)}
    # A job_error row with counts and the kind of Xero's answer only (2026-12-29): the reason names a
    # contact and stays in the history, with Xero's status.
    assert not PG or _job_errors() == [{"service": "petty-cash-api", "job_name": "xero_publish_report",
                              "error_class": "PublishIncomplete", "error_code": "XERO_PUBLISH_FAILED",
                              "error_message": "<n> failed: refused, <n> published", "entity_id": mapped.entity.id,
                              "user_id": mapped.owner.id}]


def _sync_status(report):
    return XeroReportSync.objects.filter(report_id=report.id).values_list("sync_status", flat=True).first()


def test_the_sync_row_says_failed_after_a_failed_run_and_completed_after_a_full_one(mapped, xero, monkeypatch):
    """``xero_report_sync.sync_status`` follows the run's end, as ``publishing_status`` does (TESTING,
    2026-12-24: it stayed "completed" for a failed report, and a later run failing outright left it)."""
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    assert _sync_status(report) == "completed"

    token, down = pub.xero_token, {"yes": True}

    def refused(entity_id):
        if down["yes"]:
            raise XeroTokenUnavailable(reconnect=True)
        return token(entity_id)

    monkeypatch.setattr(pub, "xero_token", refused)
    assert _run(mapped, report, prior="completed").publishing_status == "failed"
    assert _sync_status(report) == "failed"

    down["yes"] = False
    assert _run(mapped, report, prior="failed", republish_all=True).publishing_status == "completed"
    assert _sync_status(report) == "completed"


def test_a_report_never_in_xero_gets_no_sync_row_from_a_failed_run(mapped, xero, monkeypatch):
    def refused(entity_id):
        raise XeroTokenUnavailable(reconnect=False)

    monkeypatch.setattr(pub, "xero_token", refused)
    report = _run(mapped, _report(mapped, bank_deposit=10))
    assert report.publishing_status == "failed"
    assert not XeroReportSync.objects.filter(report_id=report.id).exists()


def test_a_selective_re_publish_retries_only_what_failed(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)  # everything in Xero
    ReportHistory.objects.create(report_id=report.id, action="publish_failed", new_value=json.dumps(
        [{"text": "Expense 'Taxi' — x", "scope": "expense", "expense_id": str(second.id), "module": "expenses"}]))
    xero.calls.clear()

    _run(mapped, report, prior="failed")

    assert [b["bankTransactions"][0]["lineItems"][0]["description"] for b in xero.sent("POST", "BankTransactions")] == [
        "Taxi receipt"]
    assert xero.sent("PUT", "Invoices") == [] and xero.sent("POST", "BankTransfers") == []


def _retry_only_second(report, second):
    """The last run failed on ``second`` only; dated earlier, so the retry's own row is the latest."""
    ReportHistory.objects.create(report_id=report.id, action="publish_failed", new_value=json.dumps(
        [{"text": "Expense 'Taxi' — x", "scope": "expense", "expense_id": str(second.id), "module": "expenses"}]),
        created_at=datetime.now(UTC) - timedelta(minutes=1))


def test_a_selective_re_publish_finds_an_unchanged_line_deleted_in_xero(mapped, xero):
    """The retry after a failed run sends only what failed, and used never to look at the rest: a line
    deleted in Xero but unchanged in Minty went unseen and the report read published (Retest 1,
    2026-12-24). It now reads what this report recorded and didn't send: a deleted one fails as a
    full republish says it, and nothing is made again behind the person's back."""
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"]
    xero.delete_in_xero(old)
    _retry_only_second(report, second)
    xero.calls.clear()

    report = _run(mapped, report, prior="failed")

    assert report.publishing_status == "failed"
    (item,) = _failure_items(report)
    assert item["text"] == f"Expense 'Account 429' HKD\u00a010.00 — {XERO_DELETED}"
    assert (item["cause"], item["expense_id"]) == ("deleted", str(first.id))
    assert _created_transactions(xero) == []
    assert publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"] == old
    # the failed line was still sent; the unchanged one only read
    assert [b["bankTransactions"][0]["lineItems"][0]["description"] for b in xero.sent("POST", "BankTransactions")] == [
        "Taxi receipt"]
    assert ("GET", f"BankTransactions/{old}", None) in xero.calls


def test_a_selective_re_publish_finds_a_deposit_gone_from_xero(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    deposit = publish_record.recorded_entry(publish_record.load_record(report.id), "deposit")["id"]
    xero.delete_in_xero(deposit)
    _retry_only_second(report, second)
    xero.calls.clear()

    report = _run(mapped, report, prior="failed")

    assert report.publishing_status == "failed"
    (item,) = _failure_items(report)
    assert item["text"] == f"Deposit HKD\u00a0150.00 — {XERO_DELETED}"
    assert (item["cause"], item["module"]) == ("deleted", "deposit")
    assert xero.sent("POST", "BankTransfers") == []  # not made again: that is Republish all


def test_a_selective_re_publish_with_nothing_gone_completes_and_sends_only_what_failed(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    _retry_only_second(report, second)
    xero.calls.clear()

    report = _run(mapped, report, prior="failed")

    assert report.publishing_status == "completed"
    assert len(xero.sent("POST", "BankTransactions")) == 1
    assert xero.sent("PUT", "Invoices") == [] and xero.sent("POST", "BankTransfers") == []


def test_a_rejected_token_stops_the_run_with_one_reason(mapped, xero):
    report, *_ = _full_day(mapped)
    xero.answers[("POST", "BankTransfers")] = _Response(401, {"Title": "Unauthorized"})

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    items = json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value)
    assert [i["text"] for i in items] == ["Xero connection has expired"]
    assert xero.sent("PUT", "Invoices") == []  # stopped after the withdrawal


@pytest.mark.parametrize("reconnect, reason", [(True, "Xero connection has expired"),
                                               (False, "could not reach Xero, please try again")])
def test_a_worker_with_no_token_fails_with_a_reason(mapped, xero, monkeypatch, reconnect, reason):
    def refused(entity_id):
        raise XeroTokenUnavailable(reconnect=reconnect)

    monkeypatch.setattr(pub, "xero_token", refused)
    report = _run(mapped, _report(mapped, bank_deposit=10))
    assert report.publishing_status == "failed"
    assert json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value) == [
        {"text": reason}]
    if PG:
        (row,) = _job_errors()
        assert (row["error_class"], row["error_code"]) == (
            "XeroTokenUnavailable", "XERO_RECONNECT" if reconnect else "XERO_UNREACHABLE")


def test_a_crash_never_leaves_the_report_publishing(mapped, xero, monkeypatch):
    report = _report(mapped, bank_deposit=10, publishing_status="publishing")
    monkeypatch.setattr(pub, "publish_report", lambda *a, **k: 1 / 0)
    assert _run(mapped, report).publishing_status == "failed"
    if PG:
        (row,) = _job_errors()
        assert (row["job_name"], row["error_class"], row["entity_id"]) == (
            "xero_publish_report", "ZeroDivisionError", mapped.entity.id)


def test_a_whole_publish_writes_no_job_error(mapped, xero):
    report, *_ = _full_day(mapped)
    assert _run(mapped, report).publishing_status == "completed"
    assert _job_errors() == []


# ---- republishing ----------------------------------------------------------------------------


def test_a_republish_updates_what_this_report_made_instead_of_duplicating(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    before = publish_record.load_record(report.id)["objects"]
    xero.calls.clear()

    _run(mapped, report)

    paths = [p for m, p, _ in xero.calls if m in ("POST", "PUT") and not p.startswith(("Files", "Contacts"))]
    assert f"BankTransactions/{before['expenses'][str(first.id)]['id']}" in paths
    assert f"Invoices/{before['invoices']['id']}" in paths and ("PUT", "Invoices") not in [(m, p) for m, p, _ in xero.calls]
    # A transfer Xero holds as it is (2026-12-24) is left alone: read, never deleted and made again.
    assert ("GET", f"BankTransfers/{before['deposit']['id']}") in [(m, p) for m, p, _ in xero.calls]
    assert xero.sent("POST", "BankTransfers") == []
    assert publish_record.load_record(report.id)["objects"]["deposit"]["id"] == before["deposit"]["id"]


def test_a_changed_transfer_is_deleted_then_made_again(mapped, xero):
    """Xero has no update for a transfer: a changed one is deleted, and forgotten only once Xero
    deleted it, then made again."""
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["deposit"]["id"]
    Report.objects.filter(id=report.id).update(bank_deposit=140)
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert xero.sent("POST", f"BankTransfers/{old}") == [{"Status": "DELETED"}]
    assert [b["BankTransfers"][0]["Amount"] for b in xero.sent("POST", "BankTransfers") if "BankTransfers" in b] == [
        140.0]
    assert publish_record.load_record(report.id)["objects"]["deposit"]["id"] != old


NOT_MODIFIABLE = {"Elements": [{"ValidationErrors": [
    {"Message": "Bank Transaction not of valid status for modification"}]}],
    "Message": "A validation exception occurred"}


def _failure_items(report):
    return json.loads(ReportHistory.objects.filter(
        report_id=report.id, action="publish_failed").latest("created_at").new_value)


def _created_transactions(xero):
    return [b for b in xero.sent("POST", "BankTransactions") if "bankTransactionID" not in b["bankTransactions"][0]]


def _created_transfers(xero):
    return [b for m, p, b in xero.calls if m == "POST" and p == "BankTransfers"]


def test_a_reconciled_transaction_minty_has_not_changed_counts_as_published(mapped, xero):
    """Dine at Venus 2, 2026-12-23: only a cash count was added, yet the 3 reconciled expenses failed
    every republish. Xero's copy matches what Minty would send, so it is in Xero already (the user,
    2026-12-24)."""
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    objects = publish_record.load_record(report.id)["objects"]
    old = objects["expenses"][str(first.id)]["id"]
    xero.reconcile(old)
    xero.reconcile(objects["deposit"]["id"])
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"] == old
    assert _created_transactions(xero) == [] and _created_transfers(xero) == []


def test_a_reconciled_transaction_minty_changed_fails_saying_unreconcile_it(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"]
    xero.reconcile(old)
    ReportExpense.objects.filter(id=first.id).update(amount=12)
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    (item,) = _failure_items(report)
    assert item["text"] == f"Expense 'Account 429' HKD\u00a012.00 — {XERO_RECONCILED}"
    assert (item["expense_id"], item["cause"]) == (str(first.id), "reconciled")
    assert publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"] == old
    assert _created_transactions(xero) == []


def _refusal_logs(caplog, level):
    return [r for r in caplog.records if r.levelno == level and "Xero refused a bank transaction" in r.getMessage()]


def test_a_refused_update_xero_already_holds_as_minty_has_it_logs_no_error(mapped, xero, caplog):
    """dev 2026-12-24 (report 563bafe6): five "Xero refused a bank transaction" ERRORs a publish, yet
    the summary counted them ok - the read-back found each in Xero as Minty has it. A refusal the
    read-back settles is not an error: INFO before the read, the outcome after it."""
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    xero.reconcile(publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"])
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="petty-cash-api"):
        report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert _refusal_logs(caplog, logging.ERROR) == []
    assert any("left alone" in r.getMessage() for r in caplog.records)


def test_a_refused_update_that_fails_the_line_logs_one_error_after_the_read(mapped, xero, caplog):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    xero.reconcile(publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"])
    ReportExpense.objects.filter(id=first.id).update(amount=12)
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="petty-cash-api"):
        report = _run(mapped, report)

    assert report.publishing_status == "failed"
    (error,) = _refusal_logs(caplog, logging.ERROR)
    reads = [i for i, r in enumerate(caplog.records) if "reading what Xero holds" in r.getMessage()]
    assert reads and reads[0] < caplog.records.index(error)


def test_a_refused_new_transaction_still_logs_an_error(mapped, xero, caplog):
    report, first, second = _full_day(mapped)

    def refused(method, url, body, real=xero.request):
        if xero._path(url) == "BankTransactions" and body["bankTransactions"][0]["lineItems"][0][
                "description"] == "Taxi receipt":
            return _Response(400, {"Elements": [{"ValidationErrors": [{"Message": "The contact is archived"}]}]})
        return real(method, url, body)

    xero.request = refused
    with caplog.at_level(logging.INFO, logger="petty-cash-api"):
        report = _run(mapped, report)

    assert report.publishing_status == "failed"
    assert len(_refusal_logs(caplog, logging.ERROR)) == 1


@pytest.mark.parametrize("gone", ["deleted", "voided", "404"])
def test_a_transaction_deleted_in_xero_asks_first_and_republish_all_makes_it_again(mapped, xero, gone):
    """A transaction deleted (or voided, or gone) in Xero is not made again behind the person's back
    (the user, 2026-12-24; 376f3c2 made it again on any republish): the line fails "deleted in Xero"
    and the record keeps its id; Republish all makes it again, with its receipt, once."""
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"]
    if gone == "404":
        xero.answers[("GET", f"BankTransactions/{old}")] = _Response(404, {})
    xero.delete_in_xero(old)
    if gone == "voided":
        xero.held[old]["Status"] = "VOIDED"
        xero.answers[("POST", f"BankTransactions/{old}")] = _Response(400, NOT_MODIFIABLE)
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    (item,) = _failure_items(report)
    assert item["text"] == f"Expense 'Account 429' HKD\u00a010.00 — {XERO_DELETED}"
    assert item["cause"] == "deleted"
    assert _created_transactions(xero) == []
    assert publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"] == old

    for _ in range(2):  # Republish all, pressed twice: one new transaction, never two
        report = _run(mapped, report, prior="failed", republish_all=True)

    assert report.publishing_status == "completed"
    assert len(_created_transactions(xero)) == 1
    new = publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"]
    assert new != old
    assert any(p.startswith("Files") for m, p, _ in xero.calls if m == "POST")  # its receipt goes too


def test_a_transaction_xero_still_has_but_will_not_change_says_so_in_mintys_words(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"]
    ReportExpense.objects.filter(id=first.id).update(amount=12)
    xero.answers[("POST", f"BankTransactions/{old}")] = [_Response(400, NOT_MODIFIABLE)]

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    texts = [i["text"] for i in _failure_items(report)]
    assert len(texts) == 1 and "not of valid status" not in texts[0]
    assert texts[0].endswith(XERO_NOT_CHANGEABLE)
    assert publish_record.load_record(report.id)["objects"]["expenses"][str(first.id)]["id"] == old


def test_a_reconciled_transfer_minty_changed_is_kept_and_never_duplicated(mapped, xero):
    """Before 2026-12-24 the recorded transfer was forgotten even when Xero refused to delete it
    (reconciled), so the next republish made a second one."""
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["deposit"]["id"]
    xero.reconcile(old)
    Report.objects.filter(id=report.id).update(bank_deposit=140)
    xero.calls.clear()

    for republish_all in (False, True, True):
        report = _run(mapped, report, prior="failed", republish_all=republish_all)
        assert report.publishing_status == "failed"
        items = [i for i in _failure_items(report) if i.get("module") == "deposit"]
        assert [i["text"] for i in items] == [f"Deposit HKD\u00a0140.00 — {XERO_RECONCILED}"]
        assert publish_record.load_record(report.id)["objects"]["deposit"]["id"] == old

    assert xero.sent("POST", f"BankTransfers/{old}") == []  # never asked to delete a reconciled one
    assert _created_transfers(xero) == []  # never a second


def test_a_transfer_deleted_in_xero_asks_first_and_republish_all_makes_it_once(mapped, xero):
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["deposit"]["id"]
    xero.delete_in_xero(old)
    xero.calls.clear()

    report = _run(mapped, report)
    assert report.publishing_status == "failed"
    assert [i["text"] for i in _failure_items(report)] == [f"Deposit HKD\u00a0150.00 — {XERO_DELETED}"]
    assert _created_transfers(xero) == []

    for _ in range(2):
        report = _run(mapped, report, prior="failed", republish_all=True)

    assert report.publishing_status == "completed"
    assert len(_created_transfers(xero)) == 1
    assert publish_record.load_record(report.id)["objects"]["deposit"]["id"] != old


def test_xero_not_answering_a_transfer_read_keeps_the_record(mapped, xero):
    report, *_ = _full_day(mapped)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["deposit"]["id"]
    xero.answers[("GET", f"BankTransfers/{old}")] = requests.ConnectionError("down")
    xero.calls.clear()

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    assert [i["text"] for i in _failure_items(report)] == ["Deposit HKD\u00a0150.00 — could not reach Xero, please try again"]
    assert publish_record.load_record(report.id)["objects"]["deposit"]["id"] == old
    assert _created_transfers(xero) == []


def test_xeros_refusal_is_one_log_line_and_the_run_counts_entries(mapped, xero, caplog):
    """TESTING 2026-12-29: one refusal's ERROR carried Xero's pretty-printed JSON over about 20 lines
    (one line a record, 2026-10-22); and the end's WARNING said "12 ok, 1 failed" beside "11/12 expense
    line(s)" - it counts every entry, not lines."""
    report = _report(mapped, expense_total=30)
    _line(mapped, report, "Coffee", 10)
    _line(mapped, report, "Tea", 20)
    pretty = '{\n  "Elements": [\n    {\n      "ValidationErrors": [\n        {"Message": "The contact is archived"}\n      ]\n    }\n  ]\n}'
    xero.answers[("POST", "BankTransactions")] = [_Response(400, {}, text=pretty)]

    with caplog.at_level(logging.INFO):
        _run(mapped, report)

    refused = [r.getMessage() for r in caplog.records if "Xero refused a bank transaction" in r.getMessage()]
    assert refused and all("\n" not in m for m in refused)
    assert '"Elements": [ { "ValidationErrors"' in refused[0]
    ended = [r.getMessage() for r in caplog.records if "partly published" in r.getMessage()]
    assert ended and "1 entry in Xero, 1 failed" in ended[0]


def test_the_cash_sales_invoice_refused_for_an_archived_contact_names_it(mapped, xero):
    """TESTING 2026-12-29: a refusal for an archived contact names the contact, the cash sales one too."""
    report = _report(mapped, cashsale_total=200)
    xero.answers[("PUT", "Invoices")] = _Response(400, {"Message": "The contact is archived"})

    report = _run(mapped, report)

    texts = [i["text"] for i in _failure_items(report)]
    assert len(texts) == 1 and texts[0].endswith(ARCHIVED_IN_XERO.format(name="Cash Sale")), texts


def test_two_lines_on_the_same_account_failing_are_two_reasons(mapped, xero):
    report = _report(mapped, expense_total=30)
    _line(mapped, report, "Coffee", 10)
    _line(mapped, report, "Tea", 20)
    xero.answers[("POST", "BankTransactions")] = _Response(400, {"Message": "The contact is archived"})

    report = _run(mapped, report)

    assert sorted(i["text"] for i in _failure_items(report)) == [  # the lines go in id order
        f"Expense 'Account 429' HKD\u00a010.00 — {ARCHIVED_IN_XERO.format(name='ABC Supplies')}",
        f"Expense 'Account 429' HKD\u00a020.00 — {ARCHIVED_IN_XERO.format(name='ABC Supplies')}"]


def test_republish_all_sends_everything_not_only_what_failed(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    ReportHistory.objects.create(report_id=report.id, action="publish_failed", new_value=json.dumps(
        [{"text": "Expense 'Taxi' — x", "scope": "expense", "expense_id": str(second.id), "module": "expenses"}]))
    xero.calls.clear()

    _run(mapped, report, prior="failed", republish_all=True)

    assert len(xero.sent("POST", "BankTransactions/")) == 3  # both lines and the discrepancy
    assert xero.sent("POST", "Invoices/") != []


def test_a_record_from_another_xero_organisation_is_ignored(mapped, xero):
    report = _report(mapped, cashsale_total=200)
    publish_record.record_object(report.id, "old-org", "invoices", "inv-old", object_type="INVOICE")
    _run(mapped, report)
    assert len(xero.sent("PUT", "Invoices")) == 1 and xero.sent("POST", "Invoices/inv-old") == []


def test_what_no_longer_applies_comes_out_of_xero(mapped, xero):
    report, first, second = _full_day(mapped)
    _run(mapped, report)
    before = publish_record.load_record(report.id)["objects"]
    taxi = before["expenses"][str(second.id)]["id"]
    second.delete()
    Report.objects.filter(id=report.id).update(bank_deposit=0, expense_total=10)
    xero.calls.clear()

    _run(mapped, report)

    assert xero.sent("POST", f"BankTransactions/{taxi}") == [
        {"bankTransactions": [{"bankTransactionID": taxi, "status": "DELETED"}]}]
    assert xero.sent("POST", f"BankTransfers/{before['deposit']['id']}") == [{"Status": "DELETED"}]
    after = publish_record.load_record(report.id)["objects"]
    assert "deposit" not in after and set(after["expenses"]) == {str(first.id)}


# ---- receipts and contacts -------------------------------------------------------------------


def test_an_unchanged_receipt_is_left_alone_and_a_changed_one_replaced_after(mapped, xero):
    report = _report(mapped, expense_total=10)
    _line(mapped, report, "Coffee", 10, receipt="r/coffee.png")
    _run(mapped, report)
    transaction_id = next(iter(publish_record.load_record(report.id)["objects"]["expenses"].values()))["id"]
    xero.attached[transaction_id] = [{"FileId": "file-old", "Name": "COFFEE_RECEIPT.png", "Size": len(b"receipt-bytes")}]
    xero.calls.clear()

    _run(mapped, report)
    assert [p for m, p, _ in xero.calls if m == "POST" and p.startswith("Files")] == []  # unchanged: nothing sent

    xero.attached[transaction_id] = [{"FileId": "file-old", "Name": "COFFEE_RECEIPT.png", "Size": 1}]
    xero.calls.clear()
    _run(mapped, report)
    order = [(m, p) for m, p, _ in xero.calls if p.startswith("Files")]
    assert order[0] == ("POST", "Files") and order[-1] == ("DELETE", "Files/file-old")


def _uploaded_names(xero) -> list[str]:
    return [name for m, p, body in xero.calls if m == "POST" and p == "Files" for name in body]


def test_every_receipt_of_a_line_goes_to_xero_and_keeps_its_own_file_id(mapped, xero):
    """Payment Request's rule (the user, 2026-12-29: "Every receipt, like PR"; until then only the first
    receipt was sent, Flask's): each receipt of a line in its own name slot, each row keeping Xero's id
    for its own file (``report_expense_attachment.xero_attachment_id``). A republish leaves the
    unchanged files alone and replaces only the changed one, deleting its old file after."""
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10, receipt="r/coffee.png")
    for n, sort in ((2, 5), (3, 7)):
        extra = Attachment.objects.create(id=uuid.uuid4(), original_name=f"r{n}.png", stored_name=f"r{n}.png",
                                          file_path=f"r/coffee-{n}.png", file_extension="png")
        ReportExpenseAttachment.objects.create(report_expense_id=line.id, attachment_id=extra.id, sort_order=sort)
    names = ["COFFEE_RECEIPT.png", "COFFEE_RECEIPT_2.png", "COFFEE_RECEIPT_3.png"]

    def ids():
        return list(ReportExpenseAttachment.objects.filter(report_expense_id=line.id).order_by("sort_order")
                    .values_list("xero_attachment_id", flat=True))

    report = _run(mapped, report)
    assert report.publishing_status == "completed"
    assert _uploaded_names(xero) == names
    first = ids()
    assert all(i.startswith("file") for i in first) and len(set(first)) == 3

    transaction_id = next(iter(publish_record.load_record(report.id)["objects"]["expenses"].values()))["id"]
    size = len(b"receipt-bytes")
    xero.attached[transaction_id] = [{"FileId": f, "Name": n, "Size": size} for f, n in zip(first, names, strict=True)]
    xero.calls.clear()
    _run(mapped, report)
    assert _uploaded_names(xero) == [] and ids() == first

    xero.attached[transaction_id][1]["Size"] = 1  # the second receipt changed
    xero.calls.clear()
    _run(mapped, report)
    assert _uploaded_names(xero) == ["COFFEE_RECEIPT_2.png"]
    now = ids()
    assert (now[0], now[2]) == (first[0], first[2]) and now[1] not in ("", first[1])
    assert [p for m, p, _ in xero.calls if m == "DELETE"] == [f"Files/{first[1]}"]


def test_a_supplier_xero_lost_is_made_again_on_the_same_row(mapped, xero):
    """Xero no longer has the contact (404): it is looked for by name, else made again as a
    supplier, and the new id goes on the same Minty contact - no second row."""
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10, contact="con-gone")
    rows = XeroContactSync.objects.filter(entity_id=mapped.entity.id).count()
    xero.answers[("GET", "Contacts/con-gone")] = _Response(404, {})

    _run(mapped, report)

    made, = xero.sent("POST", "Contacts")
    assert made == {"Contacts": [{"Name": "ABC Supplies", "IsCustomer": False, "IsSupplier": True}]}
    line.refresh_from_db()
    new_id = XeroContactSync.objects.get(id=line.contact_id).xero_contact_id
    assert new_id != "con-gone"
    assert XeroContactSync.objects.filter(entity_id=mapped.entity.id).count() == rows
    assert xero.sent("POST", "BankTransactions")[0]["bankTransactions"][0]["contact"] == {"contactID": new_id}


# ---- contacts at publish (owner's decisions doc C1, 2026-11-19) --------------------------------


def _own_line(shop, report, item, amount, name):
    """A line whose supplier was made in Minty and isn't in Xero yet."""
    line = _line(shop, report, item, amount)
    own = XeroContactSync.objects.create(entity_id=shop.entity.id, name=name, source="user")
    ReportExpense.objects.filter(id=line.id).update(contact_id=own.id)
    return line, own


def test_a_contact_xero_has_by_name_is_linked_at_publish_never_made(mapped, xero):
    report = _report(mapped, expense_total=10)
    _own_line(mapped, report, "Coffee", 10, "Kee Wah")
    xero.found = [{"ContactID": "con-kee", "Name": "KEE  WAH", "ContactStatus": "ACTIVE"}]

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert xero.sent("POST", "Contacts") == []
    own = XeroContactSync.objects.get(entity_id=mapped.entity.id, xero_contact_id="con-kee")
    assert (own.name, own.xero_org_id) == ("KEE  WAH", ORG)  # Xero's name at the link (2026-11-27)
    assert xero.sent("POST", "BankTransactions")[0]["bankTransactions"][0]["contact"] == {"contactID": "con-kee"}


def test_a_contact_xero_hasnt_is_made_there_as_a_supplier_and_kept_on_the_same_row(mapped, xero):
    report = _report(mapped, expense_total=10)
    _own_line(mapped, report, "Coffee", 10, "Kee Wah")
    rows = XeroContactSync.objects.filter(entity_id=mapped.entity.id).count()

    _run(mapped, report)

    assert xero.sent("POST", "Contacts") == [{"Contacts": [{"Name": "Kee Wah", "IsCustomer": False,
                                                            "IsSupplier": True}]}]
    own = XeroContactSync.objects.get(entity_id=mapped.entity.id, name="Kee Wah")
    assert own.xero_contact_id and XeroContactSync.objects.filter(entity_id=mapped.entity.id).count() == rows
    sent = xero.sent("POST", "BankTransactions")[0]["bankTransactions"][0]
    assert sent["contact"] == {"contactID": own.xero_contact_id}


def test_a_daily_closing_contact_not_in_xero_is_linked_too(mapped, xero):
    """The cash sale contact made in Minty: its invoice names the Xero contact found by name, never
    an empty ContactID."""
    XeroContactSync.objects.filter(entity_id=mapped.entity.id, xero_contact_id="con-cash").update(
        xero_contact_id=None, source="user")
    xero.found = [{"ContactID": "con-walkin", "Name": "Cash Sale", "ContactStatus": "ACTIVE"}]
    report = _report(mapped, cashsale_total=200)

    _run(mapped, report)

    invoice = xero.sent("PUT", "Invoices")[0]["Invoices"][0]
    assert invoice["Contact"] == {"ContactID": "con-walkin"}


def test_xero_not_answering_for_a_contact_fails_that_entry_never_posts_it_without_one(mapped, xero):
    report = _report(mapped, expense_total=10)
    _own_line(mapped, report, "Coffee", 10, "Kee Wah")
    xero.answers[("GET", "Contacts")] = requests.ConnectionError("down")

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    assert xero.sent("POST", "BankTransactions") == [] and xero.sent("POST", "Contacts") == []


def test_the_worker_waits_out_xeros_rate_limit_and_the_day_publishes(mapped, xero, slept):
    """2026-12-16/21: a 17-line report spends Xero's 60 calls a minute by itself, and each 429 failed its
    entry ("partly published"). The worker waits as long as Xero says, then goes on."""
    report, *_ = _full_day(mapped)
    xero.answers[("GET", "Contacts/")] = [_limited(20)]
    xero.answers[("POST", "BankTransactions")] = [_limited(30)]
    xero.answers[("POST", "Files")] = [_limited(5)]

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert slept == [20.0, 30.0, 5.0]
    assert not ReportHistory.objects.filter(report_id=report.id, action="publish_failed").exists()


def test_a_contact_check_xero_keeps_refusing_says_busy_not_a_contact_problem(mapped, xero, slept):
    """Xero's daily limit is never waited for; the entry's reason says Xero is busy, never "couldn't
    find or add the contact" (2026-12-15: the person read a contact problem that did not exist)."""
    report = _report(mapped, expense_total=10)
    _line(mapped, report, "Coffee", 10)
    xero.answers[("GET", "Contacts/")] = _limited(2, problem="day")

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    texts = _failure_texts(report)
    assert any(steps.XERO_BUSY in t for t in texts)
    assert not any("couldn't find or add" in t for t in texts)
    assert xero.sent("POST", "BankTransactions") == [] and slept == []


def test_a_new_contact_xero_keeps_refusing_says_busy_too(mapped, xero, slept):
    report = _report(mapped, expense_total=10)
    _own_line(mapped, report, "Coffee", 10, "Kee Wah")
    xero.answers[("GET", "Contacts")] = _limited(2, problem="day")

    report = _run(mapped, report)

    texts = _failure_texts(report)
    assert any(steps.XERO_BUSY in t for t in texts) and not any("couldn't find or add" in t for t in texts)


def test_a_refused_entry_after_the_waits_says_busy(mapped, xero, slept):
    report = _report(mapped, expense_total=10)
    _line(mapped, report, "Coffee", 10)
    xero.answers[("POST", "BankTransactions")] = _limited(2, problem="day")

    report = _run(mapped, report)

    assert any(steps.XERO_BUSY in t for t in _failure_texts(report))


def test_a_long_run_waits_past_three_minutes_and_finishes(mapped, xero, slept):
    """28 Dec 2026: several days published one after another shared the organisation's budget, and a
    worker's 180 s of waiting in all ran out - the rest failed "busy" (``PublishIncomplete``). A
    publish worker now waits as long as the work needs (20 min in all), a minute a wait at most."""
    report, *_ = _full_day(mapped)
    xero.answers[("POST", "BankTransactions")] = [_limited(60), _limited(60)]
    xero.answers[("POST", "Files")] = [_limited(60), _limited(60)]

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert sum(slept) == 240


# ---- the Idempotency-Key of a create (2026-12-29, Payment Request's rule) --------------------------


def _created_with_keys(xero) -> list[tuple[str, str | None]]:
    return [(p, h.get("Idempotency-Key")) for m, p, h in xero.headers_sent
            if p in ("BankTransactions", "BankTransfers", "Invoices")]


def test_every_create_sends_its_own_idempotency_key_and_an_update_none(mapped, xero):
    report, *_ = _full_day(mapped)

    _run(mapped, report)

    created = _created_with_keys(xero)
    assert {p for p, _ in created} == {"BankTransactions", "BankTransfers", "Invoices"}
    keys = [k for _, k in created]
    assert all(keys) and len(set(keys)) == len(keys)

    xero.headers_sent.clear()
    _run(mapped, report)  # a republish updates what it made
    assert _created_with_keys(xero) == []
    assert not any("Idempotency-Key" in h for m, p, h in xero.headers_sent)


def test_a_create_whose_answer_was_lost_sends_the_same_key_again(mapped, xero):
    """Xero may have made the transaction when its answer was lost: the next publish sends the same
    key, so Xero answers what it made instead of making a second one."""
    report = _report(mapped, expense_total=10)
    _line(mapped, report, "Coffee", 10)
    xero.answers[("POST", "BankTransactions")] = [requests.ReadTimeout("lost")]

    assert _run(mapped, report).publishing_status == "failed"
    assert "pending" in publish_record.load_record(report.id)

    report = _run(mapped, report, prior="failed")

    assert report.publishing_status == "completed"
    [(_, lost), (_, again)] = _created_with_keys(xero)
    assert lost == again
    assert "pending" not in publish_record.load_record(report.id)


def test_a_changed_line_after_a_lost_answer_is_a_new_key(mapped, xero):
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10)
    xero.answers[("POST", "BankTransactions")] = [_Response(503, {"Message": "unavailable"})]
    _run(mapped, report)
    ReportExpense.objects.filter(id=line.id).update(amount=12)

    _run(mapped, report, prior="failed")

    [(_, lost), (_, again)] = _created_with_keys(xero)
    assert lost != again


def test_a_transaction_made_again_after_a_delete_in_xero_is_a_new_key(mapped, xero):
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10)
    _run(mapped, report)
    old = publish_record.load_record(report.id)["objects"]["expenses"][str(line.id)]["id"]
    xero.delete_in_xero(old)

    _run(mapped, report, republish_all=True)

    [(_, first), (_, again)] = _created_with_keys(xero)
    assert first != again


# ---- GET /reports/{id}/publishing-status -----------------------------------------------------


def test_a_publishing_report_says_so(client, mapped, xero):
    report = _report(mapped, publishing_status="publishing")
    body = _status(client, mapped, report.id).json()
    assert (body["publishing_status"], body["status_label"], body["reasons"]) == ("publishing", "Publishing to Xero", [])
    assert xero.calls == []


def test_a_failed_publish_brings_its_reasons(client, mapped, xero):
    report = _report(mapped, publishing_status="failed")
    # The publish's stored reason: a line that has since been removed, so it reads resolved.
    ReportHistory.objects.create(report_id=report.id, action="publish_failed",
                                 new_value=json.dumps([{"text": REASON["text"], "scope": "expense",
                                                        "expense_id": str(uuid.uuid4())}]))
    body = _status(client, mapped, report.id).json()
    assert (body["publishing_status"], body["status_label"], body["status_tone"]) == ("failed", "Publish failed", "danger")
    assert body["reasons"] == [REASON]


def test_a_report_in_xero_reads_published(client, mapped, xero):
    report = _report(mapped, status="published", publishing_status="completed", xero_integrated=True,
                     published_at=datetime(2026, 10, 14, 2, 30, tzinfo=UTC))
    body = _status(client, mapped, report.id).json()
    assert (body["status_label"], body["xero_integrated"], body["published_at"]) == (
        "Published to Xero", True, "2026-10-14T10:30:00+08:00")


def test_another_companys_report_status_is_404(client, mapped, xero):
    stranger = make_user("stranger@test.com")
    theirs = make_report(make_entity(stranger, name="Their Shop"), D3, created_by=stranger.id)
    assert _status(client, mapped, theirs.id).status_code == 404


# ---- Phase 3 of the Xero matching (owner, 2026-11-12): a stale match is refused, named ----------------


def _copies(shop, *guids):
    """The organisation's accounts as the sync's copies hold them."""
    from django.utils import timezone
    from minty_db.models import XeroAccount

    for guid in guids:
        XeroAccount.objects.create(entity_id=shop.entity.id, xero_org_id=ORG, xero_guid=guid, name=guid,
                                   xero_type="EXPENSE", status="ACTIVE", synced_at=timezone.now())


def test_an_account_not_matched_to_this_organisation_is_refused_by_name(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)
    held = AccountInfo.objects.filter(entity_id=mapped.entity.id).exclude(xero_code="429")
    _copies(mapped, *held.values_list("xero_account_id", flat=True))
    AccountInfo.objects.filter(entity_id=mapped.entity.id, xero_code="429").update(xero_account_id="old-429")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409
    assert resp.json() == {"error": "Account 429 (429) isn't matched to your Xero organisation. Match it in "
                                    "Settings, under Integration, then publish again."}
    assert threads == [] and Report.objects.get(id=report.id).publishing_status != "publishing"


def test_an_account_archived_in_xero_is_refused_by_name(client, mapped, xero, threads):
    from minty_db.models import XeroAccount

    report, *_ = _full_day(mapped)
    _copies(mapped, *AccountInfo.objects.filter(entity_id=mapped.entity.id).values_list("xero_account_id", flat=True))
    XeroAccount.objects.filter(entity_id=mapped.entity.id, xero_guid="acc-429").update(status="ARCHIVED")
    xero.answers[("GET", "Accounts/acc-429")] = _Response(200, {"Accounts": [{"AccountID": "acc-429",
                                                                              "Status": "ARCHIVED"}]})

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409
    assert resp.json() == {"error": "Account 429 (429) is archived in Xero. Please check it in Xero, then map this "
                                    "account to the one you want to use (Settings, under General), and publish again."}
    assert ("GET", "Accounts/acc-429", None) in xero.calls


@pytest.mark.parametrize("stored", ["ARCHIVED", "DELETED"])
def test_an_account_restored_in_xero_since_the_last_sync_publishes(client, mapped, xero, threads, stored):
    """2026-11-18, Dine at Venus 2 - Demo: Office Supply was restored in Xero after the last sync, and
    every publish still said it was archived. The publish asks Xero about a stored archived account
    (the sync copies only ACTIVE ones, so an archived one reads DELETED) and takes its answer."""
    from minty_db.models import XeroAccount

    report, *_ = _full_day(mapped)
    _copies(mapped, *AccountInfo.objects.filter(entity_id=mapped.entity.id).values_list("xero_account_id", flat=True))
    XeroAccount.objects.filter(entity_id=mapped.entity.id, xero_guid="acc-429").update(status=stored)
    AccountInfo.objects.filter(entity_id=mapped.entity.id, xero_code="429").update(status="ARCHIVED")
    xero.answers[("GET", "Accounts/acc-429")] = _Response(200, {"Accounts": [{"AccountID": "acc-429",
                                                                              "Status": "ACTIVE"}]})

    assert _publish(client, mapped, report.id).status_code == 202
    assert XeroAccount.objects.get(entity_id=mapped.entity.id, xero_guid="acc-429").status == "ACTIVE"
    assert AccountInfo.objects.get(entity_id=mapped.entity.id, xero_code="429").status == "ACTIVE"
    assert len(threads) == 1


def test_an_archived_account_xero_cannot_be_asked_about_keeps_the_stored_answer(client, mapped, xero, threads):
    from minty_db.models import XeroAccount

    report, *_ = _full_day(mapped)
    _copies(mapped, *AccountInfo.objects.filter(entity_id=mapped.entity.id).values_list("xero_account_id", flat=True))
    XeroAccount.objects.filter(entity_id=mapped.entity.id, xero_guid="acc-429").update(status="ARCHIVED")
    xero.answers[("GET", "Accounts/acc-429")] = requests.ConnectionError("down")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409
    assert "Account 429 (429) is archived in Xero." in resp.json()["error"]
    assert threads == []


def test_a_daily_closing_contact_archived_in_minty_is_restored_and_the_day_publishes(client, mapped, xero, threads):
    """The owner's final rule (2026-12-02): publish restores an archived contact it uses, and goes on.
    2026-11-17's refusal (Company of Friends' cash sale contact) is gone."""
    report, *_ = _full_day(mapped)  # cash sales, a company withdrawal and a short count
    cash = XeroContactSync.objects.get(entity_id=mapped.entity.id, xero_contact_id="con-cash")
    XeroContactSync.objects.filter(id=cash.id).update(record_status="archived")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 202, resp.json()
    assert resp.json()["restored_contacts"] == [{"id": str(cash.id), "name": "Cash Sale"}]
    assert XeroContactSync.objects.get(id=cash.id).record_status == "active"
    assert len(threads) == 1


def test_an_archived_contact_the_day_does_not_need_stays_archived(client, mapped, xero, threads):
    """The director contact is used only for a personal withdrawal; this day's is from the company."""
    report, *_ = _full_day(mapped)
    XeroContactSync.objects.filter(entity_id=mapped.entity.id, xero_contact_id="con-dir").update(
        record_status="archived")
    resp = _publish(client, mapped, report.id)
    assert resp.status_code == 202 and resp.json()["restored_contacts"] == []
    assert XeroContactSync.objects.get(entity_id=mapped.entity.id,
                                       xero_contact_id="con-dir").record_status == "archived"


def test_a_supplier_archived_in_minty_is_restored_and_the_day_publishes(client, mapped, xero, threads):
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10)
    XeroContactSync.objects.filter(id=line.contact_id).update(record_status="archived")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 202, resp.json()
    assert resp.json()["restored_contacts"] == [{"id": str(line.contact_id), "name": "ABC Supplies"}]
    assert XeroContactSync.objects.get(id=line.contact_id).record_status == "active"


def test_an_archived_supplier_whose_name_another_contact_has_is_refused_by_name(client, mapped, xero, threads):
    """Restoring it would make two active contacts of one name: nothing is sent, and the person merges."""
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10)
    XeroContactSync.objects.filter(id=line.contact_id).update(record_status="archived")
    XeroContactSync.objects.create(entity_id=mapped.entity.id, name="abc  supplies")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409
    assert resp.json() == {"error": "ABC Supplies is archived and another contact has its name. Merge them in "
                                    "Settings, then publish."}
    assert threads == [] and XeroContactSync.objects.get(id=line.contact_id).record_status == "archived"


def test_xero_refusing_an_archived_contact_says_contact_not_account():
    """The cash sales step reads Xero's refusal with "account" as its subject; Xero's own sentence
    names the contact, and that wins (2026-11-17: it said "account is archived" for a contact)."""
    from petty_cash.xero.errors import translate_xero_error

    body = json.dumps({"Elements": [{"ValidationErrors": [
        {"Message": "The contact '7-Eleven' is archived. Restore the contact or choose another one."}]}]})
    assert translate_xero_error(400, body, subject="account") == "contact is archived in Xero"
    account = json.dumps({"Elements": [{"ValidationErrors": [{"Message": "Account code '260' has been archived"}]}]})
    assert translate_xero_error(400, account, subject="contact") == "account is archived in Xero"


@pytest.mark.parametrize("message", ["Organisation is not subscribed to currency SGD",
                                     "The currency code SGD is not valid for bank account 090"])
def test_xero_refusing_the_currency_says_what_to_change(message):
    """A currency refusal names the account too; it must not read as "account is no longer active"."""
    from petty_cash.xero.errors import XERO_CURRENCY, translate_xero_error

    body = json.dumps({"Elements": [{"ValidationErrors": [{"Message": message}]}]})
    assert translate_xero_error(400, body, subject="account") == XERO_CURRENCY
    assert XERO_CURRENCY == ("Xero doesn't use this entity's currency. Disconnect Xero in Settings, change the "
                             "entity's currency to your Xero organisation's, then connect again")


def test_a_supplier_of_an_older_organisation_is_not_refused(client, mapped, xero, threads):
    """The census (production's data, 2026-11-12): the publish re-creates a supplier Xero doesn't
    know, as it always has, so an older organisation's supplier isn't a reason to refuse."""
    report, *_ = _full_day(mapped)
    XeroContactSync.objects.filter(entity_id=mapped.entity.id, xero_contact_id="con-sup").update(
        xero_org_id="org-old")
    assert _publish(client, mapped, report.id).status_code == 202


def test_several_stale_matches_are_listed_one_a_line(client, mapped, xero, threads):
    report, *_ = _full_day(mapped)
    _copies(mapped, "acc-091")
    resp = _publish(client, mapped, report.id)
    assert resp.status_code == 409
    lines = resp.json()["error"].split("\n")
    assert len(lines) > 1 and all("isn't matched to your Xero organisation" in line for line in lines)


@pytest.mark.parametrize("reason", ["first", "new_accounts", "new_org"])
def test_an_open_matching_holds_every_publish(client, mapped, xero, threads, reason):
    Entity.objects.filter(id=mapped.entity.id).update(xero_matching=reason)
    report, *_ = _full_day(mapped)
    resp = _publish(client, mapped, report.id)
    assert (resp.status_code, resp.json()) == (409, {"error": pub.STILL_MATCHING})


def test_a_change_of_matches_in_progress_does_not_hold_a_publish(client, mapped, xero, threads):
    Entity.objects.filter(id=mapped.entity.id).update(xero_matching="change")
    report, *_ = _full_day(mapped)
    assert _publish(client, mapped, report.id).status_code == 202



# ---- Cash Sales only on the day's sales invoice (the user, 2026-12-21: Electronic and Delivery sales are
# not published to Xero, codes or not; 2026-11-17 to 2026-12-21 they were a line each) ----


def _sale(shop, report, name, kind, amount):
    from minty_db.models import ReportSale, SaleInfo

    row = SaleInfo.objects.create(sale_name=name, value_name=f"{name.lower()}_sales", type=kind, display_order=1)
    ReportSale.objects.create(report_id=report.id, sale_id=row.id, amount=amount)


def _sale_codes(shop):
    def account(code, name):
        return AccountInfo.objects.create(entity_id=shop.entity.id, xero_account_id=f"acc-{code}", xero_code=code,
                                          name=name, type="REVENUE", status="ACTIVE").id

    EntityPettycashSettings.objects.filter(entity_id=shop.entity.id).update(
        electronic_sale_account_id=account("201", "Credit Card Sales"),
        delivery_sale_account_id=account("202", "Online Sales"))


def test_electronic_and_delivery_sales_are_not_published_even_with_their_codes(mapped, xero):
    _sale_codes(mapped)
    report = _report(mapped, cashsale_total=200, nocashsale_total=80)
    _sale(mapped, report, "Visa", "electronic", 50)
    _sale(mapped, report, "Keeta", "delivery", 30)
    _run(mapped, report)
    invoice, = xero.sent("PUT", "Invoices")
    lines = [(li["Description"], li["AccountCode"], li["LineAmount"]) for li in invoice["Invoices"][0]["LineItems"]]
    assert lines == [(f"MT{D3:%Y%m%d}Cash Sales", "200", 200.0)]
    assert invoice["Invoices"][0]["Contact"] == {"ContactID": "con-cash"}


def test_a_sales_account_with_no_code_yet_is_left_out_as_before(mapped, xero):
    report = _report(mapped, cashsale_total=200, nocashsale_total=50)
    _sale(mapped, report, "Visa", "electronic", 50)
    _run(mapped, report)
    invoice, = xero.sent("PUT", "Invoices")
    assert [li["AccountCode"] for li in invoice["Invoices"][0]["LineItems"]] == ["200"]


def test_a_day_with_card_and_delivery_sales_and_no_cash_sends_no_invoice(mapped, xero):
    _sale_codes(mapped)
    report = _report(mapped, cashsale_total=0, nocashsale_total=80)
    _sale(mapped, report, "Visa", "electronic", 50)
    _sale(mapped, report, "Keeta", "delivery", 30)
    report = _run(mapped, report)
    assert xero.sent("PUT", "Invoices") == []
    assert report.publishing_status == "completed"


# ---- an archived contact at publish (C4 2026-11-19; archived in Xero refuses, the user 2026-12-11) ---


def test_a_contact_xero_merged_follows_it_with_no_prompt(client, mapped, xero, threads, monkeypatch):
    from petty_cash.xero import contacts

    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10, contact="con-old")
    xero.answers[("GET", "Contacts/con-old")] = _Response(200, {"Contacts": [
        {"ContactID": "con-old", "ContactStatus": "ARCHIVED", "MergedToContactID": "con-kept"}]})
    relinked = []
    monkeypatch.setattr(contacts, "relink", lambda *args, **kw: relinked.append(args) or {"merged": False})

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 202, resp.json()
    assert relinked == [(mapped.entity.id, line.contact_id, "con-kept", "merged_in_xero")]


ARCHIVED_SENTENCE = ("{name} is archived in Xero, so this wasn't published. Restore it in Xero, or pick another "
                     "contact, then publish again.")


def test_a_contact_archived_in_xero_refuses_the_publish_and_nothing_is_sent(client, mapped, xero, threads):
    """The user, 2026-12-11, replacing the owner's 2026-12-02 restore: a contact archived in Xero (not
    merged) fails the publish with a pop-up. Nothing is sent, and Xero isn't written."""
    report = _report(mapped, expense_total=10)
    line = _line(mapped, report, "Coffee", 10, contact="con-gone")
    xero.answers[("GET", "Contacts/con-gone")] = _Response(200, {"Contacts": [
        {"ContactID": "con-gone", "ContactStatus": "ARCHIVED"}]})

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 409
    assert resp.json() == {"error": ARCHIVED_SENTENCE.format(name="ABC Supplies"), "code": "contact_archived",
                           "contact": {"id": str(line.contact_id), "name": "ABC Supplies"}}
    assert threads == [] and [c for c in xero.calls if c[0] != "GET"] == []
    assert Report.objects.get(id=report.id).publishing_status != "publishing"


def test_a_contact_archived_in_xero_refuses_before_any_other_contact_is_restored_or_relinked(client, mapped, xero,
                                                                                            threads, monkeypatch):
    """Every contact is asked of Xero first: a merged one isn't relinked and one archived in Minty
    isn't brought back when a later one is archived in Xero."""
    from petty_cash.xero import contacts

    report = _report(mapped, expense_total=30)
    merged = _line(mapped, report, "Coffee", 10, contact="con-old")
    minty_only = _line(mapped, report, "Taxi", 10, contact="con-minty")
    gone = _line(mapped, report, "Tea", 10, contact="con-gone")
    XeroContactSync.objects.filter(id=minty_only.contact_id).update(name="Minty Only", record_status="archived")
    XeroContactSync.objects.filter(id=gone.contact_id).update(name="Zed Gone")
    XeroContactSync.objects.filter(id=merged.contact_id).update(name="Aardvark")
    xero.answers[("GET", "Contacts/con-old")] = _Response(200, {"Contacts": [
        {"ContactID": "con-old", "ContactStatus": "ARCHIVED", "MergedToContactID": "con-kept"}]})
    xero.answers[("GET", "Contacts/con-gone")] = _Response(200, {"Contacts": [
        {"ContactID": "con-gone", "ContactStatus": "ARCHIVED"}]})
    relinked = []
    monkeypatch.setattr(contacts, "relink", lambda *args, **kw: relinked.append(args) or {"merged": False})

    resp = _publish(client, mapped, report.id)

    assert (resp.status_code, resp.json()["code"]) == (409, "contact_archived")
    assert resp.json()["contact"] == {"id": str(gone.contact_id), "name": "Zed Gone"}
    assert relinked == [] and threads == [] and [c for c in xero.calls if c[0] != "GET"] == []
    assert XeroContactSync.objects.get(id=minty_only.contact_id).record_status == "archived"


def test_an_unlinked_contact_whose_name_xero_has_only_archived_fails_that_entry_never_made(mapped, xero):
    """Xero keeps an archived contact's name taken: making a second one would be refused with no
    reason. The entry fails with the archived sentence; nothing is made or posted for it."""
    report = _report(mapped, expense_total=10)
    _own_line(mapped, report, "Coffee", 10, "Kee Wah")
    xero.found = [{"ContactID": "con-kee", "Name": "Kee Wah", "ContactStatus": "ARCHIVED"}]

    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    assert xero.sent("POST", "Contacts") == [] and xero.sent("POST", "BankTransactions") == []
    items = json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value)
    assert [i["text"] for i in items] == [f"Expense 'Account 429' HKD\u00a010.00 — {ARCHIVED_SENTENCE.format(name='Kee Wah')}"]
    assert XeroContactSync.objects.get(entity_id=mapped.entity.id, name="Kee Wah").xero_contact_id is None


def test_an_active_contact_of_the_name_wins_over_an_archived_one(mapped, xero):
    report = _report(mapped, expense_total=10)
    _own_line(mapped, report, "Coffee", 10, "Kee Wah")
    xero.found = [{"ContactID": "con-old", "Name": "Kee Wah", "ContactStatus": "ARCHIVED"},
                  {"ContactID": "con-kee", "Name": "Kee Wah", "ContactStatus": "ACTIVE"}]

    report = _run(mapped, report)

    assert report.publishing_status == "completed"
    assert xero.sent("POST", "BankTransactions")[0]["bankTransactions"][0]["contact"] == {"contactID": "con-kee"}


def test_xero_not_answering_the_contact_check_stops_the_start(client, mapped, xero, threads):
    report = _report(mapped, expense_total=10)
    _line(mapped, report, "Coffee", 10, contact="con-x")
    xero.answers[("GET", "Contacts/con-x")] = requests.ConnectionError("down")

    resp = _publish(client, mapped, report.id)

    assert resp.status_code == 503 and threads == []


def test_a_line_whose_account_has_no_xero_code_is_refused_never_sent_as_200(mapped, xero):
    """Fail loudly (the user, 2026-11-24): an account with no Xero code (none yet, or a name in Xero's
    code field) used to go to Xero as account 200 without a word. The line is refused with its reason;
    the others go."""
    report = _report(mapped, expense_total=30)
    good = _line(mapped, report, "Coffee", 10)
    bad = _line(mapped, report, "Taxi", 20, code="471")
    AccountInfo.objects.filter(id=bad.account_id).update(xero_code=None, code="6100", name="Taxi Fares")
    report = _run(mapped, report)

    assert report.publishing_status == "failed"
    sent = [b["bankTransactions"][0]["lineItems"][0] for b in xero.sent("POST", "BankTransactions")]
    assert [li["accountCode"] for li in sent] == ["429"], "never a silent 200"
    items = json.loads(ReportHistory.objects.get(report_id=report.id, action="publish_failed").new_value)
    assert [(i["text"], i["expense_id"]) for i in items] == [
        ("Expense 'Taxi Fares' HKD\u00a020.00 — " + steps.NO_XERO_CODE.format(name="Taxi Fares"), str(bad.id))]
    assert set(publish_record.load_record(report.id)["objects"]["expenses"]) == {str(good.id)}


def test_the_map_now_endpoints_are_gone(client, mapped):
    """C4's "map it to another contact now" went with its question (owner, 2026-12-02)."""
    kee = XeroContactSync.objects.create(entity_id=mapped.entity.id, name="Kee Wah", xero_contact_id="x-old")
    assert client.get(url(mapped.entity.id, "/xero/contacts"), headers=headers(mapped.owner.id)).status_code == 404
    resp = client.post(url(mapped.entity.id, f"/contacts/{kee.id}/xero-link"), {"xero_contact_id": "x-a"},
                       content_type="application/json", headers=headers(mapped.owner.id))
    assert resp.status_code == 404
