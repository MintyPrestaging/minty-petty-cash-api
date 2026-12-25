"""The door (``core/auth.py``), check by check, as Flask's ``tests/test_petty_cash_api_door.py``
pins its ``guard.py``: who gets in, what every refusal says, and that CORS and ``no-store`` are on
every answer - a bare 401 reads to the browser as a CORS failure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from minty_db.enums import EntityRole, EntityStatus, SystemRole
from minty_db.models import EntityModuleSubscription
from minty_shared.django import sessions as session_rows

from petty_cash.tests.conftest import HUB, WEB, headers, make_entity, make_user, url

_REAL_STILL_OPEN = session_rows.still_open  # before the hub_sessions plugin stands in for it

pytestmark = pytest.mark.django_db


def _get(client, entity_id, hdrs):
    return client.get(url(entity_id), headers=hdrs)


def test_a_member_reads_the_company_and_who_they_are(client, shop):
    resp = _get(client, shop.entity.id, headers(shop.owner.id))

    assert resp.status_code == 200, resp.content
    assert resp.json() == {
        "company": {
            "id": str(shop.entity.id),
            "name": "Acme Shop",
            "role": "admin",
            "role_label": "Admin",
            "currency": {"code": "HKD", "decimal_places": 2},
        },
        "person": {
            "id": str(shop.owner.id),
            "first_name": "Olive",
            "last_name": "Owner",
            "name": "Olive Owner",
            "initials": "OO",
            "email": "owner@test.com",
        },
    }
    assert resp["Cache-Control"] == "no-store"
    assert resp["Access-Control-Allow-Origin"] == WEB


@pytest.mark.parametrize(
    "token_kwargs",
    [
        {"module": "onboarding"},  # an onboarding token is the onboarding API's alone
        {"module": None},
        {"secret": "not-the-key-flask-and-this-service-share"},
        {"expires_in": -120},  # past the 60 s leeway
    ],
)
def test_a_token_that_is_not_a_petty_cash_module_token_is_unauthorized(client, shop, token_kwargs):
    resp = _get(client, shop.entity.id, headers(shop.owner.id, **token_kwargs))

    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized"}
    assert resp["Access-Control-Allow-Origin"] == WEB  # the app must SEE the 401 to re-authenticate
    assert resp["Cache-Control"] == "no-store"


def test_no_token_is_unauthorized(client, shop):
    resp = client.get(url(shop.entity.id), headers={"Origin": WEB})

    assert resp.status_code == 401 and resp.json() == {"error": "unauthorized"}


def test_an_unknown_or_unapproved_person_is_unauthorized(client, shop):
    pending = make_user("pending@test.com", approved=False)

    assert _get(client, shop.entity.id, headers("1d0a5bb5-0000-4000-8000-000000000000")).status_code == 401
    assert _get(client, shop.entity.id, headers(pending.id)).status_code == 401


def test_a_token_whose_sign_in_has_ended_is_unauthorized(client, shop, hub_sessions):
    # Signed out of Minty, or 60 minutes without activity (Phase 9): every app ends with it.
    hub_sessions.end("gone")
    resp = _get(client, shop.entity.id, headers(shop.owner.id, sid="gone"))

    # The reason (owner, 2026-11-19): the app says "Your session has expired", never renews.
    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized", "reason": "session_expired"}
    assert resp["Access-Control-Allow-Origin"] == WEB


def test_accounts_api_unreachable_refuses_a_sign_in_not_confirmed_lately_with_a_503(client, shop, hub_sessions):
    # minty-shared v0.9 (owner, 2026-11-19): a short grace, then refuse - never a sign-out.
    hub_sessions.unreachable()
    resp = _get(client, shop.entity.id, headers(shop.owner.id, sid="s1"))

    assert resp.status_code == 503
    assert resp.json() == {"error": "Minty can't check your sign-in just now. Try again in a minute."}
    assert resp["Access-Control-Allow-Origin"] == WEB
    hub_sessions.reachable()
    assert _get(client, shop.entity.id, headers(shop.owner.id, sid="s1")).status_code == 200


def test_someone_who_owes_the_terms_is_refused_with_a_403_until_they_accept(client, shop, hub_sessions):
    # The T&C rework (2026-12-02, fail closed): accounts-api's touch says the Terms are owed.
    hub_sessions.owe_terms("s1")
    resp = _get(client, shop.entity.id, headers(shop.owner.id, sid="s1"))

    assert resp.status_code == 403
    assert resp.json() == {"error": "Accept Minty's terms to continue.", "code": "terms_acceptance_required"}
    assert resp["Access-Control-Allow-Origin"] == WEB
    hub_sessions.accept_terms("s1")
    assert _get(client, shop.entity.id, headers(shop.owner.id, sid="s1")).status_code == 200


def test_a_sign_out_ends_the_token_at_once(client, shop, hub_sessions):
    """The user, 2026-12-25 (minty-shared-py v0.45): the gate remembers "alive" for a minute, but
    the sign-in's row is read on every call, so a sign-out ends the token at once."""
    assert _get(client, shop.entity.id, headers(shop.owner.id, sid="s1")).status_code == 200
    hub_sessions.end("s1")  # signed out: the row is gone
    resp = _get(client, shop.entity.id, headers(shop.owner.id, sid="s1"))
    assert resp.status_code == 401 and resp.json()["reason"] == "session_expired"
    assert hub_sessions.calls == ["s1"]  # no second touch: the row said so


