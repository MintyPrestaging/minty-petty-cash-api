"""The report wizard's Expenses step - Flask's ``blueprints/report/services/expenses.py``, ported.

Flask's rules: a line's item is the chosen account's name; it carries one receipt; a line can be
added to, or deleted from, a DRAFT only; every change recomputes ``expense_total`` and the closing
balance (``opening + addition + cash sales - expenses - deposit`` - the step formula, without the
cash count's difference); the step's Save & Next marks Expenses done, Save & Exit records nothing.

Two orders changed, deliberately, so nothing is lost on a failure: a receipt uploaded for a line
whose row then fails to save is deleted again, and a deleted line's receipts leave the bucket only
AFTER the rows are committed (Flask deleted the files first).
"""

from __future__ import annotations

import logging
import mimetypes
import os
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Lower
from minty_db.enums import ReportStatus
from minty_db.models import (
    AccountInfo,
    Attachment,
    Entity,
    EntityAccountXero,
    Report,
    ReportExpense,
    ReportExpenseAttachment,
    XeroAccount,
    XeroContact,
    XeroContactSync,
)
from minty_shared import fx, images, names
from minty_shared.django import ai_allowance

from petty_cash.files import storage
from petty_cash.money import cents
from petty_cash.services.cash import _money
from petty_cash.services.reports import (
    NOT_SENT,
    check_version,
    log_history,
    mark_saved,
    update_draft_progress,
)
from petty_cash.services.sales import cash_sales_from_detail

logger = logging.getLogger("petty-cash-api")

NOT_A_DRAFT = "This report isn't a draft anymore, so I can't change its expenses."
PHOTO_WONT_OPEN = "This photo can't be opened. Attach it again as a JPEG or PNG."


