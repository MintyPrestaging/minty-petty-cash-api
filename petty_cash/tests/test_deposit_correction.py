"""``POST /deposit-correction`` (``petty_cash/routes/home.py``, ``services/deposit_correction.py``):
the dashboard's deposit correction, done here since Phase 3 of the Flask retirement. Flask's
``tests/test_report_deposit_change.py`` and the correction tests of
``tests/test_petty_cash_api_home.py`` / ``test_petty_cash_internal_deposit_correction.py``,
restated against real rows. Xero is stubbed at ``requests`` and the token service at ``xero_token``.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import requests
from minty_db.enums import EntityRole
from minty_db.models import (
    AccountInfo,
    CurrencyInfo,
    Entity,
    EntityPettycashSettings,
    Report,
    ReportCashCount,
    ReportHistory,
    UserEntity,
    XeroReportSync,
)

from core.xero_tokens import XeroToken, XeroTokenUnavailable
from petty_cash.services import deposit_correction as dc
from petty_cash.tests.conftest import headers, make_report, make_user, url
from petty_cash.xero import publish_record

pytestmark = pytest.mark.django_db

DAY = date(2026, 10, 13)
BODY = {"kind": "change", "date": DAY.isoformat(), "amount": 3000}


class _Response:
    def __init__(self, status, body=None, text=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


class FakeXero:
    """``GET /BankTransfers`` answers ``transfers``; each ``POST /BankTransfers`` answers the next of
    ``posts`` (default: 200 with a new id)."""

    def __init__(self):
        self.transfers = [{"BankTransferID": "bt-orig", "Reference": "MT20261013Deposit", "Amount": 5000.0}]
        self.gets, self.posted = [], []
        self.posts: list = []
        self.token_problem: XeroTokenUnavailable | None = None
        self.base_currency: str | None = None  # ``GET /Organisation``: None = Xero doesn't say

    def get(self, url, headers=None, params=None, timeout=None, **_):
        self.gets.append({"url": url, "params": params, "headers": headers})
        if url.endswith("/Organisation"):
            found = {"OrganisationID": "org-1", "Name": "Acme Ltd"}
            if self.base_currency:
                found["BaseCurrency"] = self.base_currency
            return _Response(200, {"Organisations": [found]})
        return _Response(200, {"BankTransfers": self.transfers})

    def post(self, url, data=None, headers=None, timeout=None, **_):
        assert timeout == (30, 60)
        payload = json.loads(data)["BankTransfers"][0]
        self.posted.append(payload)
        if self.posts:
            answer = self.posts.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return _Response(200, {"BankTransfers": [{"BankTransferID": f"bt-{len(self.posted)}"}]})

    def token(self, entity_id):
        if self.token_problem is not None:
            raise self.token_problem
        return XeroToken(access_token="tok", xero_org_id="org-1")


@pytest.fixture
def xero(monkeypatch) -> FakeXero:
    fake = FakeXero()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(dc, "xero_token", fake.token)
    return fake


@pytest.fixture
def day(shop):
    """The previous day's submitted report (opening 20,000, deposit 5,000, closing 15,000), the
    next day's draft opened from it, and the deposit and petty cash accounts mapped."""
    shop.entity.xero_org_id = "org-1"
    shop.entity.save(update_fields=["xero_org_id"])
    bank = AccountInfo.objects.create(entity_id=shop.entity.id, xero_account_id="acc-bank", xero_code="090",
                                      name="Deposit Bank", type="BANK", status="ACTIVE")
    petty = AccountInfo.objects.create(entity_id=shop.entity.id, xero_account_id="acc-petty", xero_code="091",
                                       name="Petty Cash", type="BANK", status="ACTIVE")
    EntityPettycashSettings.objects.create(entity_id=shop.entity.id, bank_account_id=bank.id,
                                           pettycash_account_id=petty.id)
    report = make_report(shop.entity, DAY, created_by=shop.owner.id, opening_balance=20000, bank_deposit=5000,
                         closing_balance=15000)
    draft = make_report(shop.entity, DAY + timedelta(days=1), status="draft", created_by=shop.owner.id,
                        opening_balance=15000, adjusted_opening_balance=15000, closing_balance=15000)
    return report, draft


