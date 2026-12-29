"""A line's receipts on its Xero bank transaction, through Xero's Files API.

**Every receipt of the line goes (2026-12-29, the user: "Every receipt, like PR"; Payment Request
and Petty Cash work alike):** each in its own name slot - ``<stem>.<ext>``, then ``<stem>_2.<ext>``,
``<stem>_3.<ext>`` in the line's order (Payment Request's ``_attachment_slots``) - so no file
overwrites another, and each row keeps Xero's id for its own file (``xero_attachment_id``). Until
then only the first receipt was sent (Flask's rule).

Republishing runs every step again, so per name: leave the receipt alone when Xero already holds
exactly it (one file of that name, same size); otherwise attach the new file. Only when every
receipt is in Xero are the files no receipt names any more deleted (add then delete), so a failed
upload never leaves the transaction with fewer files than before.

Xero takes no HEIC: an iPhone photo kept as HEIC is sent as ``<name>.jpg``, made on the fly
(``minty_shared.images.for_xero``; the user, 2026-11-24). The same photo always makes the same
JPEG, so a republish still sees Xero's file as unchanged. Every other receipt goes as it is.

A bucket read that fails is read again (``BUCKET_PAUSES``; 2026-12-24: Noodle Town's receipt was
posted without its file after one closed connection); a file the bucket does not have is not.
``attach_receipts`` says which receipts did not reach Xero and Xero's status for each; the step
records them (the report still publishes - Payment Request's rule, 2026-12-29) and the person sends
them again with "Upload again" (``services/receipt_resend.py``).
"""

from __future__ import annotations

import logging
import mimetypes
import time
from dataclasses import dataclass, field

import requests
from botocore.exceptions import ClientError
from minty_db.models import Attachment, ReportExpenseAttachment
from minty_shared import images

from petty_cash.files import storage
from petty_cash.files.receipt_keys import safe_stem
from petty_cash.xero.client import one_line, send

logger = logging.getLogger("petty-cash-api")

FILES_API = "https://api.xero.com/files.xro/1.0"
#: Generous: the publish may send a 10 MB receipt.
RECEIPT_LIMIT = 32 * 1024 * 1024
#: Seconds between tries of a bucket read that failed: 3 tries in all.
BUCKET_PAUSES = (1, 3)
_NOT_IN_BUCKET = frozenset({"NoSuchKey", "404", "NotFound"})


@dataclass
class Receipt:
    """One receipt of a line: its ``report_expense_attachment`` row and its file in the bucket."""

    row_id: object
    key: str


@dataclass
class Failed:
    """A receipt that did not reach Xero: its row, the name it was sent under, Xero's status (None
    when Xero never answered - the bucket, a HEIC that would not convert, no connection)."""

    row_id: object
    name: str
    status: int | None


@dataclass
class Outcome:
    """What ``attach_receipts`` did for a line: how many receipts Xero now holds, and those it doesn't."""

    in_xero: int = 0
    failed: list[Failed] = field(default_factory=list)


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _read_from_bucket(key: str) -> bytes | None:
    """The receipt's bytes, read again after a failure (``BUCKET_PAUSES``); None (logged) when the
    bucket does not have it or still fails."""
    for tries, pause in enumerate((*BUCKET_PAUSES, None), start=1):
        try:
            return storage.read_receipt(key, RECEIPT_LIMIT)
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") in _NOT_IN_BUCKET:
                logger.error("Publish: receipt %s is not in the bucket", key)
                return None
            error: Exception = exc
        except Exception as exc:  # the bucket's own errors are many (a closed connection, a timeout)
            error = exc
        if pause is None:
            logger.error("Publish: could not read receipt %s from the bucket after %s tries: %s", key, tries, error)
            return None
        logger.warning("Publish: reading receipt %s from the bucket failed (%s); trying again in %s s",
                       key, error, pause)
        _pause(pause)
    return None


def _headers(run, **extra) -> dict[str, str]:
    return {"Authorization": f"Bearer {run.access_token}", "Xero-Tenant-Id": str(run.org),
            "Accept": "application/json", **extra}


def receipts_of(line) -> list[Receipt]:
    """The line's receipts in their order on the line (deleted files left out)."""
    rows = list(ReportExpenseAttachment.objects.filter(report_expense_id=line.id).order_by("sort_order", "created_at")
                .values_list("id", "attachment_id"))
    if not rows:
        return []
    paths = dict(Attachment.objects.filter(id__in=[a for _, a in rows]).exclude(is_deleted=True)
                 .values_list("id", "file_path"))
    return [Receipt(row_id, paths[attachment_id]) for row_id, attachment_id in rows if paths.get(attachment_id)]


def first_receipt_key(line) -> str | None:
    """The line's first receipt (by its order on the line)."""
    found = receipts_of(line)
    return found[0].key if found else None


def slot_name(stem: str, ext: str, index: int) -> str:
    """The name of the line's ``index``-th receipt (0-based) in Xero: ``LUNCH.png``, ``LUNCH_2.png``…"""
    return f"{stem}.{ext}" if index == 0 else f"{stem}_{index + 1}.{ext}"


def _associations(run, object_id) -> list[dict] | None:
    """The files on a Xero object; None when unknown (never delete on a guess)."""
    try:
        response = send("get", f"{FILES_API}/Associations/{object_id}", headers=_headers(run), timeout=(10, 30))
    except requests.RequestException as exc:
        logger.warning("Publish: could not list Xero files on %s: %s", object_id, exc)
        return None
    if response.status_code == 404:
        return []
    if response.status_code != 200:
        logger.warning("Publish: listing Xero files on %s answered %s", object_id, response.status_code)
        return None
    try:
        found = response.json() or []
    except ValueError:
        return None
    return [a for a in found if (a or {}).get("FileId")]


