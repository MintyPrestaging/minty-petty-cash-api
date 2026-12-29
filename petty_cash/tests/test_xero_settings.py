"""Petty Cash Settings' Xero cards (``petty_cash/routes/settings.py``, ``services/xero_cards.py``),
done here since Phase 3 of the Flask retirement.

Restated against real rows:
- Flask's ``tests/test_petty_cash_api_xero_settings.py`` and ``test_xero_mapping_state.py``;
- the live check (accounts-api's token, Xero's /connections);
- the refresh through accounts-api's one sync.

The token service is stubbed at ``xero_token``; ``requests`` answers for /connections and for
accounts-api's sync.
"""

from __future__ import annotations

import jwt
import pytest
import requests
from django.conf import settings
from minty_db.enums import EntityRole
from minty_db.models import (
    AccountInfo,
    Entity,
    EntityAccountXero,
    EntityPettycashSettings,
    XeroContactSync,
)

from core.xero_tokens import XeroToken, XeroTokenUnavailable
from petty_cash.services import xero_cards
from petty_cash.tests.conftest import make_entity
from petty_cash.tests.test_settings import call, member

pytestmark = pytest.mark.django_db
ORG = "org-1"
MAPPING = {"main_bank": "acc-pc", "deposit_bank": "acc-dep",
           # the bank a company cash addition comes from (2026-12-21): may be the deposit bank
           "addition_bank": "acc-dep", "cashsale_account": "acc-sales",
           # the other two sales accounts' codes (owner, 2026-11-17), optional
           "electronicsale_account": "acc-sales", "deliverysale_account": "acc-sales",
           "cashsale_contact": "con-1", "owners_account": "acc-owner", "owners_contact": "con-1",
           "discrepancy_account": "acc-adv", "discrepancy_contact": "con-1"}
NO_RIGHT = "You don't have permission to change these settings. Ask an Accountant or an Admin."


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


class Xero:
    """Xero's /connections and accounts-api's sync; ``listed`` = the organisation is connected."""

    def __init__(self):
        self.listed = True
        self.sync_answer = _Resp(200, {"accounts": None, "contacts": None})
        self.syncs: list[dict] = []
        self.sync_bodies: list = []
        self.token_problem: XeroTokenUnavailable | None = None

    def get(self, url, headers=None, timeout=None, **_):
        assert url == "https://api.xero.com/connections"
        return _Resp(200, [{"tenantId": ORG}] if self.listed else [])

    def post(self, url, headers=None, timeout=None, json=None, **_):
        assert url == f"{settings.ACCOUNTS_API_URL}/api/internal/xero/sync"
        self.syncs.append(headers)
        self.sync_bodies.append(json)
        if isinstance(self.sync_answer, Exception):
            raise self.sync_answer
        return self.sync_answer

    def token(self, entity_id):
        if self.token_problem is not None:
            raise self.token_problem
        return XeroToken(access_token="tok", xero_org_id=ORG)


@pytest.fixture
def xero(monkeypatch) -> Xero:
    fake = Xero()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(xero_cards, "xero_token", fake.token)
    return fake


@pytest.fixture
def lists(shop):
    """The company connected, with the accounts and the contact the mapping chooses from, and two
    Petty Cash codes (400 ticked, 404 not) - Flask's fixture."""
    Entity.objects.filter(id=shop.entity.id).update(xero_org_id=ORG, xero_tenant_name="Corner Shop Ltd",
                                                    status="connected")
    shop.entity.refresh_from_db()
    for xero_id, kind, code, name, tick in (("acc-pc", "BANK", "", "Petty Cash", None),
                                            ("acc-dep", "BANK", "", "Business Bank", None),
                                            ("acc-cash", "BANK", "", "Cash Withdrawal Bank", None),
                                            ("acc-sales", "REVENUE", "200", "Sales", None),
                                            ("acc-owner", "CURRLIAB", "800", "Director Loan", None),
                                            ("acc-adv", "EXPENSE", "400", "Advertising", True),
                                            ("acc-fee", "EXPENSE", "404", "Bank Fees", False)):
        account = AccountInfo.objects.create(entity_id=shop.entity.id, type=kind, name=name, xero_code=code,
                                             xero_account_id=xero_id, status="ACTIVE")
        if tick is not None:
            EntityAccountXero.objects.create(account_id=account.id, name=name, type=kind, xero_account_id=xero_id,
                                             is_active=tick)
    XeroContactSync.objects.create(entity_id=shop.entity.id, xero_contact_id="con-1", name="Cash Customer")
    return shop


