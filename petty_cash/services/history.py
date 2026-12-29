"""Report history's list - Flask's ``blueprints/report/services/history_query.py::
get_entity_report_history``, ported: one page of a company's reports, newest day first, filtered by
one Status pill and a date range, counted and cut in SQL. A failed report's publish reasons are not
on the list (they may ask Xero): they are the report's History (``GET /reports/{id}/history``,
``services/publish_reasons.publish_history``; owner's H1, 2026-11-19).
"""

from __future__ import annotations

from django.db.models import Q
from minty_db.enums import ReportStatus
from minty_db.models import Report, ReportHistory, User

from petty_cash.days import entity_zone, local
from petty_cash.people import NAME_FIELDS, entity_subscriber, shown_first_name

#: The history page's filter chips -> the Status pills each keeps (``report_page.report_status``).
STATUS_FILTERS = ("draft", "submitted", "published", "failed")
WORKING = ("failed", "publishing")


def _status_q(status: str) -> Q:
    """``report_status()``'s pills as SQL, so the filter runs before the page is cut. ``status``
    and ``publishing_status`` are NOT NULL, so a negation keeps Flask's meaning."""
    draft = Q(status=ReportStatus.DRAFT)
    in_xero = Q(xero_integrated=True)
    not_in_xero = Q(xero_integrated__isnull=True) | Q(xero_integrated=False)
    working = Q(publishing_status__in=WORKING)
    return {
        "draft": draft,
        "published": ~draft & in_xero,
        "failed": ~draft & not_in_xero & working,
        "submitted": ~draft & not_in_xero & ~working,
    }[status]


def report_history(entity_id, viewer, *, status=None, start_date=None, end_date=None, page=1, per_page=10) -> dict:
    """``{reports, first_names, publishers, total_count, total_pages, latest_report_id}`` -
    ``first_names`` maps a creator's or publisher's id to their first name as ``viewer`` may see it
    ("Minty Support" for Minty's team to a customer, the entity's subscriber excepted; one query
    for the page);
    ``publishers`` maps a report in Xero to who published it last (its newest ``published`` history
    row's person; None when that row names nobody - the old site's, blanked at the cutover; a report
    with no such row, as loaded from pettycashv2, is not in it)."""
    reports = Report.objects.filter(entity_id=entity_id)
    if start_date and end_date:
        reports = reports.filter(transaction_date__gte=start_date, transaction_date__lte=end_date)
    if status:
        reports = reports.filter(_status_q(status))
    total_count = reports.count()
    total_pages = (total_count + per_page - 1) // per_page if total_count else 1
    rows = list(reports.order_by("-transaction_date")[(page - 1) * per_page:page * per_page])
    publishers = {}
    in_xero = [r.id for r in rows if r.xero_integrated]
    if in_xero:
        published = (ReportHistory.objects.filter(report_id__in=in_xero, action="published")
                     .order_by("report_id", "-created_at").values_list("report_id", "user_id"))
        for report_id, user_id in published:
            publishers.setdefault(report_id, user_id)  # newest first within each report
    people = {r.created_by for r in rows if r.created_by} | {u for u in publishers.values() if u}
    subscriber = entity_subscriber(entity_id)
    first_names = {u.id: shown_first_name(viewer, u, subscriber=subscriber)
                   for u in User.objects.filter(id__in=people).only(*NAME_FIELDS)}
    # The newest day of any status, a draft included.
    latest = Report.objects.filter(entity_id=entity_id).order_by("-transaction_date").values_list("id", flat=True).first()
    return {"reports": rows, "first_names": first_names, "publishers": publishers, "total_count": total_count, "total_pages": total_pages,
            "latest_report_id": str(latest) if latest else None}


# ---- the Updated badge's (i): what changed since the publish (owner, 2026-12-07) ------------------

#: The bubble lists this many changes, newest first, then says how many more.
CHANGES_SHOWN = 5
#: A publish attempt is not a change to the report, nor is a submit or a reopen (the History lists them).
_NOT_CHANGES = (Q(action="published") | Q(action__startswith="publish_failed")
                | Q(action__in=("submitted", "reopened", "receipt_not_sent")))


def change_text(field: str | None, old: str | None, new: str | None) -> str:
    """One ``report_history`` row as the sentence the bubble shows: the edits that move no balance
    (Edit Details), the deposit corrected from the next day, and the wizard's own lines when a
    reopened day was submitted again."""
    field, old, new = field or "", old or "", new or ""
    if field == "deposit_correction":
        return f"Bank Deposit {old} → {new}"
    if field == "xero_deposit":
        return new
    if field == "discrepancy_reason":
        return "Difference reason changed"
    if field == "cash_addition_type":
        return f"Cash addition from {new.capitalize()}"
    if field.startswith("expense_"):
        return f"Expense line - {new}"
    if field == "opening_entry":
        return "Opening changed"
    if field == "sales_entry":
        return "Sales changed"
    if field == "expense":
        if new == "deleted":
            return "An expense deleted"
        if new.startswith("updated to amount:"):
            return f"Expense {new}"
        return new
    if field in ("bank_deposit", "cash_count"):
        return new
    return field.replace("_", " ").capitalize() + " changed"


def changes_since_publish(reports, viewer) -> dict:
    """``{report id: {items: [{text, by, at}], more}}`` for the rows that read "Updated": the
    history lines written since the report's last publish (``published_at``), newest first - one
    query for the page. ``by`` is a first name as ``viewer`` may see it ("Minty Support" for
    Minty's team to a customer, the entity's subscriber excepted; None when the line names
    nobody), ``at`` on the
    entity's clock (ISO)."""
    updated = [r for r in reports if r.publishing_status == "completed" and not r.xero_integrated
               and str(r.status or "submitted") != "draft"]
    if not updated:
        return {}
    since = Q()
    for report in updated:
        one = Q(report_id=report.id)
        if report.published_at:
            one &= Q(created_at__gt=report.published_at)
        since |= one
    lines = (ReportHistory.objects.filter(since).exclude(_NOT_CHANGES).select_related("user")
             .order_by("-created_at", "-id"))
    answer = {str(r.id): {"items": [], "more": 0} for r in updated}
    zone = entity_zone(updated[0].entity_id)  # one entity's reports
    subscriber = entity_subscriber(updated[0].entity_id)
    for line in lines:
        entry = answer[str(line.report_id)]
        if len(entry["items"]) >= CHANGES_SHOWN:
            entry["more"] += 1
            continue
        entry["items"].append({
            "text": change_text(line.field_changed, line.old_value, line.new_value),
            "by": shown_first_name(viewer, line.user, subscriber=subscriber) if line.user else None,
            "at": local(line.created_at, zone).isoformat() if line.created_at else None,
        })
    return answer
