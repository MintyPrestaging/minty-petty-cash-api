"""Minty's own team, hidden from customers (owner, 2026-12-21; ``minty_shared.staff``).

A person whose ``email``, ``username`` or ``xero_email`` is on ``@oliveandvinehk.com`` or
``@dailyminty.com`` is one of the team. A customer (a viewer on neither domain) sees "Minty Support"
and never an email wherever a record names one of them - submitted by, published by, the Updated
badge's ``by``, the publish History, the "already saved by" sentence, the dashboard - and the
dashboard's "N users" leaves them out. The team see the real names, as before. The public share
link has no viewer: always the customer's view. Nothing stored changes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from minty_db.enums import EntityRole
from minty_db.models import Entity, Report, ReportHistory, UserEntity

from petty_cash.tests.conftest import headers, make_report, make_user, url
from petty_cash.tests.test_close import D3, _outcome, _ready, _submit
from petty_cash.tests.test_history import _older, flask  # noqa: F401 - the history list's fixture
from petty_cash.tests.test_public_share import _read
from petty_cash.tests.test_two_people import _get as _step
from petty_cash.tests.test_two_people import _put, _saved_by, _sentence

pytestmark = pytest.mark.django_db
SUPPORT = "Minty Support"


@pytest.fixture
def ann(shop):
    """One of Minty's team, an admin of the customer's company."""
    user = make_user("ann@DailyMinty.com", first_name="Ann", last_name="Staff")
    UserEntity.objects.create(
        user_id=user.id, entity_id=shop.entity.id, role=EntityRole.ADMIN, approved=True
    )
    return user


def _no_team_address(resp):
    body = resp.content.decode().lower()
    assert "dailyminty.com" not in body and "oliveandvinehk.com" not in body


def _by(report, user):
    Report.objects.filter(id=report.id).update(created_by=user.id)


# --- report history: submitted by, published by, the Updated badge's by ------------------------------


def _history_rows(client, shop, viewer):
    resp = client.get(url(shop.entity.id, "/reports"), headers=headers(viewer.id))
    assert resp.status_code == 200, resp.content
    return resp, {r["id"]: r for r in resp.json()["reports"]}


def _team_made_history(shop, ann):
    published = _older(shop, days_back=0, xero_integrated=True, publishing_status="completed")
    _by(published, ann)
    ReportHistory.objects.create(
        id=uuid.uuid4(), report_id=published.id, user_id=ann.id, action="published"
    )
    at = datetime(2026, 10, 13, 2, 0, tzinfo=UTC)
    edited = _older(
        shop, days_back=1, xero_integrated=False, publishing_status="completed", published_at=at
    )
    change = ReportHistory.objects.create(
        id=uuid.uuid4(),
        report_id=edited.id,
        user_id=ann.id,
        action="updated",
        field_changed="discrepancy_reason",
        old_value="",
        new_value="x",
    )
    ReportHistory.objects.filter(id=change.id).update(created_at=at + timedelta(minutes=5))
    return published, edited


def test_a_customer_reads_the_team_in_the_history_as_minty_support(client, shop, ann, flask):  # noqa: F811
    published, edited = _team_made_history(shop, ann)

    resp, rows = _history_rows(client, shop, shop.owner)

    assert (rows[str(published.id)]["submitted_by"], rows[str(published.id)]["published_by"]) == (
        SUPPORT,
        SUPPORT,
    )
    assert rows[str(edited.id)]["submitted_by"] == "Olive"  # the customer's own name stays
    assert rows[str(edited.id)]["changes"]["items"][0]["by"] == SUPPORT
    _no_team_address(resp)


def test_the_team_read_their_own_names_in_the_history(client, shop, ann, flask):  # noqa: F811
    published, edited = _team_made_history(shop, ann)

    _, rows = _history_rows(client, shop, ann)

    assert (rows[str(published.id)]["submitted_by"], rows[str(published.id)]["published_by"]) == (
        "Ann",
        "Ann",
    )
    assert rows[str(edited.id)]["changes"]["items"][0]["by"] == "Ann"


# --- the dashboard -------------------------------------------------------------------------------------


def _home(client, shop, viewer):
    resp = client.get(url(shop.entity.id, "/home"), headers=headers(viewer.id))
    assert resp.status_code == 200, resp.content
    return resp.json()


def test_a_customers_dashboard_names_the_team_minty_support_and_does_not_count_them(
    client, shop, ann
):
    report = make_report(shop.entity, D3, created_by=ann.id, closing_balance=10)

    home = _home(client, shop, shop.owner)

    assert home["latest"]["submitter_first_name"] == SUPPORT
    assert home["published"][D3.isoformat()]["submitter_first_name"] == SUPPORT
    assert home["published"][D3.isoformat()]["id"] == str(report.id)
    assert home["user_count"] == 1  # the owner; Ann is not counted for a customer


def test_the_teams_dashboard_is_as_before(client, shop, ann):
    make_report(shop.entity, D3, created_by=ann.id, closing_balance=10)

    home = _home(client, shop, ann)

    assert home["latest"]["submitter_first_name"] == "Ann"
    assert home["user_count"] == 2


# --- the publish History ---------------------------------------------------------------------------------


def test_a_customer_reads_the_team_in_the_publish_history_as_minty_support(client, shop, ann):
    report = make_report(
        shop.entity,
        D3,
        created_by=shop.owner.id,
        xero_integrated=True,
        publishing_status="completed",
    )
    ReportHistory.objects.create(
        id=uuid.uuid4(), report_id=report.id, user_id=ann.id, action="published"
    )
    path = url(shop.entity.id, f"/reports/{report.id}/history")

    customer = client.get(path, headers=headers(shop.owner.id))
    team = client.get(path, headers=headers(ann.id))

    published = [h for h in customer.json()["history"] if h["action"] == "published"]
    assert [h["user_name"] for h in published] == [SUPPORT]
    _no_team_address(customer)
    assert [h["user_name"] for h in team.json()["history"] if h["action"] == "published"] == ["Ann Staff"]


def test_a_customer_reads_the_team_as_minty_support_on_submits_and_edits(client, shop, ann):
    """The History's submits and edits name people as its publishes do (2026-12-21): a submit with no
    row of its own reads ``created_by`` off the report, under the same rule."""
    report = make_report(shop.entity, D3, created_by=ann.id, submitted_at=datetime(2026, 10, 13, 2, 0, tzinfo=UTC))
    edit = ReportHistory.objects.create(
        id=uuid.uuid4(), report_id=report.id, user_id=ann.id, action="updated",
        field_changed="discrepancy_reason", old_value="", new_value="x",
    )
    ReportHistory.objects.filter(id=edit.id).update(created_at=datetime(2026, 10, 13, 3, 0, tzinfo=UTC))
    path = url(shop.entity.id, f"/reports/{report.id}/history")

    customer = client.get(path, headers=headers(shop.owner.id))
    team = client.get(path, headers=headers(ann.id))

    assert [(h["action"], h["user_name"]) for h in customer.json()["history"]] == [
        ("edited", SUPPORT), ("submitted", SUPPORT)]
    _no_team_address(customer)
    assert [h["user_name"] for h in team.json()["history"]] == ["Ann Staff", "Ann Staff"]


# --- the Daily Report, the outcome and the share link -----------------------------------------------------


def test_the_daily_report_and_the_outcome_name_the_team_minty_support_for_a_customer(
    client, shop, ann, notes
):
    report = _ready(shop, notes)
    assert _submit(client, shop).status_code == 200
    _by(report, ann)
    daily = url(shop.entity.id, f"/reports/{report.id}")

    assert client.get(daily, headers=headers(shop.owner.id)).json()["submitted_by"] == SUPPORT
    assert _outcome(client, shop, report.id).json()["submitted_by"] == SUPPORT
    assert client.get(daily, headers=headers(ann.id)).json()["submitted_by"] == "Ann Staff"
    assert _outcome(client, shop, report.id, user=ann).json()["submitted_by"] == "Ann Staff"


def test_the_share_link_always_names_the_team_minty_support(client, shop, ann, notes):
    report = _ready(shop, notes)
    assert _submit(client, shop).status_code == 200
    _by(report, ann)
    link = client.post(
        url(shop.entity.id, f"/reports/{report.id}/share-link"), headers=headers(ann.id)
    )
    assert link.status_code == 200, link.content

    resp = _read(link.json()["path"])

    assert resp.status_code == 200, resp.content
    assert resp.json()["submitted_by"] == SUPPORT
    _no_team_address(resp)


# --- "This step was already saved by ..." ------------------------------------------------------------------


def test_the_already_saved_sentence_names_the_team_minty_support_for_a_customer(client, shop, ann):
    draft = make_report(
        shop.entity,
        D3,
        status="draft",
        created_by=shop.owner.id,
        opening_balance=0,
        cash_addition=30,
        current_section="sales",
        completed_sections=["opening"],
    )
    opened = _step(client, shop, "opening").json()["edit_version"]
    _saved_by(draft, ann)

    customer = _put(client, shop, "opening", {"cash_addition": 999, "edit_version": opened})
    team = _put(client, shop, "opening", {"cash_addition": 999, "edit_version": opened}, user=ann)

    assert customer.status_code == 409 and customer.json()["error"] == _sentence(draft, SUPPORT)
    _no_team_address(customer)
    assert team.status_code == 409 and team.json()["error"] == _sentence(draft, "Ann Staff")


def test_a_team_member_by_their_xero_address_alone_is_hidden_and_never_by_email(client, shop):
    """No name on the row: the sentence used to fall back to the email. A Xero address on a team
    domain is enough to be one of the team."""
    kit = make_user("kit@gmail.com", first_name="", last_name="")
    kit.xero_email = "kit@oliveandvinehk.com"
    kit.save(update_fields=["xero_email"])
    draft = make_report(
        shop.entity,
        D3,
        status="draft",
        created_by=shop.owner.id,
        opening_balance=0,
        cash_addition=30,
        current_section="sales",
        completed_sections=["opening"],
    )
    opened = _step(client, shop, "opening").json()["edit_version"]
    _saved_by(draft, kit)

    resp = _put(client, shop, "opening", {"cash_addition": 999, "edit_version": opened})

    assert resp.status_code == 409 and resp.json()["error"] == _sentence(draft, SUPPORT)
    assert "kit@" not in resp.content.decode()


# --- the entity's subscriber is never hidden from that entity (owner, 2026-12-22) ------------------------
#
# A team member who holds the entity's subscription (``entities.subscriber_user_id``) is shown with
# their real name on every surface and counted; any other team member stays "Minty Support". Once
# they stop being the subscriber they are hidden again (the tests above: no subscriber).


@pytest.fixture
def ann_subscribes(shop, ann):
    """Ann, one of the team, is the customer's subscriber."""
    Entity.objects.filter(id=shop.entity.id).update(subscriber_user_id=ann.id)
    return ann


