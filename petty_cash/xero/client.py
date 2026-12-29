"""HTTP to Xero's accounting API for one company: the headers, a timeout on every call, and the
id Xero gives back. Flask's ``publish.py`` helpers (``bank_transfer_to_xero``, ``_parse_xero_id``),
which had no timeout on the transfer post.
"""

from __future__ import annotations

import json
import logging

import requests
from django.conf import settings
from minty_shared.django import xero_gate

logger = logging.getLogger("petty-cash-api")

#: (connect, read): Flask's for every Xero call it timed.
TIMEOUT = (30, 60)


def headers(access_token: str, xero_org_id) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Xero-Tenant-Id": str(xero_org_id),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def send(verb: str, url: str, **kwargs) -> requests.Response:
    """Every call to Xero (accounting, files, connections): ``requests.<verb>(url, **kwargs)`` in the
    organisation's budget shared by every Minty service and worker (``minty_shared.django.xero_gate``,
    2026-12-24), sent again after a 429 when Xero's wait is one ``minty_shared.ratelimit`` allows -
    short while a person waits, up to a minute inside the publish worker (``ratelimit.patient``). A
    turn too far off answers as Xero's 429 does, without calling Xero. Raises
    ``requests.RequestException`` when Xero can't be reached."""
    return xero_gate.send(verb, url, **kwargs)


def get(path: str, access_token: str, xero_org_id, *, params=None) -> requests.Response:
    """``GET {XERO_API_BASE_URL}/{path}``. Raises ``requests.RequestException`` when Xero can't be reached."""
    return send("get", f"{settings.XERO_API_BASE_URL}/{path}", headers=headers(access_token, xero_org_id),
                params=params, timeout=TIMEOUT)


def post(path: str, access_token: str, xero_org_id, payload: dict, *, extra_headers=None) -> requests.Response:
    """``POST {XERO_API_BASE_URL}/{path}`` with a JSON body (``extra_headers``: an ``Idempotency-Key``).
    Raises ``requests.RequestException``."""
    return send("post", f"{settings.XERO_API_BASE_URL}/{path}",
                headers={**headers(access_token, xero_org_id), **(extra_headers or {})},
                data=json.dumps(payload), timeout=TIMEOUT)


def put(path: str, access_token: str, xero_org_id, payload: dict, *, extra_headers=None) -> requests.Response:
    """``PUT {XERO_API_BASE_URL}/{path}`` with a JSON body (Xero's create for invoices)."""
    return send("put", f"{settings.XERO_API_BASE_URL}/{path}",
                headers={**headers(access_token, xero_org_id), **(extra_headers or {})},
                data=json.dumps(payload), timeout=TIMEOUT)


def parse_id(response_text: str | None, collection: str, id_field: str) -> str:
    """The id of the first object in a Xero success body (``{"Invoices": [{"InvoiceID": ...}]}``),
    or "". Never raises: a publish Xero accepted is not failed over an unreadable id (it only means
    a later republish cannot update that object)."""
    try:
        payload = json.loads(response_text or "")
        return str(payload[collection][0][id_field] or "")
    except (ValueError, TypeError, KeyError, IndexError):
        logger.warning("Xero's answer had no %s; a later republish cannot update this object", id_field)
        return ""


def one_line(text: str | None, limit: int) -> str:
    """Xero's answer for a log line: its whitespace (Xero pretty-prints its JSON) made single spaces,
    cut at ``limit`` - one line a record (2026-10-22; TESTING 2026-12-29: a refusal took about 20)."""
    return " ".join((text or "").split())[:limit]


def organisation(access_token: str, xero_org_id, entity_id) -> tuple[str, str] | None:
    """``(base currency, name)`` from Xero's ``GET Organisation``, the currency upper-cased; None when
    Xero can't be reached or doesn't say (logged)."""
    try:
        response = get("Organisation", access_token, xero_org_id)
    except requests.RequestException as exc:
        logger.warning("Xero unreachable reading the organisation's currency for company %s: %s", entity_id, exc)
        return None
    if response.status_code != 200:
        logger.warning("Xero answered %s reading the organisation's currency for company %s",
                       response.status_code, entity_id)
        return None
    try:
        found = (response.json() or {}).get("Organisations") or []
        org = next((o for o in found if o.get("OrganisationID") == str(xero_org_id)), found[0] if found else {})
    except (ValueError, AttributeError):
        logger.warning("Xero's organisation answer was not JSON for company %s", entity_id)
        return None
    base = str(org.get("BaseCurrency") or "").strip().upper()
    if not base:
        logger.warning("Xero's organisation answer had no base currency for company %s", entity_id)
        return None
    return base, str(org.get("Name") or "")
