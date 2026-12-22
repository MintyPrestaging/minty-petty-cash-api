"""api_error rows in ui_event (minty_shared.django.ui_events, the user, 2026-12-22): every 5xx and
every 4xx but 401 and 404, with the endpoint's template, the request id and the tab, never the
request's own values; and the preflight lets the front end send its call id and tab."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.test import Client
from minty_db.models import UiEvent

from petty_cash.tests.conftest import WEB, headers, make_user, url


@pytest.fixture(autouse=True)
def _no_storm():
    from minty_shared.django import ui_events

    ui_events.storm.reset()


#: The rows are written with Postgres SQL into the schema: the SQLite run checks none of them.
pg_only = pytest.mark.skipif(connection.vendor != "postgresql", reason="ui_event rows are Postgres SQL")


def _rows():
    return list(UiEvent.objects.filter(event_type="api_error"))


@pg_only
def test_a_crash_is_a_row_with_its_class_place_template_request_id_and_tab(shop, monkeypatch):
    def crash(*a, **k):
        raise KeyError("boom")

    monkeypatch.setattr("petty_cash.routes.home.home_payload", crash)
    call, tab = uuid.uuid4(), uuid.uuid4()
    resp = Client(raise_request_exception=False).get(
        url(shop.entity.id, "/home"),
        headers={**headers(shop.owner.id), "X-Request-ID": str(call), "X-Minty-Session": str(tab)},
    )
    assert resp.status_code == 500 and resp["X-Request-ID"] == call.hex
    (row,) = _rows()
    assert (row.app, row.service, row.module_code) == ("api", "petty-cash-api", "PETTY_CASH")
    assert (row.http_method, row.http_status, row.error_class) == ("GET", 500, "KeyError")
    assert row.endpoint.endswith("/home") and str(shop.entity.id) not in row.endpoint
    assert (row.request_id, row.session_id) == (call, tab)
    assert row.user_id == shop.owner.id and row.entity_id == shop.entity.id
    assert row.stack_hash and row.duration_ms is not None


@pg_only
def test_a_refusal_is_a_row_without_a_message(client, shop):
    stranger = make_user("stranger@test.com")
    assert client.get(url(shop.entity.id, "/home"), headers=headers(stranger.id)).status_code == 403
    (row,) = _rows()
    assert row.http_status == 403 and row.error_message is None


@pg_only
def test_signed_out_and_not_found_write_nothing(client, shop):
    assert client.get(url(shop.entity.id, "/home"), headers={"Origin": WEB}).status_code == 401
    assert client.get("/api/petty-cash/v1/no-such-thing", headers=headers(shop.owner.id)).status_code == 404
    assert _rows() == []


def test_the_preflight_lets_the_front_end_send_its_call_id_and_tab(client, shop):
    resp = client.options(
        url(shop.entity.id, "/home"),
        headers={"Origin": WEB, "Access-Control-Request-Method": "GET",
                 "Access-Control-Request-Headers": "authorization, x-request-id, x-minty-session"},
    )
    allowed = resp["Access-Control-Allow-Headers"].lower()
    assert "x-request-id" in allowed and "x-minty-session" in allowed