@pytest.fixture
def bo(shop):
    """Another of the team, an admin of the customer's company, not the subscriber."""
    user = make_user("bo@oliveandvinehk.com", first_name="Bo", last_name="Staff")
    UserEntity.objects.create(
        user_id=user.id, entity_id=shop.entity.id, role=EntityRole.ADMIN, approved=True
    )
    return user


def test_a_team_subscriber_is_named_in_the_history_and_other_team_stay_hidden(
    client,
    shop,
    ann_subscribes,
    bo,
    flask,  # noqa: F811
):
    published, edited = _team_made_history(shop, ann_subscribes)
    _by(edited, bo)

    _, rows = _history_rows(client, shop, shop.owner)

    assert (rows[str(published.id)]["submitted_by"], rows[str(published.id)]["published_by"]) == (
        "Ann",
        "Ann",
    )
    assert rows[str(edited.id)]["changes"]["items"][0]["by"] == "Ann"
    assert rows[str(edited.id)]["submitted_by"] == SUPPORT  # Bo, not the subscriber


def test_a_team_subscriber_is_named_and_counted_on_the_dashboard(client, shop, ann_subscribes, bo):
    make_report(shop.entity, D3, created_by=ann_subscribes.id, closing_balance=10)

    home = _home(client, shop, shop.owner)

    assert home["latest"]["submitter_first_name"] == "Ann"
    assert home["user_count"] == 2  # the owner and Ann; Bo is not counted


