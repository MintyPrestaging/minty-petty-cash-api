"""The report wizard's Expenses step - Flask's ``petty_cash_api/routes/expenses.py``.

- ``GET /reports/expenses?transaction_date=``: the day's draft, its lines and total, the suppliers
  and accounts a line may use. No draft is 409 ``{error, to: "opening"}``.
- ``POST /reports/expenses/lines`` (multipart): ``transaction_date, amount, description, supplier_id,
  account_id`` and one ``receipt`` - every field checked here: an amount above 0 and up to the
  maximum, a supplier and an account from the lists above, a description of at most 300
  characters, one PDF / JPEG / PNG / HEIC of at most 10 MB judged by its bytes (a HEIC must open;
  it is stored as it is, the user 2026-11-24). Instead of ``supplier_id``
  it takes the receipt reader's ``new_supplier_token`` (the user, 2026-11-23): the supplier the
  reader read and the company does not have is added once every other check passes, as
  ``POST /suppliers`` adds one but by anyone who may add a line; a token altered, for another company
  or older than 7 days is 422. ``PATCH`` below takes it too.
- ``DELETE /expense-lines/{id}``: a line of this company's draft.
- ``PATCH /expense-lines/{id}`` (multipart): change that line - amount, description, supplier,
  account, its receipt replaced or some receipts removed - checked as adding is
  (``services/expenses.py::update_expense``, Flask's ``update_expense``).
- ``POST /reports/expenses/extract`` (multipart ``receipt``, optional ``transaction_date``): the
  model's suggestions for a line, read here (``services/receipt_reader.py`` on ``minty_shared.ai``) -
  nothing is written. A receipt in another currency comes back converted (``exchange``, owner
  2026-11-19); adding or changing a line takes those six details back (``fx.COLUMNS``), checked
  against its amount by ``fx.saved_exchange`` - all or none, else 422.
- ``GET /expense-lines/{id}/receipts/{attachment id}``: the receipt's bytes - by id, never by key.
  ``?as=jpeg`` turns a HEIC into an upright JPEG on the fly (for a browser that can't draw HEIC;
  the user, 2026-11-24) - nothing is stored; any other receipt comes back exactly as it is.
- ``PUT /reports/expenses`` ``{transaction_date, action, edit_version}``: the step's Save & Next /
  Save & Exit. A Save & Next opened from an older ``edit_version`` is 409 ``{error: "This step was
  already saved by {name} at {time}", saved, next: "deposit"}`` (owner's decisions doc R2,
  2026-11-19); adding, changing or deleting a line never checks or moves the version.
- ``POST /suppliers`` ``{name}``: a new supplier, created in the company's Xero organisation
  (``CONTACT_CREATE``) - 201 ``{id, name}``; a refusal from the connection is 409, Flask's token
  service unreachable 503.
"""

from __future__ import annotations

import logging
import os
import uuid
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from minty_db.enums import ReportStatus
from minty_db.models import (
    Attachment,
    Report,
    ReportExpense,
    ReportExpenseAttachment,
    XeroContactSync,
)
from minty_shared import ai, fx, images
from ninja import Router

from core.exceptions import Refused
from core.policy import Permission, can_delete_report, can_view_report, has_permission
from petty_cash.days import parse_day, today
from petty_cash.files import storage
from petty_cash.files.storage import sniff_mime
from petty_cash.money import MAX_AMOUNT, cents, out
from petty_cash.routes._input import (
    BAD_DATE,
    action_type,
    already_saved,
    form_and_files,
    json_body,
    opened_version,
    query_day,
    require_edit,
)
from petty_cash.services import chart_view, receipt_reader
from petty_cash.services.expenses import (
    CLEAR_EXCHANGE,
    DUPLICATE,
    KEEP_A_RECEIPT,
    KEEP_EXCHANGE,
    NOT_A_DRAFT,
    ExpenseRefused,
    add_expense,
    archived_pick,
    checked_receipt,
    contacts_archived_in_xero,
    delete_expense,
    duplicates,
    find_account,
    find_supplier,
    lines,
    picker_accounts,
    public_id,
    save_expenses_step,
    suppliers,
    update_expense,
)
from petty_cash.services.reports import (
    StepAlreadySaved,
    currency_code,
    draft_payload,
    find_draft,
    progress_payload,
)
from petty_cash.services.suppliers import MAX_NAME as MAX_SUPPLIER_NAME
from petty_cash.services.suppliers import SupplierRefused, create_supplier