class ExpenseRefused(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def checked_receipt(upload, *, to_store: bool = True) -> tuple[bytes, str, str]:
    """One uploaded receipt checked as the Expenses step takes it (Flask's ``checked_receipt``, shared
    with the Daily Report's line edit): ``(bytes, mime judged by the bytes, name)``, or
    ``ExpenseRefused`` with the sentence. ``to_store`` (the user, 2026-11-26): a photo comes back as
    the copy B2 keeps - ``images.for_storage``: a JPEG of at most 2048 px named ``<stem>.jpg`` (a
    PNG only when that is smaller), a PDF as uploaded. The AI read passes False and reads the
    original."""
    if upload.size == 0:
        raise ExpenseRefused("That file is empty. Attach the receipt again.")
    if upload.size > settings.MAX_RECEIPT_BYTES:
        raise ExpenseRefused("Attach a file of 10 MB or less.")
    data = upload.read()
    mime = storage.sniff_mime(data[:16])
    if mime is None:
        raise ExpenseRefused("Attach a PDF, JPEG, PNG or HEIC file.")
    name = upload.name
    try:
        if to_store:
            data, mime, name = images.for_storage(data, mime, name or "")
        elif images.is_heif(mime):
            images.check_decodes(data)
    except images.ImageError as exc:
        logger.warning("A %s receipt that won't open was refused (%s bytes): %s", mime, len(data), exc)
        raise ExpenseRefused(PHOTO_WONT_OPEN) from None
    return data, mime, name


def public_id(row: AccountInfo | XeroContactSync) -> str:
    """How an account or supplier is named to the screens: its Xero id, or (Xero optional,
    2026-11-10) its own id when it is Minty's alone - made by a company keeping its books in Minty."""
    xero_id = row.xero_account_id if isinstance(row, AccountInfo) else row.xero_contact_id
    return xero_id or str(row.id)


def _by_public_id(rows, xero_field: str, value):
    """The row a screen named (``public_id``), or None. Several accounts may share one Xero account
    (the owner, 2026-12-09): the oldest - the group's main - is the one named."""
    value = str(value or "").strip()
    if not value:
        return None
    found = rows.filter(**{xero_field: value}).order_by("created_at", "id").first()
    if found is not None:
        return found
    try:
        return rows.filter(**{xero_field: None}, id=uuid.UUID(value)).first()
    except ValueError:
        return None


def find_supplier(entity_id, value) -> XeroContactSync | None:
    """The supplier a screen named - one archived in Xero included, so a line already on it still
    saves; its publish then says it is archived (the user, 2026-12-11)."""
    return _by_public_id(company_suppliers(entity_id), "xero_contact_id", value)


#: A supplier archived in Xero picked for a line (TESTING 2026-12-29; as Payment Request's bill).
SUPPLIER_ARCHIVED = "{name} is archived in Xero. Pick another supplier, or restore it in Xero first."


def archived_pick(supplier: XeroContactSync, keep_id=None) -> str | None:
    """The sentence refusing ``supplier`` for a line when it is archived in Xero, else None.
    ``keep_id``: the supplier the line is on now - kept, so a line already on it still saves and its
    publish says it is archived (the user, 2026-12-11); only a new pick is refused."""
    if keep_id is not None and supplier.id == keep_id:
        return None
    if XeroContactSync.objects.filter(id=supplier.id).filter(contact_archived_in_xero()).exists():
        return SUPPLIER_ARCHIVED.format(name=supplier.name)
    return None


def find_account(entity_id, value, keep_id=None) -> AccountInfo | None:
    """The account a screen named. ``keep_id``: the account a line is on now - kept while the screen
    still names its Xero account, so an old line on a shared Xero account stays on its own account
    (the owner, 2026-12-09); a new pick goes to the group's main (``_by_public_id``)."""
    rows = expense_accounts(entity_id)
    if keep_id is not None:
        kept = rows.filter(id=keep_id).first()
        if kept is not None and public_id(kept) == str(value or "").strip():
            return kept
    return _by_public_id(rows, "xero_account_id", value)


def picker_accounts(entity_id) -> list[AccountInfo]:
    """``expense_accounts`` as the pickers offer them: each Xero account once, as its main - the
    oldest of the accounts sharing it (the owner, 2026-12-09); Minty's own accounts each. Never one
    archived in Xero (TESTING, 2026-12-25: a line already on it still saves, ``find_account``). In
    code order as Petty Cash Settings, then those with no code A to Z."""
    org = Entity.objects.filter(id=entity_id).values_list("xero_org_id", flat=True).first()
    archived_in_xero = XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=org or "",
                                                  xero_guid=OuterRef("xero_account_id"), status="ARCHIVED")
    rows = expense_accounts(entity_id).exclude(status="ARCHIVED").exclude(Exists(archived_in_xero))
    seen: set = set()
    picked = []
    for row in rows.order_by("created_at", "id"):
        key = public_id(row)
        if key not in seen:
            seen.add(key)
            picked.append(row)
    return sorted(picked, key=lambda a: (not a.xero_code, a.xero_code or "", (a.name or "").lower()))


def suppliers(entity_id, keep=()) -> list[XeroContactSync]:
    """The company's active suppliers, A to Z - the only ones a line can pick. Archived and merged
    ones are off every picker (owner, 2026-11-12: a deleted contact leaves the lists). As Payment
    Request's list (the user, 2026-11-23): with a Xero organisation, its contacts and those with no
    organisation recorded (made in Minty, or older rows) - never one of an organisation the company
    was connected to before; with none, every contact. Never one archived in Xero. Of several of one
    name, the one linked to Xero, never a copy kept only in Minty (Lazy Sunday, 2026-12-24: an
    organisation change left a copy of each supplier; TESTING 2026-12-25 saw both in the picker).
    ``keep``: rows listed whatever their name (a Petty Cash Settings contact set on a copy)."""
    # archived in Xero (accounts-api's sync notes it on the copy): off the picker (TESTING, 2026-12-24)
    return without_copies(company_suppliers(entity_id).exclude(contact_archived_in_xero()), keep)


def contact_archived_in_xero() -> Exists:
    """A ``XeroContactSync`` filter: the contact's copy (its company and organisation) reads ARCHIVED.
    Xero's list leaves archived contacts out, so accounts-api's sync marks it from Xero's by-id answer
    and sets it back to ACTIVE once Xero lists it again; Minty's row stays active (the user, 2026-12-29)."""
    return Exists(XeroContact.objects.filter(entity_id=OuterRef("entity_id"), xero_guid=OuterRef("xero_contact_id"),
                                             xero_org_id=OuterRef("xero_org_id"), status="ARCHIVED"))