def test_a_team_subscriber_is_named_in_the_publish_history(client, shop, ann_subscribes, bo):
    report = make_report(
        shop.entity,
        D3,
        created_by=shop.owner.id,
        xero_integrated=True,
        publishing_status="completed",
    )
    ReportHistory.objects.create(
        id=uuid.uuid4(), report_id=report.id, user_id=ann_subscribes.id, action="published"
    )
    ReportHistory.objects.create(
        id=uuid.uuid4(), report_id=report.id, user_id=bo.id, action="published"
    )

    resp = client.get(
        url(shop.entity.id, f"/reports/{report.id}/history"), headers=headers(shop.owner.id)
    )

    assert sorted(h["user_name"] for h in resp.json()["history"] if h["action"] == "published") == ["Ann Staff", SUPPORT]


def test_a_team_subscriber_is_named_on_the_daily_report_outcome_and_share_link(
    client, shop, ann_subscribes, notes
):
    report = _ready(shop, notes)
    assert _submit(client, shop).status_code == 200
    _by(report, ann_subscribes)
    daily = url(shop.entity.id, f"/reports/{report.id}")
    link = client.post(
        url(shop.entity.id, f"/reports/{report.id}/share-link"), headers=headers(shop.owner.id)
    )
    assert link.status_code == 200, link.content

    assert client.get(daily, headers=headers(shop.owner.id)).json()["submitted_by"] == "Ann Staff"
    assert _outcome(client, shop, report.id).json()["submitted_by"] == "Ann Staff"
    assert _read(link.json()["path"]).json()["submitted_by"] == "Ann Staff"


def test_the_already_saved_sentence_names_a_team_subscriber(client, shop, ann_subscribes, bo):
    draft = make_report(
        shop.entity,
        D3,
        status="draft",
        created_by=shop.owner.id,
        opening_balance=0,
        cash_addition=30,
        current_section="sales",
        completed_sections=["opening"],
    )
    opened = _step(client, shop, "opening").json()["edit_version"]
    _saved_by(draft, ann_subscribes)
    subscriber = _put(client, shop, "opening", {"cash_addition": 999, "edit_version": opened})
    assert subscriber.status_code == 409
    assert subscriber.json()["error"] == _sentence(draft, "Ann Staff")

    _saved_by(draft, bo)
    other = _put(client, shop, "opening", {"cash_addition": 999, "edit_version": opened})
    assert other.status_code == 409 and other.json()["error"] == _sentence(draft, SUPPORT)


def test_a_team_member_who_stops_being_subscriber_is_hidden_again(client, shop, ann_subscribes):
    make_report(shop.entity, D3, created_by=ann_subscribes.id, closing_balance=10)
    Entity.objects.filter(id=shop.entity.id).update(subscriber_user_id=shop.owner.id)

    home = _home(client, shop, shop.owner)

    assert home["latest"]["submitter_first_name"] == SUPPORT
    assert home["user_count"] == 1
