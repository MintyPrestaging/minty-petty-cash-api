"""A published report reopened with nothing changed stays Published (owner, 2026-12-29).

Dine at Venus (live, 29 Dec 2026): a published report was reopened and submitted again unchanged;
the submit took it out of Xero, the republish tried to update a Cash sales invoice Xero had a
payment on, and the report read Submitted / failed although Xero held exactly what it said.

At reopen, a report in Xero (``published``, ``xero_integrated``) leaves a fingerprint of everything
a publish sends - opening, sales, expenses and their receipts, deposit, cash count, difference,
closing - with its status, under ``reopened`` in its publish record (``xero_report_sync``,
``publish_record``). The submit (or Cancel edit) works the fingerprint out again: the same, in the
same Xero organisation, and the report goes back to what it was, with no Xero call; anything
changed, and the submit goes on as before (Submitted, republish needed).

An expense line counts by its id: the record finds each line's Xero entry by that id, so a line
deleted and added again with the same figures is a change.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime

from django.utils import timezone
from minty_db.enums import ReportStatus
from minty_db.models import (
    Report,
    ReportCashCount,
    ReportExpense,
    ReportExpenseAttachment,
    ReportSale,
    XeroReportSync,
)

from petty_cash.xero import publish_record

logger = logging.getLogger("petty-cash-api")

KEY = "reopened"
_EXPENSE_FIELDS = ("id", "account_id", "contact_id", "item", "amount", "description", "original_currency",
                   "original_amount", "exchange_rate", "exchange_rate_date", "exchange_rate_basis",
                   "exchange_rate_source")


def _text(value) -> str | None:
    return None if value is None else str(value)


def fingerprint(report: Report) -> str:
    """Everything a publish sends, as one digest; never a timestamp or the wizard's progress."""
    from petty_cash.services.submit import closing_at_submit  # submit imports this module

    lines = sorted(([_text(v) for v in row] for row in
                    ReportExpense.objects.filter(report_id=report.id).values_list(*_EXPENSE_FIELDS)),
                   key=lambda row: row[0])
    content = {
        "opening": [_text(report.opening_balance), _text(report.cash_addition), report.cash_addition_type or ""],
        "sales": sorted([str(s), _text(a)] for s, a in
                        ReportSale.objects.filter(report_id=report.id).values_list("sale_id", "amount")),
        "expenses": lines,
        "receipts": sorted([str(e), str(a), str(r), int(o or 0)] for e, a, r, o in
                           ReportExpenseAttachment.objects.filter(report_expense_id__in=[row[0] for row in lines])
                           .values_list("report_expense_id", "attachment_id", "attachment_role", "sort_order")),
        "deposit": [_text(report.bank_deposit), _text(report.deposit_correction)],
        "count": sorted([str(c), int(q or 0), _text(v)] for c, q, v in
                        ReportCashCount.objects.filter(report_id=report.id)
                        .values_list("cash_id", "quantity", "cash_value")),
        "safe_box": _text(report.safe_box_balance),
        "difference": [_text(report.discrepancy_amount), str(report.discrepancy_type or "none"),
                       report.discrepancy_reason or ""],
        "closing": _text(closing_at_submit(report)),
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def in_xero(report: Report) -> bool:
    """Published and unchanged since: what a reopen keeps a snapshot of."""
    return str(report.status) == ReportStatus.PUBLISHED and bool(report.xero_integrated)


def _stamp(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _read(report_id) -> tuple[XeroReportSync | None, dict]:
    row = XeroReportSync.objects.select_for_update().filter(report_id=report_id).first()
    if row is None or not row.xero_response_text:
        return row, {"version": publish_record.RECORD_VERSION, "org": "", "objects": {}}
    record = json.loads(row.xero_response_text)  # unreadable: raised, never treated as no record
    if not isinstance(record, dict):
        raise ValueError(f"xero_report_sync for report {report_id} is not a JSON object")
    return row, record


def _write(report: Report, row: XeroReportSync | None, record: dict) -> None:
    """Only the record's JSON (never ``publish_record._save``: it swallows a failure and stamps the
    run's status). Inside the caller's transaction: a failure rolls the reopen or submit back."""
    if row is None:
        now = timezone.now()
        row = XeroReportSync(report_id=report.id, sync_status=str(report.publishing_status), reported_at=now,
                             completed_at=now)
    row.xero_response_text = json.dumps(record)
    row.save()


def keep(report: Report) -> None:
    """At reopen, before the status changes: what the report is now (inside the reopen's lock)."""
    row, record = _read(report.id)
    record[KEY] = {
        "digest": fingerprint(report),
        "org": str(publish_record.current_org(report.entity_id) or ""),
        "status": str(report.status),
        "publishing_status": str(report.publishing_status),
        "xero_integrated": bool(report.xero_integrated),
        "completed_sections": list(report.completed_sections or []),
        "current_section": report.current_section,
        "submitted_at": _stamp(report.submitted_at),
        "created_at": _stamp(report.created_at),
        "created_by": _text(report.created_by),
    }
    _write(report, row, record)
    logger.info("Report %s: reopened from Xero; its snapshot is kept", report.id)


def peek(report_id) -> dict | None:
    """The kept snapshot, or None (no lock; the draft's page reads it)."""
    row = XeroReportSync.objects.filter(report_id=report_id).values_list("xero_response_text", flat=True).first()
    if not row:
        return None
    try:
        record = json.loads(row)
    except (ValueError, TypeError):
        return None
    entry = record.get(KEY) if isinstance(record, dict) else None
    return entry if isinstance(entry, dict) else None


def take(report: Report) -> dict | None:
    """The kept snapshot, removed from the record (inside the caller's lock); None when none."""
    row, record = _read(report.id)
    entry = record.pop(KEY, None)
    if entry is None:
        return None
    _write(report, row, record)
    return entry if isinstance(entry, dict) else None


def matches(report: Report, entry: dict) -> bool:
    """Nothing changed since the reopen, and the company is on the same Xero organisation."""
    same_org = str(publish_record.current_org(report.entity_id) or "") == str(entry.get("org") or "")
    return same_org and entry.get("digest") == fingerprint(report)


def restore(report: Report, entry: dict) -> None:
    """The report as it was before the reopen (the caller saves it). ``closing_balance`` and
    ``published_at`` are unchanged by a reopen, so they stand."""
    report.status = entry["status"]
    report.xero_integrated = bool(entry["xero_integrated"])
    report.publishing_status = entry["publishing_status"]
    report.completed_sections = list(entry.get("completed_sections") or [])
    report.current_section = entry.get("current_section")
    for field in ("submitted_at", "created_at"):
        if entry.get(field):
            setattr(report, field, datetime.fromisoformat(entry[field]))
    if entry.get("created_by"):
        report.created_by = entry["created_by"]