def contacts_archived_in_xero(ids) -> set:
    """Of the contacts ``ids``, those archived in Xero - one query for a whole screen."""
    ids = {i for i in ids if i}
    if not ids:
        return set()
    return set(XeroContactSync.objects.filter(id__in=ids).filter(contact_archived_in_xero()).values_list("id", flat=True))


def without_copies(rows, keep=()) -> list[XeroContactSync]:
    """``rows`` less each row kept only in Minty whose name a Xero-linked row holds (an organisation
    change's copy), except those in ``keep``."""
    rows = list(rows)
    linked = {names.name_key(r.name) for r in rows if r.xero_contact_id}
    return [r for r in rows
            if r.xero_contact_id or r.id in keep or not (key := names.name_key(r.name)) or key not in linked]


def company_suppliers(entity_id):
    """Active, unmerged and the company's own (``org_scope``), A to Z."""
    rows = XeroContactSync.objects.filter(entity_id=entity_id, record_status="active", merged_into__isnull=True)
    return rows.filter(org_scope(entity_id)).order_by(Lower("name"))


def org_scope(entity_id) -> Q:
    """The company's own contacts: with a Xero organisation, its contacts and those with no
    organisation recorded; with none, all of them (Payment Request's ``xero_org_scope``)."""
    org = Entity.objects.filter(id=entity_id).values_list("xero_org_id", flat=True).first()
    if not org:
        return Q()
    return Q(xero_org_id=str(org)) | Q(xero_org_id="") | Q(xero_org_id__isnull=True)


def expense_accounts(entity_id):
    """The company's accounts switched on for Petty Cash (``entity_account_xero.is_active``)."""
    active = EntityAccountXero.objects.filter(account_id=OuterRef("id"), is_active=True)
    return AccountInfo.objects.filter(entity_id=entity_id).filter(Exists(active))


def lines(report_id):
    return ReportExpense.objects.filter(report_id=report_id).order_by("created_at")


def recompute_totals(report: Report) -> Decimal:
    """``expense_total`` = the sum of the lines, then the closing balance. Returns the total."""
    total = sum((cents(a) for a in lines(report.id).values_list("amount", flat=True)), Decimal("0.00"))
    report.expense_total = total
    report.closing_balance = (
        cents(report.opening_balance)
        + cents(report.cash_addition)
        + cash_sales_from_detail(report)
        - total
        - cents(report.bank_deposit)
    )
    return total


def _attachment_for(key: str, *, original_name: str, mime_type: str, file_size: int | None,
                    uploaded_by) -> Attachment:
    """The row for a stored key - reused if one exists (Flask's ``Attachment.for_key``)."""
    found = Attachment.objects.filter(file_path=key).first()
    if found is not None:
        return found
    base = os.path.basename(key) or key
    return Attachment.objects.create(
        original_name=(original_name or base)[:255],
        stored_name=base[:255],
        file_path=key,
        file_extension=os.path.splitext(base)[1].lstrip(".").lower()[:20],
        mime_type=(mime_type or mimetypes.guess_type(base)[0] or "application/octet-stream")[:100],
        file_size=file_size,
        storage_provider="s3",
        checksum_sha256="",
        uploaded_by=uploaded_by,
        is_deleted=False,
    )


#: ``update_expense``'s ``exchange``: leave a line's conversion details as they are, or clear them.
KEEP_EXCHANGE = object()
CLEAR_EXCHANGE: dict = dict.fromkeys(fx.COLUMNS)