def _post(client, shop, body=BODY, user=None):
    return client.post(url(shop.entity.id, "/deposit-correction"), body, content_type="application/json",
                       headers=headers((user or shop.owner).id))


def _published(report):
    Report.objects.filter(id=report.id).update(publishing_status="completed", xero_integrated=True,
                                               status="published")


# ---- the report ------------------------------------------------------------------------------


def test_an_unpublished_change_corrects_the_day_and_the_next_draft_and_skips_xero(client, shop, day, xero):
    report, draft = day

    resp = _post(client, shop)

    assert resp.status_code == 200, resp.json()
    assert resp.json() == {
        "status": "success", "message": "Previous day's deposit updated successfully.", "id": str(report.id),
        "previous_deposit": 5000.0, "bank_deposit": 3000.0, "closing_balance": 17000.0, "is_published": False,
        "xero_status": "skipped", "next_transaction_date": "2026-10-14",
    }
    report.refresh_from_db()
    draft.refresh_from_db()
    assert (report.bank_deposit, report.closing_balance) == (Decimal("3000.00"), Decimal("17000.00"))
    assert (draft.opening_balance, draft.adjusted_opening_balance, draft.closing_balance) == (
        Decimal("17000.00"), Decimal("17000.00"), Decimal("17000.00"))
    assert xero.gets == [] and xero.posted == []


def test_no_deposit_zeroes_it(client, shop, day, xero):
    report, _ = day
    resp = _post(client, shop, {"kind": "no", "date": DAY.isoformat(), "amount": 0})
    assert resp.status_code == 200
    assert (resp.json()["bank_deposit"], resp.json()["closing_balance"]) == (0.0, 20000.0)


def test_the_closing_balance_keeps_the_counted_difference(client, shop, day, xero):
    report, _ = day
    Report.objects.filter(id=report.id).update(discrepancy_amount=Decimal("-50"))
    assert _post(client, shop).json()["closing_balance"] == 16950.0


def test_a_deposit_above_the_cash_on_hand_is_refused_and_nothing_changes(client, shop, day, xero):
    report, _ = day
    resp = _post(client, shop, {**BODY, "amount": 20000.01})
    assert resp.status_code == 400
    assert resp.json() == {"error": "The deposit can't be more than the cash on hand. Enter HKD 20,000.00 or less."}
    report.refresh_from_db()
    assert (report.bank_deposit, report.deposit_correction) == (Decimal("5000.00"), None)


def test_a_report_with_no_deposit_is_never_raised(client, shop, day, xero):
    """The dashboard offers the correction only for a day that deposited; with nothing in Xero to
    reverse, a deposit can't be added here."""
    report, _ = day
    Report.objects.filter(id=report.id).update(bank_deposit=0, closing_balance=20000)
    resp = _post(client, shop, {**BODY, "amount": 100})
    assert resp.status_code == 400 and resp.json() == {"error": dc.NO_DEPOSIT}
    assert Report.objects.get(id=report.id).deposit_correction is None


# ---- the Cash Count's Adjustment (the owner, 2026-12-07) ----------------------------------------


@pytest.fixture
def counted(shop, notes, day):
    """The previous day as the owner's screenshots have it: opening 2,000, a deposit of 1,000, one
    1,000 note counted, closing 1,000."""
    report, _ = day
    Report.objects.filter(id=report.id).update(opening_balance=2000, adjusted_opening_balance=2000,
                                               bank_deposit=1000, closing_balance=1000, safe_box_balance=0,
                                               completed_sections=["opening", "sales", "expenses", "deposit",
                                                                   "cash_count", "ending"])
    ReportCashCount.objects.create(report_id=report.id, cash_id=notes[1000], quantity=1, cash_value=Decimal("1000"))
    return Report.objects.get(id=report.id)


def _cash(client, shop, report):
    return client.get(url(shop.entity.id, f"/reports/{report.id}"), headers=headers(shop.owner.id)).json()["cash"]


def test_a_smaller_deposit_adds_the_difference_to_the_till(client, shop, counted, xero):
    resp = _post(client, shop, {**BODY, "amount": 500})

    assert resp.status_code == 200 and resp.json()["closing_balance"] == 1500.0
    report = Report.objects.get(id=counted.id)
    assert (report.deposit_correction, report.discrepancy_amount) == (Decimal("500.00"), Decimal("0.00"))
    cash = _cash(client, shop, report)
    assert (cash["deposit_correction"], cash["counted"], cash["expected"]) == (500, 1500, 1500)
    assert cash["difference"]["kind"] == "none"  # no false shortage