def _field(body, key):
    return next(f for f in body["mapping"] if f["key"] == key)


# ---- Flask's -------------------------------------------------------------------------------


def test_the_cards_read_the_lists_once_the_connection_is_live(client, lists, xero):
    body = call(client, lists, "get", "/settings/xero").json()

    assert (body["live"], body["organisation"], body["mapping_saved"]) == (True, "Corner Shop Ltd", False)
    assert len(xero.syncs) == 1
    assert [f["key"] for f in body["mapping"]] == list(MAPPING)
    assert {o["id"] for o in _field(body, "main_bank")["options"]} == {"acc-pc", "acc-dep", "acc-cash"}
    assert {o["id"] for o in _field(body, "addition_bank")["options"]} == {"acc-pc", "acc-dep", "acc-cash"}
    assert _field(body, "cashsale_contact")["options"] == [{"id": "con-1", "name": "Cash Customer"}]
    assert body["account_codes"] == [{"code": "400", "name": "Advertising", "selected": True},
                                     {"code": "404", "name": "Bank Fees", "selected": False}]
    assert body["permissions"] == {"edit_mapping": True, "edit_account_codes": True}


def test_without_a_live_connection_the_accounts_codes_and_contacts_all_stay(client, lists, xero):
    """Owner, 2026-11-12: without Xero the card still shows - the five accounts from the company's
    stored chart, the account codes and (later that day) the contacts, all saved here."""
    xero.listed = False  # revoked on Xero's side: the token still works

    body = call(client, lists, "get", "/settings/xero").json()
    assert body["live"] is False and xero.syncs == []
    assert [f["key"] for f in body["mapping"]] == [
        "main_bank", "deposit_bank", "addition_bank", "cashsale_account", "electronicsale_account", "deliverysale_account",
        "cashsale_contact", "owners_account", "owners_contact",
        "discrepancy_account", "discrepancy_contact"]
    assert {o["id"] for o in _field(body, "main_bank")["options"]} >= {"acc-pc", "acc-dep"}
    assert body["account_codes"] == [{"code": "400", "name": "Advertising", "selected": True},
                                     {"code": "404", "name": "Bank Fees", "selected": False}]
    assert Entity.objects.get(id=lists.entity.id).status == "disconnected"

    # the five accounts and the contacts save without Xero
    saved = call(client, lists, "put", "/settings/xero/mapping", MAPPING)
    assert saved.status_code == 200, saved.json()
    assert saved.json()["message"] == "Account mapping saved."
    row = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert row.pettycash_account_id == AccountInfo.objects.get(xero_account_id="acc-pc").id
    assert row.discrepancy_bank_account_id == row.pettycash_account_id
    assert row.cash_sale_contact_id is not None
    assert _field(saved.json(), "main_bank")["selected"] == "acc-pc"

    resp = call(client, lists, "put", "/settings/xero/account-codes", {"codes": ["404"]})
    assert resp.status_code == 200, resp.json()
    assert resp.json()["message"] == "Account codes saved." and resp.json()["live"] is False
    assert resp.json()["account_codes"] == [{"code": "400", "name": "Advertising", "selected": False},
                                            {"code": "404", "name": "Bank Fees", "selected": True}]
    assert xero.syncs == [], "Xero is never asked"


def test_a_disconnected_company_is_never_re_connected_by_the_card(client, lists, xero):
    """Connecting is accounts-api's callback's job (it checks who holds the organisation): the card's
    live check may mark a company disconnected, never connected (2026-12-14's 500)."""
    Entity.objects.filter(id=lists.entity.id).update(status="disconnected")

    resp = call(client, lists, "get", "/settings/xero")
    assert resp.status_code == 200, resp.json()
    assert resp.json()["live"] is False and xero.syncs == []
    assert Entity.objects.get(id=lists.entity.id).status == "disconnected"