def add_expense(report: Report, user, *, amount: Decimal, description: str, supplier: XeroContactSync,
                account: AccountInfo, receipt: bytes, receipt_mime: str, receipt_name: str,
                exchange: dict | None = None, ai_read_id: uuid.UUID | None = None) -> ReportExpense:
    """Store one line on ``report`` with its receipt, recompute the totals, log it. The receipt is
    uploaded first; if the rows then fail, the upload is deleted again. ``exchange``: how a receipt
    in another currency was converted (the six ``fx.COLUMNS``, checked by the route), or None.
    ``ai_read_id``: the receipt reader's read the line came from (``link_reading``)."""
    if report.status != ReportStatus.DRAFT:
        raise ExpenseRefused(NOT_A_DRAFT)
    amount = cents(amount)
    item = account.name
    key, stored_mime, stored_size = storage.upload_receipt(
        receipt, receipt_mime, report, filename=receipt_name, description=item or description or "EXPENSE",
        amount=amount,
    )
    try:
        with transaction.atomic():
            locked = Report.objects.select_for_update().get(id=report.id)
            if locked.status != ReportStatus.DRAFT:
                raise ExpenseRefused(NOT_A_DRAFT)
            line = ReportExpense.objects.create(
                report_id=locked.id, item=item, amount=amount, description=description,
                account_id=account.id, contact_id=supplier.id, **(exchange or {}),
            )
            attachment = _attachment_for(key, original_name=receipt_name, mime_type=stored_mime,
                                         file_size=stored_size, uploaded_by=user.id)
            ReportExpenseAttachment.objects.create(report_expense_id=line.id, attachment_id=attachment.id,
                                                   sort_order=0, xero_attachment_id="")
            if ai_read_id is not None:
                link_reading(ai_read_id, locked, user, line)
            recompute_totals(locked)
            locked.save()
            log_history(locked, user, action="added", field_changed="expense", old_value="previous_expenses",
                        new_value=f"Added expense: {item} ({_money(locked, amount)})")
    except BaseException:
        storage.delete_files([key])
        raise
    report.expense_total = locked.expense_total
    report.closing_balance = locked.closing_balance
    return line


def _drop_orphans(row_id, old_ids, keep_keys=()) -> None:
    """After a line's links changed (inside ``transaction.atomic``): the ``attachment`` rows of
    ``old_ids`` no link uses any more are deleted, and their files leave the bucket after the
    commit (a failed change keeps the old receipt AND its file)."""
    orphans = list(
        Attachment.objects.filter(id__in=old_ids).exclude(file_path__in=list(keep_keys))
        .exclude(id__in=ReportExpenseAttachment.objects.filter(attachment_id__in=old_ids).values("attachment_id"))
    )
    replaced = [a.file_path for a in orphans if a.file_path]
    Attachment.objects.filter(id__in=[a.id for a in orphans]).delete()

    def remove():
        storage.delete_files(replaced)
        if replaced:
            logger.info("Expense %s: %s replaced receipt file(s) removed", row_id, len(replaced))

    transaction.on_commit(remove)


def replace_receipts(row: ReportExpense, uploaded, user) -> None:
    """The line's receipts become ``uploaded`` (``(key, stored mime, original name, stored size)``, already in the
    bucket); an old file no other link still uses leaves the bucket after the commit. Shared by the
    draft edit (``update_expense``) and the submitted-report edit (``report_edits``)."""
    keys = [key for key, *_ in uploaded]
    old_ids = list(ReportExpenseAttachment.objects.filter(report_expense_id=row.id)
                   .values_list("attachment_id", flat=True))
    ReportExpenseAttachment.objects.filter(report_expense_id=row.id).delete()
    for order, (key, mime, name, size) in enumerate(uploaded):
        attachment = _attachment_for(key, original_name=name, mime_type=mime, file_size=size, uploaded_by=user.id)
        ReportExpenseAttachment.objects.create(report_expense_id=row.id, attachment_id=attachment.id,
                                               sort_order=order, xero_attachment_id="")
    _drop_orphans(row.id, old_ids, keep_keys=keys)


def _remove_receipts(row: ReportExpense, remove: set[str]) -> None:
    """Drop the links to the attachments in ``remove``; the rest keep their order, renumbered from 0
    (Flask's ``set_receipts``)."""
    links = list(ReportExpenseAttachment.objects.filter(report_expense_id=row.id).order_by("sort_order"))
    gone = [link.attachment_id for link in links if str(link.attachment_id) in remove]
    ReportExpenseAttachment.objects.filter(report_expense_id=row.id, attachment_id__in=gone).delete()
    for order, link in enumerate(link for link in links if str(link.attachment_id) not in remove):
        if link.sort_order != order:
            ReportExpenseAttachment.objects.filter(id=link.id).update(sort_order=order)
    _drop_orphans(row.id, gone)


