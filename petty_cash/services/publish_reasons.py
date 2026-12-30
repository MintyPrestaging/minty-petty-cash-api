"""Why a failed report didn't publish to Xero, and whether each reason is fixed now.

Ported from Flask in Phase 3 of the Flask retirement (2026-11-05). It replaces the call to
Flask's ``POST /api/internal/xero/publish-reasons``. The Flask sources:
- ``report/services/history_query.py``: ``publish_reasons``, ``publish_reasons_for``;
- ``xero/services/publish_errors.py``: ``PublishFailureReason.reason_items_from_history``,
  ``latest_publish_reason_items``;
- ``xero/services/publish_resolution.py``: ``annotate_resolution``.

The publish writes each failure as a ``report_history`` row:
- ``action = "publish_failed"``;
- ``new_value`` = a JSON list of items ``{text, scope, expense_id, deps, ...}``.

Older rows hold plain strings, or the reason in the action itself (``publish_failed: ...``).

Each item is re-checked against the current state:
- **A contact** is asked of live Xero (``GET /Contacts/{id}``, once per contact per answer). If
  Xero cannot be asked, the synced ``xero_contact_sync`` table answers instead.
- **An account** is the database's word: archived accounts leave ``account_info`` on sync.

A check that fails never breaks the list. The reason then reads unresolved.

``publish_history`` is the report's History (owner's H1, 2026-11-19; ``GET /reports/{id}/history``):
every publish attempt, newest first, with who and when - and since the 2026-12-21 check its submits,
reopens and edits beside them. Only its newest failed attempt is re-checked,
and only while the report is still failed, so one read asks Xero about one attempt at most.
"""

from __future__ import annotations

import logging
import re

import requests
from django.conf import settings
from django.db.models import Q
from minty_db.enums import ReportStatus
from minty_db.models import (
    AccountInfo,
    Report,
    ReportExpense,
    ReportHistory,
    User,
    XeroContactSync,
)

from core.xero_tokens import XeroTokenUnavailable, xero_token
from petty_cash.days import entity_zone, local
from petty_cash.people import NAME_FIELDS, OLD_SITE_PUBLISHER, entity_subscriber, shown_name
from petty_cash.services.history import change_text
from petty_cash.services.xero_settings import account_for_role, contact_for_role
from petty_cash.xero import client
from petty_cash.xero.errors import PublishFailureReason
from petty_cash.xero.steps import DEPS_CASH_SALES, DEPS_DEPOSIT, DEPS_DISCREPANCY

logger = logging.getLogger("petty-cash-api")

#: A company-wide step whose accounts never vary, by the item's ``module``. Withdrawal is left
#: out: what it uses depends on who added the cash (director or company bank).
MODULE_FIXED_DEPS = {"discrepancy": DEPS_DISCREPANCY, "deposit": DEPS_DEPOSIT, "invoices": DEPS_CASH_SALES}

#: The most report ids one answer works out (the history page shows 10 a page).
MAX_REPORTS = 100
#: A live contact look-up is a badge, not a publish: it must not hold the page.
CONTACT_TIMEOUT = (5, 15)

_EXPENSE_TEXT_RE = re.compile(r"^Expense '(.+?)'")

#: A publish attempt's ``report_history`` action: a success, a failure, or an old failure that
#: carries its reason in the action itself (``publish_failed: ...``).
PUBLISHED = "published"
PUBLISH_FAILED = PublishFailureReason.HISTORY_ACTION_LABEL
_OLD_FAILED_PREFIX = f"{PUBLISH_FAILED}:"
#: The History's other entries (2026-12-21): a submit, a reopen (rows of their own) and an edit.
SUBMITTED = "submitted"
#: A receipt Xero didn't take while the report published (2026-12-29): ``new_value`` = its name.
RECEIPT_NOT_SENT = "receipt_not_sent"
REOPENED = "reopened"
#: The details of a reopened published report put back unchanged (``new_value`` "published").
KEPT_PUBLISHED = "No changes since it was published, so it stays Published."
EDIT_CANCELLED = "Edit cancelled with no changes, so it stays Published."
EDITED = "edited"
#: The ``updated`` rows that edit a submitted report: Edit Details (and ``expense_<id>``, an expense
#: line's details) and the deposit corrected from the next day. The wizard's own saves (``expense``,
#: ``opening_entry``, ``sales_entry``, ``bank_deposit``, ``cash_count``) are not listed.
EDIT_FIELDS = ("discrepancy_reason", "cash_addition_type", "deposit_correction", "xero_deposit")



# ---- the stored items ------------------------------------------------------------------------


