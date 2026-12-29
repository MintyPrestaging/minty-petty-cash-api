"""Publishing a report to Xero: the start, then the work in the background.

Ported from Flask in Phase 3 of the Flask retirement (2026-11-05). It replaces the call to Flask's
``POST /api/internal/xero/publish``. The Flask sources:
- ``xero/services/publish_start.py``: ``start_publish``;
- ``xero/services/publish.py``: ``process_xero_integration_background``.

**The start**, in Flask's order:
1. the Xero token (accounts-api's token service);
2. the company's Xero settings;
3. a connection re-sync when the company isn't marked connected;
4. the report (never a draft);
5. the system-account check;
5b. the currencies (2026-11-24): the organisation's base currency from Xero's ``Organisation`` must be
   the company's, or nothing is sent (Xero can't change its base currency, so the sentence points at
   Minty's). Xero not answering only logs: every entry names the company's currency, so Xero itself
   refuses one its organisation doesn't use;
6. ``SELECT ... FOR UPDATE NOWAIT`` and ``publishing_status = publishing``, so a second click is a
   409. Then the worker starts on its own thread.

**The worker** puts the report into Xero (``petty_cash/xero/steps.py``). After a failed publish it
retries only the parts that failed. Then it stamps the report:
- **completed:** ``status = published`` and ``xero_integrated`` on;
- **failed:** a ``publish_failed`` history row holding the reasons.

It never leaves a report ``publishing``.

Deliberate differences from Flask:
- The worker asks for its own token rather than reusing the start's.
- A worker that can't get a token writes a reason ("Xero connection has expired" / "could not reach
  Xero"); Flask wrote none, so the page showed a failure with no reason.
- The history rows name the person who published; Flask's named the company's connector.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotYet

import requests
from django.conf import settings
from django.db import DatabaseError, close_old_connections, connection, transaction
from django.utils import timezone
from minty_db.models import (
    AccountInfo,
    Entity,
    EntityPettycashSettings,
    Report,
    ReportExpense,
    ReportHistory,
    XeroAccount,
    XeroContactSync,
    XeroReportSync,
)
from minty_shared import logctx, ratelimit
from minty_shared.django import xero_gate
from minty_shared.django.ui_events import record_job_error

from core.xero_tokens import XeroTokenUnavailable, xero_token
from petty_cash.services.publish_reasons import latest_reason_items
from petty_cash.services.reports import currency_code
from petty_cash.services.xero_settings import minty_on_its_own, missing_slots
from petty_cash.xero import client
from petty_cash.xero import errors as pub_err
from petty_cash.xero.steps import Run, publish_report, system_account_errors

logger = logging.getLogger("petty-cash-api")

STARTED = "Publishing to Xero. This can take a few minutes."
ALREADY = "Publishing already in progress. Please wait..."
DRAFT = "This report is still a draft. Submit the day before publishing it."
RECONNECT = "I've lost access to your Xero account. Mind reconnecting it in Settings?"
#: An archived contact the publish would restore, but another active contact has its name.
NAME_TAKEN = "{name} is archived and another contact has its name. Merge them in Settings, then publish."
XERO_UNANSWERED = "Xero didn't answer just now. Mind trying again in a moment?"
#: Xero refusing for its rate limit (429) at the start, when the wait is too long for a person to sit
#: through (``minty_shared.ratelimit``, 2026-12-23).
NO_TOKEN_SERVICE = "I couldn't reach Xero to start the publish. Try again in a moment."
#: Petty Cash Settings not finished (the user, 2026-12-11: the three Petty Cash contacts are set there,
#: and the app's pop-up links there). ``INCOMPLETE_CONTACTS`` when only contacts are missing.
INCOMPLETE = "Finish Petty Cash Settings before publishing: {missing}."
INCOMPLETE_CONTACTS = "Set the Petty Cash contacts in Petty Cash Settings before publishing: {missing}."
#: ``missing_slots``' contact labels as Petty Cash Settings (minty-web) names them.
CONTACT_LABELS = {"Cash Sale Contact": "Cash Sales contact", "Owners Contact": "Director / Responsible person",
                  "Discrepancy Contact": "Discrepancy contact"}
#: A company keeping its books in Minty with no Xero organisation (Xero optional, 2026-11-10).
NOT_IN_XERO = "This entity keeps its books in Minty and isn't connected to Xero, so there's nowhere to publish to."
#: Connecting Xero later (Settings Phase 2, 2026-11-11): signed in, the accounts not matched yet.
STILL_MATCHING = ("Finish matching your accounts to Xero first (Settings, under Integration), then publish.")
#: Phase 3 of the matching (owner, 2026-11-12): an open matching for these holds every publish; a
#: change of the matches (``change``) doesn't - the company stays connected meanwhile.
HOLDING_MATCHES = ("first", "new_accounts", "new_org")
#: A stale match: an account the report uses isn't in the company's current organisation, or Xero
#: archived it. (Suppliers aren't held: the publish re-creates one Xero doesn't know, as it always has.)
STALE_ACCOUNT = ("{name} ({code}) isn't matched to your Xero organisation. Match it in Settings, under "
                 "Integration, then publish again.")
#: The owner's decisions doc A3 (2026-11-19): an account Xero archived or removed is mapped again.
ARCHIVED_ACCOUNT = ("{name} ({code}) is archived in Xero. Please check it in Xero, then map this account to the one you want to "
                    "use (Settings, under General), and publish again.")
#: The organisation's base currency isn't the company's (2026-11-24): nothing is sent.
CURRENCY_MISMATCH = ("Xero uses {xero} for {org}, but this entity uses {minty} in Minty, so nothing was sent. "
                     "Disconnect Xero in Settings, change the entity's currency to {xero}, then connect again.")
CONNECTIONS_URL = "https://api.xero.com/connections"
#: Asking Xero about an archived account holds the Publish click: short.
ACCOUNT_TIMEOUT = (5, 15)


class PublishRefused(Exception):
    """A publish that can't start: the sentence, the status, whether Xero must be connected again,
    and anything else the answer carries (``extra``)."""

    def __init__(self, message: str, status: int, *, reconnect: bool = False, extra: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.reconnect = reconnect
        self.extra = extra or {}


def _active_in_xero(org: str, access_token: str, guid: str) -> bool:
    """Whether Xero (``GET /Accounts/{id}``) says account ``guid`` is ACTIVE. Any other answer, or Xero
    not answering, is False (logged). Xero only - no rows read or written, so the start can ask it on
    another thread (``_XeroChecks``)."""
    try:
        response = client.send("get", f"{settings.XERO_API_BASE_URL}/Accounts/{guid}",
                               headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json",
                                        "Xero-Tenant-Id": org}, timeout=ACCOUNT_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("Publish: Xero unreachable checking archived account %s: %s", guid, exc)
        return False
    if response.status_code != 200:
        logger.warning("Publish: Xero answered %s checking archived account %s", response.status_code, guid)
        return False
    try:
        found = (response.json() or {}).get("Accounts") or []
    except ValueError:
        logger.warning("Publish: Xero's answer for archived account %s was not JSON", guid)
        return False
    return bool(found) and str(found[0].get("Status") or "").strip().upper() == "ACTIVE"


def _restored_in_xero(entity_id, org: str, access_token: str, account: AccountInfo, active=None) -> bool:
    """Ask Xero whether an account the copies hold as archived is ACTIVE again (``active(guid)`` when
    the start asked already, else ``_active_in_xero``). The copies change only when accounts-api's
    sync runs (opening Settings), so an account restored in Xero since then would hold every publish
    (2026-11-18, Dine at Venus 2 - Demo). ACTIVE: the copy and ``account_info`` read ACTIVE again, as
    the next sync would make them. Any other answer, or Xero not answering, keeps the stored word."""
    guid = account.xero_account_id
    if not (active(guid) if active else _active_in_xero(org, access_token, guid)):
        return False
    XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=org, xero_guid=guid).update(
        status="ACTIVE", synced_at=timezone.now())
    AccountInfo.objects.filter(id=account.id).exclude(status="ACTIVE").update(status="ACTIVE")
    logger.info("Publish: account %s (%s) is active in Xero again; its stored status updated", account.id, guid)
    return True


def _report_accounts(entity: Entity, report: Report) -> tuple[list[AccountInfo], dict]:
    """The report's accounts (its expense lines' and daily closing's) and the organisation's copies,
    ``{xero_guid: status}``."""
    account_ids = set(ReportExpense.objects.filter(report_id=report.id).values_list("account_id", flat=True))
    row = EntityPettycashSettings.objects.filter(entity_id=entity.id).first()
    if row is not None:
        account_ids |= {row.pettycash_account_id, row.bank_account_id, row.cash_addition_bank_account_id,
                        row.cash_sale_account_id,
                        row.director_account_id, row.discrepancy_account_id, row.discrepancy_bank_account_id,
                        row.electronic_sale_account_id, row.delivery_sale_account_id}
    account_ids.discard(None)
    copies = dict(XeroAccount.objects.filter(entity_id=entity.id, xero_org_id=str(entity.xero_org_id or ""))
                  .values_list("xero_guid", "status"))
    accounts = sorted(AccountInfo.objects.filter(id__in=account_ids), key=lambda a: (a.xero_code or "", a.name))
    return accounts, copies


def _archived_copies(accounts: list[AccountInfo], copies: dict) -> list[str]:
    """The Xero ids of the accounts the copies hold as archived - the ones ``stale_matches`` asks Xero."""
    return [a.xero_account_id for a in accounts
            if a.xero_account_id and a.xero_account_id in copies and copies[a.xero_account_id] != "ACTIVE"]


def stale_matches(entity: Entity, report: Report, access_token: str | None = None, active=None) -> list[str]:
    """The report's accounts that aren't in the company's current Xero organisation, or that Xero
    archived, one sentence each (Phase 3 of the matching, owner 2026-11-12) - nothing is sent then. An
    account is stale with no Xero id, or with one the organisation's copies don't hold (when the
    company has copies at all: older data without them isn't held). The report's expense lines and
    daily closing's accounts. Suppliers aren't held: the publish re-creates one Xero doesn't know.
    With ``access_token``, an account the copies hold as archived is asked of Xero first
    (``_restored_in_xero``; ``active(guid)`` is the start's answer, asked at once with its other
    checks)."""
    org = str(entity.xero_org_id or "")
    accounts, copies = _report_accounts(entity, report)
    out = []
    for account in accounts:
        named = {"name": account.name, "code": account.xero_code or account.code or "-"}
        if not account.xero_account_id or (copies and account.xero_account_id not in copies):
            out.append(STALE_ACCOUNT.format(**named))
        elif copies and copies[account.xero_account_id] != "ACTIVE" and not (
                access_token and _restored_in_xero(entity.id, org, access_token, account, active)):
            out.append(ARCHIVED_ACCOUNT.format(**named))
    if out:
        logger.info("Publish: report %s refused - %s stale match(es) for organisation %s", report.id, len(out), org)
    return out


def _contacts_sent(entity: Entity, report: Report) -> list[XeroContactSync]:
    """The contacts this day sends to Xero: each expense line's supplier, and daily closing's
    contacts of the steps with an amount (``_needed_contacts``)."""
    ids = set(ReportExpense.objects.filter(report_id=report.id, contact_id__isnull=False)
              .values_list("contact_id", flat=True))
    row = EntityPettycashSettings.objects.filter(entity_id=entity.id).first()
    if row is not None:
        ids |= {cid for cid, _label in _needed_contacts(row, report) if cid}
    return list(XeroContactSync.objects.filter(id__in=ids).order_by("name"))


#: How long the start waits for Xero's answers about the day's contacts while the person waits on
#: the button (TESTING 2026-12-29: 5.6-9.9 s to the 202, each check waiting its turn at the shared
#: Xero budget). Contacts not answered by then are the worker's, which checks each one as it sends it.
CONTACT_CHECK_SECONDS = 2.0
#: The start's Xero questions asked at once: the gate lets a person's calls take all four of an
#: organisation's slots (``minty_shared.django.xero_gate.SLOTS``).
START_CALLS_AT_ONCE = 4


class _XeroChecks:
    """The start's questions to Xero, asked at once (TESTING 2026-12-29: one after another, the 202
    took 2.9-4.6 s): the connection list, the organisation's currency, each account the copies hold
    as archived and each linked contact. Only the calls run on the ``START_CALLS_AT_ONCE`` threads -
    every row is read before they start and written after, on the request's thread - and the start
    reads the answers in its old order, so the same refusal wins. A contact's answer is waited for
    until ``CONTACT_CHECK_SECONDS`` after the asking began (``NotYet`` past that). ``close()`` drops
    whatever hasn't started."""

    def __init__(self, entity: Entity, report: Report, token) -> None:
        from petty_cash.xero.contacts import in_xero

        access = self._access = token.access_token
        self._org = str(entity.xero_org_id or "")
        self.contacts = _contacts_sent(entity, report)
        accounts, copies = _report_accounts(entity, report)
        self._pool = ThreadPoolExecutor(max_workers=START_CALLS_AT_ONCE, thread_name_prefix="publish-check")
        self._began = time.monotonic()
        self._connections = self._ask(_connections, entity.id, access)
        self._organisation = (self._ask(client.organisation, access, str(token.xero_org_id or entity.xero_org_id),
                                        entity.id) if currency_code(entity.id) else None)
        self._accounts = {guid: self._ask(_active_in_xero, self._org, access, guid)
                          for guid in _archived_copies(accounts, copies)}
        self._contacts = {c.id: self._ask(in_xero, access, str(token.xero_org_id), c.xero_contact_id)
                          for c in self.contacts if c.xero_contact_id}

    def _ask(self, fn, *args) -> Future:
        # a context copy each: one copy can't be entered by two threads at once
        return self._pool.submit(logctx.carry_context(fn), *args)

    def connections(self) -> list | None:
        return self._connections.result()

    def organisation(self):
        return self._organisation.result() if self._organisation else None

    def account_active(self, guid: str) -> bool:
        asked = self._accounts.get(guid)  # one archived since the rows were read: asked now
        return asked.result() if asked else _active_in_xero(self._org, self._access, guid)

    def contact(self, contact: XeroContactSync) -> dict | None:
        """Xero's contact, or None when Xero no longer has it; raises ``XeroContactUnavailable``, or
        ``NotYet`` once ``CONTACT_CHECK_SECONDS`` have passed."""
        left = self._began + CONTACT_CHECK_SECONDS - time.monotonic()
        return self._contacts[contact.id].result(timeout=max(0.0, left))

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def restore_archived(entity: Entity, report: Report, checks: _XeroChecks) -> list[dict]:
    """The day's archived contacts, checked before anything is sent: ``[{id, name}]`` of each one
    archived in Minty and brought back, A to Z.

    - Archived in Minty (``record_status``, not merged): active again (the owner's rule, 2026-12-02).
      If another active contact of the company has its name, nothing is changed and the publish is
      refused (``NAME_TAKEN``).
    - Archived in Xero (asked live; the sync copies only active contacts): merged into another ->
      followed through accounts-api's relink, as before; otherwise the publish is refused, 409
      ``contact_archived`` with the contact (the user, 2026-12-11, replacing the owner's 2026-12-02
      restore in Xero): Minty never sets it ACTIVE there. Xero or accounts-api not answering -> 503.
      **Xero refusing for its rate limit is not a refusal (2026-12-29):** the start goes on and
      the rest of the checks are left to the worker, which checks each contact again as it sends
      it (an archived one fails its entry with ``ARCHIVED_IN_XERO``). On 28 Dec the next day's
      start was refused 503 while the day before was still publishing. **The same after
      ``CONTACT_CHECK_SECONDS``** (TESTING, 2026-12-29): no answer is waited for once the start
      has spent that long on them, so the button answers in about two seconds however busy the
      organisation's Xero budget is. The contacts are asked at once (``checks``, ``_XeroChecks``).

    Every linked contact is asked of Xero before anything changes, so a refusal leaves Xero and
    Minty's rows as they were. A contact not linked yet is searched by name at publish (C1): one
    Xero has only archived fails its entry there (``xero_id_for``) - asking here would add a search
    per contact to the click."""
    from minty_shared import names

    from petty_cash.services.expenses import org_scope
    from petty_cash.xero.contacts import (
        ARCHIVED_IN_XERO,
        RelinkRefused,
        XeroContactUnavailable,
        relink,
    )

    contacts = checks.contacts
    in_minty = [c for c in contacts if c.record_status == "archived" and c.merged_into_id is None]
    if in_minty:
        active = list(XeroContactSync.objects.filter(entity_id=entity.id, record_status="active",
                                                     merged_into__isnull=True).filter(org_scope(entity.id))
                      .values_list("name", flat=True))
        taken = [c for c in in_minty if any(names.same_name(c.name, other) for other in active)]
        if taken:
            raise PublishRefused("\n".join(NAME_TAKEN.format(name=c.name) for c in taken), 409)
    restored = {c.id: c for c in in_minty}
    merges = []
    for contact in contacts:
        if not contact.xero_contact_id:
            continue  # not in Xero yet: found or made at publish (C1)
        try:
            found = checks.contact(contact)
        except NotYet:
            logger.info("Publish: report %s's contact checks stopped after %.0f s; the worker checks the rest as "
                        "it sends", report.id, CONTACT_CHECK_SECONDS)
            break
        except XeroContactUnavailable as unavailable:
            if unavailable.status == 429:
                logger.info("Publish: Xero is busy checking report %s's contacts; the worker checks them as "
                            "it sends", report.id)
                break
            raise PublishRefused(XERO_UNANSWERED, 503) from None
        if found is None or str(found.get("ContactStatus") or "ACTIVE").upper() != "ARCHIVED":
            continue  # active, or lost (found or made again at publish)
        target = found.get("MergedToContactID")
        if not target:
            logger.info("Publish: report %s refused - contact %s (%s) is archived in Xero", report.id, contact.id,
                        contact.xero_contact_id)
            raise PublishRefused(ARCHIVED_IN_XERO.format(name=contact.name), 409, extra={
                "code": "contact_archived", "contact": {"id": str(contact.id), "name": contact.name}})
        merges.append((contact, target))
    for contact, target in merges:
        try:
            relink(entity.id, contact.id, target, "merged_in_xero")
        except RelinkRefused as refused:
            raise PublishRefused(refused.message, refused.status) from None
        logger.info("Publish: contact %s followed Xero's merge into %s", contact.id, target)
        restored.pop(contact.id, None)
    if in_minty:
        XeroContactSync.objects.filter(id__in=[c.id for c in in_minty if c.id in restored]).update(
            record_status="active")
        logger.info("Publish: %s contact(s) archived in Minty restored for report %s", len(in_minty), report.id)
    return [{"id": str(c.id), "name": c.name} for c in sorted(restored.values(), key=lambda c: c.name.lower())]