router = Router()
logger = logging.getLogger("petty-cash-api")

NO_DRAFT = "I don't see a draft yet - let's start with the opening entry."
NOT_FOUND = "Hmm, I couldn't find that expense."
NO_FILE = "I couldn't find that file."
MAX_DESCRIPTION = 300
READER_SUPPLIER_GONE = "The suggested contact has expired. Choose a contact from the list or add it."


def _receipt_name(attachment: Attachment) -> str:
    return attachment.original_name or os.path.basename(attachment.file_path or "") or "Receipt"


def lines_payload(rows, mark_archived: bool = True) -> list[dict]:
    """Each line as the page reads it - the suppliers, accounts and receipts loaded in bulk.
    ``mark_archived``: say a supplier archived in Xero - not on a report in Xero and unchanged, which
    needs no publish (TESTING, 2026-12-29: as a published Payment Request)."""
    rows = list(rows)
    # the supplier and account as the chart has them now - a merged one shows the one kept (the user's
    # rule, 2026-11-24); ``item`` is the account's name now, the saved text only for a line with none
    contacts = chart_view.contacts(r.contact_id for r in rows)
    # a supplier Xero archived (its copy reads ARCHIVED): said before publish (the user, 2026-12-29)
    in_xero_archived = contacts_archived_in_xero(c.row.id for c in contacts.values()) if mark_archived else set()
    accounts = chart_view.accounts(r.account_id for r in rows)
    links = list(
        ReportExpenseAttachment.objects.filter(report_expense_id__in=[r.id for r in rows]).order_by("sort_order")
    )
    files = {a.id: a for a in Attachment.objects.filter(id__in=[link.attachment_id for link in links])}
    receipts: dict[str, list] = {}
    for link in links:
        attachment = files.get(link.attachment_id)
        if attachment is not None:
            receipts.setdefault(link.report_expense_id, []).append(
                {"id": attachment.id, "name": _receipt_name(attachment), "mime_type": attachment.mime_type}
            )
    payload = []
    for row in rows:
        account = accounts.get(row.account_id) if row.account_id else None
        supplier = contacts.get(row.contact_id) if row.contact_id else None
        payload.append(
            {
                "id": str(row.id),
                "item": chart_view.item_name(row, accounts),
                "amount": out(row.amount),
                "description": row.description or "",
                "supplier": (
                    {"id": public_id(supplier.row), "name": supplier.name,
                     **({"archived_in_xero": True} if supplier.row.id in in_xero_archived else {})}
                    if supplier
                    else None
                ),
                "account": (
                    {"id": public_id(account.row), "code": account.code, "name": account.name}
                    if account
                    else None
                ),
                "receipts": receipts.get(row.id, []),
            }
        )
    return payload


def expenses_payload(request, day) -> dict:
    entity_id = request.company.id
    draft = find_draft(entity_id, day)
    if draft is None:
        raise Refused(NO_DRAFT, 409, to="opening")
    rows = list(lines(draft.id))
    return {
        "transaction_date": day.isoformat(),
        "currency_code": currency_code(entity_id),
        "draft": draft_payload(draft),
        "edit_version": draft.edit_version,
        "lines": lines_payload(rows),
        "total": out(sum((cents(r.amount) for r in rows), Decimal("0.00"))),
        "suppliers": [{"id": public_id(c), "name": c.name} for c in suppliers(entity_id)],
        "accounts": [{"id": public_id(a), "code": a.xero_code or "", "name": a.name}
                     for a in picker_accounts(entity_id)],
        "permissions": {"create_supplier": has_permission(request.auth_user, Permission.CONTACT_CREATE, entity_id)},
        # whether a receipt is read on attaching (the user, 2026-11-26) - on, and the company's AI
        # allowance (shared with Payment Request) not used up - and when this person first read
        "reader": receipt_reader.reader_status(entity_id, request.auth_user.id),
    }