def test_a_larger_deposit_takes_the_difference_from_the_till(client, shop, counted, xero):
    resp = _post(client, shop, {**BODY, "amount": 1500})

    assert resp.status_code == 200 and resp.json()["closing_balance"] == 500.0
    assert Report.objects.get(id=counted.id).deposit_correction == Decimal("-500.00")
    cash = _cash(client, shop, counted)
    assert (cash["deposit_correction"], cash["counted"], cash["expected"]) == (-500, 500, 500)


def test_a_larger_deposit_than_the_till_holds_is_refused(client, shop, counted, xero):
    resp = _post(client, shop, {**BODY, "amount": 2000.01})  # cash on hand 2,000: refused there first
    assert resp.status_code == 400
    ReportCashCount.objects.filter(report_id=counted.id).update(quantity=0)  # nothing in the till
    Report.objects.filter(id=counted.id).update(discrepancy_amount=-1000, discrepancy_type="short")

    resp = _post(client, shop, {**BODY, "amount": 1000.01})

    assert resp.status_code == 400 and resp.json() == {"error": dc.TILL_SHORT}
    assert Report.objects.get(id=counted.id).bank_deposit == Decimal("1000.00")


def test_corrections_add_up(client, shop, counted, xero):
    assert _post(client, shop, {**BODY, "amount": 800}).status_code == 200
    assert _post(client, shop, {**BODY, "amount": 600}).status_code == 200
    assert Report.objects.get(id=counted.id).deposit_correction == Decimal("400.00")
    assert _cash(client, shop, counted)["counted"] == 1400


def test_no_deposit_puts_all_of_it_back_in_the_till(client, shop, counted, xero):
    assert _post(client, shop, {"kind": "no", "date": DAY.isoformat(), "amount": 0}).status_code == 200
    assert Report.objects.get(id=counted.id).deposit_correction == Decimal("1000.00")


def test_the_same_amount_is_no_adjustment(client, shop, counted, xero):
    """The Adjustment shows only when the deposit changed: the same amount leaves it unset."""
    assert _post(client, shop, {**BODY, "amount": 1000}).status_code == 200
    assert Report.objects.get(id=counted.id).deposit_correction is None
    assert _cash(client, shop, counted)["deposit_correction"] is None


def test_a_net_zero_change_still_shows_the_adjustment(client, shop, counted, xero):
    _post(client, shop, {**BODY, "amount": 500})
    _post(client, shop, {**BODY, "amount": 1000})
    assert _cash(client, shop, counted)["deposit_correction"] == 0


def test_a_published_larger_deposit_reverses_and_replaces_it_in_xero(client, shop, counted, xero):
    _published(counted)
    xero.transfers = [{"BankTransferID": "bt-orig", "Reference": "MT20261013Deposit", "Amount": 1000.0}]

    body = _post(client, shop, {**BODY, "amount": 1500}).json()

    assert body["xero_status"] == "success"
    assert [(p["Reference"], p["Amount"]) for p in xero.posted] == [
        ("MT20261013DepositReversal", 1000.0), ("MT20261013DepositUpdated", 1500.0)]


@pytest.mark.parametrize("unmapped, named", [
    (("bank_account_id",), "Deposit Bank Account"),
    (("bank_account_id", "pettycash_account_id"), "Deposit Bank Account, Petty Cash Account"),
])
def test_an_unmapped_account_blocks_the_correction(client, shop, day, xero, unmapped, named):
    report, _ = day
    EntityPettycashSettings.objects.filter(entity_id=shop.entity.id).update(**{c: None for c in unmapped})

    resp = _post(client, shop)

    assert resp.status_code == 409
    assert f"not configured: {named}." in resp.json()["error"]
    report.refresh_from_db()
    assert report.bank_deposit == Decimal("5000.00") and xero.posted == []


def test_no_report_that_day_is_a_warning(client, shop, xero):
    resp = _post(client, shop)
    assert resp.status_code == 200
    assert resp.json() == {"status": "warning", "message": "No previous report found to update.",
                           "next_transaction_date": "2026-10-14"}


