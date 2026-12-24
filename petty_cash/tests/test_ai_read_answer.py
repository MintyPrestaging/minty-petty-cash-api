# ruff: noqa: F811 - pytest fixtures imported from the sibling suites are used as parameters
"""What the receipt reader answered, kept beside the line the person saved (the user, 2026-12-23):
``ai_read_answer`` - one row per read that returned suggestions, linked to the expense line saved
with its ``read_id`` and stamped with what was saved on the line's first save."""

from __future__ import annotations

import logging
import uuid

import pytest
from minty_db.enums import EntityRole
from minty_db.models import AiRead, AiReadAnswer, ReportExpense, UserEntity

from petty_cash.tests.conftest import make_user
from petty_cash.tests.test_expense_extract import FakeResponse, _extract, _reply, model  # noqa: F401 - the model fixture
from petty_cash.tests.test_expenses import D3, _add, _draft, _edit, _line, lists, s3  # noqa: F401 - fixtures

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("lists", "on_trial")]


def _read(client, shop, user=None) -> dict:
    resp = _extract(client, shop, user)
    assert resp.status_code == 200, resp.content
    return resp.json()


def test_a_read_keeps_what_the_ai_answered_and_hands_back_its_id(client, shop, model):
    body = _read(client, shop)

    read = AiRead.objects.get(entity_id=shop.entity.id, status="ok")
    assert body["read_id"] == str(read.id)
    kept = AiReadAnswer.objects.get(ai_read_id=read.id)
    assert (kept.entity_id, kept.user_id, kept.module) == (shop.entity.id, shop.owner.id, "petty_cash")
    assert kept.answer == body["suggestions"]  # exactly what the page got
    assert kept.report_expense_id is None and kept.submitted is None and kept.submitted_at is None


def test_a_refused_read_keeps_no_answer_and_hands_back_no_id(client, shop, model):
    model.answer = FakeResponse(_reply(document_count=2))
    body = _read(client, shop)

    assert body["suggestions"] is None and "read_id" not in body
    assert not AiReadAnswer.objects.exists()


def test_a_failed_read_keeps_no_answer(client, shop, model):
    model.answer = RuntimeError("down")
    body = _read(client, shop)

    assert body["suggestions"] is None and "read_id" not in body
    assert not AiReadAnswer.objects.exists()


def test_the_line_saved_from_a_read_is_kept_beside_what_the_ai_answered(client, shop, model, s3):
    _draft(shop)
    body = _read(client, shop)

    resp = _add(client, shop, ai_read_id=body["read_id"], description="Flyers for the fair")

    assert resp.status_code == 201, resp.content
    line = ReportExpense.objects.get()
    kept = AiReadAnswer.objects.get(ai_read_id=body["read_id"])
    assert kept.report_expense_id == line.id and kept.submitted_at is not None
    assert kept.answer["amount"]["value"] == "120.00"
    assert kept.submitted == {
        "supplier": {"value": "ABC Supplies", "contact_id": "con-0001"},
        "account": {"value": "400 Advertising", "account_id": "acc-0001", "code": "400", "name": "Advertising"},
        "amount": {"value": "1012.50"},
        "description": {"value": "Flyers for the fair"},
        "document_date": {"value": D3.isoformat()},
        "currency": "HKD",
        "exchange": None,
    }
    # the same keys as the answer, so the two compare field by field
    for key in ("supplier", "account", "amount", "description", "document_date"):
        assert set(kept.submitted[key]) <= set(kept.answer[key]), key


def test_a_line_saved_without_a_read_links_nothing(client, shop, model, s3):
    _draft(shop)
    body = _read(client, shop)

    assert _add(client, shop).status_code == 201
    kept = AiReadAnswer.objects.get(ai_read_id=body["read_id"])
    assert kept.report_expense_id is None and kept.submitted is None


def test_a_read_id_that_is_not_one_is_refused_and_nothing_is_saved(client, shop, model, s3):
    _draft(shop)

    resp = _add(client, shop, ai_read_id="not-a-read")

    assert resp.status_code == 422
    assert not ReportExpense.objects.exists()


def test_someone_else_s_read_is_not_linked_but_the_line_saves(client, shop, model, s3, caplog):
    _draft(shop)
    body = _read(client, shop)
    cashier = make_user("cashier@test.com", first_name="Cass")
    UserEntity.objects.create(user_id=cashier.id, entity_id=shop.entity.id, role=EntityRole.CASHIER, approved=True)

    with caplog.at_level(logging.WARNING, logger="minty-shared.ai"):
        resp = _add(client, shop, cashier, ai_read_id=body["read_id"])
        unknown = _add(client, shop, ai_read_id=str(uuid.uuid4()), amount="7", confirm_duplicate="true")

    assert resp.status_code == 201 and unknown.status_code == 201
    kept = AiReadAnswer.objects.get(ai_read_id=body["read_id"])
    assert kept.report_expense_id is None and kept.submitted is None
    said = [r.getMessage() for r in caplog.records]
    assert any("another person's read" in m for m in said) and any("no answer for this read" in m for m in said)
    assert not any("ABC Supplies" in m or "120.00" in m for m in said)  # ids only, never a value


def test_a_receipt_read_again_while_editing_links_a_line_that_had_no_read(client, shop, model, s3):
    draft = _draft(shop)
    line, _ = _line(shop, draft, s3)
    body = _read(client, shop)

    resp = _edit(client, shop, line.id, amount="88.80", ai_read_id=body["read_id"])

    assert resp.status_code == 200, resp.content
    kept = AiReadAnswer.objects.get(ai_read_id=body["read_id"])
    assert kept.report_expense_id == line.id and kept.submitted["amount"] == {"value": "88.80"}


def test_the_first_save_from_a_read_is_the_one_kept(client, shop, model, s3):
    _draft(shop)
    first = _read(client, shop)
    assert _add(client, shop, ai_read_id=first["read_id"]).status_code == 201
    line = ReportExpense.objects.get()
    again = _read(client, shop)

    # the same read sent again, and a second read on the same line: the first submission stands
    assert _edit(client, shop, line.id, amount="5", ai_read_id=first["read_id"]).status_code == 200
    assert _edit(client, shop, line.id, amount="6", ai_read_id=again["read_id"]).status_code == 200

    kept = AiReadAnswer.objects.get(ai_read_id=first["read_id"])
    assert kept.report_expense_id == line.id and kept.submitted["amount"] == {"value": "1012.50"}
    later = AiReadAnswer.objects.get(ai_read_id=again["read_id"])
    assert later.report_expense_id is None and later.submitted is None
