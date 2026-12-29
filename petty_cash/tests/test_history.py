"""Report history (``petty_cash/routes/history.py``) - Flask's ``tests/test_petty_cash_api_history.py``
and ``tests/test_report_history_state.py`` expectations, restated. A failed report's reasons are
worked out here (``services/publish_reasons.py``, its own tests in ``test_publish_reasons.py``);
Flask is still faked, to show it is never asked."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, timedelta

import pytest
from minty_db.enums import EntityRole
from minty_db.models import Entity, Report, ReportHistory, UserEntity
from minty_shared.time import today_in

from petty_cash.tests.conftest import headers, make_entity, make_report, make_user, url
from petty_cash.tests.test_close import D3

pytestmark = pytest.mark.django_db
REASON = {"text": "No account code for Cleaning", "resolved": False}


class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeFlask:
    def __init__(self):
        self.sent = []
        self.failure = None

    def post(self, url, json=None, headers=None, timeout=None, **_):
        self.sent.append({"url": url, "json": json, "headers": headers or {}})
        if self.failure is not None:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        return _Response(200, {"reasons": {i: [REASON] for i in json["report_ids"]}})


@pytest.fixture
def flask(monkeypatch) -> FakeFlask:
    fake = FakeFlask()
    monkeypatch.setattr("requests.post", fake.post)
    return fake


def _older(shop, days_back=1, **fields):
    values = {"opening_balance": 0, "closing_balance": 10, "completed_sections": ["opening"],
              "current_section": "submitted"}
    values.update(fields)
    report = make_report(shop.entity, D3 - timedelta(days=days_back), status=values.pop("status", "submitted"),
                         created_by=shop.owner.id, **values)
    if values.get("publishing_status") == "failed":
        # The publish's stored reason: nothing it can re-check, so it reads unresolved (REASON).
        ReportHistory.objects.create(id=uuid.uuid4(), report_id=report.id, action="publish_failed",
                                     new_value=json.dumps([{"text": REASON["text"]}]))
    return report


def _get(client, shop, user=None, **query):
    return client.get(url(shop.entity.id, "/reports"), query, headers=headers((user or shop.owner).id))


def test_one_page_newest_first_with_what_may_be_done(client, shop, flask):
    older = _older(shop, days_back=1, publishing_status="failed")
    latest = _older(shop, days_back=0, total_sales=12, expense_total=3)

    resp = _get(client, shop)

    assert resp.status_code == 200, resp.json()
    body = resp.json()
    assert [r["id"] for r in body["reports"]] == [str(latest.id), str(older.id)]
    first, second = body["reports"]
    assert first["transaction_date"] == D3.isoformat()
    assert (first["status"], first["status_label"], first["status_tone"]) == ("submitted", "Submitted", "info")
    assert first["submitted_by"] == "Olive"
    assert (first["total_sales"], first["total_expenses"]) == (12, 3)
    assert first["created_at"].endswith("+08:00") and first["submitted_at"] is None
    assert first["was_published"] is False and second["was_published"] is True
    assert (first["publishing_status"], second["publishing_status"]) == ("unpublished", "failed")
    assert first["permissions"] == {"edit": True, "delete": True, "edit_details": False}
    assert second["status_label"] == "Publish failed"
    assert second["permissions"] == {"edit": False, "delete": False, "edit_details": True}
    assert {k: body[k] for k in ("page", "per_page", "total_pages", "total_count", "latest_report_id",
                                 "can_publish", "currency_code")} == {
        "page": 1, "per_page": 10, "total_pages": 1, "total_count": 2, "latest_report_id": str(latest.id),
        "can_publish": True, "currency_code": "HKD"}


def test_a_row_edited_after_a_publish_says_it_was_updated(client, shop, flask):
    """Owner, 2026-12-01: the badge says the report changed since it went to Xero; the row's
    ``updated_after_publish`` lets the app warn before it is published again."""
    edited = _older(shop, days_back=0, xero_integrated=False, publishing_status="completed")
    published = _older(shop, days_back=1, xero_integrated=True, publishing_status="completed")
    failed = _older(shop, days_back=2, publishing_status="failed")
    never = _older(shop, days_back=3)

    rows = {r["id"]: r for r in _get(client, shop).json()["reports"]}

    assert {i: (r["status_label"], r["status_tone"], r["was_published"], r["updated_after_publish"])
            for i, r in rows.items()} == {
        str(edited.id): ("Updated", "warning", True, True),
        str(published.id): ("Published to Xero", "success", True, False),
        str(failed.id): ("Publish failed", "danger", True, False),
        str(never.id): ("Submitted", "info", False, False),
    }


def test_the_list_carries_no_publish_reasons_and_asks_nobody(client, shop, flask, monkeypatch):
    """A failed publish's issues are the report's History (``GET /reports/{id}/history``, H1
    2026-11-19): the list no longer re-checks them (it asked Xero per failed row on every load)."""
    monkeypatch.setattr("requests.get", lambda *a, **k: pytest.fail("the list asked Xero"))
    _older(shop, days_back=1, publishing_status="failed")
    _older(shop, days_back=0)

    reports = _get(client, shop).json()["reports"]

    assert all("publish_reasons" not in r for r in reports)
    assert [r["status_label"] for r in reports] == ["Submitted", "Publish failed"]
    assert flask.sent == []


def test_filters_and_pages(client, shop, flask):
    ids = [str(_older(shop, days_back=i).id) for i in range(12)]
    draft = _older(shop, days_back=20, status="draft")

    page2 = _get(client, shop, page=2).json()
    assert [r["id"] for r in page2["reports"]] == ids[10:] + [str(draft.id)] and page2["total_pages"] == 2
    drafts = _get(client, shop, status="draft").json()["reports"]
    assert [(r["id"], r["current_section"]) for r in drafts] == [(str(draft.id), "submitted")]
    assert drafts[0]["created_at"] and drafts[0]["submitted_at"] is None
    ranged = _get(client, shop, start_date=(D3 - timedelta(days=2)).isoformat(), end_date=D3.isoformat()).json()
    assert [r["id"] for r in ranged["reports"]] == ids[:3]
    assert _get(client, shop, per_page=25).json()["total_pages"] == 1


def test_each_status_filter_keeps_its_pill(client, shop, flask):
    rows = {
        "draft": _older(shop, days_back=0, status="draft"),
        "submitted": _older(shop, days_back=1),
        "published": _older(shop, days_back=2, xero_integrated=True, publishing_status="completed"),
        "failed": _older(shop, days_back=3, publishing_status="failed"),
        "publishing": _older(shop, days_back=4, publishing_status="publishing"),
        "edited after xero": _older(shop, days_back=5, xero_integrated=False, publishing_status="completed"),
    }

    def ids(status):
        return {r["id"] for r in _get(client, shop, status=status).json()["reports"]}

    assert ids("draft") == {str(rows["draft"].id)}
    assert ids("published") == {str(rows["published"].id)}
    assert ids("failed") == {str(rows["failed"].id), str(rows["publishing"].id)}
    assert ids("submitted") == {str(rows["submitted"].id), str(rows["edited after xero"].id)}


@pytest.mark.parametrize("query, message", [
    ({"status": "nonsense"}, "That status filter isn't one I know. Choose Draft, Submitted, Published or Failed."),
    ({"per_page": 7}, "Show 10, 25, 50 or 100 reports a page."),
    ({"page": 0}, "Pages start at 1. Choose a page from the list."),
    ({"page": "x"}, "The page or the page size isn't a whole number. Choose a page from the list."),
    ({"start_date": "2026-10-01"}, "Choose both dates to see the reports between them."),
    ({"start_date": "01/10/2026", "end_date": "2026-10-02"}, "A date isn't in the YYYY-MM-DD form. Choose it from the calendar."),
    ({"start_date": "2026-10-05", "end_date": "2026-10-02"},
     "The start date is after the end date. Choose a start on or before the end."),
])
def test_a_bad_filter_is_refused(client, shop, flask, query, message):
    resp = _get(client, shop, **query)

    assert resp.status_code == 422 and resp.json() == {"error": message}


def test_a_cashier_edits_only_reports_they_created(client, shop, flask):
    """Owner, 2026-11-17: a cashier edits (reopens or Edit Details) only their own reports; a shop
    manager anyone's."""
    latest = _older(shop, days_back=0)
    older = _older(shop, days_back=1)
    cashier, manager = make_user("cashier@test.com"), make_user("manager@test.com")
    UserEntity.objects.create(user_id=cashier.id, entity_id=shop.entity.id, role=EntityRole.CASHIER, approved=True)
    UserEntity.objects.create(user_id=manager.id, entity_id=shop.entity.id, role=EntityRole.SHOP_MANAGER,
                              approved=True)

    def rows(user):
        return {r["id"]: r["permissions"] for r in _get(client, shop, user=user).json()["reports"]}

    assert rows(cashier) == {str(latest.id): {"edit": False, "delete": False, "edit_details": False},
                             str(older.id): {"edit": False, "delete": False, "edit_details": False}}
    assert rows(manager) == {str(latest.id): {"edit": True, "delete": True, "edit_details": False},
                             str(older.id): {"edit": False, "delete": False, "edit_details": True}}
    Report.objects.filter(id__in=[latest.id, older.id]).update(created_by=cashier.id)
    assert rows(cashier) == {str(latest.id): {"edit": True, "delete": True, "edit_details": False},
                             str(older.id): {"edit": False, "delete": False, "edit_details": True}}


