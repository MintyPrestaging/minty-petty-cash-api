"""What can be done to a report after it is submitted - reopening it as a draft and deleting it -
Flask's ``blueprints/report/services/report_actions.py``, ported.

Flask's rules: only the latest report (by day, any status) may be reopened or deleted; reopening
needs ``REPORT_EDIT_OWN`` and keeps the report's figures and its Xero markers (so a republish can
warn); deleting needs ``can_delete_report`` and takes the report's lines, receipts, sales, counts,
history and Xero publish record with it; both refresh the company's cash in stock. A draft can't be
reopened, nothing is reopened or deleted while Xero is publishing it, and a deleted report's
receipts leave storage only after the commit. The owner's rule (2026-10-15): a report already in
Xero CAN be deleted - the app warns, reading ``was_published``.

The rows are deleted one table at a time: Postgres would cascade them from ``report``, but the
SQLite test tables carry no foreign keys, and naming each table says what a delete takes.
"""

from __future__ import annotations

import logging

from django.db import transaction
from minty_db.enums import ReportStatus
from minty_db.models import (
    Attachment,
    Report,
    ReportCashCount,
    ReportExpense,
    ReportExpenseAttachment,
    ReportHistory,
    ReportSale,
    XeroBankTransaction,
    XeroBankTransfer,
    XeroReportSync,
)

from core.policy import Permission, can_delete_report, can_edit_report, has_permission
from petty_cash.files import storage
from petty_cash.services import reopen_snapshot
from petty_cash.services.denominations import refresh_cash_stock
from petty_cash.services.reports import is_stale_draft, log_history
from petty_cash.xero import publish_record

logger = logging.getLogger("petty-cash-api")

PUBLISHING = "publishing"
NEWER_REOPEN = "You can only edit the most recent report. Delete or edit the newer reports first."
NEWER_DELETE = "I can only delete the most recent report, and there's a newer one after this."
IN_XERO_RIGHT = "Only an accountant or admin can delete a report that's in Xero."
STILL_PUBLISHING_DELETE = "Xero is still publishing this report. Wait until it finishes before deleting it."


class ReportActionRefused(Exception):
    """A reopen or delete the rules refuse: the sentence and the HTTP status to answer with, and any
    key the app routes on (``reasons``: what Xero refused; ``reconnect``)."""

    def __init__(self, message: str, status: int, **extra):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra


def was_published(report: Report) -> bool:
    """Whether the report has ever gone to Xero (fully or not): its Xero entries may exist."""
    return bool(report.xero_integrated) or report.publishing_status not in (None, "unpublished")


def newer_exists(report: Report) -> bool:
    return Report.objects.filter(entity_id=report.entity_id, transaction_date__gt=report.transaction_date).exists()


#: The steps a reopened report keeps done: each holds saved figures. Cash Count is left to save again.
REOPEN_DONE = ("opening", "sales", "expenses", "deposit")


def reopen_report(report: Report, user) -> Report:
    """Turn the latest submitted (or published) report back into a draft at Opening, its figures
    and Xero markers kept. Opening to Bank Deposit stay done, so the stepper opens every step up to
    Cash Count without a save; Cash Count must be saved again before Ending (user, 2026-12-15).

    A failed publish is closed by the reopen (the user, 2026-12-29: the resubmitted report read
    "Publish failed" with no reason, since 39bf11c closes the old run's reasons): ``unpublished``
    when its record names nothing in Xero, else ``completed`` - published and changed since
    (Updated). Either way the next publish sends every line; Xero updates what it already has.

    A report in Xero leaves a snapshot (``reopen_snapshot``): submitted again unchanged, or its edit
    cancelled, it goes back to Published with no Xero call (owner, 2026-12-29)."""
    # a cashier reopens only the reports they created; a shop manager and up anyone's (owner, 2026-11-17)
    if not can_edit_report(user, report):
        raise ReportActionRefused("You do not have permission to edit this report.", 403)
    with transaction.atomic():
        locked = Report.objects.select_for_update().get(id=report.id)
        if locked.status == ReportStatus.DRAFT:
            raise ReportActionRefused("This report is already a draft. Carry on with the Daily Closing.", 409)
        if locked.publishing_status == PUBLISHING:
            raise ReportActionRefused("Xero is still publishing this report. Wait until it finishes, then edit it.",
                                      409)
        if newer_exists(locked):
            raise ReportActionRefused(NEWER_REOPEN, 400)
        was = str(locked.status)
        if reopen_snapshot.in_xero(locked):
            reopen_snapshot.keep(locked)
        locked.status = ReportStatus.DRAFT
        locked.current_section = "opening"
        locked.completed_sections = list(REOPEN_DONE)
        fields = ["status", "current_section", "completed_sections"]
        if locked.publishing_status == "failed":
            in_xero = publish_record.load_record(locked.id, publish_record.current_org(locked.entity_id))["objects"]
            locked.publishing_status = "completed" if in_xero else "unpublished"
            fields.append("publishing_status")
            logger.info("Report %s: the failed publish is closed by the reopen (now %s)", locked.id,
                        locked.publishing_status)
        locked.save(update_fields=fields)
        # who reopened it, for the report's History (2026-12-21)
        log_history(locked, user, action="reopened", field_changed="status", old_value=was, new_value="draft")
        refresh_cash_stock(locked.entity_id)
    logger.info("Report %s reopened as a draft (was_published=%s)", locked.id, bool(locked.xero_integrated))
    return locked


NOT_FROM_XERO = "This report wasn't published before it was reopened, so there's no edit to cancel."
CHANGED_SINCE = "You've changed this report. Submit it to keep the changes."