def _needed_contacts(row: EntityPettycashSettings, report: Report) -> list[tuple]:
    """Daily closing's contacts THIS day sends, with the name Settings gives each field. Only the
    steps with an amount use one: cash sales, a personal withdrawal, a counted difference."""
    needed = []
    if report.cashsale_total and report.cashsale_total > 0:
        needed.append((row.cash_sale_contact_id, "Cash Sales contact"))
    if report.cash_addition and report.cash_addition > 0 and report.cash_addition_type != "company":
        needed.append((row.director_contact_id, "Director / Responsible person"))
    if report.discrepancy_amount and report.discrepancy_type in ("over", "short"):
        needed.append((row.discrepancy_contact_id, "Discrepancy contact"))
    return needed


def currency_mismatch(entity_id, access_token: str, org: str, organisation=None) -> str | None:
    """The sentence when the organisation's base currency (Xero's ``Organisation``) isn't the
    company's; None when they match, when the company has no currency (each step then refuses with
    its reason), or when Xero can't tell - logged, as every entry names the company's currency.
    ``organisation()`` is the start's answer, asked at once with its other checks."""
    minty = currency_code(entity_id)
    if not minty:
        return None
    found = organisation() if organisation else client.organisation(access_token, org, entity_id)
    if found is None:
        return None
    xero, name = found
    if xero == minty.upper():
        return None
    logger.warning("Publish: company %s uses %s but its Xero organisation %s uses %s; refused", entity_id, minty,
                   org, xero)
    return CURRENCY_MISMATCH.format(xero=xero, minty=minty, org=name or "your Xero organisation")


