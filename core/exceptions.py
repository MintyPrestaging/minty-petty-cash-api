"""How the Petty Cash API answers a refusal - Flask's ``petty_cash_api/api.py``, byte for byte:

THE BODY IS ``{"error": "<sentence>"}`` - a sentence minty-petty-cash-web shows as it stands -
except ``Unauthorized`` (401), which the app answers by going back through Flask's
``/handoff/petty-cash-web`` for a fresh token - or, with ``"reason": "session_expired"`` (the
sign-in behind the token has ended), by saying the session has expired. Some refusals add a key the app routes on:
``to`` (where to go: ``opening``, ``dashboard``, ...), ``field`` (the input it is about),
``report_id``. A 500 says one generic sentence; the detail goes to the log, never the caller.
"""

from __future__ import annotations

import logging

from minty_shared import tokens
from minty_shared.django.errors import envelope, field_messages, validation_message
from ninja.errors import AuthenticationError, HttpError
from ninja.errors import ValidationError as SchemaValidationError

logger = logging.getLogger("petty-cash-api")

#: Flask's ``api.FAILED``.
FAILED = "Something went wrong on our side. Please try again."
UNAUTHORIZED = "Unauthorized"


def log_line(message: str) -> str:
    """A refusal's sentence for the one log line: its lines joined by " / " (TESTING 2026-12-29, as
    Payment Request: a two-line refusal split its record in two). The answer keeps its lines."""
    return " / ".join(part.strip() for part in str(message).splitlines() if part.strip())


class Refused(Exception):
    """A rule refused the request: ``{"error": message, **extra}`` with ``status``."""

    def __init__(self, message: str, status: int, **extra):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra

    def body(self) -> dict:
        return {"error": self.message, **self.extra}


def register_exception_handlers(api):
    @api.exception_handler(AuthenticationError)
    def on_unauthorized(request, exc):
        # ``reason: session_expired`` when the sign-in behind the token has ended (core/auth.py).
        return api.create_response(
            request, {"error": UNAUTHORIZED, **tokens.unauthorized_reason(request)}, status=401
        )

    @api.exception_handler(tokens.SessionCheckUnavailableError)
    def on_session_check_unavailable(request, exc):
        # minty-shared v0.9 (owner, 2026-11-19): accounts-api cannot say whether the sign-in lives
        # and it was not confirmed in the last 5 minutes - the request is refused, nobody is signed out
        return api.create_response(request, {"error": str(exc)}, status=503)

    @api.exception_handler(tokens.TermsOwedError)
    def on_terms_owed(request, exc):
        # minty-shared v0.30 (the T&C rework, 2026-12-02, fail closed): the person still owes
        # Minty's Terms, or accounts-api did not say they don't - the app shows the acceptance panel
        return api.create_response(request, tokens.terms_owed_body(), status=403)

    @api.exception_handler(Refused)
    def on_refused(request, exc: Refused):
        if exc.status >= 500:
            logger.error("Refused %s on %s: %s", exc.status, request.path, log_line(exc.message))
        return api.create_response(request, exc.body(), status=exc.status)

    @api.exception_handler(SchemaValidationError)
    def on_schema_validation(request, exc):
        # The routes read their bodies by hand to answer with Flask's sentences; a schema error
        # here means a path or query parameter ninja itself refused. The shared error format
        # (2026-12-25): one sentence naming the fields, and one per field.
        logger.warning("Schema validation error on %s: %s", request.path, exc.errors)
        body = envelope(validation_message(exc.errors), field_messages(exc.errors))
        return api.create_response(request, body, status=422)

    @api.exception_handler(HttpError)
    def on_http_error(request, exc: HttpError):
        return api.create_response(request, {"error": str(exc)}, status=exc.status_code)

    @api.exception_handler(Exception)
    def on_unhandled(request, exc):
        # Nothing half-written survives: every write is in a ``transaction.atomic`` block, which
        # Django rolls back when the exception leaves it.
        company = getattr(getattr(request, "company", None), "id", None)
        logger.exception("Petty Cash API failure on company %r: %r", company, exc)
        return api.create_response(request, {"error": FAILED}, status=500)