def cancel_edit(report: Report, user) -> Report:
    """Cancel edit on a reopened published report (owner, 2026-12-29): back to Published, with no
    Xero call, when nothing changed since the reopen. The steps save as they go, so a changed report
    can't be put back: 409, and it stays a draft to submit."""
    if not can_edit_report(user, report):
        raise ReportActionRefused("You do not have permission to edit this report.", 403)
    with transaction.atomic():
        locked = Report.objects.select_for_update().get(id=report.id)
        if locked.status != ReportStatus.DRAFT:
            raise ReportActionRefused("This report isn't being edited.", 409)
        entry = reopen_snapshot.take(locked)
        if entry is None:
            raise ReportActionRefused(NOT_FROM_XERO, 409)
        if not reopen_snapshot.matches(locked, entry):  # the raise rolls the take back: the snapshot stays
            raise ReportActionRefused(CHANGED_SINCE, 409)
        reopen_snapshot.restore(locked, entry)
        locked.save()
        log_history(locked, user, action="reopened", field_changed="status", old_value="draft",
                    new_value=locked.status)
        refresh_cash_stock(locked.entity_id)
    logger.info("Report %s: edit cancelled with no changes, kept as %s", locked.id, locked.status)
    return locked


def may_delete(user, report: Report) -> bool:
    """The delete right, and for a report that has been to Xero the publish right too: its entries
    come out of Xero with it (owner, 2026-11-17: accountant and up)."""
    return can_delete_report(user, report) and (
        not was_published(report) or has_permission(user, Permission.REPORT_PUBLISH, report.entity_id))


def _refuse_undeletable(report: Report, *, claimed: bool = False) -> bool:
    """Publishing (unless this delete claimed it) is 409, a newer report 400. Whether it is a stale
    draft: a draft dated before the last submitted day may go though it is not the latest - nothing
    can finish it, and nothing after it depends on it (owner, 2026-10-26)."""
    if report.publishing_status == PUBLISHING and not claimed:
        raise ReportActionRefused(STILL_PUBLISHING_DELETE, 409)
    stale = is_stale_draft(report)
    if newer_exists(report) and not stale:
        raise ReportActionRefused(NEWER_DELETE, 400)
    return stale


def delete_report(report: Report, user) -> None:
    """Delete the latest report with everything hanging off it; its receipt files go after the
    commit, so a failed delete keeps the report AND its files. A report in Xero has its entries
    taken out of Xero first, and is kept if Xero refuses any (``services/unpublish.py``)."""
    from petty_cash.services import unpublish  # it imports this module

    if not can_delete_report(user, report):
        raise ReportActionRefused("You are not authorized to delete this report.", 403)
    if not may_delete(user, report):
        raise ReportActionRefused(IN_XERO_RIGHT, 403)
    _refuse_undeletable(report)
    claimed, prior = unpublish.take_out_of_xero(report) if was_published(report) else (False, None)
    try:
        _delete(report, claimed=claimed)
    except BaseException:
        if claimed:
            # its entries are out of Xero already: back as a report no longer in Xero
            unpublish.release(report.id, prior, diverged=True)
        raise


def remove_draft(report: Report) -> None:
    """A draft Petty Cash Settings removes with a start date or opening balance change (the user,
    2026-12-12): the save's own right (``ENTITY_UPDATE``) decided it, so no person check here.
    Never a report beyond a draft. The caller removes newer drafts first."""
    if report.status != ReportStatus.DRAFT:
        raise ValueError(f"report {report.id} is not a draft")
    _delete(report, claimed=False)
    logger.info("draft %s for %s removed by a start date or opening balance change", report.id, report.transaction_date)


def _delete(report: Report, *, claimed: bool) -> None:
    with transaction.atomic():
        locked = Report.objects.select_for_update().get(id=report.id)
        stale = _refuse_undeletable(locked, claimed=claimed)

        report_id, entity_id = locked.id, locked.entity_id
        if not stale:  # the sequence has moved on past a stale day: the report before keeps its link
            _clear_previous_next_date(locked)

        line_ids = list(ReportExpense.objects.filter(report_id=report_id).values_list("id", flat=True))
        attachment_ids = list(
            ReportExpenseAttachment.objects.filter(report_expense_id__in=line_ids).values_list("attachment_id", flat=True)
        )
        ReportExpenseAttachment.objects.filter(report_expense_id__in=line_ids).delete()
        ReportExpense.objects.filter(id__in=line_ids).delete()
        # attachment rows no other line still links
        orphans = list(
            Attachment.objects.filter(id__in=attachment_ids).exclude(
                id__in=ReportExpenseAttachment.objects.filter(attachment_id__in=attachment_ids).values("attachment_id")
            )
        )
        keys = [a.file_path for a in orphans if a.file_path]
        Attachment.objects.filter(id__in=[a.id for a in orphans]).delete()
        ReportSale.objects.filter(report_id=report_id).delete()
        ReportCashCount.objects.filter(report_id=report_id).delete()
        ReportHistory.objects.filter(report_id=report_id).delete()
        XeroReportSync.objects.filter(report_id=report_id).delete()
        XeroBankTransfer.objects.filter(sync_report_id=report_id).delete()
        XeroBankTransaction.objects.filter(sync_report_id=report_id).delete()
        Report.objects.filter(id=report_id).delete()
        refresh_cash_stock(entity_id)
        transaction.on_commit(lambda: storage.delete_files(keys))
    logger.info("Report %s deleted with %s receipt file(s)", report_id, len(keys))


def _clear_previous_next_date(report: Report) -> None:
    previous = (
        Report.objects.filter(entity_id=report.entity_id, transaction_date__lt=report.transaction_date)
        .order_by("-transaction_date")
        .first()
    )
    if previous is not None and previous.next_transaction_date is not None:
        Report.objects.filter(id=previous.id).update(next_transaction_date=None)