def reason_items(action: str | None, new_value: str | None) -> list[dict]:
    """The items one ``report_history`` row holds (``reason_items_from_history``)."""
    return PublishFailureReason.reason_items_from_history(action, new_value)


def latest_reason_items(report: Report, *, since_reopen: bool = False) -> list[dict]:
    """The items of the report's newest failed-publish row (``latest_publish_reason_items``).
    ``since_reopen``: none when the report was reopened after that row - what the page lists
    (TESTING, 2026-12-24: reopened, fixed and resubmitted, it still listed the old run's reasons).
    The publish's selective retry reads them without it: the failed lines are still the ones to send."""
    for row in ReportHistory.objects.filter(report_id=report.id).order_by("-created_at"):
        if since_reopen and row.action == REOPENED:
            return []
        items = reason_items(row.action, row.new_value)
        if items:
            return items
    return []


# ---- is each reason fixed? -------------------------------------------------------------------


def _live_contact_active(entity_id, xero_contact_id: str) -> bool | None:
    """Xero's word on a contact: True when ACTIVE, False otherwise, None when Xero can't be asked."""
    try:
        token = xero_token(entity_id)
    except XeroTokenUnavailable:
        return None
    try:
        response = client.send(
            "get",
            f"{settings.XERO_API_BASE_URL}/Contacts/{xero_contact_id}",
            headers={"Authorization": f"Bearer {token.access_token}", "Accept": "application/json",
                     "Xero-Tenant-Id": str(token.xero_org_id)},
            timeout=CONTACT_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.warning("Publish reasons: Xero unreachable looking up contact %s: %s", xero_contact_id, exc)
        return None
    if response.status_code != 200:
        logger.warning("Publish reasons: Xero answered %s for contact %s", response.status_code, xero_contact_id)
        return None
    try:
        contacts = (response.json() or {}).get("Contacts") or []
    except ValueError:
        return None
    if contacts and isinstance(contacts[0], dict):
        return str(contacts[0].get("ContactStatus", "")).upper() == "ACTIVE"
    return False  # Xero did not return it: not active


def _contact_active(entity_id, xero_contact_id: str | None, cache: dict) -> bool:
    if not xero_contact_id:
        return False
    statuses = cache.setdefault("contact_status", {})
    if xero_contact_id not in statuses:
        statuses[xero_contact_id] = _live_contact_active(entity_id, xero_contact_id)
    live = statuses[xero_contact_id]
    if live is None:
        # Xero could not be asked: the (possibly stale) synced table answers.
        return XeroContactSync.objects.filter(entity_id=entity_id, xero_contact_id=xero_contact_id).exists()
    return live


def _account_not_known_bad(entity_id, account_code: str | None) -> bool:
    """True unless the code is a known account that is not ACTIVE (an unknown code is not held
    against the person)."""
    if not account_code:
        return True
    row = AccountInfo.objects.filter(entity_id=entity_id, xero_code=str(account_code)).order_by("created_at", "id").first()
    return row is None or row.status == "ACTIVE"


def _role_account_valid(entity_id, role: str) -> bool:
    found = account_for_role(entity_id, role)
    if not found:
        return False
    return AccountInfo.objects.filter(id=found["account_id"], status="ACTIVE").exists()


def _role_contact_valid(entity_id, role: str, cache: dict) -> bool:
    try:
        contact = contact_for_role(entity_id, role)
    except ValueError:
        logger.warning("Publish reasons: unknown contact role %s", role)
        return False
    if contact is None or not contact.xero_contact_id:
        return False
    return _contact_active(entity_id, contact.xero_contact_id, cache)


def _dep_valid(entity_id, kind: str, role: str, cache: dict) -> bool:
    if kind == "contact":
        return _role_contact_valid(entity_id, role, cache)
    if kind == "account":
        return _role_account_valid(entity_id, role)
    return False


def _expense_targets(report_id, item: dict) -> list[ReportExpense] | None:
    """The expense lines an item is about; ``[]`` when they are gone; None when it is not about an
    expense. A text-only (legacy) row finds its line by name within the report."""
    expense_id = item.get("expense_id")
    if expense_id:
        return list(ReportExpense.objects.select_related("account", "contact").filter(id=expense_id))
    match = _EXPENSE_TEXT_RE.match(item.get("text") or "")
    if match and report_id:
        return list(ReportExpense.objects.select_related("account", "contact")
                    .filter(report_id=report_id, item=match.group(1)))
    return None


def _petty_cash_not_known_bad(entity_id) -> bool:
    """Every expense posts into the petty cash account: a mapped one that is no longer active
    holds the reason open (an unmapped one is the settings' problem, not the line's)."""
    found = account_for_role(entity_id, "pettycash")
    if not found:
        return True
    return AccountInfo.objects.filter(id=found["account_id"], status="ACTIVE").exists()


def _infer_deps(text: str | None) -> list[list[str]]:
    """What a legacy entity-wide reason with no stored deps depends on, from its wording."""
    t = (text or "").lower()
    if "cash sale" in t:
        return [list(d) for d in DEPS_CASH_SALES]
    if "discrepancy" in t:
        return [list(d) for d in DEPS_DISCREPANCY]
    if "deposit" in t:
        return [list(d) for d in DEPS_DEPOSIT]
    if "withdrawal" in t or "director" in t:
        return [["contact", "director_contact"], ["account", "director"], ["account", "pettycash"]]
    return []


#: Causes no copy in Minty can clear (``steps._module_error``).
OPEN_UNTIL_PUBLISHED = {"receipt", "deleted", "reconciled", "paid", "not_changeable"}


def _resolve_item(entity_id, report_id, item: dict, cache: dict) -> tuple[bool, bool]:
    """``(resolved, resolvable)`` for one item."""
    targets = _expense_targets(report_id, item)
    if targets is not None and not targets:
        return True, True  # the line was removed: nothing left to fix
    # What Minty's copies can't tell (2026-12-24): a receipt that didn't reach Xero, an entry deleted
    # or reconciled in Xero - only a publish clears them (a reconciled line read resolved before, so
    # the pop-up lost it).
    if item.get("cause") in OPEN_UNTIL_PUBLISHED:
        return False, True
    if targets is not None:
        # a line Xero refused (498 reads ACTIVE in the copy) stays open while it keeps the account
        # that was sent
        sent = str(item.get("sent_account_code") or "").strip()
        if item.get("cause") == "refused" and sent and any(
            str((line.account.xero_code if line.account else "") or "").strip() == sent for line in targets
        ):
            return False, True
        resolved = _petty_cash_not_known_bad(entity_id) and all(
            _contact_active(entity_id, line.contact.xero_contact_id if line.contact else None, cache)
            and _account_not_known_bad(entity_id, line.account.xero_code if line.account else None)
            for line in targets
        )
        return resolved, True
    deps = [list(d) for d in (item.get("deps") or _infer_deps(item.get("text")))]
    # Rows stored before a step's deps were complete are re-checked against what the step uses now.
    for dep in MODULE_FIXED_DEPS.get(item.get("module"), []):
        if deps and list(dep) not in deps:
            deps.append(list(dep))
    if deps:
        return all(_dep_valid(entity_id, kind, role, cache) for kind, role in deps), True
    return False, False


def annotate(entity_id, items: list[dict], report_id=None, cache: dict | None = None) -> list[dict]:
    """``[{text, resolved, resolvable}]`` for the items with text (``annotate_resolution``)."""
    cache = {} if cache is None else cache
    annotated = []
    for item in items or []:
        text = item.get("text")
        if not text:
            continue
        try:
            resolved, resolvable = _resolve_item(entity_id, report_id, item, cache)
        except Exception as exc:  # a badge never breaks the list; logged
            logger.warning("Publish reasons: could not re-check %r: %s", text, exc)
            resolved, resolvable = False, False
        annotated.append({"text": text, "resolved": resolved, "resolvable": resolvable})
    return annotated


# ---- the answer the routes use ---------------------------------------------------------------


def publish_reasons(entity_id, report_ids) -> dict[str, list[dict]]:
    """``{report id: [{text, resolved}]}`` for those of ``report_ids`` that are this company's; a
    report that did not fail has ``[]``. Live contact look-ups are shared across the reports."""
    reports = Report.objects.filter(entity_id=entity_id, id__in=[str(i) for i in report_ids])
    cache: dict = {}
    answer = {}
    for report in reports:
        if report.publishing_status != "failed":
            answer[str(report.id)] = []
            continue
        items = annotate(entity_id, latest_reason_items(report, since_reopen=True), report_id=report.id,
                         cache=cache)
        answer[str(report.id)] = [{"text": r["text"], "resolved": bool(r["resolved"])} for r in items]
    return answer


def _entries(report_id):
    """The report's History rows with their people, newest first - one query: the publish attempts,
    the submits and reopens, and the edits made to it while submitted (``EDIT_FIELDS``)."""
    edits = Q(action="updated") & (Q(field_changed__in=EDIT_FIELDS) | Q(field_changed__startswith="expense_"))
    return (ReportHistory.objects.select_related("user")
            .filter(report_id=report_id)
            .filter(Q(action__in=(PUBLISHED, PUBLISH_FAILED, SUBMITTED, REOPENED, RECEIPT_NOT_SENT))
                    | Q(action__startswith=_OLD_FAILED_PREFIX) | edits)
            .order_by("-created_at", "-id"))


def _action(row) -> str:
    """The entry's action: an attempt's, a submit's or a reopen's own, else an edit."""
    if row.action in (PUBLISHED, SUBMITTED, REOPENED, RECEIPT_NOT_SENT):
        return row.action
    if row.action == PUBLISH_FAILED or row.action.startswith(_OLD_FAILED_PREFIX):
        return PUBLISH_FAILED
    return EDITED


def _submit_from_report(report: Report, zone, viewer, subscriber) -> dict | None:
    """A report submitted before submits were written to its history has one submit all the same:
    by ``created_by``, at ``submitted_at`` - else ``created_at``, as report history's list stamps it
    (most reports loaded from pettycashv2 have no ``submitted_at``; a submit sets both). A resubmit
    overwrote them, so only the last. None on a draft."""
    when = report.submitted_at or report.created_at
    if report.status == ReportStatus.DRAFT or not when:
        return None
    person = User.objects.filter(id=report.created_by).only(*NAME_FIELDS).first() if report.created_by else None
    return {
        "at": local(when, zone).isoformat(),
        "user_name": shown_name(viewer, person, subscriber=subscriber) if person else None,
        "action": SUBMITTED,
        "details": [],
        "_when": when,
    }


def publish_history(entity_id, report: Report, viewer) -> list[dict]:
    """``[{at, user_name, action, details}]``, newest first: ``at`` on the entity's clock (ISO),
    ``user_name`` "First Last" as ``viewer`` may see it ("Minty Support" for Minty's team to a
    customer, the entity's subscriber excepted; a publish naming nobody: "Minty", the old site's;
    anything else naming nobody: None). ``action``: "submitted", "reopened", "edited" (an Edit
    Details save or the deposit corrected from the next day; the wizard's own saves are not listed),
    "published", "publish_failed" or "receipt_not_sent" (2026-12-29). ``details``: an edit's sentence (``history.change_text``) with
    ``resolved`` None, a failure's ``[{text, resolved}]``, else ``[]``. ``resolved`` on a failure is
    the re-check (``annotate``) on the newest failed attempt while the report is still failed, else
    None - not re-checked, so Xero is asked about one attempt at most. A report with no submit row
    (submitted before 2026-12-21's rows) shows its submit from the report (``_submit_from_report``)."""
    recheck = report.publishing_status == "failed"
    zone = entity_zone(entity_id)
    subscriber = entity_subscriber(entity_id)
    history = []
    submitted = False
    for row in _entries(report.id):
        action = _action(row)
        details = []
        if action == PUBLISH_FAILED:
            items = reason_items(row.action, row.new_value)
            if recheck:
                details = [{"text": r["text"], "resolved": bool(r["resolved"])}
                           for r in annotate(entity_id, items, report_id=report.id)]
                recheck = False
            else:
                details = [{"text": item["text"], "resolved": None} for item in items]
        elif action == EDITED:
            details = [{"text": change_text(row.field_changed, row.old_value, row.new_value), "resolved": None}]
        elif action == RECEIPT_NOT_SENT:
            details = [{"text": f"Receipt '{row.new_value or ''}' didn't upload", "resolved": None}]
        elif row.new_value == "published" and action in (SUBMITTED, REOPENED):
            # a reopened published report put back unchanged (owner, 2026-12-29; reopen_snapshot)
            details = [{"text": KEPT_PUBLISHED if action == SUBMITTED else EDIT_CANCELLED, "resolved": None}]
        submitted = submitted or action == SUBMITTED
        history.append({
            "at": local(row.created_at, zone).isoformat() if row.created_at else None,
            # a publish that names nobody is the old site's, blanked at the cutover: "Minty"
            "user_name": shown_name(viewer, row.user, subscriber=subscriber) if row.user else (
                OLD_SITE_PUBLISHER if action == PUBLISHED else None),
            "action": action,
            "details": details,
            "_when": row.created_at,
        })
    if not submitted:
        fallback = _submit_from_report(report, zone, viewer, subscriber)
        if fallback is not None:
            # newest first: before the first entry older than it (stable, so a tie keeps the rows first)
            at = next((i for i, h in enumerate(history) if h["_when"] and h["_when"] < fallback["_when"]),
                      len(history))
            history.insert(at, fallback)
    for entry in history:
        del entry["_when"]
    return history