def sync_connection_status(entity: Entity, access_token: str) -> None:
    """The company's ``status`` from Xero's own list of connections (Flask's
    ``sync_entity_xero_status``): disconnected when its organisation is no longer listed. Never the
    other way (2026-12-14): Xero lists an organisation another company may hold, and connecting is
    accounts-api's callback's job, which checks the claim (``uq_entities_connected_xero_org``).
    Xero not answering keeps the status as it is (logged). ``entity.status`` follows. The start
    asks ``_connections`` at once with its other checks and applies it with ``_apply_connections``."""
    _apply_connections(entity, _connections(entity.id, access_token))


def _connections(entity_id, access_token: str) -> list | None:
    """Xero's list of connections, or None when Xero doesn't give it (logged). Xero only - no rows."""
    try:
        response = client.send("get", CONNECTIONS_URL, headers={"Authorization": f"Bearer {access_token}"},
                               timeout=(10, 30))
    except requests.RequestException as exc:
        logger.warning("Publish: Xero connections unreachable for company %s: %s", entity_id, exc)
        return None
    if response.status_code != 200:
        logger.warning("Publish: Xero connections answered %s for company %s; status kept", response.status_code,
                       entity_id)
        return None
    try:
        return response.json() or []
    except ValueError:
        logger.warning("Publish: Xero connections answer unreadable for company %s; status kept", entity_id)
        return None