def test_an_empty_history_is_one_empty_page(client, shop, flask):
    body = _get(client, shop).json()

    assert body["reports"] == [] and (body["total_pages"], body["total_count"]) == (1, 0)
    assert body["latest_report_id"] is None


def test_the_list_says_what_today_is_on_the_companys_calendar(client, shop, flask):
    """The date filter's calendar rings the company's today, not the viewer's or Hong Kong's
    (the user, 2026-12-29). UTC+14 and UTC-11 are never on the same day as each other."""
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):
        Entity.objects.filter(id=shop.entity.id).update(timezone=zone)
        assert _get(client, shop).json()["today"] == today_in(zone).isoformat()


def test_another_companys_history_is_refused_at_the_door(client, shop, flask):
    theirs = make_entity(make_user("stranger@test.com"), name="Their Shop")

    resp = client.get(url(theirs.id, "/reports"), headers=headers(shop.owner.id))

    assert resp.status_code == 403


def test_each_row_names_who_submitted_and_who_published_it(client, shop, flask):
    """Submitted by = ``report.created_by``; Published by = the latest ``published`` history row,
    only while the report is in Xero (edited since, or never published: null)."""
    publisher = make_user("pub@test.com", first_name="Sam")
    later = make_user("later@test.com", first_name="Kit")
    published = _older(shop, days_back=0, xero_integrated=True, publishing_status="completed")
    first = ReportHistory.objects.create(id=uuid.uuid4(), report_id=published.id, user_id=later.id,
                                         action="published")
    ReportHistory.objects.create(id=uuid.uuid4(), report_id=published.id, user_id=publisher.id, action="published")
    # now() is frozen in a test transaction: the earlier publish gets an earlier time by hand
    ReportHistory.objects.filter(id=first.id).update(created_at=first.created_at - timedelta(hours=1))
    edited = _older(shop, days_back=1, xero_integrated=False, publishing_status="completed")
    ReportHistory.objects.create(id=uuid.uuid4(), report_id=edited.id, user_id=publisher.id, action="published")
    submitted = _older(shop, days_back=2)
    no_row = _older(shop, days_back=3, xero_integrated=True, publishing_status="completed")

    rows = {r["id"]: r for r in _get(client, shop).json()["reports"]}

    assert {i: (r["submitted_by"], r["published_by"]) for i, r in rows.items()} == {
        str(published.id): ("Olive", "Sam"),
        str(edited.id): ("Olive", None),
        str(submitted.id): ("Olive", None),
        str(no_row.id): ("Olive", None),
    }