def test_a_disconnected_company_whose_organisation_another_company_holds_still_opens(client, lists, xero):
    """2026-12-11 and 12-14: Xero lists the organisation because another company is connected to it;
    re-connecting this one broke ``uq_entities_connected_xero_org`` and the card answered 500."""
    Entity.objects.filter(id=lists.entity.id).update(status="disconnected")
    holder = make_entity(lists.owner, name="Holder Ltd", status="connected")
    Entity.objects.filter(id=holder.id).update(xero_org_id=ORG)

    resp = call(client, lists, "get", "/settings/xero")
    assert resp.status_code == 200, resp.json()
    assert resp.json()["live"] is False
    assert Entity.objects.get(id=lists.entity.id).status == "disconnected"
    assert Entity.objects.get(id=holder.id).status == "connected"


def test_the_mapping_is_saved_and_read_back(client, lists, xero):
    resp = call(client, lists, "put", "/settings/xero/mapping", MAPPING)

    assert resp.status_code == 200, resp.json()
    body = resp.json()
    assert (body["message"], body["first_save"], body["mapping_saved"]) == ("Account mapping saved.", True, True)
    assert _field(body, "deposit_bank")["selected"] == "acc-dep" and _field(body, "owners_contact")["selected"] == "con-1"
    saved = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert saved.discrepancy_bank_account_id == saved.pettycash_account_id  # it mirrors the Petty Cash Account
    assert call(client, lists, "put", "/settings/xero/mapping", MAPPING).json()["first_save"] is False


def test_cash_can_be_added_from_another_bank_than_the_deposit_goes_to(client, lists, xero):
    """2026-12-21 (the user): the cash addition bank and the deposit bank can be different - and the
    same one stays allowed (``MAPPING`` uses the deposit bank for both)."""
    resp = call(client, lists, "put", "/settings/xero/mapping", {**MAPPING, "addition_bank": "acc-cash"})

    assert resp.status_code == 200, resp.json()
    assert _field(resp.json(), "addition_bank")["selected"] == "acc-cash"
    assert _field(resp.json(), "deposit_bank")["selected"] == "acc-dep"
    saved = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert saved.cash_addition_bank_account_id == AccountInfo.objects.get(xero_account_id="acc-cash").id
    assert saved.bank_account_id == AccountInfo.objects.get(xero_account_id="acc-dep").id


@pytest.mark.parametrize("changes, message", [
    ({"cashsale_contact": ""}, "Choose the Cash Sales contact."),
    ({"deposit_bank": "acc-pc"}, "The Petty Cash Account and the Deposit Bank Account can't be the same. "
                                 "Choose a different one for each."),
    ({"deposit_bank": "acc-ghost"}, "Choose the Deposit Bank Account from the list."),
    ({"addition_bank": ""}, "Choose the Cash Addition Bank Account."),
    ({"addition_bank": "acc-pc"}, "The Petty Cash Account and the Cash Addition Bank Account can't be the same. "
                                  "Choose a different one for each."),
    ({"addition_bank": "acc-sales"}, "Choose the Cash Addition Bank Account from the list."),  # not a bank
    ({"owners_contact": "con-ghost"}, "Choose the Director / Responsible person from the list."),
    ({"cashsale_account": "acc-adv"}, "Choose the Cash Sales account code from the list."),  # an expense isn't a sale
])
def test_a_mapping_that_does_not_add_up_is_refused(client, lists, xero, changes, message):
    resp = call(client, lists, "put", "/settings/xero/mapping", {**MAPPING, **changes})
    assert resp.status_code == 422 and resp.json() == {"error": message}
    assert not EntityPettycashSettings.objects.filter(entity_id=lists.entity.id).exists()


def test_the_account_codes_keep_at_least_one(client, lists, xero):
    done = call(client, lists, "put", "/settings/xero/account-codes", {"codes": ["404"]})
    assert done.status_code == 200, done.json()
    assert [c["selected"] for c in done.json()["account_codes"]] == [False, True]
    assert done.json()["message"] == "Account codes saved."

    refused = call(client, lists, "put", "/settings/xero/account-codes", {"codes": []})
    assert refused.status_code == 422 and refused.json() == {"error": "Pick at least one account code."}
    assert call(client, lists, "put", "/settings/xero/account-codes", {"codes": "400"}).status_code == 422