def _apply_connections(entity: Entity, answer: list | None) -> None:
    """``sync_connection_status``'s rows: disconnected when the organisation isn't in ``answer``."""
    if answer is None:
        return
    try:
        listed = any(c.get("tenantId") == str(entity.xero_org_id) for c in answer)
    except AttributeError:
        logger.warning("Publish: Xero connections answer unreadable for company %s; status kept", entity.id)
        return
    if not listed and entity.status != "disconnected":
        Entity.objects.filter(id=entity.id).update(status="disconnected")
        entity.status = "disconnected"
        logger.info("Publish: company %s is no longer connected in Xero; status updated", entity.id)


def start_publish(entity_id, report: Report, person, republish_all: bool = False) -> dict:
    """Start the publish of ``report`` (this company's, viewable, ``REPORT_PUBLISH`` - checked by the
    route). ``republish_all``: the pop-up's Republish all (2026-12-24) - every step, not only what
    failed, and an entry deleted in Xero made again. The 202 answer; raises ``PublishRefused``."""
    entity = Entity.objects.get(id=entity_id)
    if (entity.setup_mode == "minty" and entity.xero_org_id) or entity.xero_matching in HOLDING_MATCHES:
        # An organisation is recorded but the accounts aren't matched (a first connect, a new
        # organisation, accounts added meanwhile): nothing goes to Xero until Finish.
        raise PublishRefused(STILL_MATCHING, 409)
    if minty_on_its_own(entity_id):
        raise PublishRefused(NOT_IN_XERO, 409)
    try:
        token = xero_token(entity_id)
    except XeroTokenUnavailable as unavailable:
        if unavailable.reconnect:
            raise PublishRefused(RECONNECT, 400, reconnect=True) from None
        raise PublishRefused(NO_TOKEN_SERVICE, 503) from None
    missing = missing_slots(entity_id)
    if missing:
        named = [CONTACT_LABELS.get(label, label) for label in missing]
        sentence = INCOMPLETE_CONTACTS if all(label in CONTACT_LABELS for label in missing) else INCOMPLETE
        raise PublishRefused(sentence.format(missing=", ".join(named)), 400,
                             extra={"code": "settings_incomplete", "missing": named})
    if entity.status == "disconnected":
        # Only accounts-api's connect makes it connected again (``sync_connection_status``).
        logger.warning("Publish: company %s is marked disconnected; refused, reconnect asked", entity_id)
        raise PublishRefused(RECONNECT, 400, reconnect=True)
    # Xero's questions asked at once, the answers read below in the old order (TESTING 2026-12-29)
    checks = _XeroChecks(entity, report, token)
    try:
        # Asked every time, `connected` included (2026-12-23): Minty removed under Xero's Connected Apps
        # leaves the token working and the company reading connected, and Xero then answers 403 to
        # everything - ten companies were told to "try again" on 2026-12-21.
        _apply_connections(entity, checks.connections())
        if entity.status == "disconnected":
            logger.warning("Publish: company %s is no longer connected in Xero; refused, reconnect asked", entity_id)
            raise PublishRefused(RECONNECT, 400, reconnect=True)
        if report.status == "draft":
            raise PublishRefused(DRAFT, 409)
        errors = system_account_errors(entity_id, report.id)
        if errors:
            # each line and its account named (2026-12-24: one line read only "System accounts are not
            # allowed to be published to Xero.")
            if len(errors) == 1:
                message = (f"Expense '{errors[0]['expense']}' is on {errors[0]['account']}, a Xero system account "
                           "that can't take an expense. Choose another account for it, then publish again.")
            else:
                listed = "\n".join(f"• Expense '{e['expense']}' - {e['account']}" for e in errors)
                message = (f"These lines are on Xero system accounts, which can't take an expense:\n{listed}\n\n"
                           "Choose another account for each, then publish again.")
            # the page shows these as a pop-up, one line each (2026-12-25: a fading toast lost the breaks)
            raise PublishRefused(message, 400, extra={
                "code": "system_account",
                "lines": [{"expense": e["expense"], "account": e["account"]} for e in errors]})
        mismatch = currency_mismatch(entity_id, token.access_token, str(token.xero_org_id or entity.xero_org_id),
                                     checks.organisation)
        if mismatch:
            raise PublishRefused(mismatch, 409)
        stale = stale_matches(entity, report, token.access_token, checks.account_active)
        if stale:
            raise PublishRefused("\n".join(stale), 409)
        restored = restore_archived(entity, report, checks)
    finally:
        checks.close()

    try:
        with transaction.atomic():
            locked = Report.objects.select_for_update(nowait=True).get(id=report.id)
            if locked.publishing_status == "publishing":
                raise PublishRefused(ALREADY, 409)
            # Before the flip: the worker retries only the failed parts of a failed publish.
            prior = locked.publishing_status
            locked.publishing_status = "publishing"
            locked.save(update_fields=["publishing_status"])
    except DatabaseError as exc:  # NOWAIT: another start holds the row
        logger.warning("Publish: report %s is locked by another start: %s", report.id, exc)
        raise PublishRefused(ALREADY, 409) from None

    try:
        threading.Thread(target=logctx.carry_context(_in_background),
                         args=(entity_id, report.id, getattr(person, "id", None), prior, republish_all),
                         daemon=True).start()
    except Exception:
        _unstick(report.id)
        raise
    logger.info("Publish: started for report %s", report.id)
    return {"publishing_status": "publishing", "message": STARTED, "restored_contacts": restored}


