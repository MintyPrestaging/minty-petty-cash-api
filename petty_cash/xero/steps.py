"""Putting one report into Xero: withdrawal, cash sales, expenses, deposit, discrepancy, then
removing what no longer applies. Flask's ``xero/services/publish.py`` (``xero_integrated_module``
and the step functions it calls), ported in Phase 3 of the Flask retirement (2026-11-05).

Each step answers ``(succeeded, failed)`` and writes its failures into ``run.pfr`` (the
``report_history`` items the publish reasons re-check). A step that succeeds records what Xero
made (``publish_record``), so a republish updates it rather than making a second one.

Differences from Flask, deliberate:
- every Xero call has a timeout (Flask's transfer and invoice posts had none);
- transfers carry the company's currency (owner, 2026-11-06), never a fixed HKD, and so does every
  other entry (2026-11-24): without it Xero books the amount in its own currency, silently;
- a line's supplier that Xero lost is replaced for THIS company's lines only;
- money goes to Xero as the stored 2-place amounts, read exactly.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import requests
from minty_db.models import AccountInfo, Entity, Report, ReportExpense

from petty_cash import money
from petty_cash.money import cents
from petty_cash.services.xero_settings import account_for_role, contact_for_role
from petty_cash.xero import client, publish_record
from petty_cash.xero import errors as pub_err
from petty_cash.xero.contacts import (
    ARCHIVED_IN_XERO,
    XeroBusy,
    XeroContactArchived,
    ensure_contact,
    xero_id_for,
)
from petty_cash.xero.errors import (
    XERO_AUTH_EXPIRED,
    XERO_BUSY,
    XERO_CURRENCY,
    XERO_DELETED,
    XERO_HAS_PAYMENT,
    XERO_NOT_CHANGEABLE,
    XERO_RECONCILED,
    PublishFailureReason,
    currency_refusal,
    translate_xero_error,
)
from petty_cash.xero.receipts import attach_receipts

logger = logging.getLogger("petty-cash-api")

# What each company-wide step depends on (the reasons' re-check): [kind, role].
DEPS_CASH_SALES = [["contact", "cashsale_contact"], ["account", "cash_sale"]]
DEPS_DISCREPANCY = [["contact", "discrepancy_contact"], ["account", "discrepancy_account"], ["account", "pettycash"]]
DEPS_DEPOSIT = [["account", "pettycash"], ["account", "bank"]]
DEPS_WITHDRAWAL_PERSONAL = [["contact", "director_contact"], ["account", "director"], ["account", "pettycash"]]
DEPS_WITHDRAWAL_COMPANY = [["account", "cash_addition_bank"], ["account", "pettycash"]]
#: Xero's system expense accounts by their default codes (497 Bank Revaluations, 498 Unrealised and 499
#: Realised Currency Gains): refused before anything is sent (2026-12-24, TESTING: Xero refuses 498 and
#: takes 499). Minty keeps no copy of Xero's SystemAccount flag yet; a column would make it exact.
SYSTEM_ACCOUNT_CODES = {"497", "498", "499"}
#: Xero refusals the reasons' re-check already reads right from Minty's copies or a fresh try (the
#: supplier's status, a busy Xero, a sign-in): any other refusal is marked ``refused`` and stays open
#: while the line keeps the account sent (2026-12-24: 498 refused, read ACTIVE in the copy).
_RECHECKED_REFUSALS = {"contact is archived in Xero", "contact no longer exists in Xero", XERO_BUSY,
                       XERO_AUTH_EXPIRED, "no permission to post this in Xero"}
#: Reasons only a publish can clear (2026-12-24): the entry's state in Xero, not Minty's copies. A
#: payment or a lock in Xero too (TESTING 2026-12-30: "has a payment" read Fixed in History and the
#: next Republish lost its pop-up) - ``publish_reasons.OPEN_UNTIL_PUBLISHED``.
_CAUSES = {XERO_RECONCILED: "reconciled", XERO_DELETED: "deleted", XERO_HAS_PAYMENT: "paid",
           XERO_NOT_CHANGEABLE: "not_changeable"}
#: Xero's answer for an entry it no longer has.
GONE = {"DELETED", "VOIDED"}
#: Expenses go in batches of five with a short pause between, as Flask sends them.
EXPENSE_BATCH = 5
BATCH_PAUSE = 0.5


@dataclass
class Run:
    """One publish: the company, its Xero token and organisation, its currency, the reasons
    collected so far."""

    entity: Entity
    access_token: str
    org: str
    currency: str | None
    pfr: PublishFailureReason = field(default_factory=PublishFailureReason)
    #: ``XERO_CURRENCY`` refined once per run (``errors.currency_refusal``), on the first currency refusal.
    currency_sentence: str | None = None
    #: Republish all (the user, 2026-12-24): an entry deleted in Xero is made again. Otherwise it
    #: fails with ``XERO_DELETED`` and the record keeps its id, so the person is asked first.
    recreate_gone: bool = False
    #: The report and the person publishing: the creates' Idempotency-Key slots and the job_error
    #: rows of a receipt that didn't upload (2026-12-29). None outside a publish (unpublish, repair).
    report_id: object = None
    user_id: object = None


def _amount(value) -> float:
    """A stored amount as Xero's JSON number."""
    return float(cents(value))


def _labelled(run: Run, name: str, value) -> str:
    """An entry's name with its amount, as the reasons say it (2026-12-24): ``Deposit HKD 2,000.00``."""
    return f"{name} {money.text(run.currency, value) if run.currency else f'{cents(value):,.2f}'}"


def xero_date(value) -> date | None:
    """Xero's ``/Date(1572480000000+0000)/`` or an ISO date, as a date."""
    if not value:
        return None
    match = re.match(r"/Date\((-?\d+)", str(value))
    if match:
        return datetime.fromtimestamp(int(match.group(1)) / 1000, tz=UTC).date()
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


#: A contact Xero couldn't be asked about or refused (owner's decisions doc C1, 2026-11-19): the entry
#: fails rather than go to Xero without its contact.
CONTACT_NOT_IN_XERO = "Xero couldn't find or add the contact {name}, please try again"
#: Never a silent currency: an entry without one is booked in Xero's own (2026-11-24).
NO_CURRENCY = "the entity's currency is not chosen"
#: Never a silent account (the user, 2026-11-24): a line once went to Xero as account 200 when its
#: account had no Xero code (none yet, or a name in Xero's code field - longer than Xero's 10).
NO_XERO_CODE = "{name} has no Xero code yet. Match it to a Xero account in Settings, then publish again."
NO_ACCOUNT = "this expense has no account. Choose one, then publish again."