@pytest.mark.parametrize("body, error", [
    (["x"], "Send the correction as JSON."),
    ({**BODY, "kind": "maybe"}, "Choose whether the deposit changed or there was no deposit."),
    ({**BODY, "date": "13/10/2026"}, "The report date is missing. Reload the page and try again."),
    ({**BODY, "date": "2026-02-30"}, "The report date is missing. Reload the page and try again."),
    ({**BODY, "amount": -1}, "Enter the amount deposited, 0 or more."),
    ({**BODY, "amount": "12"}, "Enter the amount deposited, 0 or more."),
    ({**BODY, "amount": True}, "Enter the amount deposited, 0 or more."),
    ({"kind": "no", "date": DAY.isoformat(), "amount": 5}, "No deposit means an amount of 0."),
])
def test_a_bad_body_is_refused(client, shop, day, xero, body, error):
    resp = _post(client, shop, body)
    assert resp.status_code == 422 and resp.json() == {"error": error}


def test_a_cashier_may_not_correct_a_deposit(client, shop, day, xero):
    cashier = make_user("cashier@test.com")
    UserEntity.objects.create(user_id=cashier.id, entity_id=shop.entity.id, role=EntityRole.CASHIER, approved=True)
    resp = _post(client, shop, user=cashier)
    assert resp.status_code == 403
    assert resp.json() == {"error": "You don't have permission to change this entity's reports."}
    assert Report.objects.get(id=day[0].id).bank_deposit == Decimal("5000.00")


# ---- Xero ------------------------------------------------------------------------------------


def test_a_published_change_reverses_and_replaces_the_deposit_in_xero(client, shop, day, xero):
    report, _ = day
    _published(report)
    publish_record.record_object(report.id, "org-1", "deposit", "bt-orig", object_type="BANK_TRANSFER", amount=5000.0)

    resp = _post(client, shop)

    assert resp.status_code == 200
    assert (resp.json()["status"], resp.json()["xero_status"], resp.json()["is_published"]) == ("success", "success", True)
    get, = xero.gets
    assert get["url"].endswith("/BankTransfers") and get["headers"]["Xero-Tenant-Id"] == "org-1"
    assert get["params"] == {"where": "Date>=DateTime(2026,10,13)&&Date<DateTime(2026,10,14)"}
    reversal, replacement = xero.posted
    assert reversal == {"FromBankAccount": {"AccountID": "acc-bank", "CurrencyCode": "HKD"},
                        "ToBankAccount": {"AccountID": "acc-petty", "CurrencyCode": "HKD"},
                        "Date": "2026-10-13", "Amount": 5000.0, "Reference": "MT20261013DepositReversal"}
    assert replacement == {"FromBankAccount": {"AccountID": "acc-petty", "CurrencyCode": "HKD"},
                           "ToBankAccount": {"AccountID": "acc-bank", "CurrencyCode": "HKD"},
                           "Date": "2026-10-13", "Amount": 3000.0, "Reference": "MT20261013DepositUpdated"}
    record = publish_record.load_record(report.id)
    assert record["objects"]["deposit"] == {"type": "BANK_TRANSFER", "id": "bt-2", "amount": 3000.0}
    assert record["org"] == "org-1"


def test_the_transfers_are_in_the_companys_currency_never_a_silent_hkd(client, shop, day, xero):
    report, _ = day
    _published(report)
    sgd = CurrencyInfo.objects.create(id=uuid.uuid4(), currency_code="SGD", currency_name="SGD", symbol="$",
                                      decimal_places=2)
    Entity.objects.filter(id=shop.entity.id).update(currency_id=sgd.id)

    assert _post(client, shop).json()["xero_status"] == "success"
    assert {p["FromBankAccount"]["CurrencyCode"] for p in xero.posted} == {"SGD"}
    assert {p["ToBankAccount"]["CurrencyCode"] for p in xero.posted} == {"SGD"}

    xero.posted.clear()
    xero.transfers = [{"BankTransferID": "bt-2", "Reference": "MT20261013DepositUpdated", "Amount": 3000.0}]
    Report.objects.filter(id=report.id).update(bank_deposit=3000, publishing_status="completed")
    Entity.objects.filter(id=shop.entity.id).update(currency_id=None)
    body = _post(client, shop, {**BODY, "amount": 1000}).json()
    assert body["message"] == ("Local report updated, but Xero sync failed: This entity has no currency chosen, "
                               "so nothing was posted to Xero")
    assert xero.posted == []