def _unstick(report_id) -> None:
    """Never leave a report ``publishing``: nothing could then publish, edit or delete it."""
    try:
        Report.objects.filter(id=report_id, publishing_status="publishing").update(publishing_status="failed")
    except DatabaseError:
        logger.exception("Publish: could not put report %s back to failed", report_id)


def _retry_filter(report: Report, prior) -> dict | None:
    """After a failed publish, only the parts that failed; None (everything) when they can't be told."""
    if prior != "failed":
        return None
    targets = pub_err.retry_targets_from_items(latest_reason_items(report))
    if targets["unmappable"] or not (targets["modules"] or targets["expense_ids"]):
        logger.warning("Publish: selective re-publish unavailable for report %s; publishing everything", report.id)
        return None
    logger.info("Publish: selective re-publish for report %s: %s", report.id, targets)
    return {"modules": targets["modules"], "expense_ids": targets["expense_ids"]}


def _snapshot(report_id) -> None:
    """What the publish sent, frozen on each expense line (Xero optional, 2026-11-10): the account's
    code and name and the supplier's name. A published report shows these; no sync or later code
    change rewrites them - only the next publish."""
    rows = list(ReportExpense.objects.filter(report_id=report_id))
    accounts = {a.id: a for a in AccountInfo.objects.filter(id__in=[r.account_id for r in rows if r.account_id])}
    contacts = {c.id: c for c in XeroContactSync.objects.filter(id__in=[r.contact_id for r in rows if r.contact_id])}
    for row in rows:
        account, contact = accounts.get(row.account_id), contacts.get(row.contact_id)
        ReportExpense.objects.filter(id=row.id).update(
            published_account_code=((account.xero_code or "")[:10] or None) if account else None,
            published_account_name=account.name if account else None,
            published_contact_name=contact.name if contact else None,
        )