def _contact_id(run: Run, contact) -> tuple[str | None, str]:
    """``contact``'s ContactID (``xero_id_for``) and the entry's reason should it be None: the
    archived sentence when Xero has its name only archived (the user, 2026-12-11), ``XERO_BUSY`` on
    Xero's rate limit (2026-12-23)."""
    try:
        found = xero_id_for(run, contact)
    except XeroContactArchived:
        return None, ARCHIVED_IN_XERO.format(name=contact.name)
    except XeroBusy:
        return None, XERO_BUSY
    return found, CONTACT_NOT_IN_XERO.format(name=contact.name)


def _module_error(run: Run, label: str, reason: str, meta: dict | None = None, *, status: int | None = None) -> None:
    """One reason for ``label``. ``status``: Xero's HTTP status for it (429 for a busy Xero, as its
    rate limit answers), kept on the item so the cause can be read later (2026-12-29)."""
    meta = meta or {}
    if status is None and reason == XERO_BUSY:
        status = 429
    if reason in _CAUSES and not meta.get("cause"):
        meta = {**meta, "cause": _CAUSES[reason]}
    if reason == XERO_CURRENCY:
        if run.currency_sentence is None:
            run.currency_sentence = currency_refusal(run.access_token, run.org, run.currency, run.entity.id)
        reason = run.currency_sentence
    run.pfr.add_module_error(label, reason, scope=meta.get("scope"), expense_id=meta.get("expense_id"),
                             deps=meta.get("deps"), failed_contact_id=meta.get("failed_contact_id"),
                             module=meta.get("module"), cause=meta.get("cause"),
                             sent_account_code=meta.get("sent_account_code"), xero_status=status)


def _existing_id(entry, expected_type: str) -> str | None:
    """A recorded id, only when it is the type about to be sent (a withdrawal can change shape)."""
    if not isinstance(entry, dict):
        return None
    if entry.get("type") and entry.get("type") != expected_type:
        return None
    return entry.get("id") or None


def _record(run: Run, report, module: str, xero_id, object_type: str, **extra) -> None:
    publish_record.record_object(report.id, run.org, module, xero_id, object_type=object_type, **extra)


# ---- the three kinds of Xero entry -----------------------------------------------------------


def bank_transaction(run: Run, day, *, kind: str, purpose: str, contact_id, bank_account_id, line_items,
                     label: str, meta: dict, subject: str = "contact", existing_id=None,
                     contact_name: str | None = None, replaces=None):
    """Post (or, with ``existing_id``, update) a bank transaction. Its id (or True) or False.
    ``purpose`` names its reference: ``expense``, ``discrepancy``, else a withdrawal. ``replaces``:
    the id of the transaction deleted in Xero this one is made again for (its own Idempotency-Key)."""
    if not run.currency:
        logger.error("Publish: company %s has no currency; %s not posted", run.entity.id, label)
        _module_error(run, label, NO_CURRENCY, meta)
        return False
    given_contact = contact_id  # Minty's, for making it again below (contact_id becomes Xero's)
    try:
        if contact_id:
            try:
                valid = ensure_contact(run, contact_id, contact_name)
            except XeroContactArchived:
                _module_error(run, label, ARCHIVED_IN_XERO.format(name=contact_name or contact_id), meta)
                return False
            except XeroBusy:
                _module_error(run, label, XERO_BUSY, meta)
                return False
            if not valid:
                _module_error(run, label, CONTACT_NOT_IN_XERO.format(name=contact_name or contact_id), meta)
                return False
            contact_id = valid
        stamp = day.strftime("%Y%m%d")
        reference = {"expense": "Expense", "discrepancy": "Discrepancy"}.get(purpose, "Withdrawal")
        transaction = {"type": kind, "lineItems": line_items, "Date": day.isoformat(),
                       "bankAccount": {"accountID": bank_account_id}, "Reference": f"MT{stamp}{reference}",
                       "currencyCode": run.currency}
        if contact_id:
            transaction["contact"] = {"contactID": contact_id}
        if existing_id:
            transaction["bankTransactionID"] = existing_id
        path = f"BankTransactions/{existing_id}" if existing_id else "BankTransactions"
        payload = {"bankTransactions": [transaction]}
        if existing_id:
            response = client.post(path, run.access_token, run.org, payload)
        else:
            response = _create(run, _slot(meta), payload, replaces,
                               lambda key: client.post(path, run.access_token, run.org, payload,
                                                       extra_headers={"Idempotency-Key": key}))
    except requests.Timeout as exc:
        logger.error("Publish: Xero did not answer a bank transaction: %s", exc)
        _module_error(run, label, "Xero did not respond, please try again", meta)
        return False
    except requests.RequestException as exc:
        logger.error("Publish: Xero unreachable for a bank transaction: %s", exc)
        _module_error(run, label, "could not reach Xero, please try again", meta)
        return False
    if response.status_code != 200:
        found = None
        if existing_id and response.status_code in (400, 404):
            # Xero won't update it (Dine at Venus 2, 2026-12-23: "not of valid status for
            # modification" for good): what Xero holds says why. Not an error yet - the read-back
            # may settle it (dev 2026-12-24: five ERRORs a publish for lines counted ok)
            logger.info("Publish: Xero would not update transaction %s (%s): %s; reading what Xero holds",
                        existing_id, label, response.status_code)
            state, found = _read_entry(run, "BankTransactions", existing_id)
            if state == "gone":
                if not run.recreate_gone:
                    logger.warning("Publish: transaction %s is gone from Xero; %s waits for Republish all",
                                   existing_id, label)
                    _module_error(run, label, XERO_DELETED, meta)
                    return False
                logger.warning("Publish: transaction %s is gone from Xero; %s made again", existing_id, label)
                return bank_transaction(run, day, kind=kind, purpose=purpose, contact_id=given_contact,
                                        bank_account_id=bank_account_id, line_items=line_items, label=label,
                                        meta=meta, subject=subject, contact_name=contact_name,
                                        replaces=existing_id)
            if state == "here" and _same_transaction(found, transaction, day):
                # reconciled (or locked) but already as Minty has it: nothing to change (the user,
                # 2026-12-24)
                logger.info("Publish: transaction %s is in Xero as Minty has it; %s left alone", existing_id, label)
                return existing_id
        logger.error("Publish: Xero refused a bank transaction (%s): %s %s", label, response.status_code,
                     client.one_line(response.text, 500))
        why = translate_xero_error(response.status_code, response.text, subject=subject)
        if found and found.get("IsReconciled"):
            why = XERO_RECONCILED
        elif existing_id and "not of valid status" in (response.text or "").lower():
            why = XERO_NOT_CHANGEABLE
        said = why
        if why == "contact is archived in Xero" and given_contact and contact_name:
            # the contact named, as the start's pop-up names it (TESTING 2026-12-29: "Expense
            # 'Depreciation' ... contact is archived in Xero" didn't say which to restore)
            said = ARCHIVED_IN_XERO.format(name=contact_name)
        _module_error(run, label, said,
                      meta if why in _RECHECKED_REFUSALS or why in _CAUSES else {**meta, "cause": "refused"},
                      status=response.status_code)
        return False
    created = client.parse_id(response.text, "BankTransactions", "BankTransactionID")
    return created or True


