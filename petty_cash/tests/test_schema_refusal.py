"""A schema refusal answers the shared error format (``minty_shared.django.errors``; 2026-12-25).

ninja's ``[{type, loc, msg}, ...]`` becomes **422** ``{"error": <one sentence naming the fields>,
"fields": {<field>: <sentence>}}`` - the sentence for a toast, ``fields`` for inline messages.
The structured errors stay in the log.
"""

from __future__ import annotations

import json

from django.test import RequestFactory
from ninja.errors import ValidationError as SchemaValidationError

from config.urls import api


def _refused(errors):
    request = RequestFactory().post("/x")
    resp = api.on_exception(request, SchemaValidationError(errors))
    return resp.status_code, json.loads(resp.content)


def test_missing_fields_are_named_and_each_gets_its_own_sentence():
    status, body = _refused([
        {"type": "missing", "loc": ["body", "payload", "email"], "msg": "Field required"},
        {"type": "missing", "loc": ["body", "payload", "first_name"], "msg": "Field required"},
    ])
    assert status == 422
    assert body == {
        "error": "I still need email and first name to continue.",
        "fields": {
            "email": "The email is still empty. Add the email to continue.",
            "first_name": "The first name is still empty. Add the first name to continue.",
        },
    }


def test_a_wrong_value_is_named():
    status, body = _refused([{"type": "uuid_parsing", "loc": ["query", "entity_id"], "msg": "Input should be"}])
    assert status == 422
    assert body["error"] == "Mind checking entity id? That didn't look quite right."
    assert body["fields"] == {"entity_id": "The entity id doesn't look right. Check it and try again."}


def test_a_refusal_naming_no_field_has_no_fields():
    status, body = _refused([{"type": "json_invalid", "loc": ["body"], "msg": "Invalid JSON"}])
    assert status == 422
    assert body == {"error": "Some of those details didn't look right. Mind checking them?"}