def _finish(report_id, user_id, result: dict) -> None:
    with transaction.atomic():
        report = Report.objects.select_for_update().get(id=report_id)
        if result.get("failed", 1) == 0:
            report.xero_integrated = True
            report.publishing_status = "completed"
            report.status = "published"
            report.published_at = timezone.now()
            _snapshot(report.id)
            ReportHistory.objects.create(report_id=report.id, user_id=user_id, action="published")
            logger.info("Publish: report %s is in Xero", report.id)
        else:
            report.xero_integrated = False
            report.publishing_status = "failed"
            ReportHistory.objects.create(report_id=report.id, user_id=user_id,
                                         action=pub_err.PublishFailureReason.HISTORY_ACTION_LABEL,
                                         new_value=json.dumps(result.get("reason_items") or []))
            # entries, every step's - not lines (TESTING 2026-12-29: "12 ok" beside "11/12 expense line(s)")
            done = result.get("succeeded", 0)
            logger.warning("Publish: report %s %s: %s %s in Xero, %s failed: %s", report.id,
                           "partly published" if done else "not published", done,
                           "entry" if done == 1 else "entries", result.get("failed"), result.get("reasons"))
        report.save()
        # The record's row says how the run ended, as publishing_status does (TESTING, 2026-12-24:
        # it stayed "completed" after a failed run). A report with nothing in Xero has no row to mark.
        XeroReportSync.objects.filter(report_id=report.id).update(sync_status=report.publishing_status)