def _read_entry(run: Run, collection: str, xero_id: str) -> tuple[str, dict | None]:
    """What Xero holds for a recorded entry: ``("gone", None)`` for 404, DELETED or VOIDED;
    ``("here", entry)``; ``("unknown", None)`` when Xero doesn't answer or says nothing readable -
    never taken as gone."""
    try:
        response = client.get(f"{collection}/{xero_id}", run.access_token, run.org)
    except requests.RequestException as exc:
        logger.error("Publish: reading %s %s failed: %s", collection, xero_id, exc)
        return "unknown", None
    if response.status_code == 404:
        return "gone", None
    if response.status_code != 200:
        logger.error("Publish: Xero refused reading %s %s: %s", collection, xero_id, response.status_code)
        return "unknown", None
    try:
        found = (response.json().get(collection) or [None])[0]
    except (ValueError, AttributeError, IndexError):
        found = None
    if not isinstance(found, dict) or not found:
        return "unknown", None
    if str(found.get("Status") or "").upper() in GONE:
        return "gone", None
    return "here", found


def _decimal(value) -> Decimal | None:
    try:
        return cents(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _same_id(a, b) -> bool:
    return str(a or "").lower() == str(b or "").lower()


def _same_transaction(found: dict, sent: dict, day) -> bool:
    """Xero's transaction is what Minty would send: type, day, bank account, contact, currency, and
    each line's amount, account code and description."""
    lines = found.get("LineItems") or []
    if (str(found.get("Type") or "").upper() != sent["type"]
            or xero_date(found.get("DateString") or found.get("Date")) != day
            or not _same_id((found.get("BankAccount") or {}).get("AccountID"), sent["bankAccount"]["accountID"])
            or not _same_id((found.get("Contact") or {}).get("ContactID"), (sent.get("contact") or {}).get("contactID"))
            or (found.get("CurrencyCode") or sent["currencyCode"]) != sent["currencyCode"]
            or len(lines) != len(sent["lineItems"])):
        return False
    for have, want in zip(lines, sent["lineItems"], strict=True):
        unit, quantity = _decimal(have.get("UnitAmount")), _decimal(have.get("Quantity") or 1)
        if (unit is None or quantity is None
                or cents(unit * quantity) != cents(Decimal(str(want["unitAmount"])) * Decimal(str(want.get("quantity", 1))))
                or str(have.get("AccountCode") or "") != str(want.get("accountCode") or "")
                or (have.get("Description") or "").strip() != (want.get("description") or "").strip()):
            return False
    return True


def _same_invoice(found: dict, sent: dict) -> bool:
    """Xero's invoice is what Minty would send: contact, dates, reference, currency and each line's
    description, account code, tax and amount - its status and payments aside (Payment Request's
    ``_same_invoice``)."""
    if not (_same_id((found.get("Contact") or {}).get("ContactID"), sent["Contact"]["ContactID"])
            and xero_date(found.get("DateString") or found.get("Date")) == date.fromisoformat(sent["Date"])
            and xero_date(found.get("DueDateString") or found.get("DueDate")) == date.fromisoformat(sent["DueDate"])
            and (found.get("Reference") or "") == sent["Reference"]
            and (found.get("CurrencyCode") or sent["CurrencyCode"]) == sent["CurrencyCode"]):
        return False
    held, lines = found.get("LineItems") or [], sent["LineItems"]
    return len(held) == len(lines) and all(
        (h.get("Description") or "").strip() == (s.get("Description") or "").strip()
        and str(h.get("AccountCode") or "") == str(s.get("AccountCode") or "")
        and (h.get("TaxType") or "NONE") == (s.get("TaxType") or "NONE")
        and _decimal(h.get("LineAmount")) == _decimal(s.get("LineAmount"))
        for h, s in zip(held, lines, strict=True))


def _paid(found: dict) -> bool:
    """A payment or credit note against the invoice in Xero (Payment Request's ``_paid``)."""
    return (str(found.get("Status") or "").upper() == "PAID" or (_decimal(found.get("AmountPaid")) or 0) > 0
            or (_decimal(found.get("AmountCredited")) or 0) > 0 or bool(found.get("Payments")))


def _same_transfer(found: dict, from_account, to_account, amount, day) -> bool:
    """Xero's transfer is what Minty would send: the two accounts, the amount and the day."""
    return (_same_id((found.get("FromBankAccount") or {}).get("AccountID"), from_account)
            and _same_id((found.get("ToBankAccount") or {}).get("AccountID"), to_account)
            and _decimal(found.get("Amount")) == cents(amount)
            and xero_date(found.get("DateString") or found.get("Date")) == day)


#: The job_error of a receipt that didn't upload (2026-12-29, the QA ticket), Payment Request's code.
ATTACHMENT_NOT_SENT = "XERO_ATTACHMENT_NOT_SENT"
#: Its job name: a publish's, or "Upload again"'s.
PUBLISH_JOB = "xero_publish_report"


class ReceiptNotSent(Exception):
    """A receipt Xero didn't take (a job_error row's class; never raised). Xero's answer as words only
    (``errors.status_kind``; ``ui_event`` keeps no digits or ids): the file's name stays in the
    report's History."""

    code = ATTACHMENT_NOT_SENT

    def __init__(self, status):
        super().__init__(f"receipt not in Xero: {pub_err.status_kind(status)}")


def receipts_to_xero(run: Run, line: ReportExpense, transaction_id, *, only_rows=None,
                     job: str = PUBLISH_JOB) -> int:
    """The line's receipts on its transaction; how many didn't upload. A receipt that doesn't reach
    Xero no longer fails the line (2026-12-29, the user: "Match Payment Request"): the transaction is
    published and each such receipt is written down - a History row naming it, a job_error
    ``XERO_ATTACHMENT_NOT_SENT``, a log line - and its row keeps no Xero id, so the report shows
    "Published, but 1 receipt didn't upload" and "Upload again" sends it to the same transaction."""
    from minty_db.models import ReportHistory
    from minty_shared.django.ui_events import record_job_error

    if transaction_id is True:  # Xero's answer named no transaction: nothing to put a receipt on
        return 0
    try:
        outcome = attach_receipts(run, line, transaction_id, only_rows=only_rows)
    except Exception:
        logger.exception("Publish: attaching the receipts for line %s failed", line.id)
        outcome = None
        failed = [(row.row_id, None, None) for row in _rows_without_id(line, only_rows)]
    else:
        failed = [(f.row_id, f.name, f.status) for f in (outcome.failed if outcome else [])]
    for row_id, name, status in failed:
        logger.warning("Publish: transaction %s stands, receipt %s of line %s not in Xero (Xero status %s)",
                       transaction_id, row_id, line.id, status)
        ReportHistory.objects.create(report_id=line.report_id, user_id=run.user_id, action="receipt_not_sent",
                                     field_changed="receipt", new_value=name or _item(line))
        record_job_error(job, ReceiptNotSent(status), entity_id=run.entity.id,
                         user_id=run.user_id, error_code=ATTACHMENT_NOT_SENT)
    return len(failed)


def _rows_without_id(line: ReportExpense, only_rows=None):
    from petty_cash.xero.receipts import receipts_of

    return [r for r in receipts_of(line) if only_rows is None or str(r.row_id) in only_rows]


def _delete_transfer(run: Run, transfer_id: str) -> tuple[bool, str | None]:
    """Xero can't edit a bank transfer; it deletes one by POSTing ``{"Status": "DELETED"}``."""
    try:
        response = client.post(f"BankTransfers/{transfer_id}", run.access_token, run.org, {"Status": "DELETED"})
    except requests.RequestException as exc:
        logger.error("Publish: deleting transfer %s failed: %s", transfer_id, exc)
        return False, "could not reach Xero, please try again"
    if response.status_code == 200:
        return True, None
    logger.error("Publish: Xero refused deleting transfer %s: %s %s", transfer_id, response.status_code,
                 client.one_line(response.text, 300))
    return False, translate_xero_error(response.status_code, response.text, subject="account")


def bank_transfer(run: Run, report, day, *, from_account, to_account, amount, purpose: str, label: str, meta: dict,
                  existing_id=None, module: str | None = None):
    """Post a bank transfer (a recorded one is deleted first: Xero has no update). Its id or False."""
    if not run.currency:
        logger.error("Publish: company %s has no currency; transfer not posted", run.entity.id)
        _module_error(run, label, NO_CURRENCY, meta)
        return False
    stamp = day.strftime("%Y%m%d")
    reference = f"MT{stamp}Withdrawal" if purpose == "company" else f"MT{stamp}Deposit"
    payload = {"BankTransfers": [{
        "FromBankAccount": {"AccountID": from_account, "CurrencyCode": run.currency},
        "ToBankAccount": {"AccountID": to_account, "CurrencyCode": run.currency},
        "Date": day.isoformat(), "Amount": _amount(amount), "Reference": reference,
    }]}
    if existing_id:
        # read first (2026-12-24): an unchanged one stays, a reconciled one is never deleted, one
        # gone waits for Republish all; the record is forgotten only once Xero has no transfer
        # (before, a refused delete was forgotten too and the next republish made a second one)
        state, found = _read_entry(run, "BankTransfers", existing_id)
        if state == "unknown":
            _module_error(run, label, "could not reach Xero, please try again", meta)
            return False
        if state == "gone" and not run.recreate_gone:
            _module_error(run, label, XERO_DELETED, meta)
            return False
        if state == "here":
            if _same_transfer(found, from_account, to_account, amount, day):
                logger.info("Publish: transfer %s is in Xero as Minty has it; %s left alone", existing_id, label)
                return existing_id
            if found.get("FromIsReconciled") or found.get("ToIsReconciled"):
                _module_error(run, label, XERO_RECONCILED, meta)
                return False
            deleted, why = _delete_transfer(run, existing_id)
            if not deleted:
                logger.error("Publish: transfer %s not deleted; no replacement, it would duplicate", existing_id)
                _module_error(run, label, why or "the previous transfer could not be removed from Xero", meta)
                return False
        # Forget BEFORE creating: a failed create then leaves no id pointing at nothing.
        if module:
            publish_record.forget_object(report.id, module)
    try:
        response = _create(run, _slot(meta), payload, existing_id,
                           lambda key: client.post("BankTransfers", run.access_token, run.org, payload,
                                                   extra_headers={"Idempotency-Key": key}))
    except requests.RequestException as exc:
        logger.error("Publish: Xero unreachable for a transfer (%s): %s", label, exc)
        _module_error(run, label, "Xero rejected this entry", meta)
        return False
    if response.status_code != 200:
        logger.error("Publish: Xero refused a transfer (%s): %s %s", label, response.status_code,
                     client.one_line(response.text, 500))
        _module_error(run, label, translate_xero_error(response.status_code, response.text, subject="account"), meta,
                      status=response.status_code)
        return False
    return client.parse_id(response.text, "BankTransfers", "BankTransferID") or True


def _invoice_call(run: Run, payload: dict, existing_id=None) -> requests.Response:
    """PUT /Invoices creates (with its Idempotency-Key); POST /Invoices/{id} updates in place (a republish)."""
    if existing_id:
        return client.post(f"Invoices/{existing_id}", run.access_token, run.org, payload)
    return _create(run, "invoices:", payload, None,
                   lambda key: client.put("Invoices", run.access_token, run.org, payload,
                                          extra_headers={"Idempotency-Key": key}))


def _slot(meta: dict) -> str:
    """An entry's place in the report, for its Idempotency-Key: the step, and the line for an expense."""
    return f"{meta.get('module') or ''}:{meta.get('expense_id') or ''}"


def _create(run: Run, slot: str, payload, replaces, send) -> requests.Response:
    """``send(key)`` a create with its ``Idempotency-Key`` (2026-12-29, Payment Request's rule): the key
    of the lost attempt that sent exactly this (``publish_record.create_key``), else a new one. Xero
    not answering, or failing with a 5xx, keeps the key for the next attempt; any other answer drops it.
    A retry after Xero's rate limit goes with the same headers, so the same key."""
    sent = publish_record.digest(payload, replaces)
    key = publish_record.create_key(run.report_id, slot, sent)
    try:
        response = send(key)
    except requests.RequestException:
        publish_record.keep_key(run.report_id, slot, key, sent)
        raise
    if response.status_code >= 500:
        publish_record.keep_key(run.report_id, slot, key, sent)
    else:
        publish_record.drop_key(run.report_id, slot)
    return response


# ---- the steps -------------------------------------------------------------------------------


def withdrawal(run: Run, report: Report, existing) -> tuple[int, int]:
    """The cash added at the start: from the director (a transaction) or the company's bank (a transfer
    from the Cash Addition Bank Account, which may differ from the deposit's bank - 2026-12-21)."""
    day = report.transaction_date
    label = _labelled(run, "Withdrawal", report.cash_addition)
    try:
        if report.cash_addition_type == "personal":
            director = contact_for_role(run.entity.id, "director_contact")
            if director is None:
                run.pfr.add_missing(pub_err.LABEL_DIRECTOR_CONTACT, deps=[["contact", "director_contact"]],
                                    module="withdrawal_from")
                return 0, 1
            director_code = (account_for_role(run.entity.id, "director") or {}).get("account_code")
            if not director_code:
                run.pfr.add_missing(pub_err.LABEL_DIRECTOR_ACCOUNT_CODE, deps=[["account", "director"]],
                                    module="withdrawal_from")
                return 0, 1
            petty = (account_for_role(run.entity.id, "pettycash") or {}).get("xero_account_id")
            meta = {"scope": "entity", "deps": DEPS_WITHDRAWAL_PERSONAL, "module": "withdrawal_from"}
            director_id, reason = _contact_id(run, director)
            if director_id is None:
                _module_error(run, label, reason, meta)
                return 0, 1
            made = bank_transaction(
                run, day, kind="RECEIVE", purpose="withdrawal", contact_id=director_id, contact_name=director.name,
                bank_account_id=petty,
                line_items=[{"description": f"Amount due to {director.name}", "quantity": 1,
                             "unitAmount": _amount(report.cash_addition), "accountCode": director_code,
                             "taxType": "NONE"}],
                label=label, meta=meta, existing_id=_existing_id(existing, "BANK_TRANSACTION"),
            )
            if made:
                _record(run, report, "withdrawal_from", made, "BANK_TRANSACTION")
            return (1, 0) if made else (0, 1)
        if report.cash_addition_type == "company":
            made = bank_transfer(
                run, report, day,
                from_account=(account_for_role(run.entity.id, "cash_addition_bank") or {}).get("xero_account_id"),
                to_account=(account_for_role(run.entity.id, "pettycash") or {}).get("xero_account_id"),
                amount=report.cash_addition, purpose="company", label=label,
                meta={"scope": "entity", "deps": DEPS_WITHDRAWAL_COMPANY, "module": "withdrawal_from"},
                existing_id=_existing_id(existing, "BANK_TRANSFER"), module="withdrawal_from",
            )
            if made:
                _record(run, report, "withdrawal_from", made, "BANK_TRANSFER", amount=_amount(report.cash_addition))
            return (1, 0) if made else (0, 1)
        _module_error(run, label, "withdrawal type is not set")
        return 0, 1
    except Exception:
        logger.exception("Publish: the withdrawal failed for report %s", report.id)
        _module_error(run, label, "Xero rejected this entry")
        return 0, 1


def sales_lines(entity_id, report: Report) -> list[tuple[str, object, str | None]]:
    """The day's sales invoice lines, ``(label, amount, account code)``: Cash Sales against the Cash
    Sales account code, when it has an amount. Electronic Payments and Delivery Sales are not
    published to Xero (the user, 2026-12-21), codes or not: their Account mapping codes are kept but
    the publish does not read them (2026-11-17 to 2026-12-21 they were a line each). A republish of a
    report sent with those lines updates the same invoice (same reference) without them."""
    cash = cents(report.cashsale_total)
    if cash <= 0:
        return []
    return [("Cash Sales", cash, (account_for_role(entity_id, "cash_sale") or {}).get("account_code"))]


def cash_sales(run: Run, report: Report, lines, existing) -> tuple[int, int]:
    """The day's sales as one authorised sales invoice to the cash sale contact, a line per sales
    account (``sales_lines``)."""
    meta = {"scope": "entity", "deps": DEPS_CASH_SALES, "module": "invoices"}
    label = _labelled(run, "Cash sales", sum((amount for _, amount, _ in lines), Decimal("0")))
    if not run.currency:
        logger.error("Publish: company %s has no currency; cash sales not posted", run.entity.id)
        _module_error(run, label, NO_CURRENCY, meta)
        return 0, 1
    try:
        contact = contact_for_role(run.entity.id, "cashsale_contact")
        if contact is None:
            run.pfr.add_missing(pub_err.LABEL_CASHSALE_CONTACT, deps=[["contact", "cashsale_contact"]],
                                module="invoices")
            return 0, 1
        contact_id, reason = _contact_id(run, contact)
        if contact_id is None:
            _module_error(run, label, reason, meta)
            return 0, 1
        day = report.transaction_date
        stamp = f"MT{day.strftime('%Y%m%d')}"
        # the reference stays the cash sales one: an invoice published before the other lines keeps it
        description = f"{stamp}Cash Sales"
        payload = {"Invoices": [{
            "Type": "ACCREC", "Contact": {"ContactID": contact_id},
            "LineItems": [{"Description": f"{stamp}{label}", "Quantity": 1, "UnitAmount": _amount(amount),
                           "AccountCode": code, "TaxType": "NONE", "LineAmount": _amount(amount)}
                          for label, amount, code in lines],
            "Date": day.isoformat(), "DueDate": day.isoformat(), "Reference": description, "Status": "AUTHORISED",
            "CurrencyCode": run.currency,
        }]}
        existing_id = _existing_id(existing, "INVOICE")
        if existing_id:
            payload["Invoices"][0]["InvoiceID"] = existing_id
        try:
            response = _invoice_call(run, payload, existing_id)
        except requests.RequestException as exc:
            logger.error("Publish: Xero unreachable for the cash sales invoice: %s", exc)
            _module_error(run, label, "could not reach Xero, please try again", meta)
            return 0, 1
        if response.status_code != 200 and existing_id and response.status_code in (400, 404):
            # Xero won't update it: what Xero holds says why, as Payment Request's bill (the user,
            # 2026-12-29: the two apps work alike) and Petty Cash's own bank transactions
            logger.info("Publish: Xero would not update invoice %s: %s; reading what Xero holds", existing_id,
                        response.status_code)
            state, found = _read_entry(run, "Invoices", existing_id)
            if state == "gone" and not run.recreate_gone:
                logger.warning("Publish: invoice %s is gone from Xero; cash sales waits for Republish all",
                               existing_id)
                _module_error(run, label, XERO_DELETED, meta)
                return 0, 1
            if state == "gone":
                logger.warning("Publish: invoice %s is gone from Xero; cash sales made again", existing_id)
                fresh = {"Invoices": [{k: v for k, v in payload["Invoices"][0].items() if k != "InvoiceID"}]}
                try:
                    response = _create(run, "invoices:", fresh, existing_id,
                                       lambda key: client.put("Invoices", run.access_token, run.org, fresh,
                                                              extra_headers={"Idempotency-Key": key}))
                except requests.RequestException as exc:
                    logger.error("Publish: Xero unreachable making the cash sales invoice again: %s", exc)
                    _module_error(run, label, "could not reach Xero, please try again", meta)
                    return 0, 1
            elif state == "here" and _same_invoice(found, payload["Invoices"][0]):
                # paid (or locked) but already as Minty has it: nothing to change
                logger.info("Publish: invoice %s is in Xero as Minty has it; cash sales left alone", existing_id)
                _record(run, report, "invoices", existing_id, "INVOICE")
                return 1, 0
            elif state == "here":
                logger.info("Publish: invoice %s differs in Xero (%s); refused", existing_id,
                            "paid" if _paid(found) else "not changeable")
                _module_error(run, label, XERO_HAS_PAYMENT if _paid(found) else XERO_NOT_CHANGEABLE, meta,
                              status=response.status_code)
                return 0, 1
        if response.status_code != 200:
            logger.error("Publish: Xero refused the cash sales invoice: %s %s", response.status_code,
                         client.one_line(response.text, 500))
            why = translate_xero_error(response.status_code, response.text, subject="account")
            if why == "contact is archived in Xero" and contact.name:
                why = ARCHIVED_IN_XERO.format(name=contact.name)  # which contact (TESTING 2026-12-29)
            _module_error(run, label, why, meta, status=response.status_code)
            return 0, 1
        made = client.parse_id(response.text, "Invoices", "InvoiceID") or True
        _record(run, report, "invoices", made, "INVOICE")
        return 1, 0
    except Exception:
        logger.exception("Publish: the cash sales invoice failed for report %s", report.id)
        _module_error(run, label, "Xero rejected this entry", meta)
        return 0, 1


def _item(line: ReportExpense) -> str:
    """The line's account name as the chart has it now (the user's rule, 2026-11-24); the saved
    ``item`` only for a line with no account."""
    return ((line.account.name if line.account else None) or line.item or "").strip()


def _line_description(line: ReportExpense) -> str | None:
    """The expense's description in Xero: what the person typed; the account name
    (``_item``) only when they typed nothing, or a placeholder (the CSV export's rule)."""
    description = (line.description or "").strip()
    return _item(line) if description in ("", "No description", "-") else description


def expenses(run: Run, report: Report, existing: dict, only_ids=None) -> tuple[int, int]:
    """One spend transaction per expense line, each with its receipt. ``only_ids``: a selective
    re-publish's lines (the ones that failed last time)."""
    try:
        lines = ReportExpense.objects.select_related("account", "contact").filter(report_id=report.id)
        if only_ids is not None:
            lines = lines.filter(id__in=[str(i) for i in only_ids])
        lines = list(lines.order_by("created_at", "id"))
        if not lines:
            if only_ids is not None:
                logger.info("Publish: the lines to retry were since deleted")
                return 0, 0
            _module_error(run, "Expenses", "expense details are missing")
            return 0, 1
        petty = (account_for_role(run.entity.id, "pettycash") or {}).get("xero_account_id")
        succeeded = 0
        for index, line in enumerate(lines):
            if index and index % EXPENSE_BATCH == 0:
                time.sleep(BATCH_PAUSE)
            contact = line.contact
            label = _labelled(run, f"Expense '{_item(line)}'", line.amount)
            xero_contact, reason = _contact_id(run, contact) if contact else (None, "")
            meta = {"scope": "expense", "expense_id": str(line.id), "failed_contact_id": xero_contact,
                    "module": "expenses"}
            if contact and xero_contact is None:
                _module_error(run, label, reason, meta)
                continue
            code = str((line.account.xero_code if line.account else None) or "").strip()
            if not code or len(code) > 10:
                _module_error(run, label, NO_XERO_CODE.format(name=line.account.name) if line.account
                              else NO_ACCOUNT, meta)
                continue
            meta["sent_account_code"] = code
            try:
                made = bank_transaction(
                    run, report.transaction_date, kind="SPEND", purpose="expense", contact_id=xero_contact,
                    bank_account_id=petty,
                    line_items=[{"description": _line_description(line), "unitAmount": _amount(line.amount),
                                 "accountCode": code,
                                 "taxType": "NONE"}],
                    label=label, meta=meta, existing_id=(existing or {}).get(str(line.id)),
                    # The name a lost supplier is made again under: the synced name, else the item.
                    contact_name=(contact.name if contact and contact.name else None) or _item(line),
                )
            except Exception:
                logger.exception("Publish: expense line %s failed", line.id)
                _module_error(run, label, "Xero rejected this entry", meta)
                made = False
            if made:
                # ``receipts``: this publish sends every receipt and keeps their Xero ids, so a row
                # with none is one that didn't upload ("Upload again", 2026-12-29)
                publish_record.record_object(report.id, run.org, "expenses", made, source_id=str(line.id),
                                             object_type="BANK_TRANSACTION", receipts=True)
                receipts_to_xero(run, line, made)
                succeeded += 1
        failed = len(lines) - succeeded
        logger.info("Publish: %s/%s expense line(s) in Xero for report %s", succeeded, len(lines), report.id)
        return succeeded, failed
    except Exception:
        logger.exception("Publish: the expenses failed for report %s", report.id)
        _module_error(run, "Expenses", "Xero rejected this entry")
        return 0, 1


def deposit(run: Run, report: Report, existing) -> tuple[int, int]:
    meta = {"scope": "entity", "deps": DEPS_DEPOSIT, "module": "deposit"}
    label = _labelled(run, "Deposit", report.bank_deposit)
    try:
        made = bank_transfer(
            run, report, report.transaction_date,
            from_account=(account_for_role(run.entity.id, "pettycash") or {}).get("xero_account_id"),
            to_account=(account_for_role(run.entity.id, "bank") or {}).get("xero_account_id"),
            amount=report.bank_deposit, purpose="deposit", label=label, meta=meta,
            existing_id=_existing_id(existing, "BANK_TRANSFER"), module="deposit",
        )
        if made:
            _record(run, report, "deposit", made, "BANK_TRANSFER", amount=_amount(report.bank_deposit))
        return (1, 0) if made else (0, 1)
    except Exception:
        logger.exception("Publish: the deposit failed for report %s", report.id)
        _module_error(run, label, "Xero rejected this entry", meta)
        return 0, 1


def _discrepancy_word(value) -> str | None:
    key = str(value or "").strip().lower()
    return {"shortage": "short", "surplus": "over"}.get(key, key) or None


def discrepancy(run: Run, report: Report, existing) -> tuple[int, int]:
    """The counted difference: a short day spends from petty cash, an over day receives into it."""
    meta = {"scope": "entity", "deps": DEPS_DISCREPANCY, "module": "discrepancy"}
    label = _labelled(run, "Discrepancy", abs(cents(report.discrepancy_amount)))
    try:
        word = _discrepancy_word(report.discrepancy_type)
        if word not in ("over", "short"):
            _module_error(run, label, "the discrepancy type is not set")
            return 0, 1
        contact = contact_for_role(run.entity.id, "discrepancy_contact")
        if contact is None:
            _module_error(run, label, "discrepancy contact is not set up in Xero settings",
                          {"scope": "entity", "deps": [["contact", "discrepancy_contact"]], "module": "discrepancy"})
            return 0, 1
        contact_id, reason = _contact_id(run, contact)
        if contact_id is None:
            _module_error(run, label, reason, meta)
            return 0, 1
        made = bank_transaction(
            run, report.transaction_date, kind="SPEND" if word == "short" else "RECEIVE", purpose="discrepancy",
            contact_id=contact_id, contact_name=contact.name,
            bank_account_id=(account_for_role(run.entity.id, "pettycash") or {}).get("xero_account_id"),
            line_items=[{"description": report.discrepancy_reason, "unitAmount": abs(_amount(report.discrepancy_amount)),
                         "accountCode": (account_for_role(run.entity.id, "discrepancy_account") or {}).get("account_code"),
                         "taxType": "NONE"}],
            label=label, meta=meta, existing_id=_existing_id(existing, "BANK_TRANSACTION"),
        )
        if made:
            _record(run, report, "discrepancy", made, "BANK_TRANSACTION")
        return (1, 0) if made else (0, 1)
    except Exception:
        logger.exception("Publish: the discrepancy failed for report %s", report.id)
        _module_error(run, label, "Xero rejected this entry", meta)
        return 0, 1


# ---- what no longer applies ------------------------------------------------------------------


def _delete_transaction(run: Run, xero_id) -> tuple[bool, str | None]:
    """Delete a bank transaction: ``(True, None)``, or ``(False, why)`` in plain English."""
    if not xero_id:
        return False, None
    try:
        response = client.post(f"BankTransactions/{xero_id}", run.access_token, run.org,
                               {"bankTransactions": [{"bankTransactionID": xero_id, "status": "DELETED"}]})
    except requests.RequestException as exc:
        logger.error("Publish: deleting transaction %s failed: %s", xero_id, exc)
        return False, "could not reach Xero, please try again"
    if response.status_code == 200:
        return True, None
    logger.error("Publish: Xero refused deleting transaction %s: %s", xero_id, response.status_code)
    return False, translate_xero_error(response.status_code, response.text, subject="account")


def _void_invoice(run: Run, xero_id) -> tuple[bool, str | None]:
    """Xero refuses to void an invoice with payments: the id is then kept, so the next run tries again.
    ``(True, None)``, or ``(False, why)`` in plain English."""
    if not xero_id:
        return False, None
    try:
        response = _invoice_call(run, {"Invoices": [{"InvoiceID": xero_id, "Status": "VOIDED"}]}, xero_id)
    except requests.RequestException as exc:
        logger.error("Publish: voiding invoice %s failed: %s", xero_id, exc)
        return False, "could not reach Xero, please try again"
    if response.status_code == 200:
        return True, None
    logger.error("Publish: Xero refused voiding invoice %s: %s", xero_id, client.one_line(response.text, 300))
    return False, translate_xero_error(response.status_code, response.text, subject="account")


def sweep_removed(run: Run, report: Report) -> None:
    """Remove from Xero what this report made and no longer has: a deleted line, a discrepancy, cash
    sales or a deposit gone to zero. Only ever what this report recorded. A failure here never fails
    the publish (the stale entry is the status quo), but is logged."""
    try:
        record = publish_record.load_record(report.id, run.org)
        if not record.get("objects"):
            return
        live = {str(i) for i in ReportExpense.objects.filter(report_id=report.id).values_list("id", flat=True)}
        for line_id, xero_id in publish_record.recorded_expense_ids(record).items():
            if line_id not in live and _delete_transaction(run, xero_id)[0]:
                publish_record.forget_object(report.id, "expenses", source_id=line_id)
        zeroed = []
        if not (report.discrepancy_amount and report.discrepancy_type in ("over", "short")):
            zeroed.append(("discrepancy", "BANK_TRANSACTION"))
        if not cents(report.cashsale_total) > 0:
            zeroed.append(("invoices", "INVOICE"))
        if not cents(report.bank_deposit) > 0:
            zeroed.append(("deposit", "BANK_TRANSFER"))
        for module, object_type in zeroed:
            entry = publish_record.recorded_entry(record, module)
            if not entry:
                continue
            logger.info("Publish: %s no longer applies to report %s; removing %s", module, report.id, entry["id"])
            if object_type == "BANK_TRANSACTION":
                removed, _ = _delete_transaction(run, entry["id"])
            elif object_type == "BANK_TRANSFER":
                removed, _ = _delete_transfer(run, entry["id"])
            else:
                removed, _ = _void_invoice(run, entry["id"])
            if removed:
                publish_record.forget_object(report.id, module)
    except Exception:
        logger.exception("Publish: removing stale Xero entries failed for report %s", report.id)


#: Where Xero keeps each kind of entry the record names.
_COLLECTIONS = {"BANK_TRANSACTION": "BankTransactions", "BANK_TRANSFER": "BankTransfers", "INVOICE": "Invoices"}


def unsent_gone(run: Run, report: Report, record: dict, retry_modules, retry_lines) -> dict[str, int]:
    """On a selective re-publish, what this report recorded in Xero and the retry does not send, read
    back: each one deleted or voided in Xero fails ``XERO_DELETED`` as a full republish says it, so
    the report never reads published with a hole in Xero (Retest 1, 2026-12-24). One read per entry;
    an answer that can't be read is never taken as gone. Nothing is made again (that is Republish
    all). ``{module: entries gone}``."""
    gone: dict[str, int] = {}
    retry_modules = set(retry_modules or ())
    lines_retried = {str(i) for i in (retry_lines or ())}

    def check(module, object_type, xero_id, label, meta):
        collection = _COLLECTIONS.get(object_type)
        if not collection or not xero_id:
            return
        if _read_entry(run, collection, xero_id)[0] != "gone":
            return
        logger.warning("Publish: %s %s of report %s is gone from Xero; it waits for Republish all",
                       collection, xero_id, report.id)
        _module_error(run, label, XERO_DELETED, meta)
        gone[module] = gone.get(module, 0) + 1

    recorded = publish_record.recorded_expense_ids(record)
    if recorded and cents(report.expense_total) > 0:
        unsent = [i for i in recorded if "expenses" not in retry_modules or i not in lines_retried]
        for line in ReportExpense.objects.filter(report_id=report.id, id__in=unsent).order_by("created_at", "id"):
            check("expenses", "BANK_TRANSACTION", recorded[str(line.id)],
                  _labelled(run, f"Expense '{_item(line)}'", line.amount),
                  {"scope": "expense", "expense_id": str(line.id), "module": "expenses"})
    personal = report.cash_addition_type == "personal"
    entries = (
        ("withdrawal_from", cents(report.cash_addition) > 0,
         "BANK_TRANSACTION" if personal else "BANK_TRANSFER", _labelled(run, "Withdrawal", report.cash_addition),
         DEPS_WITHDRAWAL_PERSONAL if personal else DEPS_WITHDRAWAL_COMPANY),
        ("invoices", cents(report.cashsale_total) > 0, "INVOICE",
         _labelled(run, "Cash sales", sum((a for _, a, _ in sales_lines(run.entity.id, report)), Decimal("0"))),
         DEPS_CASH_SALES),
        ("deposit", cents(report.bank_deposit) > 0, "BANK_TRANSFER", _labelled(run, "Deposit", report.bank_deposit),
         DEPS_DEPOSIT),
        ("discrepancy", bool(report.discrepancy_amount) and report.discrepancy_type in ("over", "short"),
         "BANK_TRANSACTION", _labelled(run, "Discrepancy", abs(cents(report.discrepancy_amount or 0))),
         DEPS_DISCREPANCY),
    )
    for module, applies, object_type, label, deps in entries:
        entry = publish_record.recorded_entry(record, module)
        if not applies or module in retry_modules or not entry:
            continue
        check(module, entry.get("type") or object_type, entry["id"], label,
              {"scope": "entity", "deps": deps, "module": module})
    return gone


# ---- the whole report ------------------------------------------------------------------------


def whole_failure(reason: str) -> dict:
    """The result of a publish that failed as a whole (Flask's ``_aggregate_error_result``)."""
    pfr = PublishFailureReason()
    if reason:
        pfr.add_module_error("Publish", reason)
    return {"modules": {m: {"status": "error"} for m in ("withdrawal_from", "deposit", "invoices", "expenses",
                                                         "discrepancy")},
            "succeeded": 0, "failed": 1, "reasons": pfr.to_reason_bullets(), "reason_items": pfr.to_reason_items()}


def publish_report(run: Run, report: Report, retry_filter: dict | None = None) -> dict:
    """Every step with an amount (only ``retry_filter``'s on a selective re-publish), then the sweep.
    ``{modules, succeeded, failed, reasons, reason_items}``. A rejected token stops the run at once
    with one reason."""
    try:
        record = publish_record.load_record(report.id, run.org)
        modules: dict[str, dict] = {}
        totals = {"succeeded": 0, "failed": 0}
        retry_modules = retry_filter.get("modules") if retry_filter else None
        retry_lines = retry_filter.get("expense_ids") if retry_filter else None

        def counted(key, counts):
            ok, bad = counts
            totals["succeeded"] += ok
            totals["failed"] += bad
            modules[key] = {"status": "error" if bad else "success"}

        lines = sales_lines(run.entity.id, report)
        steps = (
            ("withdrawal_from", cents(report.cash_addition) > 0,
             lambda: withdrawal(run, report, publish_record.recorded_entry(record, "withdrawal_from"))),
            ("invoices", bool(lines),
             lambda: cash_sales(run, report, lines, publish_record.recorded_entry(record, "invoices"))),
            ("expenses", cents(report.expense_total) > 0,
             lambda: expenses(run, report, publish_record.recorded_expense_ids(record), retry_lines)),
            ("deposit", cents(report.bank_deposit) > 0,
             lambda: deposit(run, report, publish_record.recorded_entry(record, "deposit"))),
            ("discrepancy", bool(report.discrepancy_amount) and report.discrepancy_type in ("over", "short"),
             lambda: discrepancy(run, report, publish_record.recorded_entry(record, "discrepancy"))),
        )
        for key, applies, step in steps:
            if not applies:
                modules[key] = {"status": "success"}
            elif retry_modules is None or key in retry_modules:
                counted(key, step())
            if run.pfr.has_auth_expired():
                return whole_failure(pub_err.XERO_AUTH_EXPIRED)
        if retry_filter is None:
            sweep_removed(run, report)
        else:
            for key, count in unsent_gone(run, report, record, retry_modules, retry_lines).items():
                totals["failed"] += count
                modules[key] = {"status": "error"}
        return {**{"modules": modules}, **totals, "reasons": run.pfr.to_reason_bullets(),
                "reason_items": run.pfr.to_reason_items()}
    except Exception:
        logger.exception("Publish: the run failed for report %s", report.id)
        return whole_failure("Xero rejected this entry")


def system_account_errors(entity_id, report_id) -> list[dict]:
    """Lines mapped to a Xero system account, which may not be published (Flask's
    ``validate_expenses_for_system_accounts``)."""
    rows = list(ReportExpense.objects.filter(report_id=report_id).order_by("created_at")
                .values_list("id", "account_id", "description", "item"))
    accounts = {a.id: a for a in AccountInfo.objects.filter(id__in=[r[1] for r in rows if r[1]], entity_id=entity_id)}
    errors = []
    for line_id, account_id, description, item in rows:
        account = accounts.get(account_id)
        code = str(account.xero_code or "").strip() if account else ""
        if code in SYSTEM_ACCOUNT_CODES:
            errors.append({"expense": (description or item or "").strip() or f"Expense {line_id}",
                           "account": f"{code} {account.name or ''}".strip()})
    return errors
