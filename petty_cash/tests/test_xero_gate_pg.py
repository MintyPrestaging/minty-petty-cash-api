"""minty_shared.django.xero_gate against a real database (2026-12-24): the shared Xero budget in
``xero_rate_budget`` (minty-db v0.41) and the advisory-lock slots, as every service and worker sees
them. minty-shared-py's own tests run the same gate against a fake connection (its CI has no
Postgres); this is the check that the SQL is right.
"""

from __future__ import annotations

import threading
import uuid

import pytest
from django.db import connection, transaction
from minty_shared.django import xero_gate

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def gate(settings):
    if connection.vendor != "postgresql":
        pytest.skip("the gate is Postgres's (advisory locks, xero_rate_budget)")
    settings.MINTY_XERO_GATE = True
    org = str(uuid.uuid4())
    xero_gate.close()
    yield org
    xero_gate.close()
    with connection.cursor() as cur:
        cur.execute(f"DELETE FROM {settings.DB_SCHEMA}.xero_rate_budget WHERE xero_org_id = %s", [org])


def _tokens(org) -> float:
    from django.conf import settings

    with connection.cursor() as cur:
        cur.execute(f"SELECT tokens FROM {settings.DB_SCHEMA}.xero_rate_budget WHERE xero_org_id = %s", [org])
        return float(cur.fetchone()[0])


def test_a_burst_is_taken_then_the_next_call_is_told_to_wait(gate):
    waits = [xero_gate._take_token(gate) for _ in range(int(xero_gate.BURST))]
    assert waits == [0.0] * int(xero_gate.BURST)
    wait = xero_gate._take_token(gate)
    assert 0 < wait <= 60 / xero_gate.RATE_PER_MINUTE
    assert _tokens(gate) < 1


def test_the_budget_fills_again_with_time_up_to_the_burst(gate, settings):
    for _ in range(int(xero_gate.BURST)):
        xero_gate._take_token(gate)
    with connection.cursor() as cur:
        cur.execute(f"UPDATE {settings.DB_SCHEMA}.xero_rate_budget SET refilled_at = now() - interval '1 hour' "
                    "WHERE xero_org_id = %s", [gate])
    assert xero_gate._take_token(gate) == 0.0
    assert _tokens(gate) == pytest.approx(xero_gate.BURST - 1, abs=0.01)


def test_workers_at_once_never_take_more_than_the_budget(gate):
    granted: list[float] = []
    errors: list[BaseException] = []

    def worker():
        try:
            for _ in range(5):
                granted.append(xero_gate._take_token(gate))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            xero_gate.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    taken = sum(1 for w in granted if w == 0.0)
    assert int(xero_gate.BURST) <= taken <= int(xero_gate.BURST) + 2  # a token or two refills meanwhile
    assert _tokens(gate) >= 0


def test_no_more_than_the_slots_at_once_and_each_is_let_go(gate):
    held = [xero_gate._new_connection() for _ in range(xero_gate.SLOTS)]
    try:
        for i, other in enumerate(held):
            with other.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", [xero_gate._slot_key(gate, i)])
        assert xero_gate._try_slot(gate) is None
        with held[1].cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [xero_gate._slot_key(gate, 1)])
        with xero_gate.turn(gate):
            with held[1].cursor() as cur:  # another session: the turn holds the freed slot
                cur.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", [xero_gate._slot_key(gate, 1)])
                assert cur.fetchone()[0] is False
    finally:
        for other in held:
            other.close()
    slot = xero_gate._try_slot(gate)
    assert slot == 0, "every slot is free again"
    xero_gate._release_slot(gate, slot)


def test_the_budget_row_is_never_held_by_the_callers_transaction(gate, settings):
    other = xero_gate._new_connection()
    try:
        with transaction.atomic():
            with xero_gate.turn(gate):
                with other.cursor() as cur:  # NOWAIT: fails at once if anyone still holds the row
                    cur.execute(f"SELECT 1 FROM {settings.DB_SCHEMA}.xero_rate_budget WHERE xero_org_id = %s "
                                "FOR UPDATE NOWAIT", [gate])
                    assert cur.fetchone() == (1,)
    finally:
        other.close()


def _backends() -> int:
    with connection.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")
        return cur.fetchone()[0]


def test_a_call_leaves_no_connection_open(gate, monkeypatch):
    """2026-12-24, prestaging: v0.43 kept a gate connection per thread for the thread's life and the
    session pooler (15 clients) filled with idle ones; now each turn closes its own."""
    import requests

    seen: list[int] = []

    def get(url, **kwargs):
        seen.append(_backends())
        return requests.Response()

    monkeypatch.setattr(requests, "get", get)
    before = _backends()
    for _ in range(3):
        xero_gate.send("get", "https://api.xero.com/api.xro/2.0/Contacts", headers={"Xero-Tenant-Id": gate})
    assert seen == [before + 1] * 3, "the turn's own connection, while it holds the slot"
    assert _backends() == before