#: The job_error rows of a publish (ui_event, 2026-12-22): errors readable from the database alone.
PUBLISH_JOB = "xero_publish_report"


class PublishIncomplete(Exception):
    """Xero took some lines and refused others, or none (a job_error row's class; never raised). Its
    message is counts only: Xero's reasons name suppliers and accounts and stay in the history. Since
    2026-12-29 it names the kinds of Xero's refusals (``3 failed: rate limit, refused, 14 published``;
    ``errors.status_kind``), so the cause is readable from ``ui_event`` (28 Dec: no status anywhere);
    ``ui_event`` stores no digits, so the exact statuses are on the history's items (``xero_status``)."""

    code = "XERO_PUBLISH_FAILED"

    def __init__(self, result: dict):
        kinds: list[str] = []
        for item in result.get("reason_items") or []:
            if item.get("xero_status"):
                kind = pub_err.status_kind(item["xero_status"])
                if kind not in kinds:
                    kinds.append(kind)
        named = f": {', '.join(kinds)}" if kinds else ""
        super().__init__(f"{result.get('failed')} failed{named}, {result.get('succeeded', 0)} published")


#: Seconds a publish worker may spend waiting for Xero in all (2026-12-29): nobody waits on it, and
#: its waits for the organisation's shared budget count too - 180 s ran out on 4 days of ~20 lines
#: published one after another, and the rest failed "busy". Each wait is still at most a minute.
PUBLISH_WAIT_BUDGET = 20 * 60
PUBLISH_LONGEST_WAIT = 60


