"""Petty Cash Settings' Xero cards: whether Xero is live, the account mapping, the account codes.

Ported from Flask in Phase 3 of the Flask retirement (2026-11-06). It replaces the call to Flask's
``POST /api/internal/xero/petty-cash-settings``. The Flask sources:
- ``petty_cash_api/routes/settings.py``: ``xero_settings_answer``;
- ``entity/services/xero_mapping.py``;
- ``entity/services/xero_mapping_form_context.py``;
- ``entity/services/xero_account_mapping_post.py``: ``save_mapping``;
- ``entity/services/settings.py``: ``saveable_account_codes``, ``sync_entity_account_xero_active``.

On a live company, every answer first refreshes the company's accounts and contacts from Xero,
through accounts-api's one sync (``POST /api/internal/xero/sync``; the owner's choice, 2026-11-06).
A sync that fails is logged and the cards still open from what is stored. The lists are the
database's; a saved choice is always among its field's options.

Deliberate differences from Flask:
- A choice is resolved from the stored rows only. Flask's fallback (fetch it from Xero, or make an
  "Unknown Account" row) could not be reached: a choice the lists don't offer is refused first.
- When accounts-api can't be asked whether Xero is live, the read is a 503, not "not connected".
"""

from __future__ import annotations

import html
import logging

import requests
from django.conf import settings
from django.db import transaction
from django.db.models.functions import Lower
from minty_db.models import (
    AccountInfo,
    Entity,
    EntityAccountXero,
    EntityPettycashSettings,
    XeroContactSync,
)

from core.accounts_api import assertion_headers, service_assertion
from core.xero_tokens import XeroTokenUnavailable, xero_token
from petty_cash.services.publish import sync_connection_status
from petty_cash.services.xero_settings import banks_all_sales, mask_account_number, minty_on_its_own

logger = logging.getLogger("petty-cash-api")

SYNC_SCOPE = "xero-sync"
#: Two Xero fetches (accounts, then every page of contacts) behind accounts-api.
SYNC_TIMEOUT = (5, 60)
# asked of a disconnected company too (it keeps its organisation), so it never names Xero (2026-11-18)
UNREACHABLE = "I couldn't load these settings just now. Try again in a moment."
MAPPING_KEYS = ("main_bank", "deposit_bank", "addition_bank", "cashsale_account", "electronicsale_account",
                "deliverysale_account", "cashsale_contact", "owners_account", "owners_contact",
                "discrepancy_account", "discrepancy_contact")
#: The other two sales accounts' codes (owner, 2026-11-17: "each sales should be tied"), each shown only
#: while its sales account is ticked (``sales_parts``) and optional: a sales account with no code yet is
#: left off the day's sales invoice, as before. A hidden one keeps its stored choice.
SALE_CODE_PART = {"electronicsale_account": "electronic", "deliverysale_account": "delivery"}
#: Petty Cash's code list (Flask's ``COA_INCLUDED_TYPES``).
COA_INCLUDED_TYPES = ("DIRECTCOSTS", "EXPENSE", "OVERHEADS", "PREPAYMENT")

#: (form key, label, kind, the list it chooses from, its entity_pettycash_settings column)
FIELDS = (
    ("main_bank", "Petty Cash Account", "account", "bank_accounts", "pettycash_account_id"),
    ("deposit_bank", "Deposit Bank Account", "account", "bank_accounts", "bank_account_id"),
    # the bank a company cash addition comes from (2026-12-21, the user): may be the deposit bank
    ("addition_bank", "Cash Addition Bank Account", "account", "bank_accounts", "cash_addition_bank_account_id"),
    ("cashsale_account", "Cash Sales account code", "account", "cashsale_account", "cash_sale_account_id"),
    ("electronicsale_account", "Electronic Payment sales account code", "account", "cashsale_account",
     "electronic_sale_account_id"),
    ("deliverysale_account", "Delivery sales account code", "account", "cashsale_account",
     "delivery_sale_account_id"),
    ("cashsale_contact", "Cash Sales contact", "contact", "contacts", "cash_sale_contact_id"),
    ("owners_account", "Director Personal Account code", "account", "owners_account", "director_account_id"),
    ("owners_contact", "Director / Responsible person", "contact", "contacts", "director_contact_id"),
    ("discrepancy_bank", "Discrepancy Bank Account", "account", "bank_accounts", "discrepancy_bank_account_id"),
    ("discrepancy_account", "Discrepancy account code", "account", "discrepancy_account", "discrepancy_account_id"),
    ("discrepancy_contact", "Discrepancy contact", "contact", "contacts", "discrepancy_contact_id"),
)
_LISTS = {
    "bank_accounts": lambda t: t == "BANK",
    "cashsale_account": lambda t: t in ("SALES", "REVENUE", "INCOME"),
    "owners_account": lambda t: t in ("NONCURRENT", "CURRLIAB", "TERMLIAB", "FIXED", "INVENTORY", "DIRECTCOSTS",
                                      "EXPENSE"),
    "discrepancy_account": lambda t: t in ("EXPENSE", "DIRECTCOSTS"),
}