@router.get("/reports/expenses")
def expenses_page(request):
    require_edit(request)
    return expenses_payload(request, query_day(request, required=True))


def _amount(raw) -> Decimal | None:
    """A typed amount (commas allowed), above 0 and up to the maximum."""
    text = str(raw or "").replace(",", "").strip()
    try:
        value = cents(Decimal(text))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and 0 < value <= MAX_AMOUNT else None


def _exchange(entity_id, form, amount):
    """The six details of a converted amount the save sent (``fx.saved_exchange``), or None."""
    try:
        return fx.saved_exchange(form, amount=amount, company_currency=currency_code(entity_id) or "", places=2,
                                 today=today(entity_id))
    except fx.ExchangeRefusedError:
        raise Refused(fx.EXCHANGE_REFUSED, 422) from None


def _receipt(request) -> tuple[bytes, str, str]:
    """The uploaded receipt as ``(bytes, mime judged by the bytes, original name)``."""
    files = [f for f in request.FILES.getlist("receipt") if f and (f.name or "").strip()]
    if not files:
        raise Refused("Attach the receipt to add this expense.", 422)
    if len(files) > 1:
        raise Refused("Attach one receipt per expense.", 422)
    try:
        return checked_receipt(files[0])
    except ExpenseRefused as refused:
        raise Refused(refused.message, 422) from None


@router.post("/reports/expenses/lines")
def add_expense_line(request):
    require_edit(request)
    entity_id = request.company.id
    form = request.POST
    day = parse_day(form.get("transaction_date"))
    if day is None:
        raise Refused(BAD_DATE, 422)
    amount = _amount(form.get("amount"))
    if amount is None:
        raise Refused(f"Enter the amount as a number above 0 and up to {MAX_AMOUNT:,.2f}.", 422)
    description = (form.get("description") or "").strip()
    if len(description) > MAX_DESCRIPTION:
        raise Refused(f"Keep the description to {MAX_DESCRIPTION} characters or fewer.", 422)
    supplier, read_name = None, _reader_supplier_name(entity_id, form)
    if read_name is None:
        supplier = find_supplier(entity_id, form.get("supplier_id"))
        if supplier is None:
            raise Refused("Choose a supplier from the list.", 422)
        if (archived := archived_pick(supplier)) is not None:
            raise Refused(archived, 422)
    account = find_account(entity_id, form.get("account_id"))
    if account is None:
        raise Refused("Choose an account code from the list.", 422)
    data, mime, name = _receipt(request)
    exchange = _exchange(entity_id, form, amount)
    reading = _ai_read_id(form)

    draft = find_draft(entity_id, day)
    if draft is None:
        raise Refused(NO_DRAFT, 409, to="opening")
    if read_name is not None:
        supplier = _reader_supplier(entity_id, read_name)
    _ask_about_duplicates(form, draft, supplier, amount)
    try:
        line = add_expense(draft, request.auth_user, amount=amount, description=description, supplier=supplier,
                           account=account, receipt=data, receipt_mime=mime, receipt_name=name, exchange=exchange,
                           ai_read_id=reading)
    except ExpenseRefused as refused:
        raise Refused(refused.message, 409) from None
    return JsonResponse({"line": lines_payload([line])[0], "total": out(draft.expense_total)}, status=201)