def _in_background(*args) -> None:
    """The worker thread: its own database connection, closed when it ends."""
    close_old_connections()
    try:
        run_publish(*args)
    finally:
        xero_gate.close()
        connection.close()


def run_publish(entity_id, report_id, user_id, prior, republish_all: bool = False) -> None:
    """The background publish of one report (``republish_all``: see ``start_publish``)."""
    try:
        report = Report.objects.filter(id=report_id).first()
        if report is None:
            logger.error("Publish: report %s is gone", report_id)
            return
        entity = Entity.objects.get(id=entity_id)
        try:
            token = xero_token(entity_id)
        except XeroTokenUnavailable as unavailable:
            reason = pub_err.XERO_AUTH_EXPIRED if unavailable.reconnect else "could not reach Xero, please try again"
            _finish(report_id, user_id, {"failed": 1, "succeeded": 0, "reasons": [reason],
                                         "reason_items": [{"text": reason}]})
            record_job_error(PUBLISH_JOB, unavailable, entity_id=entity_id, user_id=user_id,
                             error_code="XERO_RECONNECT" if unavailable.reconnect else "XERO_UNREACHABLE")
            return
        run = Run(entity=entity, access_token=token.access_token, org=str(token.xero_org_id or entity.xero_org_id),
                  currency=currency_code(entity_id), recreate_gone=republish_all, report_id=report.id,
                  user_id=user_id)
        # a background run waits out Xero's rate limit (2026-12-23) for as long as the work needs (2026-12-29)
        with ratelimit.patient(budget=PUBLISH_WAIT_BUDGET, longest=PUBLISH_LONGEST_WAIT):
            result = publish_report(run, report, None if republish_all else _retry_filter(report, prior))
        _finish(report_id, user_id, result)
        if result.get("failed", 1):
            record_job_error(PUBLISH_JOB, PublishIncomplete(result), entity_id=entity_id, user_id=user_id)
    except Exception as exc:
        logger.exception("Publish: the background publish failed for report %s", report_id)
        record_job_error(PUBLISH_JOB, exc, entity_id=entity_id, user_id=user_id)
    finally:
        _unstick(report_id)