def test_a_published_no_deposit_only_reverses_and_forgets_the_deposit(client, shop, day, xero):
    report, _ = day
    _published(report)
    publish_record.record_object(report.id, "org-1", "deposit", "bt-orig", object_type="BANK_TRANSFER")
    publish_record.record_object(report.id, "org-1", "invoices", "inv-1", object_type="INVOICE")

    resp = _post(client, shop, {"kind": "no", "date": DAY.isoformat(), "amount": 0})

    assert resp.json()["xero_status"] == "success"
    assert [p["Reference"] for p in xero.posted] == ["MT20261013DepositReversal"]
    assert set(publish_record.load_record(report.id)["objects"]) == {"invoices"}


def test_the_deposit_is_found_by_amount_when_its_reference_differs(client, shop, day, xero):
    report, _ = day
    _published(report)
    xero.transfers = [{"BankTransferID": "bt-x", "Reference": "Something else", "Amount": 3000},
                      {"BankTransferID": "bt-y", "Reference": "Hand typed", "Amount": "5000.00"}]
    assert _post(client, shop).json()["xero_status"] == "success"


def test_no_matching_transfer_is_a_warning_and_nothing_is_posted(client, shop, day, xero):
    report, _ = day
    _published(report)
    xero.transfers = [{"BankTransferID": "bt-x", "Reference": "MT20261013Deposit", "Amount": 4999}]

    body = _post(client, shop).json()

    assert (body["status"], body["xero_status"]) == ("warning", "failed")
    assert body["message"] == ("Local report updated, but Xero sync failed: No BankTransfer in Xero matched date "
                               "2026-10-13 and amount 5000 (saw 1 same-day transfer(s))")
    assert xero.posted == []
    assert Report.objects.get(id=report.id).bank_deposit == Decimal("3000.00")  # the report is corrected


def test_a_refused_reversal_is_a_warning_without_xeros_own_words(client, shop, day, xero):
    report, _ = day
    _published(report)
    xero.posts = [_Response(400, {"Message": "Cannot delete reconciled transfer"})]

    body = _post(client, shop).json()

    assert (body["status"], body["xero_status"]) == ("warning", "failed")
    assert "Could not post reversal BankTransfer in Xero" in body["message"]
    assert "reconciled" not in body["message"]  # Xero's text is logged, never shown
    assert len(xero.posted) == 1


def test_a_reversal_refused_over_the_currency_says_what_to_change(client, shop, day, xero):
    """Xero's currency refusal is the one its words are turned into a sentence for (2026-11-24)."""
    from petty_cash.xero.errors import XERO_CURRENCY

    report, _ = day
    _published(report)
    xero.posts = [_Response(400, {"Elements": [{"ValidationErrors": [
        {"Message": "Organisation is not subscribed to currency HKD"}]}]})]

    body = _post(client, shop).json()

    assert (body["status"], body["xero_status"]) == ("warning", "failed")
    assert body["message"] == f"Local report updated, but Xero sync failed: {XERO_CURRENCY}"


def test_a_reversal_refused_over_a_bank_accounts_currency_names_the_bank_account(client, shop, day, xero):
    """2026-12-22: Xero's organisation uses the entity's currency, so the refusal is a mapped bank
    account in another currency - not "change the entity's currency"."""
    from petty_cash.xero.errors import XERO_ACCOUNT_CURRENCY

    report, _ = day
    _published(report)
    xero.base_currency = "HKD"
    xero.posts = [_Response(400, {"Elements": [{"ValidationErrors": [
        {"Message": "The currency code HKD is not valid for bank account 090"}]}]})]

    body = _post(client, shop).json()

    assert (body["status"], body["xero_status"]) == ("warning", "failed")
    assert body["message"] == ("Local report updated, but Xero sync failed: "
                               f"{XERO_ACCOUNT_CURRENCY.format(currency='HKD')}")