def _ai_read_id(form) -> uuid.UUID | None:
    """The receipt reader's ``read_id`` the line was filled from (the user, 2026-12-23: what the AI
    answered is kept beside what is saved), or None. Not a UUID: refused, as any bad field is."""
    value = (form.get("ai_read_id") or "").strip()
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        raise Refused("Read the receipt again or fill the expense yourself.", 422) from None


def _reader_supplier_name(entity_id, form) -> str | None:
    """The supplier the receipt reader read and the company does not have (the user, 2026-11-23: a
    missing contact is added automatically, when the line is saved - even by someone who may not add
    contacts by hand). Only a name the reader signed for this company counts (``new_supplier_token``,
    ``minty_shared.ai``); a chosen ``supplier_id`` wins. None when there is no token."""
    token = form.get("new_supplier_token")
    if form.get("supplier_id") or not token:
        return None
    name = ai.new_supplier_name(settings.SECRET_KEY, token, entity_id)
    if name is None:
        raise Refused(READER_SUPPLIER_GONE, 422)
    return name


def _reader_supplier(entity_id, name: str) -> XeroContactSync:
    """The read name as the company's supplier, once every other check has passed: the one it has,
    else added as ``POST /suppliers`` adds one (C5) - with no permission check, by the user's rule."""
    try:
        return create_supplier(entity_id, name)[0]
    except SupplierRefused as refused:
        raise Refused(refused.message, refused.status) from None


def _ask_about_duplicates(form, report, supplier, amount, exclude_id=None) -> None:
    """DUP1 (owner's decisions doc, 2026-11-19): a line repeating another - same day, contact and
    amount - is asked about first (409 with the ``duplicates``); ``confirm_duplicate=true`` saves it."""
    if str(form.get("confirm_duplicate") or "").lower() == "true":
        return
    found = duplicates(report, supplier, amount, exclude_id=exclude_id)
    if found:
        raise Refused(DUPLICATE, 409, duplicates=found)


def _company_line(entity_id, line_id) -> tuple[ReportExpense | None, Report | None]:
    """The line and its report, when the line is on a report of this company."""
    try:
        line_id = str(uuid.UUID(str(line_id)))
    except ValueError:
        return None, None
    line = ReportExpense.objects.filter(id=line_id).first()
    report = Report.objects.filter(id=line.report_id).first() if line is not None else None
    if report is None or str(report.entity_id) != str(entity_id):
        return None, None
    return line, report


@router.delete("/expense-lines/{line_id}")
def delete_expense_line(request, line_id: str):
    line, report = _company_line(request.company.id, line_id)
    if line is None:
        raise Refused(NOT_FOUND, 404)
    if not can_delete_report(request.auth_user, report):
        raise Refused("It looks like you don't have permission to delete this expense.", 403)
    try:
        total = delete_expense(report, line, request.auth_user)
    except ExpenseRefused as refused:
        raise Refused(refused.message, 409) from None
    return {"total": out(total)}