def test_the_row_read_is_the_hubs_row(client, shop, monkeypatch):
    """The real read (no fake): a ``django_session`` row keyed as accounts-api keys it."""
    from django.conf import settings
    from django.db import connection
    from minty_shared import tokens

    if connection.vendor != "postgresql":
        pytest.skip("the row read is schema-qualified Postgres SQL")
    monkeypatch.setattr(session_rows, "still_open", _REAL_STILL_OPEN)
    key = session_rows.session_key_for("s-real", settings.SECRET_KEY)
    table = f'"{settings.DB_SCHEMA}".django_session'
    with connection.cursor() as cur:  # Django's own table (accounts-api's ``migrate sessions``), rolled back
        cur.execute(f"CREATE TABLE IF NOT EXISTS {table} (session_key varchar(40) PRIMARY KEY, "
                    "session_data text NOT NULL, expire_date timestamptz NOT NULL)")
        cur.execute(f"INSERT INTO {table} (session_key, session_data, expire_date) VALUES (%s, '', %s)",
                    [key, datetime.now(UTC) + timedelta(hours=1)])
    assert _get(client, shop.entity.id, headers(shop.owner.id, sid="s-real")).status_code == 200
    with connection.cursor() as cur:
        cur.execute(f"DELETE FROM {table} WHERE session_key = %s", [key])
    assert _get(client, shop.entity.id, headers(shop.owner.id, sid="s-real")).status_code == 401
    tokens.SESSIONS.forget()


def test_an_expired_token_whose_sign_in_has_ended_says_so(client, shop, hub_sessions):
    # The usual case after 60 idle minutes: the token ran out AND the sign-in ended.
    hub_sessions.end("gone")
    resp = _get(client, shop.entity.id, headers(shop.owner.id, sid="gone", expires_in=-3600))

    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized", "reason": "session_expired"}


def test_an_expired_token_whose_sign_in_lives_is_renewed_quietly(client, shop, hub_sessions):
    resp = _get(client, shop.entity.id, headers(shop.owner.id, sid="s1", expires_in=-3600))

    assert resp.status_code == 401 and resp.json() == {"error": "unauthorized"}
    assert hub_sessions.calls == ["s1"]


def test_a_forged_token_naming_an_ended_sign_in_gives_no_reason(client, shop, hub_sessions):
    hub_sessions.end("gone")
    forged = headers(shop.owner.id, sid="gone", expires_in=-3600, secret="not-the-key-the-services-share-x")
    resp = _get(client, shop.entity.id, forged)

    assert resp.status_code == 401 and resp.json() == {"error": "unauthorized"}
    assert hub_sessions.calls == []


def test_a_live_sign_in_is_kept_alive_at_most_once_a_minute(client, shop, hub_sessions):
    for _ in range(2):
        assert _get(client, shop.entity.id, headers(shop.owner.id, sid="s1")).status_code == 200
    assert hub_sessions.calls == ["s1"]


def test_a_token_from_before_the_sid_is_accepted_until_it_expires(client, shop, hub_sessions):
    assert _get(client, shop.entity.id, headers(shop.owner.id)).status_code == 200
    assert hub_sessions.calls == []


def test_a_company_they_do_not_belong_to_is_refused(client, shop):
    stranger = make_user("stranger@test.com")

    resp = _get(client, shop.entity.id, headers(stranger.id))

    assert resp.status_code == 403
    assert resp.json() == {"error": "You don't have access to that entity."}


def test_the_token_names_no_company_the_address_does(client, shop):
    """A token minted for the person's own company opens no other company."""
    other_owner = make_user("other@test.com")
    other = make_entity(other_owner, name="Other Co")

    resp = _get(client, other.id, headers(shop.owner.id, entity_id=other.id))

    assert resp.status_code == 403


def test_an_archived_company_is_refused_as_no_company(client, shop):
    """Archived (``entities.archived_at``, owner 2026-11-10) reads like a company they can't reach,
    for its members and a superuser alike - nothing says it exists."""
    from django.utils import timezone
    from minty_db.models import Entity

    Entity.objects.filter(id=shop.entity.id).update(archived_at=timezone.now())
    admin = make_user("super@test.com", system_role=SystemRole.SUPERADMIN)

    for person in (shop.owner, admin):
        resp = _get(client, shop.entity.id, headers(person.id))
        assert resp.status_code == 403
        assert resp.json() == {"error": "You don't have access to that entity."}


