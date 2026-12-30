# ruff: noqa: F811 - pytest fixtures imported from the sibling suites are used as parameters
"""A supplier archived in Xero can't be picked for a line (TESTING 2026-12-29, the Tonari fix's
check: ``PATCH /expense-lines/{id}`` answered 200). A line already on it still saves - its publish says
it is archived (the user, 2026-12-11) - but adding a line with it, or moving a line onto it, is refused
422 with the supplier's name, on a draft and on a submitted report alike (as Payment Request's bill)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from minty_db.models import ReportExpense, XeroContact, XeroContactSync

from petty_cash.tests.conftest import make_report
from petty_cash.tests.test_expenses import D3, _add, _draft, _edit, _line, lists, s3  # noqa: F401 - fixtures

ORG = "11111111-2222-3333-4444-555555555555"
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("lists")]

SAID = "Taxi Co is archived in Xero. Pick another supplier, or restore it in Xero first."


@pytest.fixture
def taxi_archived(shop):
    """Taxi Co (con-0002): its copy in the company's organisation reads ARCHIVED (accounts-api's sync)."""
    XeroContactSync.objects.filter(entity_id=shop.entity.id).update(xero_org_id=ORG)
    XeroContact.objects.create(entity_id=shop.entity.id, xero_org_id=ORG, xero_guid="con-0002", name="Taxi Co",
                               status="ARCHIVED")


def test_a_new_line_on_a_supplier_archived_in_xero_is_refused(client, shop, s3, taxi_archived):
    _draft(shop)
    resp = _add(client, shop, supplier_id="con-0002")
    assert resp.status_code == 422, resp.content
    assert resp.json()["error"] == SAID
    assert not ReportExpense.objects.exists()


def test_a_draft_line_moved_onto_a_supplier_archived_in_xero_is_refused(client, shop, s3, taxi_archived):
    draft = _draft(shop)
    line, _ = _line(shop, draft, s3)
    before = line.contact_id
    resp = _edit(client, shop, line.id, supplier_id="con-0002")
    assert resp.status_code == 422, resp.content
    assert resp.json()["error"] == SAID
    assert ReportExpense.objects.get(id=line.id).contact_id == before


def test_a_draft_line_already_on_a_supplier_archived_in_xero_still_saves(client, shop, s3, taxi_archived):
    draft = _draft(shop)
    line, _ = _line(shop, draft, s3)
    ReportExpense.objects.filter(id=line.id).update(contact_id=XeroContactSync.objects.get(xero_contact_id="con-0002").id)
    resp = _edit(client, shop, line.id, supplier_id="con-0002", description="Cab")
    assert resp.status_code == 200, resp.content
    assert ReportExpense.objects.get(id=line.id).description == "Cab"


def test_a_submitted_line_moved_onto_a_supplier_archived_in_xero_is_refused(shop, s3, taxi_archived):
    from petty_cash.services.report_edits import EditRefused, edit_expense_line

    report = _draft(shop, status="submitted")
    make_report(shop.entity, D3 + timedelta(days=1), status="submitted", created_by=shop.owner.id)  # not the latest
    line, _ = _line(shop, report, s3)
    before = line.contact_id
    with pytest.raises(EditRefused) as refused:
        edit_expense_line(report, line, shop.owner, supplier_id="con-0002")
    assert (refused.value.message, refused.value.status) == (SAID, 422)
    assert ReportExpense.objects.get(id=line.id).contact_id == before


def test_a_submitted_line_already_on_it_keeps_saving_its_other_details(shop, s3, taxi_archived):
    from petty_cash.services.report_edits import edit_expense_line

    report = _draft(shop, status="submitted")
    make_report(shop.entity, D3 + timedelta(days=1), status="submitted", created_by=shop.owner.id)  # not the latest
    line, _ = _line(shop, report, s3)
    ReportExpense.objects.filter(id=line.id).update(contact_id=XeroContactSync.objects.get(xero_contact_id="con-0002").id)
    line.refresh_from_db()
    edit_expense_line(report, line, shop.owner, supplier_id="con-0002", description="Cab")
    assert ReportExpense.objects.get(id=line.id).description == "Cab"