KEEP_A_RECEIPT = "Every expense needs its receipt. Attach a new receipt before removing the last one."


def update_expense(report: Report, line: ReportExpense, user, *, amount: Decimal, description: str,
                   supplier: XeroContactSync | None, account: AccountInfo | None, receipt=None,
                   remove_receipt_ids=(), exchange=KEEP_EXCHANGE,
                   ai_read_id: uuid.UUID | None = None) -> ReportExpense:
    """Change a line of a DRAFT in place (Flask's ``update_expense``): the amount and description as
    given, ``supplier`` / ``account`` when they change (a new account renames the line), ``receipt``
    ``(bytes, mime, name)`` replacing the line's receipts, ``remove_receipt_ids`` dropping some - a
    line always keeps one. Recompute the totals and log it. The new receipt is uploaded first and
    deleted again if the rows then fail; replaced or removed files leave the bucket after the commit.
    ``exchange``: ``KEEP_EXCHANGE`` (as it is), ``CLEAR_EXCHANGE``, or the six details to store.
    ``ai_read_id``: a receipt read again while editing (``link_reading``)."""
    if report.status != ReportStatus.DRAFT:
        raise ExpenseRefused(NOT_A_DRAFT)
    amount = cents(amount)
    item = account.name if account is not None else line.item
    remove = {str(i) for i in remove_receipt_ids or ()}
    held = [str(i) for i in ReportExpenseAttachment.objects.filter(report_expense_id=line.id)
            .values_list("attachment_id", flat=True)]
    if receipt is None and not [i for i in held if i not in remove]:
        raise ExpenseRefused(KEEP_A_RECEIPT)

    uploaded = []  # (key, stored mime, original name, stored size)
    try:
        if receipt is not None:
            data, mime, name = receipt
            key, stored_mime, stored_size = storage.upload_receipt(
                data, mime, report, filename=name, description=item or description or "EXPENSE", amount=amount,
            )
            uploaded.append((key, stored_mime, name, stored_size))
        with transaction.atomic():
            locked = Report.objects.select_for_update().get(id=report.id)
            if locked.status != ReportStatus.DRAFT:
                raise ExpenseRefused(NOT_A_DRAFT)
            row = ReportExpense.objects.select_for_update().get(id=line.id)
            row.item, row.amount, row.description = item, amount, description
            fields = ["item", "amount", "description"]
            if exchange is not KEEP_EXCHANGE:
                for name, value in exchange.items():
                    setattr(row, name, value)
                fields += list(exchange)
            if supplier is not None:
                row.contact_id = supplier.id
                fields.append("contact_id")
            if account is not None:
                row.account_id = account.id
                fields.append("account_id")
            row.save(update_fields=fields)
            if uploaded:
                replace_receipts(row, uploaded, user)
            elif remove:
                _remove_receipts(row, remove)
            if ai_read_id is not None:
                link_reading(ai_read_id, locked, user, row)
            recompute_totals(locked)
            locked.save()
            log_history(locked, user, action="updated", field_changed="expense", old_value=f"expense_{row.id}",
                        new_value=f"updated to amount: {_money(locked, amount)}")
    except BaseException:
        storage.delete_files([key for key, *_ in uploaded])
        raise
    report.expense_total = locked.expense_total
    report.closing_balance = locked.closing_balance
    return row