@router.patch("/expense-lines/{line_id}")
def edit_expense_line(request, line_id: str):
    """A line of this company's DRAFT, in place - multipart, each field only when it changes:
    ``amount``, ``description``, ``supplier_id``, ``account_id``, one ``receipt`` that replaces the line's
    receipts, ``remove_receipt_ids`` (repeatable) dropping some, ``ai_read_id`` (a receipt read again). Checked as adding is; a submitted
    report's line is ``PATCH /reports/{id}/expense-lines/{id}``'s, so here it is a 409."""
    line, report = _company_line(request.company.id, line_id)
    if line is None:
        raise Refused(NOT_FOUND, 404)
    require_edit(request)
    if report.status != ReportStatus.DRAFT:
        raise Refused(NOT_A_DRAFT, 409)
    entity_id = request.company.id
    form, files = form_and_files(request)

    amount = line.amount
    if "amount" in form:
        amount = _amount(form.get("amount"))
        if amount is None:
            raise Refused(f"Enter the amount as a number above 0 and up to {MAX_AMOUNT:,.2f}.", 422)
    description = line.description or ""
    if "description" in form:
        description = (form.get("description") or "").strip()
        if len(description) > MAX_DESCRIPTION:
            raise Refused(f"Keep the description to {MAX_DESCRIPTION} characters or fewer.", 422)
    supplier = account = None
    read_name = _reader_supplier_name(entity_id, form)
    if read_name is None and form.get("supplier_id"):
        supplier = find_supplier(entity_id, form.get("supplier_id"))
        if supplier is None:
            raise Refused("Choose a supplier from the list.", 422)
        if (archived := archived_pick(supplier, keep_id=line.contact_id)) is not None:
            raise Refused(archived, 422)
    if form.get("account_id"):
        account = find_account(entity_id, form.get("account_id"), keep_id=line.account_id)
        if account is None:
            raise Refused("Choose an account code from the list.", 422)
    uploads = [f for f in files.getlist("receipt") if f and (f.name or "").strip()]
    if len(uploads) > 1:
        raise Refused("Attach one receipt per expense.", 422)
    receipt = None
    if uploads:
        try:
            receipt = checked_receipt(uploads[0])
        except ExpenseRefused as refused:
            raise Refused(refused.message, 422) from None
    remove = [str(i).strip() for i in form.getlist("remove_receipt_ids") if str(i).strip()]
    held = {str(i) for i in ReportExpenseAttachment.objects.filter(report_expense_id=line.id)
            .values_list("attachment_id", flat=True)}
    if any(i not in held for i in remove):
        raise Refused("That receipt isn't on this expense. Reload the expenses and try again.", 422)
    if receipt is None and held and held <= set(remove):
        raise Refused(KEEP_A_RECEIPT, 422)

    # a converted amount's details: new ones replace the line's; an amount changed without them
    # clears them (they no longer describe it); otherwise the line keeps what it has
    exchange = _exchange(entity_id, form, amount)
    if exchange is None:
        exchange = CLEAR_EXCHANGE if cents(amount) != cents(line.amount) else KEEP_EXCHANGE
    reading = _ai_read_id(form)

    if read_name is not None:
        supplier = _reader_supplier(entity_id, read_name)
    _ask_about_duplicates(form, report, supplier or line.contact, amount, exclude_id=line.id)
    try:
        line = update_expense(report, line, request.auth_user, amount=amount, description=description, supplier=supplier,
                              account=account, receipt=receipt, remove_receipt_ids=remove, exchange=exchange,
                              ai_read_id=reading)
    except ExpenseRefused as refused:
        raise Refused(refused.message, 409) from None
    return {"line": lines_payload([line])[0], "total": out(report.expense_total)}

@router.get("/expense-lines/{line_id}/receipts/{attachment_id}")
def expense_receipt(request, line_id: str, attachment_id: str):
    line, report = _company_line(request.company.id, line_id)
    if line is None or not can_view_report(request.auth_user, report):
        raise Refused(NO_FILE, 404)
    try:
        attachment_id = str(uuid.UUID(str(attachment_id)))
    except ValueError:
        raise Refused(NO_FILE, 404) from None
    if not ReportExpenseAttachment.objects.filter(report_expense_id=line.id, attachment_id=attachment_id).exists():
        raise Refused(NO_FILE, 404)
    attachment = Attachment.objects.filter(id=attachment_id).first()
    if attachment is None or not attachment.file_path:
        raise Refused(NO_FILE, 404)
    body = storage.read_receipt(attachment.file_path, settings.MAX_RECEIPT_BYTES)
    if len(body) > settings.MAX_RECEIPT_BYTES:
        raise Refused("That file is too big to show here.", 413)
    mime = sniff_mime(body[:16]) or attachment.mime_type or "application/octet-stream"
    if request.GET.get("as") == "jpeg" and images.is_heif(mime):
        # a browser that can't draw HEIC asks for a JPEG, made now and never stored (the user, 2026-11-24)
        try:
            body, mime = images.to_jpeg(body), images.JPEG
        except images.ImageError as exc:
            logger.error("Receipt %s (HEIC) could not be made a JPEG to show: %s", attachment.id, exc)
            raise Refused("This photo can't be shown here.", 422) from None
    resp = HttpResponse(body, content_type=mime)
    resp["Content-Disposition"] = "inline"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@router.post("/reports/expenses/extract")