def test_a_publish_carried_over_from_the_old_site_reads_minty(client, shop, flask):
    """The cutover blanks the person on the old site's ``published`` rows (it held the Xero token's
    owner, not who published; the user, 2026-12-16): such a publish reads "Minty". A later publish on
    this site names its person again."""
    sam = make_user("sam@test.com", first_name="Sam")
    old = _older(shop, days_back=0, xero_integrated=True, publishing_status="completed")
    ReportHistory.objects.create(id=uuid.uuid4(), report_id=old.id, user_id=None, action="published")
    again = _older(shop, days_back=1, xero_integrated=True, publishing_status="completed")
    first = ReportHistory.objects.create(id=uuid.uuid4(), report_id=again.id, user_id=None, action="published")
    ReportHistory.objects.filter(id=first.id).update(created_at=first.created_at - timedelta(days=3))
    ReportHistory.objects.create(id=uuid.uuid4(), report_id=again.id, user_id=sam.id, action="published")
    edited = _older(shop, days_back=2, xero_integrated=False, publishing_status="completed")
    ReportHistory.objects.create(id=uuid.uuid4(), report_id=edited.id, user_id=None, action="published")

    rows = {r["id"]: r for r in _get(client, shop).json()["reports"]}

    assert {i: r["published_by"] for i, r in rows.items()} == {
        str(old.id): "Minty",
        str(again.id): "Sam",
        str(edited.id): None,  # not in Xero now: no publisher shown
    }