@pytest.mark.parametrize("bad", ["not-a-uuid", "00000000-0000-4000-8000-000000000000"])
def test_an_address_that_is_no_company_is_refused(client, shop, bad):
    resp = _get(client, bad, headers(shop.owner.id))

    assert resp.status_code == 403
    assert resp.json() == {"error": "You don't have access to that entity."}


def test_a_company_still_onboarding_is_a_409(client, db):
    owner = make_user()
    entity = make_entity(owner, status=EntityStatus.ONBOARDING)

    resp = _get(client, entity.id, headers(owner.id))

    assert resp.status_code == 409
    assert resp.json() == {
        "error": "This entity is still setting up. Finish setting it up to use Petty Cash."
    }


def test_petty_cash_switched_off_is_refused(client, db):
    owner = make_user()
    entity = make_entity(owner, petty_cash=False)

    resp = _get(client, entity.id, headers(owner.id))

    assert resp.status_code == 403
    assert resp.json() == {
        "error": "Petty Cash isn't switched on for this entity. An admin can turn it on in the entity's modules.",
        "code": "module_off",
        "reason": "module_off",
    }


TRIAL_ENDED = {
    "error": "Your Petty Cash free trial has ended. An admin can subscribe in Module & Subscription.",
    "code": "module_off",
    "reason": "trial_ended",
}


def _trial(entity, *, phase="trial", ends_in=timedelta(minutes=-47), payer=None):
    EntityModuleSubscription.objects.create(
        entity_id=entity.id, function_code="PETTY_CASH", phase=phase, payer_user_id=payer,
        trial_end=datetime.now(UTC) + ends_in,
    )


def test_a_payerless_trial_past_its_end_is_refused_before_the_hourly_pass(client, db):
    # The known gap (2026-12-02): trial_end passed, the switch still on until close-trials runs.
    owner = make_user()
    entity = make_entity(owner)
    _trial(entity)

    resp = _get(client, entity.id, headers(owner.id))

    assert resp.status_code == 403
    assert resp.json() == TRIAL_ENDED


def test_a_trial_still_running_is_let_in(client, db):
    owner = make_user()
    entity = make_entity(owner)
    _trial(entity, ends_in=timedelta(days=3))

    assert _get(client, entity.id, headers(owner.id)).status_code == 200


def test_a_trial_with_a_payer_waits_for_the_pass_that_may_convert_it(client, db):
    owner = make_user()
    entity = make_entity(owner)
    _trial(entity, payer=owner.id)

    assert _get(client, entity.id, headers(owner.id)).status_code == 200


def test_a_trial_the_pass_expired_says_the_trial_ended(client, db):
    owner = make_user()
    entity = make_entity(owner, petty_cash=False)
    _trial(entity, phase="expired")

    resp = _get(client, entity.id, headers(owner.id))

    assert resp.status_code == 403
    assert resp.json() == TRIAL_ENDED


def test_a_superuser_enters_any_company_with_no_role(client, shop):
    boss = make_user("boss@test.com", system_role=SystemRole.SUPERADMIN)

    resp = _get(client, shop.entity.id, headers(boss.id))

    assert resp.status_code == 200
    assert resp.json()["company"]["role"] is None and resp.json()["company"]["role_label"] is None


def test_a_cashier_reads_their_role(client, shop):
    clerk = make_user("clerk@test.com", first_name="", last_name="")
    from minty_db.models import UserEntity

    UserEntity.objects.create(user_id=clerk.id, entity_id=shop.entity.id, role=EntityRole.CASHIER, approved=True)

    body = _get(client, shop.entity.id, headers(clerk.id)).json()

    assert body["company"]["role"] == "cashier" and body["company"]["role_label"] == "Cashier"
    assert body["person"]["name"] == "clerk@test.com" and body["person"]["initials"] == "?"


def test_the_preflight_is_answered_for_the_app_without_a_token(client, shop):
    resp = client.options(
        url(shop.entity.id, "/reports/opening"),
        headers={"Origin": WEB, "Access-Control-Request-Method": "PUT",
                 "Access-Control-Request-Headers": "authorization,content-type"},
    )

    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == WEB
    assert "PUT" in resp["Access-Control-Allow-Methods"]


def test_the_hub_gets_cors_too(client, shop):
    # Petty Cash Settings lives in minty-web since 2026-11-10 (owner).
    resp = client.get(url(shop.entity.id), headers={**headers(shop.owner.id), "Origin": HUB})

    assert resp.status_code == 200
    assert resp["Access-Control-Allow-Origin"] == HUB


def test_another_origin_gets_no_cors(client, shop):
    resp = client.get(url(shop.entity.id), headers={**headers(shop.owner.id), "Origin": "https://evil.test"})

    assert "Access-Control-Allow-Origin" not in resp


def test_an_unknown_path_is_a_json_404(client, shop):
    resp = client.get(url(shop.entity.id, "/no-such-thing"), headers=headers(shop.owner.id))

    assert resp.status_code == 404
    assert resp.json() == {"error": "Not Found"}


def test_health_needs_no_token(client):
    resp = client.get("/healthz")

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "minty-petty-cash-api"}