def extract_expense(request):
    """Multipart ``receipt`` -> the model's suggestions for a line (``services/receipt_reader.py``,
    on the engine shared with Payment Request's invoice reader). Who may ask (403) and the file
    (422) are refused with the Expenses step's sentences; past those, every outcome is 200
    ``{suggestions, reason, reader}`` - switched off, the company's AI reads used up
    (``limit_reached``), too large, no accounts or suppliers, or any failure of the model is
    ``suggestions: null`` with a reason; ``reader`` is the allowance after the read. Written: the
    read's ``ai_read`` row and, with suggestions, its ``ai_read_answer`` (what the AI answered; the
    answer's ``read_id``, sent back with the line as ``ai_read_id``, links the two - 2026-12-23)."""
    require_edit(request)
    uploads = [f for f in request.FILES.getlist("receipt") if f and (f.name or "").strip()]
    if not uploads:
        raise Refused("Attach the receipt to read it.", 422)
    if len(uploads) > 1:
        raise Refused("Attach one receipt at a time.", 422)
    try:
        data, mime, _ = checked_receipt(uploads[0], to_store=False)
    except ExpenseRefused as refused:
        raise Refused(refused.message, 422) from None
    report_date = None
    if request.POST.get("transaction_date"):
        report_date = parse_day(request.POST.get("transaction_date"))
        if report_date is None:
            raise Refused(BAD_DATE, 422)
    return JsonResponse(receipt_reader.read_receipt(request.company.id, request.auth_user.id, data, mime,
                                                    report_date=report_date))

@router.put("/reports/expenses")
def save_expenses_step_route(request):
    require_edit(request)
    entity_id = request.company.id
    body = json_body(request)
    if not isinstance(body, dict):
        raise Refused("Send the step as JSON.", 422)
    day = parse_day(body.get("transaction_date"))
    if day is None:
        raise Refused(BAD_DATE, 422)
    action = action_type(body)
    if action is None:
        raise Refused("Choose Save & Next or Save & Exit.", 422)
    opened = opened_version(body)
    draft = find_draft(entity_id, day)
    if draft is None:
        raise Refused(NO_DRAFT, 409, to="opening")
    # Flask's Save & Exit records nothing (the page leaves without calling the server).
    if action == "save_next":
        try:
            draft = save_expenses_step(draft, "save_next", request.auth_user, opened)
        except StepAlreadySaved as stale:
            raise already_saved(stale, expenses_payload(request, day), "deposit") from None
    return progress_payload(draft, "deposit" if action == "save_next" else "dashboard")


@router.post("/suppliers")
def add_supplier(request):
    """``{name}`` -> a new contact in the company's Xero organisation, kept as a synced supplier
    (``services/suppliers.py``)."""
    entity_id = request.company.id
    if not has_permission(request.auth_user, Permission.CONTACT_CREATE, entity_id):
        raise Refused("You do not have permission to create contacts for this entity.", 403)
    body = json_body(request)
    name = (body.get("name") if isinstance(body, dict) else None) or ""
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        raise Refused("The supplier's name is still empty. Add the name to continue.", 422)
    if len(name) > MAX_SUPPLIER_NAME:
        raise Refused(f"Keep the supplier's name to {MAX_SUPPLIER_NAME} characters or fewer.", 422)
    try:
        row, how = create_supplier(entity_id, name)
    except SupplierRefused as refused:
        raise Refused(refused.message, refused.status) from None
    # ``how`` lets the page say what happened: never "added" when the name was the company's already
    return JsonResponse({"id": public_id(row), "name": row.name, "how": how}, status=201)
