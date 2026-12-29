"""Receipts that didn't upload, and "Upload again" (2026-12-29, the user: "Match Payment Request").

A publish sends every receipt of a line and keeps Xero's id for each on its row
(``report_expense_attachment.xero_attachment_id``). A receipt Xero didn't take leaves the report
published, with its row empty - as Payment Request's bill reads "Published, but 1 attachment didn't
upload" - and the report says so with an **Upload again** button:

- **missing:** the rows with no Xero id, on lines this kind of publish sent (``receipts: true`` on
  the line's entry in ``publish_record``) of a published report. A report published before
  2026-12-29 kept no ids, so it shows nothing: its receipts are the repair command's
  (``attach_missing_xero_receipts``).
- **Upload again** (``POST /reports/{id}/receipts/upload-again``): the publish right, a published
  report with something missing (409 otherwise), a Xero token (reconnect 400, none 503). The report is
  claimed as a publish is (``publishing_status = publishing``: no publish, edit or second Upload again
  meanwhile), a background thread sends only the missing rows to each line's recorded transaction
  inside ``ratelimit.patient`` (one Associations read per transaction; a file Xero already holds by
  name and size is recorded, not sent again), and the report goes back to ``completed``. Each receipt
  still refused is written down again (History, job_error ``XERO_ATTACHMENT_NOT_SENT``). 202.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

from django.db import DatabaseError, close_old_connections, connection, transaction
from django.db.models import Q
from minty_db.models import Attachment, Entity, Report, ReportExpense, ReportExpenseAttachment
from minty_shared import logctx, ratelimit
from minty_shared.django import xero_gate
from minty_shared.django.ui_events import record_job_error

from core.xero_tokens import XeroTokenUnavailable
from petty_cash.services import publish as pub
from petty_cash.services.publish import PublishRefused
from petty_cash.services.reports import currency_code
from petty_cash.xero import publish_record, steps

logger = logging.getLogger("petty-cash-api")

#: The job_error rows of "Upload again" (Payment Request's ``xero_attachment_resend``).
RESEND_JOB = "xero_receipt_resend"
NOTHING_MISSING = "Every receipt of this report is in Xero."
NOT_PUBLISHED = "Only a published report's receipts can be sent again."
BUSY = "This report is being published just now. Try again when it's done."


@dataclass
class Missing:
    line_id: str
    row_id: str
    attachment_id: str
    transaction_id: str


def missing(report: Report) -> list[Missing]:
    """The report's receipts that didn't upload (see the module), in a few queries."""
    if str(report.status) != "published":
        return []
    record = publish_record.load_record(report.id, publish_record.current_org(report.entity_id))
    sent = {line_id: entry["id"] for line_id, entry in ((record.get("objects") or {}).get("expenses") or {}).items()
            if isinstance(entry, dict) and entry.get("receipts") and entry.get("id") and entry["id"] != "True"}
    if not sent:
        return []
    rows = list(ReportExpenseAttachment.objects.filter(report_expense_id__in=list(sent))
                .filter(Q(xero_attachment_id="") | Q(xero_attachment_id__isnull=True)).order_by("sort_order", "created_at")
                .values_list("report_expense_id", "id", "attachment_id"))
    if not rows:
        return []
    live = set(Attachment.objects.filter(id__in=[a for _, _, a in rows]).exclude(is_deleted=True)
               .values_list("id", flat=True))
    return [Missing(str(line_id), str(row_id), str(attachment_id), str(sent[str(line_id)]))
            for line_id, row_id, attachment_id in rows if attachment_id in live]


def missing_payload(report: Report) -> dict:
    """What the report and its publish status say about receipts that didn't upload."""
    found = missing(report)
    return {"missing_receipts": len(found), "missing_receipt_ids": [m.attachment_id for m in found]}


