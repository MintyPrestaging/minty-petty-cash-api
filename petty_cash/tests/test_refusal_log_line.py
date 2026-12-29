"""A refusal's sentence in the one log line (TESTING 2026-12-29, as Payment Request): its own line
breaks joined, so the record stays one line; the answer keeps them."""

from core.exceptions import log_line


def test_a_refusal_with_line_breaks_is_one_log_line():
    assert log_line("Account 400 is archived in Xero.\nAccount 401 is archived in Xero.") == (
        "Account 400 is archived in Xero. / Account 401 is archived in Xero.")
    assert log_line("one\r\n\r\ntwo") == "one / two"
    assert log_line("plain") == "plain"