def test_a_refused_replacement_is_a_warning_after_the_reversal(client, shop, day, xero):
    report, _ = day
    _published(report)
    xero.posts = [_Response(200, {"BankTransfers": [{"BankTransferID": "bt-rev"}]}), requests.ConnectionError("down")]

    body = _post(client, shop).json()

    assert body["xero_status"] == "failed"
    assert body["message"].startswith("Local report updated, but Xero sync failed: Reversal was posted in Xero")


@pytest.mark.parametrize("reconnect, sentence", [(True, "This entity is not connected to Xero"),
                                                 (False, "Xero could not be reached")])
def test_no_token_is_a_warning(client, shop, day, xero, reconnect, sentence):
    report, _ = day
    _published(report)
    xero.token_problem = XeroTokenUnavailable(reconnect=reconnect)

    body = _post(client, shop).json()

    assert body["message"] == f"Local report updated, but Xero sync failed: {sentence}"
    assert xero.gets == []


def test_an_unexpected_xero_failure_is_a_warning_never_the_exception(client, shop, day, xero, monkeypatch):
    report, _ = day
    _published(report)

    def boom(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(dc, "_find_deposit_transfer", boom)
    body = _post(client, shop).json()

    assert body["message"] == "Local report updated, but Xero sync failed: Database updated but the Xero update failed."
    assert XeroReportSync.objects.filter(report_id=report.id).count() == 0


def test_a_published_report_with_no_previous_deposit_never_asks_xero(client, shop, day, xero):
    report, _ = day
    _published(report)
    Report.objects.filter(id=report.id).update(bank_deposit=0, closing_balance=20000)
    body = _post(client, shop, {"kind": "no", "date": DAY.isoformat(), "amount": 0}).json()
    assert body["xero_status"] == "skipped" and xero.gets == []


# ---- the report's history and the Updated status (owner, 2026-12-07) -----------------------------


def _lines(report):
    return list(ReportHistory.objects.filter(report_id=report.id).order_by("created_at")
                .values_list("user_id", "action", "field_changed", "old_value", "new_value"))


def test_a_change_is_written_to_the_days_history_with_who_made_it(client, shop, counted, xero):
    _post(client, shop, {**BODY, "amount": 500})
    assert _lines(counted) == [(shop.owner.id, "updated", "deposit_correction", "HKD 1,000.00",
                                "HKD 500.00 (Adjustment +500.00)")]


def test_a_larger_deposit_writes_a_minus_adjustment(client, shop, counted, xero):
    _post(client, shop, {**BODY, "amount": 1500})
    assert _lines(counted)[0][4] == "HKD 1,500.00 (Adjustment -500.00)"


def test_the_same_amount_writes_no_history(client, shop, counted, xero):
    _post(client, shop, {**BODY, "amount": 1000})
    assert _lines(counted) == []


def test_a_published_day_corrected_in_xero_stays_published(client, shop, counted, xero):
    _published(counted)
    xero.transfers = [{"BankTransferID": "bt-orig", "Reference": "MT20261013Deposit", "Amount": 1000.0}]

    assert _post(client, shop, {**BODY, "amount": 500}).json()["xero_status"] == "success"

    report = Report.objects.get(id=counted.id)
    assert (report.xero_integrated, report.status) == (True, "published")
    assert [line[2] for line in _lines(counted)] == ["deposit_correction"]


def test_a_published_day_xero_did_not_take_is_updated_with_why(client, shop, counted, xero):
    """The Xero step failed: the day reads "Updated" (Xero holds the old deposit) and publishing
    it again puts the corrected deposit in Xero."""
    from petty_cash.services.report_page import report_status

    _published(counted)
    xero.transfers = []  # the original transfer is not found: nothing posted

    body = _post(client, shop, {**BODY, "amount": 500}).json()

    assert (body["status"], body["xero_status"]) == ("warning", "failed")
    report = Report.objects.get(id=counted.id)
    assert (report.xero_integrated, report.status, report.publishing_status) == (False, "submitted", "completed")
    assert report_status(report) == ("Updated", "warning")
    (_, _, field, _, why), = _lines(counted)[1:]
    assert field == "xero_deposit"
    assert why.startswith("Xero not updated: No BankTransfer in Xero matched date 2026-10-13")


def test_an_unpublished_day_stays_submitted(client, shop, counted, xero):
    _post(client, shop, {**BODY, "amount": 500})
    report = Report.objects.get(id=counted.id)
    assert (report.status, report.xero_integrated) == ("submitted", False)