def start_upload_again(entity_id, report: Report, person) -> dict:
    """Claim the report and start sending its missing receipts (the route checked the right). The
    202 answer; raises ``PublishRefused``."""
    if str(report.status) != "published":
        raise PublishRefused(NOT_PUBLISHED, 409)
    found = missing(report)
    if not found:
        raise PublishRefused(NOTHING_MISSING, 409)
    try:
        pub.xero_token(entity_id)
    except XeroTokenUnavailable as unavailable:
        if unavailable.reconnect:
            raise PublishRefused(pub.RECONNECT, 400, reconnect=True) from None
        raise PublishRefused(pub.NO_TOKEN_SERVICE, 503) from None
    if Entity.objects.filter(id=entity_id).values_list("status", flat=True).first() == "disconnected":
        raise PublishRefused(pub.RECONNECT, 400, reconnect=True)
    try:
        with transaction.atomic():
            locked = Report.objects.select_for_update(nowait=True).get(id=report.id)
            if locked.publishing_status == "publishing":
                raise PublishRefused(BUSY, 409)
            locked.publishing_status = "publishing"
            locked.save(update_fields=["publishing_status"])
    except DatabaseError as exc:  # NOWAIT: a publish holds the row
        logger.warning("Upload again: report %s is locked: %s", report.id, exc)
        raise PublishRefused(BUSY, 409) from None
    try:
        threading.Thread(target=logctx.carry_context(_in_background),
                         args=(entity_id, report.id, getattr(person, "id", None)), daemon=True).start()
    except Exception:
        _done(report.id)
        raise
    count = len(found)
    logger.info("Upload again: started for report %s (%s receipt(s))", report.id, count)
    return {"publishing_status": "publishing", "missing_receipts": count,
            "message": f"Sending {'1 receipt' if count == 1 else f'{count} receipts'} to Xero."}


def _done(report_id) -> None:
    """The report back to published-and-done, whatever happened (it was ``completed`` before)."""
    try:
        Report.objects.filter(id=report_id, publishing_status="publishing").update(publishing_status="completed")
    except DatabaseError:
        logger.exception("Upload again: could not put report %s back to completed", report_id)


def _in_background(*args) -> None:
    close_old_connections()
    try:
        run_upload_again(*args)
    finally:
        xero_gate.close()
        connection.close()


def run_upload_again(entity_id, report_id, user_id) -> None:
    """Send the report's missing receipts to their transactions (the background part)."""
    try:
        report = Report.objects.get(id=report_id)
        found = missing(report)
        if not found:
            return
        entity = Entity.objects.get(id=entity_id)
        try:
            token = pub.xero_token(entity_id)
        except XeroTokenUnavailable as unavailable:
            logger.error("Upload again: no Xero token for company %s: %s", entity_id, unavailable)
            record_job_error(RESEND_JOB, unavailable, entity_id=entity_id, user_id=user_id,
                             error_code="XERO_RECONNECT" if unavailable.reconnect else "XERO_UNREACHABLE")
            return
        run = steps.Run(entity=entity, access_token=token.access_token,
                        org=str(token.xero_org_id or entity.xero_org_id), currency=currency_code(entity_id),
                        report_id=report.id, user_id=user_id)
        by_line: dict[str, list[Missing]] = {}
        for item in found:
            by_line.setdefault(item.line_id, []).append(item)
        lines = {str(line.id): line for line in ReportExpense.objects.filter(id__in=list(by_line))}
        left = 0
        with ratelimit.patient(budget=pub.PUBLISH_WAIT_BUDGET, longest=pub.PUBLISH_LONGEST_WAIT):
            for line_id, items in by_line.items():
                line = lines.get(line_id)
                if line is None:
                    continue
                left += steps.receipts_to_xero(run, line, items[0].transaction_id,
                                               only_rows={i.row_id for i in items}, job=RESEND_JOB)
        logger.info("Upload again: report %s - %s of %s receipt(s) now in Xero", report_id, len(found) - left,
                    len(found))
    except Exception as exc:
        logger.exception("Upload again: failed for report %s", report_id)
        record_job_error(RESEND_JOB, exc, entity_id=entity_id, user_id=user_id)
    finally:
        _done(report_id)