def test_a_cashier_reads_but_changes_nothing(client, lists, xero):
    person = member(lists, EntityRole.CASHIER)
    body = call(client, lists, "get", "/settings/xero", user=person).json()
    assert body["permissions"] == {"edit_mapping": False, "edit_account_codes": False}
    for path, body in (("/settings/xero/mapping", MAPPING), ("/settings/xero/account-codes", {"codes": ["400"]})):
        resp = call(client, lists, "put", path, body, user=person)
        assert resp.status_code == 403 and resp.json() == {"error": NO_RIGHT}


def test_a_base_member_cannot_open_the_cards(client, lists, xero):
    person = member(lists, EntityRole.ENTITY_BASE, "member@test.com")
    assert call(client, lists, "get", "/settings/xero", user=person).status_code == 403
    assert xero.syncs == []


# ---- the connection and the sync -------------------------------------------------------------


def test_the_sync_is_asked_with_this_companys_assertion(client, lists, xero):
    call(client, lists, "get", "/settings/xero")
    assertion = xero.syncs[0]["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(assertion, settings.SECRET_KEY, algorithms=["HS256"])
    assert (claims["scope"], claims["entity_id"]) == ("xero-sync", str(lists.entity.id))
    # opening Settings reads at most once every 2 minutes (owner's decisions doc C2, 2026-11-19)
    assert xero.sync_bodies[0] == {"throttle": True}


@pytest.mark.parametrize("failure", [requests.ConnectionError("down"), _Resp(500, {})])
def test_a_failed_sync_still_opens_the_cards_from_what_is_stored(client, lists, xero, failure):
    xero.sync_answer = failure
    body = call(client, lists, "get", "/settings/xero").json()
    assert body["live"] is True and len(body["account_codes"]) == 2


def test_a_company_with_no_working_token_is_not_live(client, lists, xero):
    xero.token_problem = XeroTokenUnavailable(reconnect=True)
    assert call(client, lists, "get", "/settings/xero").json()["live"] is False


def test_the_token_service_unreachable_is_a_503_not_not_connected(client, lists, xero):
    xero.token_problem = XeroTokenUnavailable(reconnect=False)
    resp = call(client, lists, "get", "/settings/xero")
    assert (resp.status_code, resp.json()) == (503, {"error": xero_cards.UNREACHABLE})
    # a disconnected company still has its organisation, so it is asked too: never "Xero's settings"
    assert xero_cards.UNREACHABLE == "I couldn't load these settings just now. Try again in a moment."


def test_a_company_never_connected_is_not_live_and_xero_is_never_asked(client, shop, xero):
    body = call(client, shop, "get", "/settings/xero").json()
    assert body["live"] is False and xero.syncs == []
    assert body["account_codes"] == [], "no stored accounts yet: nothing to tick"


# ---- what a save writes ----------------------------------------------------------------------


def test_a_saved_choice_no_longer_active_is_still_offered(client, lists, xero):
    call(client, lists, "put", "/settings/xero/mapping", MAPPING)
    AccountInfo.objects.filter(xero_account_id="acc-owner").update(status="INACTIVE")
    body = call(client, lists, "get", "/settings/xero").json()
    assert "acc-owner" in {o["id"] for o in _field(body, "owners_account")["options"]}
    assert _field(body, "owners_account")["selected"] == "acc-owner"


@pytest.mark.parametrize("live", [True, False], ids=["live", "without-xero"])
def test_a_saved_account_archived_in_xero_is_shown_and_marked(client, lists, xero, live):
    """2026-11-13: a Petty Cash Account archived in Xero read as an ordinary "Petty Cash", and
    every publish failed on it. It stays selected, marked, so the person knows to choose again."""
    call(client, lists, "put", "/settings/xero/mapping", MAPPING)
    AccountInfo.objects.filter(xero_account_id="acc-pc").update(status="ARCHIVED")
    xero.listed = live

    body = call(client, lists, "get", "/settings/xero").json()
    assert body["live"] is live
    main_bank = _field(body, "main_bank")
    assert main_bank["selected"] == "acc-pc" and main_bank["archived"] is True
    assert "acc-pc" in {o["id"] for o in main_bank["options"]}
    assert _field(body, "deposit_bank")["archived"] is False
    assert _field(body, "cashsale_contact")["archived"] is False


@pytest.mark.parametrize("live", [True, False], ids=["live", "without-xero"])
def test_a_saved_contact_archived_in_xero_is_marked_and_no_other_archived_one_is_offered(client, lists, xero, live):
    """2026-11-17: Company of Friends' cash sale contact, archived in Xero, read as an ordinary
    choice, and every publish of its cash sales failed on it. It stays selected, marked; a contact
    archived and not chosen is not offered."""
    XeroContactSync.objects.create(entity_id=lists.entity.id, xero_contact_id="con-old", name="Old Customer",
                                   record_status="archived")
    call(client, lists, "put", "/settings/xero/mapping", MAPPING)
    XeroContactSync.objects.filter(xero_contact_id="con-1").update(record_status="archived")
    xero.listed = live

    body = call(client, lists, "get", "/settings/xero").json()

    assert body["live"] is live
    contact = _field(body, "cashsale_contact")
    assert contact["selected"] and contact["archived"] is True
    assert next(o for o in contact["options"] if o["id"] == contact["selected"])["name"] == "Cash Customer"
    assert "Old Customer" not in {o["name"] for o in contact["options"]}


@pytest.mark.parametrize("live", [True, False], ids=["live", "without-xero"])
def test_a_saved_contact_whose_xero_copy_reads_archived_is_marked_and_off_the_options(client, lists, xero, live):
    """Tonari's "Cash Memo" (the user, 2026-12-29): accounts-api's sync no longer archives Minty's row;
    it marks the copy (``xero_contact.status``) ARCHIVED. A saved contact so marked stays selected,
    marked; one so marked and not chosen is not offered; Xero listing it again clears the mark."""
    from minty_db.models import XeroContact

    call(client, lists, "put", "/settings/xero/mapping", MAPPING)
    XeroContactSync.objects.filter(xero_contact_id="con-1").update(xero_org_id=ORG)
    XeroContactSync.objects.create(entity_id=lists.entity.id, xero_contact_id="con-2", name="Cash Memo",
                                   xero_org_id=ORG)
    for guid, name in (("con-1", "Cash Customer"), ("con-2", "Cash Memo")):
        XeroContact.objects.create(entity_id=lists.entity.id, xero_org_id=ORG, xero_guid=guid, name=name,
                                   status="ARCHIVED")
    xero.listed = live

    contact = _field(call(client, lists, "get", "/settings/xero").json(), "cashsale_contact")
    assert contact["selected"] and contact["archived"] is True
    assert "Cash Memo" not in {o["name"] for o in contact["options"]}

    XeroContact.objects.filter(entity_id=lists.entity.id).update(status="ACTIVE")
    contact = _field(call(client, lists, "get", "/settings/xero").json(), "cashsale_contact")
    assert contact["archived"] is False and "Cash Memo" in {o["name"] for o in contact["options"]}


def test_an_account_is_chosen_by_its_id_or_its_code(client, lists, xero):
    resp = call(client, lists, "put", "/settings/xero/mapping", {**MAPPING, "cashsale_account": "200"})
    assert resp.status_code == 200
    saved = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert AccountInfo.objects.get(id=saved.cash_sale_account_id).xero_account_id == "acc-sales"


def test_ticking_codes_lists_a_newly_eligible_account(client, lists, xero):
    AccountInfo.objects.create(entity_id=lists.entity.id, type="OVERHEADS", name="Rent", xero_code="469",
                               xero_account_id="acc-rent", status="ACTIVE")
    # Not listed yet, so it alone can't be the one ticked code (Flask's rule)...
    refused = call(client, lists, "put", "/settings/xero/account-codes", {"codes": ["469"]})
    assert refused.json() == {"error": "Pick at least one account code."}
    # ...but alongside a listed one, the save lists it ticked.
    body = call(client, lists, "put", "/settings/xero/account-codes", {"codes": ["400", "469"]}).json()
    assert {c["code"]: c["selected"] for c in body["account_codes"]} == {"400": True, "404": False, "469": True}


# ---- a company that banks all its sales (owner's brief, 2026-11-10) -----------------------------


def test_a_xero_company_banking_all_its_sales_needs_no_cash_sale_account_or_contact(client, lists, xero):
    from petty_cash.services.xero_settings import missing_slots

    # a restaurant (with no type it would be "None of these": Cash only, so no other sales codes)
    Entity.objects.filter(id=lists.entity.id).update(uses_sales_cash=False, business_type="fnb")
    read = call(client, lists, "get", "/settings/xero").json()
    assert {f["key"] for f in read["mapping"] if f["optional"]} == {
        "cashsale_account", "cashsale_contact", "electronicsale_account", "deliverysale_account"}
    resp = call(client, lists, "put", "/settings/xero/mapping",
                {**MAPPING, "cashsale_account": "", "cashsale_contact": ""})
    assert resp.status_code == 200, resp.json()
    saved = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert (saved.cash_sale_account_id, saved.cash_sale_contact_id) == (None, None)
    missing = missing_slots(lists.entity.id)
    assert "Cash Sale Account" not in missing and "Cash Sale Contact" not in missing


# ---- one account code per sales account (owner, 2026-11-17: "each sales should be tied") --------


def test_each_ticked_sales_account_has_its_own_optional_code(client, lists, xero):
    body = call(client, lists, "get", "/settings/xero").json()
    for key, label in (("electronicsale_account", "Electronic Payment sales account code"),
                       ("deliverysale_account", "Delivery sales account code")):
        field = _field(body, key)
        assert (field["label"], field["optional"]) == (label, True)
        assert {o["id"] for o in field["options"]} == {"acc-sales"}  # the sales list, as Cash Sales'
    resp = call(client, lists, "put", "/settings/xero/mapping",
                {**MAPPING, "electronicsale_account": "200", "deliverysale_account": ""})
    assert resp.status_code == 200, resp.json()
    saved = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert AccountInfo.objects.get(id=saved.electronic_sale_account_id).xero_account_id == "acc-sales"
    assert saved.delivery_sale_account_id is None


def test_an_unticked_sales_account_hides_its_code_and_keeps_it(client, lists, xero):
    call(client, lists, "put", "/settings/xero/mapping", MAPPING)
    Entity.objects.filter(id=lists.entity.id).update(sells_delivery=False)
    body = call(client, lists, "get", "/settings/xero").json()
    assert "deliverysale_account" not in {f["key"] for f in body["mapping"]}
    sent = {k: v for k, v in MAPPING.items() if k != "deliverysale_account"}
    assert call(client, lists, "put", "/settings/xero/mapping", sent).status_code == 200
    saved = EntityPettycashSettings.objects.get(entity_id=lists.entity.id)
    assert saved.delivery_sale_account_id is not None, "a hidden code is kept for when it comes back"


def test_a_live_company_also_offers_its_minty_made_contacts_and_saves_one(client, lists, xero):
    """One contact list (the owner's decisions doc C3, 2026-11-19): a contact made in Minty that
    isn't in Xero yet is offered beside the synced ones, named by its own id, and saved by it; it goes
    to Xero at its first publish (C1). A merged-away contact is never offered."""
    own = XeroContactSync.objects.create(entity_id=lists.entity.id, name="Walk-in", source="user")
    kept = XeroContactSync.objects.get(xero_contact_id="con-1")
    XeroContactSync.objects.create(entity_id=lists.entity.id, name="Old Walk-in", source="user",
                                   record_status="archived", merged_into_id=kept.id)

    body = call(client, lists, "get", "/settings/xero").json()
    assert _field(body, "cashsale_contact")["options"] == [{"id": "con-1", "name": "Cash Customer"},
                                                         {"id": str(own.id), "name": "Walk-in"}]

    resp = call(client, lists, "put", "/settings/xero/mapping", {**MAPPING, "cashsale_contact": str(own.id)})
    assert resp.status_code == 200, resp.json()
    assert EntityPettycashSettings.objects.get(entity_id=lists.entity.id).cash_sale_contact_id == own.id


def test_a_code_several_accounts_share_is_listed_once_and_ticked_if_any_is(client, lists, xero):
    """The owner, 2026-12-09: several accounts may share one Xero account (and so its code)."""
    second = AccountInfo.objects.create(entity_id=lists.entity.id, type="EXPENSE", name="Bank Fees", xero_code="404",
                                        xero_account_id="acc-fee", status="ACTIVE", code="6120")
    EntityAccountXero.objects.create(account_id=second.id, name="Bank Fees", type="EXPENSE", xero_account_id="acc-fee",
                                     is_active=True)

    body = call(client, lists, "get", "/settings/xero").json()

    assert body["account_codes"] == [{"code": "400", "name": "Advertising", "selected": True},
                                     {"code": "404", "name": "Bank Fees", "selected": True}]