def test_a_stale_draft_in_the_history_may_be_deleted(client, shop, flask):
    """A draft dated before the last submitted day: never the latest, yet deletable (2026-10-26)."""
    _older(shop, days_back=0)
    stale = _older(shop, days_back=4, status="draft", current_section="sales")

    rows = {r["id"]: r for r in _get(client, shop).json()["reports"]}

    assert rows[str(stale.id)]["permissions"] == {"edit": False, "delete": True, "edit_details": False}


def test_the_current_draft_in_the_history_may_be_deleted(client, shop, flask):
    """The latest report still a draft: Delete in its menu, as the report's own read allows
    (``routes/report.py``); a cashier only on a draft they created."""
    _older(shop, days_back=1)
    draft = _older(shop, days_back=0, status="draft", current_section="sales")
    cashier = make_user("cashier@test.com")
    UserEntity.objects.create(user_id=cashier.id, entity_id=shop.entity.id, role=EntityRole.CASHIER, approved=True)

    def row(user=None):
        rows = {r["id"]: r for r in _get(client, shop, **({"user": user} if user else {})).json()["reports"]}
        return rows[str(draft.id)]["permissions"]

    assert row() == {"edit": False, "delete": True, "edit_details": False}
    assert row(cashier)["delete"] is False
    Report.objects.filter(id=draft.id).update(created_by=cashier.id)
    assert row(cashier)["delete"] is True


def test_edit_details_is_offered_on_an_older_submitted_report_not_being_published(client, shop, flask):
    """The report view's Edit Details rule (``may_edit_details``), per row: details that move no
    balance may change on a submitted report older than the latest, whose own edit is Edit (reopen)
    (owner, 2026-11-17)."""
    latest = _older(shop, days_back=0)
    older = _older(shop, days_back=2)
    publishing = _older(shop, days_back=3, publishing_status="publishing")
    draft = _older(shop, days_back=5, status="draft", current_section="sales")

    rows = {r["id"]: r["permissions"]["edit_details"] for r in _get(client, shop).json()["reports"]}

    assert rows == {str(latest.id): False, str(older.id): True, str(publishing.id): False, str(draft.id): False}


def test_edit_details_needs_the_report_edit_right(client, shop, flask):
    _older(shop, days_back=0)
    base = make_user("base@test.com")
    UserEntity.objects.create(user_id=base.id, entity_id=shop.entity.id, role=EntityRole.ENTITY_BASE, approved=True)

    resp = _get(client, shop, user=base)

    assert resp.status_code == 200, resp.json()
    assert resp.json()["reports"][0]["permissions"] == {"edit": False, "delete": False, "edit_details": False}