def link_reading(ai_read_id: uuid.UUID, report: Report, user, line: ReportExpense) -> bool:
    """Inside the save's transaction: link the receipt reader's read to ``line`` and keep what the
    person saved beside what the AI answered (the user, 2026-12-23) - the same keys as the reader's
    suggestions, ids as the screens name them. Only the line's first save with this read is kept;
    a read that is not this person's for this company is logged and the line still saves."""
    account = AccountInfo.objects.filter(id=line.account_id).first()
    supplier = XeroContactSync.objects.filter(id=line.contact_id).first()
    columns = {name: getattr(line, name) for name in fx.COLUMNS}
    entity_currency = (Entity.objects.filter(id=report.entity_id)
                       .values_list("currency__currency_code", flat=True).first() or "").strip()
    submitted = {
        "supplier": {"value": supplier.name if supplier else "", "contact_id": public_id(supplier) if supplier else ""},
        "account": {
            "value": f"{account.xero_code or ''} {account.name or ''}".strip() if account else "",
            "account_id": public_id(account) if account else "",
            "code": (account.xero_code or "") if account else "",
            "name": (account.name or "") if account else "",
        },
        "amount": {"value": format(cents(line.amount), "f")},
        "description": {"value": line.description or ""},
        "document_date": {"value": report.transaction_date.isoformat()},
        "currency": columns["original_currency"] or entity_currency or "",
        "exchange": ai_allowance.submitted_exchange(columns),
    }
    return ai_allowance.link_answer(ai_read_id, entity_id=report.entity_id, user_id=user.id,
                                    module=ai_allowance.MODULE_PETTY_CASH, record_id=line.id, submitted=submitted)


def delete_expense(report: Report, line: ReportExpense, user) -> Decimal:
    """Delete ``line`` and its receipts from a DRAFT, recompute, log. Returns the new total."""
    if report.status != ReportStatus.DRAFT:
        raise ExpenseRefused(NOT_A_DRAFT)
    with transaction.atomic():
        locked = Report.objects.select_for_update().get(id=report.id)
        if locked.status != ReportStatus.DRAFT:
            raise ExpenseRefused(NOT_A_DRAFT)
        links = list(ReportExpenseAttachment.objects.filter(report_expense_id=line.id))
        attachment_ids = [link.attachment_id for link in links]
        line_id = line.id
        ReportExpenseAttachment.objects.filter(report_expense_id=line_id).delete()
        ReportExpense.objects.filter(id=line_id).delete()
        # attachment rows no other line (or bill) still links
        orphans = list(
            Attachment.objects.filter(id__in=attachment_ids)
            .exclude(id__in=ReportExpenseAttachment.objects.filter(attachment_id__in=attachment_ids)
                     .values("attachment_id"))
        )
        keys = [a.file_path for a in orphans]
        Attachment.objects.filter(id__in=[a.id for a in orphans]).delete()
        total = recompute_totals(locked)
        locked.save()
        log_history(locked, user, action="deleted", field_changed="expense", old_value=f"expense_{line_id}",
                    new_value="deleted")
        transaction.on_commit(lambda: storage.delete_files(keys))
    logger.info("Expense %s deleted from report %s; total now %s", line_id, report.id, total)
    return total


@transaction.atomic
def save_expenses_step(report: Report, action_type: str, user, opened=NOT_SENT) -> Report:
    """Save & Next marks Expenses done and moves the report on to the deposit. A save opened from
    another ``edit_version`` raises ``StepAlreadySaved`` (owner's decisions doc R2, 2026-11-19);
    the lines themselves never touch the version, so two people's lines both stay."""
    locked = Report.objects.select_for_update().get(id=report.id)
    check_version(locked, opened, user)
    update_draft_progress(locked, action_type, "expenses", "deposit")
    mark_saved(locked, user)
    locked.save()
    return locked


# ---- the duplicate reminder (the owner's decisions doc DUP1, 2026-11-19) ----------------------------

#: Asked before a save that repeats another line; "save anyway" always saves - it never blocks.
DUPLICATE = "This looks like an expense you already have on this day: the same supplier and amount. Save it anyway?"


def duplicates(report: Report, supplier: XeroContactSync | None, amount: Decimal, exclude_id=None) -> list[dict]:
    """The report's other lines with the same contact and exactly the same amount - the same date is
    the report's own day (one report per company and day)."""
    if supplier is None or amount is None:
        return []
    rows = ReportExpense.objects.filter(report_id=report.id, contact_id=supplier.id, amount=amount)
    if exclude_id is not None:
        rows = rows.exclude(id=exclude_id)
    return [{"id": str(r.id), "description": r.description or "", "amount": f"{r.amount:.2f}",
             "supplier": supplier.name} for r in rows.order_by("created_at")]