def _held_unchanged(associations: list[dict], name: str, data: bytes) -> str | None:
    """The FileId of Xero's file when it holds exactly this receipt under ``name`` (one file of the
    name, same size), else None."""
    named = [a for a in associations if (a.get("Name") or "") == name]
    if len(named) != 1:
        return None
    try:
        return named[0]["FileId"] if int(named[0].get("Size") or -1) == len(data) else None
    except (TypeError, ValueError):
        return None


def _upload(run, name: str, data: bytes, content_type: str) -> tuple[str | None, int | None]:
    """``(FileId, None)``, or ``(None, Xero's status)`` (None when Xero never answered)."""
    try:
        # The multipart part name must be the file name, extension and all, or Xero refuses it.
        response = send("post", f"{FILES_API}/Files", headers=_headers(run),
                        files={name: (name, data, content_type)}, timeout=(10, 60))
    except requests.RequestException as exc:
        logger.error("Publish: uploading %s to Xero failed: %s", name, exc)
        return None, None
    if response.status_code not in (200, 201):
        logger.error("Publish: Xero refused file %s: %s %s", name, response.status_code,
                     one_line(response.text, 300))
        return None, response.status_code
    try:
        body = response.json() or {}
    except ValueError:
        logger.error("Publish: Xero's file answer for %s was not JSON", name)
        return None, response.status_code
    file_id = body.get("FileId") or body.get("Id")
    if not file_id:
        logger.error("Publish: Xero gave no FileId for %s", name)
        return None, response.status_code
    return file_id, None


def _associate(run, file_id: str, object_id: str) -> int | None:
    """Link the file to the transaction: None when done, else Xero's status (0 when Xero never answered)."""
    try:
        response = send("post", f"{FILES_API}/Files/{file_id}/Associations",
                        headers=_headers(run, **{"Content-Type": "application/json"}),
                        json={"ObjectId": str(object_id), "ObjectGroup": "BankTransaction"}, timeout=(10, 30))
    except requests.RequestException as exc:
        logger.error("Publish: attaching file %s to %s failed: %s", file_id, object_id, exc)
        return 0
    if response.status_code in (200, 201):
        return None
    logger.error("Publish: Xero refused attaching file %s to %s: %s", file_id, object_id, response.status_code)
    return response.status_code


def _delete(run, file_ids: list[str]) -> None:
    for file_id in file_ids:
        try:
            response = send("delete", f"{FILES_API}/Files/{file_id}", headers=_headers(run), timeout=(10, 30))
            if response.status_code not in (200, 204):
                logger.warning("Publish: could not delete superseded Xero file %s: %s", file_id, response.status_code)
        except requests.RequestException as exc:
            logger.warning("Publish: deleting Xero file %s failed: %s", file_id, exc)


def _prepared(line, receipt: Receipt, index: int) -> tuple[str, bytes | None, str]:
    """The receipt as it goes to Xero: ``(name, bytes or None when it can't be had, content type)``."""
    stem = safe_stem(line.description or line.item) or "RECEIPT"
    name = slot_name(stem, receipt.key.split(".")[-1], index)
    data = _read_from_bucket(receipt.key)
    if data is None:
        return name, None, ""
    try:
        # Xero takes no HEIC: an iPhone photo goes as <name>.jpg, made now (the user, 2026-11-24)
        data, content_type, name = images.for_xero(
            data, mimetypes.guess_type(name)[0] or "application/octet-stream", name)
    except images.ImageError as exc:
        logger.error("Publish: receipt %s (HEIC) could not be made a JPEG for Xero: %s", receipt.key, exc)
        return name, None, ""
    return name, data, content_type


def attach_receipts(run, line, transaction_id: str, *, only_rows=None, prune: bool = True) -> Outcome | None:
    """Put the line's receipts on its bank transaction. None when the line has no receipt; else
    the ``Outcome`` (every failure logged). The transaction itself stands either way.

    ``only_rows``: the rows to send ("Upload again": the ones Xero has no id for); the others are
    neither sent nor deleted. ``prune``: delete the transaction's files no receipt names any more,
    once every receipt is in Xero (never on "Upload again" or the repair)."""
    found = receipts_of(line)
    if not found:
        logger.info("Publish: line %s has no receipt", line.id)
        return None
    existing = _associations(run, transaction_id)
    outcome = Outcome()
    kept: set[str] = set()
    for index, receipt in enumerate(found):
        if only_rows is not None and str(receipt.row_id) not in only_rows:
            continue
        name, data, content_type = _prepared(line, receipt, index)
        if data is None:
            outcome.failed.append(Failed(receipt.row_id, name, None))
            continue
        held = _held_unchanged(existing, name, data) if existing is not None else None
        if held:
            logger.info("Publish: receipt %s on %s is unchanged", name, transaction_id)
            _remember_file(receipt.row_id, held)
            kept.add(held)
            outcome.in_xero += 1
            continue
        file_id, status = _upload(run, name, data, content_type)
        if file_id:
            status = _associate(run, file_id, transaction_id)
        if not file_id or status is not None:
            outcome.failed.append(Failed(receipt.row_id, name, status or None))
            continue
        _remember_file(receipt.row_id, file_id)
        kept.add(file_id)
        outcome.in_xero += 1
        logger.info("Publish: receipt %s attached to %s (file %s)", name, transaction_id, file_id)
    if prune and only_rows is None and not outcome.failed and existing:
        _delete(run, [a["FileId"] for a in existing if a["FileId"] not in kept])
    return outcome


def _remember_file(row_id, file_id: str) -> None:
    """Xero's id for the receipt's file on its own row (``xero_attachment_id``)."""
    ReportExpenseAttachment.objects.filter(id=row_id).update(xero_attachment_id=str(file_id)[:36])
