"""Facts the Close stage and the outcome draw beyond the report's own columns - Flask's
``blueprints/report/services/report_page.py::report_facts``: each expense line with its receipt
count, and the audit line (who submitted, when, Xero). Read-only."""

from __future__ import annotations

from minty_db.models import (
    Attachment,
    Report,
    ReportExpense,
    ReportExpenseAttachment,
    User,
)
from minty_shared.staff import SUPPORT_LABEL, hides

from petty_cash.days import entity_zone, local
from petty_cash.money import cents
from petty_cash.people import NAME_FIELDS, entity_subscriber
from petty_cash.services import chart_view
from petty_cash.services.reports import till_total


def _submitter(report: Report, viewer) -> str | None:
    """"First Last" of the report's creator, or None (Flask looked the creator up by username);
    "Minty Support" for one of Minty's team seen by a customer (``viewer`` None = a customer),
    unless they are the entity's subscriber."""
    if not report.created_by:
        return None
    user = User.objects.filter(id=report.created_by).only(*NAME_FIELDS).first()
    if user is None:
        return None
    if hides(viewer, user, subscriber=entity_subscriber(report.entity_id)):
        return SUPPORT_LABEL
    return " ".join(p for p in ((user.first_name or "").strip(), (user.last_name or "").strip()) if p) or None


def _expense_lines(report_id) -> list[dict]:
    rows = list(ReportExpense.objects.filter(report_id=report_id).order_by("created_at"))
    # the account and supplier as the chart has them now (the user's rule, 2026-11-24)
    accounts = chart_view.accounts(r.account_id for r in rows)
    contacts = chart_view.contacts(r.contact_id for r in rows)
    links = list(ReportExpenseAttachment.objects.filter(report_expense_id__in=[r.id for r in rows])
                 .values_list("report_expense_id", "attachment_id"))
    stored = set(Attachment.objects.filter(id__in=[a for _, a in links]).exclude(file_path__isnull=True)
                 .exclude(file_path="").values_list("id", flat=True))
    receipts: dict[str, int] = {}
    for line_id, attachment_id in links:
        if attachment_id in stored:
            receipts[line_id] = receipts.get(line_id, 0) + 1
    return [
        {"id": str(r.id), "item": chart_view.item_name(r, accounts),
         "contact_name": chart_view.contact_name(r, contacts) or None, "description": r.description,
         "amount": r.amount or 0, "receipts": receipts.get(r.id, 0)}
        for r in rows
    ]


def report_facts(report: Report, viewer) -> dict:
    """``viewer``: the request's own user row, None on the share link (always a customer's view)."""
    zone = entity_zone(report.entity_id)
    return {
        "expenses": _expense_lines(report.id),
        "submitted_by": _submitter(report, viewer),
        "submitted_at": local(report.submitted_at, zone),
        "published_at": local(report.published_at, zone),
        "publishing_status": str(report.publishing_status) if report.publishing_status else None,
    }


def updated_after_publish(report: Report) -> bool:
    """A submitted report changed since it was published: an edit (Edit Details, or a reopen and a
    new submit) clears ``xero_integrated`` and keeps ``publishing_status`` "completed", so Xero holds
    an older copy until it is published again (owner, 2026-12-01). A failed publish is not this."""
    return (str(report.status or "submitted") != "draft" and not report.xero_integrated
            and report.publishing_status == "completed")


def report_status(report: Report) -> tuple[str, str]:
    """The Status pill, ``(label, tone)`` - Flask's ``daily_closing.report_status``. "Published" is
    ``xero_integrated``: an edit after publishing clears it and the report reads "Updated" (owner,
    2026-12-01; Flask's read Submitted again)."""
    if str(report.status or "submitted") == "draft":
        return "Draft", "neutral"
    if report.xero_integrated:
        return "Published to Xero", "success"
    if report.publishing_status == "failed":
        return "Publish failed", "danger"
    if report.publishing_status == "publishing":
        return "Publishing to Xero", "info"
    if updated_after_publish(report):
        return "Updated", "warning"
    return "Submitted", "info"


def cash_summary(report: Report):
    """``(till, till + safebox)``, both None when the report was never counted (Flask's
    ``cash_denominations.cash_summary``). The till includes the Cash Count's Adjustment."""
    total = till_total(report)
    if total is None:
        return None, None
    return total, total + cents(report.safe_box_balance)