class XeroUnreachable(Exception):
    """accounts-api could not say whether Xero is live."""


# ---- the connection --------------------------------------------------------------------------


def is_live(entity: Entity) -> bool:
    """A company with a Xero organisation whose token works and that Xero still lists as connected
    (``sync_connection_status`` reconciles ``status``; a connection revoked on Xero's site can leave
    the token working). Raises ``XeroUnreachable`` when accounts-api can't be asked."""
    if not entity.xero_org_id:
        return False
    try:
        token = xero_token(entity.id)
    except XeroTokenUnavailable as unavailable:
        if unavailable.reconnect:
            return False
        raise XeroUnreachable from None
    sync_connection_status(entity, token.access_token)
    entity.refresh_from_db(fields=["status"])
    return entity.status != "disconnected"


def refresh_from_xero(entity: Entity) -> None:
    """The company's accounts and contacts from Xero, through accounts-api - read only, at most
    once every 2 minutes per company (``throttle``; owner's decisions doc C2, 2026-11-19). Logged,
    never raised: the cards still open from what is stored."""
    try:
        response = requests.post(f"{settings.ACCOUNTS_API_URL}/api/internal/xero/sync",
                                 headers=assertion_headers(service_assertion(SYNC_SCOPE, entity.id)),
                                 json={"throttle": True}, timeout=SYNC_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("Xero settings: the sync could not be asked for company %s: %s", entity.id, exc)
        return
    if response.status_code != 200:
        logger.warning("Xero settings: the sync answered %s for company %s", response.status_code, entity.id)


# ---- the lists -------------------------------------------------------------------------------


def _archived(row: AccountInfo | None) -> bool:
    """A chosen account Xero no longer has active (or Minty archived): a publish into it fails."""
    return row is not None and ((row.status or "ACTIVE") != "ACTIVE" or row.record_status == "archived")


def _account(row: AccountInfo) -> dict:
    """Flask's ``account_info_to_xero_format``."""
    found = {"AccountID": row.xero_account_id, "Name": row.name, "Type": row.type, "Code": row.xero_code or "",
             "Status": row.status or "ACTIVE", "archived": _archived(row)}
    if row.type == "BANK" and row.bank_account_number:
        found["MaskedBankAccountNumber"] = mask_account_number(row.bank_account_number)
    return found


def _contact(row: XeroContactSync, in_xero_archived=frozenset()) -> dict:
    # named by ``public_id`` - its Xero id, else its own (one contact list, owner's decisions doc C3,
    # 2026-11-19: a contact made in Minty is offered too, and goes to Xero at its first publish);
    # archived here, or in Xero (its copy reads ARCHIVED, ``in_xero_archived``): a publish to it fails
    # (2026-11-17; the copy since 2026-12-29)
    from petty_cash.services.expenses import public_id

    return {"ContactID": public_id(row), "Name": row.name,
            "archived": row.record_status == "archived" or row.id in in_xero_archived}


def choices(entity_id) -> dict:
    """Each list's options (the ACTIVE accounts and the synced contacts) and each field's saved
    choice, which is always among its list's options (Flask's ``build_xero_mapping_form_context``)."""
    accounts = [_account(a) for a in AccountInfo.objects.filter(entity_id=entity_id, status="ACTIVE")]
    lists = {name: [a for a in accounts if keep(a["Type"])] for name, keep in _LISTS.items()}
    from petty_cash.services.expenses import (
        contact_archived_in_xero,
        contacts_archived_in_xero,
        without_copies,
    )

    row = EntityPettycashSettings.objects.filter(entity_id=entity_id).first()
    # an archived contact (here or in Xero) is offered only as the saved choice (added below), marked; of
    # several of one name, the Xero-linked one - a copy only while a setting names it (TESTING, 2026-12-25)
    keep = {getattr(row, column) for _k, _l, kind, _li, column in FIELDS if kind == "contact" and row is not None}
    lists["contacts"] = [_contact(c) for c in without_copies(
        XeroContactSync.objects.filter(entity_id=entity_id, merged_into__isnull=True)
        .exclude(record_status="archived").exclude(contact_archived_in_xero()).order_by(Lower("name")), keep)]
    in_xero_archived = contacts_archived_in_xero(keep)
    saved = {}
    for key, _label, kind, listed, column in FIELDS:
        value = getattr(row, column, None) if row is not None else None
        model = XeroContactSync if kind == "contact" else AccountInfo
        found = model.objects.filter(id=value).first() if value else None
        saved[key] = (_contact(found, in_xero_archived) if kind == "contact" else _account(found)) if found else None
        id_key = "ContactID" if kind == "contact" else "AccountID"
        if saved[key] and saved[key].get(id_key) and not any(o.get(id_key) == saved[key][id_key]
                                                             for o in lists[listed]):
            lists[listed] = [*lists[listed], saved[key]]
    return {"lists": lists, "saved": saved}


def read(entity_id) -> list[dict]:
    """One entry per field the person chooses (the Discrepancy Bank Account mirrors the Petty Cash
    Account, so it isn't one), with its options and its saved choice."""
    found = choices(entity_id)
    fields = []
    for key, label, kind, listed, _column in FIELDS:
        if key == "discrepancy_bank":
            continue
        id_key = "ContactID" if kind == "contact" else "AccountID"
        fields.append({
            "key": key, "label": label, "kind": kind,
            "options": [{"id": o.get(id_key), "name": o.get("Name") or "",
                         **({} if kind == "contact" else {"code": o.get("Code") or ""})}
                        for o in found["lists"][listed] if o.get(id_key)],
            "selected": (found["saved"][key] or {}).get(id_key),
            "archived": bool((found["saved"][key] or {}).get("archived")),
        })
    return fields


def unoffered(entity_id, values: dict) -> list[str]:
    """The labels of fields whose value is not among their options (an account by id or code)."""
    lists = choices(entity_id)["lists"]
    labels = []
    for key, label, kind, listed, _column in FIELDS:
        value = values.get(key)
        if not value:
            continue
        if kind == "contact":
            offered = any(o.get("ContactID") == value for o in lists[listed])
        else:
            offered = any(value in (o.get("AccountID"), o.get("Code")) for o in lists[listed])
        if not offered:
            labels.append(label)
    return labels


def account_codes(entity_id) -> list[dict]:
    """Petty Cash's account codes in code order, ``{code, name, selected}`` (``selected`` =
    ``entity_account_xero.is_active``: the codes an expense line may use)."""
    rows = (EntityAccountXero.objects.select_related("account")
            .filter(account__entity_id=entity_id, account__type__in=COA_INCLUDED_TYPES)
            .exclude(account__status="ARCHIVED").exclude(account__record_status="archived")
            .order_by("account__xero_code"))
    # each code once: several accounts may share one Xero account (the owner, 2026-12-09); ticking a code
    # ticks every account on it (``save_account_codes``), so it is ticked when any of them is
    listed: dict[str, dict] = {}
    for r in rows:
        code = r.account.xero_code or ""
        entry = listed.get(code) if code else None
        if entry is None:
            entry = {"code": code, "name": html.unescape(r.account.name or ""), "selected": bool(r.is_active)}
            listed[code or str(r.account_id)] = entry
        else:
            entry["selected"] = entry["selected"] or bool(r.is_active)
    return list(listed.values())


# ---- the saves -------------------------------------------------------------------------------


def save_account_codes(entity: Entity, codes) -> str | None:
    """Tick exactly ``codes``; the refusal, or None. At least one of the company's listed codes
    stays ticked, unless it has none at all."""
    listed = EntityAccountXero.objects.filter(account__entity_id=entity.id).values("account_id")
    live = AccountInfo.objects.exclude(status="ARCHIVED").exclude(record_status="archived")
    saveable = {str(c).strip() for c in live.filter(
        entity_id=entity.id, type__in=COA_INCLUDED_TYPES, id__in=listed,
    ).values_list("xero_code", flat=True) if c and str(c).strip()}
    wanted = {str(c).strip() for c in codes or [] if c and str(c).strip()}
    if saveable and not wanted & saveable:
        return "Pick at least one account code."
    with transaction.atomic():
        # An archived account is no code to offer or tick (one re-added under its code was listed twice).
        eligible = list(live.filter(entity_id=entity.id, type__in=COA_INCLUDED_TYPES))
        selected = {a.id for a in eligible if a.xero_code and a.xero_code.strip() in wanted}
        existing = {e.account_id: e for e in EntityAccountXero.objects.filter(account__entity_id=entity.id)}
        by_id = {a.id: a for a in eligible}
        for row in existing.values():
            row.is_active = row.account_id in selected
            account = by_id.get(row.account_id)
            if account is not None:
                row.name, row.type, row.xero_account_id = account.name, account.type, account.xero_account_id
                row.xero_org_id = entity.xero_org_id
            row.save()
        for account in eligible:
            if account.id not in existing:
                EntityAccountXero.objects.create(account_id=account.id, name=account.name, type=account.type,
                                                 xero_org_id=entity.xero_org_id, xero_account_id=account.xero_account_id,
                                                 is_active=account.id in selected)
    logger.info("Xero settings: %s of %s account codes ticked for company %s", len(selected), len(eligible), entity.id)
    return None


def save_mapping(entity: Entity, values: dict, optional=(), skip=()) -> list[str]:
    """Write the choices onto ``entity_pettycash_settings`` (in the caller's transaction). The
    labels of choices that match no stored row, if any - nothing is written then. An ``optional``
    field left empty is cleared; a ``skip`` one (a hidden sales code) is left as it is."""
    resolved, unresolved = {}, []
    current = EntityPettycashSettings.objects.filter(entity_id=entity.id).first()
    for key, label, kind, _listed, column in FIELDS:
        if key in skip:
            continue
        value = values.get(key)
        if not value and key in optional:
            resolved[column] = None
            continue
        if kind == "contact":
            # by ``public_id``: its Xero id, else (a contact made in Minty, C3) its own id
            row = XeroContactSync.objects.filter(entity_id=entity.id, xero_contact_id=value).first()
            if row is None and _is_uuid(value):
                row = XeroContactSync.objects.filter(entity_id=entity.id, id=value, xero_contact_id__isnull=True).first()
        else:
            # several accounts may share one Xero account (the owner, 2026-12-09): the slot keeps its
            # own account while it still names that Xero account, else the group's main (the oldest)
            rows = AccountInfo.objects.filter(entity_id=entity.id).order_by("created_at", "id")
            now = getattr(current, column, None) if current is not None else None
            row = (rows.filter(id=now, xero_account_id=value).first() if now else None)                 or rows.filter(xero_account_id=value).first() or rows.filter(xero_code=value).first()
        if row is None:
            unresolved.append(f"{label} ({value})" if value else label)
        else:
            resolved[column] = row.id
    if unresolved:
        return unresolved
    EntityPettycashSettings.objects.update_or_create(entity_id=entity.id, defaults=resolved)
    return []


# ---- a company keeping its books in Minty (Xero optional, 2026-11-10) ----------------------------

#: The accounts daily closing uses - the mapping's account fields, minus the discrepancy bank,
#: which follows the petty cash account.
MINTY_KEYS = ("main_bank", "deposit_bank", "addition_bank", "cashsale_account", "electronicsale_account", "deliverysale_account",
              "owners_account", "discrepancy_account")
#: The three contacts, chosen without Xero too (owner, 2026-11-12: contacts are never blocked behind
#: Xero). Optional there: an empty one leaves the stored choice as it is.
CONTACT_KEYS = ("cashsale_contact", "owners_contact", "discrepancy_contact")
#: Optional for a company banking all its sales (``xero_settings.banks_all_sales``).
CASH_SALE_KEYS = ("cashsale_account", "cashsale_contact")


def same_bank(values: dict) -> str | None:
    """A bank the petty cash account can't share: a transfer from or to itself (Xero refuses it). The
    cash addition bank and the deposit bank may be one (2026-12-21, the user)."""
    for key, label in (("deposit_bank", "Deposit Bank Account"), ("addition_bank", "Cash Addition Bank Account")):
        if values["main_bank"] == values[key]:
            return f"The Petty Cash Account and the {label} can't be the same. Choose a different one for each."
    return None


def _minty_options(entity_id) -> dict[str, list[dict]]:
    """Each list's options among the company's own active accounts, named by ``public_id``: each Xero
    account once (the owner, 2026-12-09: several accounts may share one) - ``row`` its main, the
    oldest, and ``rows`` every account on it."""
    from petty_cash.services.expenses import public_id  # the expense screens' naming, one place

    accounts = AccountInfo.objects.filter(entity_id=entity_id, status="ACTIVE", record_status="active")
    groups: dict[str, dict] = {}
    for a in accounts.order_by("created_at", "id"):
        option = groups.setdefault(public_id(a), {"id": public_id(a), "name": a.name, "code": a.xero_code or "",
                                                  "row": a.id, "rows": set(), "type": a.type,
                                                  "sort": (a.xero_code is None, a.xero_code or "", a.name or "")})
        option["rows"].add(a.id)
    ordered = sorted(groups.values(), key=lambda o: o["sort"])  # as ORDER BY xero_code, name
    return {name: [o for o in ordered if keep(o["type"])] for name, keep in _LISTS.items()}


def _contact_options(entity_id) -> list[dict]:
    """The company's active contacts, named by ``public_id`` (the expense screens' naming) - with any the
    settings name now, so a contact set on a copy still shows and saves until the copy is merged."""
    from petty_cash.services.expenses import public_id, suppliers

    current = EntityPettycashSettings.objects.filter(entity_id=entity_id).values(
        "cash_sale_contact_id", "director_contact_id", "discrepancy_contact_id").first() or {}
    keep = {v for v in current.values() if v}
    return [{"id": public_id(c), "name": c.name, "row": c.id} for c in suppliers(entity_id, keep=keep)]


def minty_read(entity_id) -> list[dict]:
    """The mapping card's fields with no Xero: the five accounts from the company's own, and the
    three contacts from its own (optional)."""
    options = {**_minty_options(entity_id), "contacts": _contact_options(entity_id)}
    row = EntityPettycashSettings.objects.filter(entity_id=entity_id).first()
    fields = []
    for key, label, kind, listed, column in FIELDS:
        if key not in MINTY_KEYS and key not in CONTACT_KEYS:
            continue
        chosen = getattr(row, column, None) if row is not None else None
        offered = options[listed]
        archived = False
        if chosen and not any(chosen in o.get("rows", {o["row"]}) for o in offered):
            # A saved account no longer active, or a saved contact archived (2026-11-17), stays shown,
            # marked, rather than reading as unchosen.
            from petty_cash.services.expenses import contacts_archived_in_xero, public_id

            if kind == "account":
                saved = AccountInfo.objects.filter(id=chosen, entity_id=entity_id).first()
                if saved is not None:
                    offered = [*offered, {"id": public_id(saved), "name": saved.name,
                                          "code": saved.xero_code or "", "row": saved.id, "rows": {saved.id}}]
                    archived = _archived(saved)
            else:
                saved = XeroContactSync.objects.filter(id=chosen, entity_id=entity_id).first()
                if saved is not None:
                    offered = [*offered, {"id": public_id(saved), "name": saved.name, "row": saved.id,
                                          "rows": {saved.id}}]
                    # archived here, or in Xero (its copy reads ARCHIVED, the user 2026-12-29)
                    archived = saved.record_status == "archived" or bool(contacts_archived_in_xero([saved.id]))
        fields.append({
            "key": key, "label": label, "kind": kind,
            "options": [{"id": o["id"], "name": o["name"], **({"code": o["code"]} if kind == "account" else {})}
                        for o in offered],
            "selected": next((o["id"] for o in offered if chosen in o.get("rows", {o["row"]})), None),
            "archived": archived,
            **({"optional": True} if kind == "contact" else {}),
        })
    return fields


def minty_save(entity: Entity, body: dict, may_edit: bool) -> tuple[dict, int]:
    """Write the five choices (and the discrepancy bank, which follows the petty cash account)."""
    values = {key: str(body.get(key) or "").strip() for key in MINTY_KEYS}
    labels = {key: label for key, label, *_ in FIELDS}
    hidden = hidden_sale_codes(entity.id)
    optional = (*(CASH_SALE_KEYS if banks_all_sales(entity.id) else ()), *SALE_CODE_PART)
    missing = [labels[key] for key in MINTY_KEYS if not values[key] and key not in optional]
    if missing:
        return {"error": " ".join(f"Choose the {label}." for label in missing)}, 422
    problem = same_bank(values)
    if problem:
        return {"error": problem}, 422
    options = {**_minty_options(entity.id), "contacts": _contact_options(entity.id)}
    current = EntityPettycashSettings.objects.filter(entity_id=entity.id).first()
    resolved, not_offered = {}, []
    for key, label, _kind, listed, column in FIELDS:
        if key in CONTACT_KEYS:
            value = str(body.get(key) or "").strip()
            if not value:
                continue  # optional without Xero: the stored choice stays
            found = next((o["row"] for o in options["contacts"] if o["id"] == value), None)
            if found is None:
                not_offered.append(label)
            resolved[column] = found
            continue
        if key not in MINTY_KEYS or key in hidden:
            continue
        option = next((o for o in options[listed] if o["id"] == values[key]), None)
        now = getattr(current, column, None) if current is not None else None
        # a Xero account several accounts share: the slot keeps its own account, else takes the main
        found = (now if now in option["rows"] else option["row"]) if option is not None else None
        if found is None and not (key in optional and not values[key]):
            not_offered.append(label)
        resolved[column] = found
    if not_offered:
        return {"error": " ".join(f"Choose the {label} from the list." for label in not_offered)}, 422
    resolved["discrepancy_bank_account_id"] = resolved["pettycash_account_id"]
    first_save = not EntityPettycashSettings.objects.filter(entity_id=entity.id).exists()
    EntityPettycashSettings.objects.update_or_create(entity_id=entity.id, defaults=resolved)
    logger.info("Account mapping saved for company %s (its own five accounts, no Xero)", entity.id)
    return {**payload(entity, may_edit), "message": "Account mapping saved.", "first_save": first_save}, 200


# ---- the answer ------------------------------------------------------------------------------


def hidden_sale_codes(entity_id) -> tuple[str, ...]:
    """The sales codes whose sales account is not ticked: not shown, and a save leaves them alone."""
    from petty_cash.services.sales import sales_parts

    parts = sales_parts(entity_id)
    return tuple(key for key, part in SALE_CODE_PART.items() if not parts[part])


def _optional(entity_id, mapping: list[dict] | None) -> list[dict] | None:
    """Each field with ``optional``: the cash-sale pair is, for a company banking all its sales, and
    the other sales accounts' codes always are. An unticked sales account's code is not shown."""
    if mapping is None:
        return None
    skip = (*(CASH_SALE_KEYS if banks_all_sales(entity_id) else ()), *SALE_CODE_PART)
    hidden = hidden_sale_codes(entity_id)
    return [{**field, "optional": field.get("optional", False) or field["key"] in skip}
            for field in mapping if field["key"] not in hidden]


def payload(entity: Entity, may_edit: bool) -> dict:
    if minty_on_its_own(entity.id):
        return {
            "live": False,
            "minty": True,
            "organisation": None,
            "mapping": _optional(entity.id, minty_read(entity.id)),
            "mapping_saved": EntityPettycashSettings.objects.filter(entity_id=entity.id).exists(),
            "account_codes": account_codes(entity.id),
            "permissions": {"edit_mapping": may_edit, "edit_account_codes": may_edit},
        }
    live = is_live(entity)
    if live:
        refresh_from_xero(entity)
    return {
        "live": live,
        "organisation": entity.xero_tenant_name if live else None,
        # without Xero the five accounts are still chosen, from the stored chart, and the three
        # contacts from the company's own (owner, 2026-11-12)
        "mapping": _optional(entity.id, read(entity.id) if live else minty_read(entity.id)),
        "mapping_saved": EntityPettycashSettings.objects.filter(entity_id=entity.id).exists(),
        # the codes are the company's stored accounts, ticked here: no Xero needed (owner, 2026-11-12)
        "account_codes": account_codes(entity.id),
        "permissions": {"edit_mapping": may_edit, "edit_account_codes": may_edit},
    }


def answer(entity_id, action: str, body, *, may_edit: bool) -> tuple[dict, int]:
    """``read``, ``mapping`` or ``account-codes`` (the route has checked the person's rights)."""
    entity = Entity.objects.get(id=entity_id)
    if minty_on_its_own(entity_id) and action != "read":
        body = body if isinstance(body, dict) else {}
        if action == "mapping":
            return minty_save(entity, body, may_edit)
        codes = body.get("codes")
        if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
            return {"error": "Send the ticked account codes as a list."}, 422
        problem = save_account_codes(entity, codes)
        if problem:
            return {"error": problem}, 422
        return {**payload(entity, may_edit), "message": "Account codes saved."}, 200
    body = body if isinstance(body, dict) else {}
    try:
        if action == "read":
            return payload(entity, may_edit), 200
        if action == "account-codes":
            # ticking the stored accounts needs no Xero, connected or not (owner, 2026-11-12)
            codes = body.get("codes")
            if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
                return {"error": "Send the ticked account codes as a list."}, 422
            problem = save_account_codes(entity, codes)
            if problem:
                return {"error": problem}, 422
            return {**payload(entity, may_edit), "message": "Account codes saved."}, 200
        if not is_live(entity):
            # without Xero the five accounts and the contacts chosen save (an empty contact stays)
            return minty_save(entity, body, may_edit)
    except XeroUnreachable:
        return {"error": UNREACHABLE}, 503

    values = {key: str(body.get(key) or "").strip() for key in MAPPING_KEYS}
    labels = {key: label for key, label, *_ in FIELDS}
    hidden = hidden_sale_codes(entity.id)
    optional = (*(CASH_SALE_KEYS if banks_all_sales(entity.id) else ()), *SALE_CODE_PART)
    missing = [labels[key] for key in MAPPING_KEYS if not values[key] and key not in optional]
    if missing:
        return {"error": " ".join(f"Choose the {label}." for label in missing)}, 422
    problem = same_bank(values)
    if problem:
        return {"error": problem}, 422
    values["discrepancy_bank"] = values["main_bank"]  # it mirrors the Petty Cash Account
    not_offered = unoffered(entity.id, values)
    if not_offered:
        return {"error": " ".join(f"Choose the {label} from the list." for label in not_offered)}, 422
    first_save = not EntityPettycashSettings.objects.filter(entity_id=entity.id).exists()
    with transaction.atomic():
        unresolved = save_mapping(entity, values, optional=optional, skip=hidden)
    if unresolved:
        return {"error": "Some choices haven't synced from Xero yet: " + "; ".join(unresolved)
                         + ". Try again once the Xero sync has finished."}, 409
    return {**payload(entity, may_edit), "message": "Account mapping saved.", "first_save": first_save}, 200


def _is_uuid(value) -> bool:
    import uuid

    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True