def test_an_updated_row_says_what_changed_since_its_publish(client, shop, flask):
    """The Updated badge's (i) (owner, 2026-12-07): the changes since the last publish, newest first,
    each with who and when - as sentences the app shows as they are. Five at most, then how many more."""
    from datetime import datetime

    published_at = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)
    edited = _older(shop, days_back=0, xero_integrated=False, publishing_status="completed",
                    published_at=published_at)
    clean = _older(shop, days_back=1, xero_integrated=True, publishing_status="completed",
                   published_at=published_at)

    def line(minutes, field, old=None, new=None, report=edited, action="updated"):
        row = ReportHistory.objects.create(id=uuid.uuid4(), report_id=report.id, user_id=shop.owner.id,
                                           action=action, field_changed=field, old_value=old, new_value=new)
        ReportHistory.objects.filter(id=row.id).update(created_at=published_at + timedelta(minutes=minutes))

    line(-5, "discrepancy_reason", "a", "b")  # before the publish: not a change since
    line(-1, None, action="published")
    line(1, "deposit_correction", "HKD 1,000.00", "HKD 500.00 (Adjustment +500.00)")
    line(2, "xero_deposit", None, "Xero not updated: Xero could not be reached")
    line(3, "discrepancy_reason", "", "Paid a courier")
    line(4, "cash_addition_type", "personal", "company")
    line(5, "expense_x", "Cleaning: HKD 50.00", "Cleaning: description added")
    line(6, "cash_count", "previous_cash_count", "Cash Count: HKD 1,000.00", action="added")
    line(1, "discrepancy_reason", "", "x", report=clean)

    rows = {r["id"]: r for r in _get(client, shop).json()["reports"]}

    changes = rows[str(edited.id)]["changes"]
    assert [c["text"] for c in changes["items"]] == [
        "Cash Count: HKD 1,000.00",
        "Expense line - Cleaning: description added",
        "Cash addition from Company",
        "Difference reason changed",
        "Xero not updated: Xero could not be reached",
    ]
    assert changes["more"] == 1  # the deposit correction, sixth
    assert changes["items"][0]["by"] == "Olive"
    assert changes["items"][0]["at"] == "2026-10-13T18:06:00+08:00"
    assert rows[str(clean.id)]["changes"] is None  # not Updated: no (i)


def test_a_reopen_and_a_resubmit_are_not_changes(client, shop, flask):
    """The Updated badge's (i) lists what changed, not the reopen and submit around it (2026-12-21)."""
    from datetime import datetime

    published_at = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)
    edited = _older(shop, days_back=0, xero_integrated=False, publishing_status="completed",
                    published_at=published_at)
    for minutes, action, field, new in ((1, "reopened", "status", "draft"),
                                        (2, "added", "cash_count", "Cash Count: HKD 1,000.00"),
                                        (3, "submitted", "status", "submitted")):
        row = ReportHistory.objects.create(id=uuid.uuid4(), report_id=edited.id, user_id=shop.owner.id,
                                           action=action, field_changed=field, new_value=new)
        ReportHistory.objects.filter(id=row.id).update(created_at=published_at + timedelta(minutes=minutes))

    changes = _get(client, shop).json()["reports"][0]["changes"]

    assert [c["text"] for c in changes["items"]] == ["Cash Count: HKD 1,000.00"] and changes["more"] == 0


def test_the_deposit_correction_reads_as_a_sentence(client, shop, flask):
    from datetime import datetime

    edited = _older(shop, days_back=0, xero_integrated=False, publishing_status="completed",
                    published_at=datetime(2026, 10, 13, 10, 0, tzinfo=UTC))
    ReportHistory.objects.create(id=uuid.uuid4(), report_id=edited.id, user_id=shop.owner.id, action="updated",
                                 field_changed="deposit_correction", old_value="HKD 1,000.00",
                                 new_value="HKD 500.00 (Adjustment +500.00)")

    changes = _get(client, shop).json()["reports"][0]["changes"]

    assert [c["text"] for c in changes["items"]] == [
        "Bank Deposit HKD 1,000.00 → HKD 500.00 (Adjustment +500.00)"]
    assert changes["more"] == 0
