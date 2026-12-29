# Logging

Every line this service writes, like every other Minty backend's (Flask included), has one format,
defined once in [`minty-shared-py`](https://github.com/minty-live/minty-shared-py)
(`minty_shared.logctx`, pinned in `requirements.txt`; since 2026-10-22):

```
2026-10-22T08:42:15.123Z INFO [trace=a1b2c3d4] [user=<uuid>|entity=<uuid>|step=home] message
```

An answer from Xero quoted in a line is flattened to one line first (`petty_cash.xero.client.one_line`: whitespace made single spaces, then cut; TESTING 2026-12-29 saw one refusal's pretty-printed JSON take about 20 lines).

`-` stands for anything not known. `config/settings.py` builds the `LOGGING` dict with
`logging_config`:

| Logger | Writes | File |
|---|---|---|
| `petty-cash-api` | everything the service logs | `logs/core.log` |
| `petty-cash-api.http` | one access line per request, `METHOD path status ms`, the path through `loggable_path` (a share link's secret is `[redacted]`) (does not propagate) | `logs/api.log` |
| `minty-shared` | minty-shared-py's own lines: the receipt reader's one line per read (`minty_shared.ai`: numbers only, never a value off the receipt) and storage's upload retries (`minty_shared.storage`). Added 2026-11-04 - without it their INFO lines were written nowhere | `logs/core.log` |
| `minty_shared` | minty-shared-py's other loggers: the Xero gate's budget waits (`minty_shared.xero_gate`, INFO since v0.48), Xero 429 waits (`minty_shared.ratelimit`), tokens, the service client, ui_events. Added 2026-12-25 (TESTING) - without it Python printed their warnings bare (no time, level or trace) and dropped their INFO lines | `logs/core.log` |

All three also go to stderr, which is what Render keeps.

- **trace**: `core.middleware.RequestLoggingMiddleware` opens one per request. An incoming
  `X-Request-ID` of 8-32 lowercase hex digits is kept; anything else (missing, uppercase, a
  newline, a forged `[user=...]`) is replaced with 8 fresh digits. The id is echoed on the
  response as `X-Request-ID` and kept on `request.request_id`.
- **user / entity**: bound only once they are verified. `core.auth.PettyCashBearerAuth` binds the person once the token is good and the user approved (so a 403/409 still names them), and the company only after every door check has passed.
- **step**: the route's URL name (ninja names every operation) unless code names one with
  `with logctx.log_step("area.action"):` or `@logctx.log_step(...)`. No step is named in code yet; the route name says what each request does.
- **Calls to Flask** send the trace (`logctx.outgoing_headers()`), so Flask's lines for the same
  request share it: `core/accounts_api.py` (`assertion_headers`: publish, settings, publish reasons, expense extract) and `core/xero_tokens.py`. Calls to Xero and Stripe never do.
- **Context is cleared** at the end of each request (`logctx.reset()`), so a reused worker never
  prints the previous caller.

Tests: `petty_cash/tests/test_logging.py`. When you add a log call, keep ids the line already carries out of the message;
a row id (`bill=…`, `link=…`) still belongs in it.

## Error rows in `ui_event` (2026-12-22)

Besides the log line, a failed request or job is a row in `pettycashv3.ui_event`, so errors can be
read from the database alone (minty-accounts-api `docs/features/ui-events.md` is the whole design).
`ApiErrorEventMiddleware` (`minty_shared.django.ui_events`, `MINTY_UI_EVENT_SERVICE = "petty-cash-api"`)
writes an `api_error` for every 5xx and every 4xx except 401 and 404, with the route template,
the request id (`X-Request-ID`, read or made, echoed back; CORS allows it and `X-Minty-Session`),
the scrubbed first line of the error and who asked. `job_error` rows: `xero_publish_report` (`petty_cash/services/publish.py`: a token that could not be had - `XERO_RECONNECT` / `XERO_UNREACHABLE` -, a publish with failures - `XERO_PUBLISH_FAILED`, counts only - or a crash). A row that cannot be
written is one ERROR line and never changes the answer; more than 20 a minute for one failure are
folded into the next minute's `props.repeat_count`. Tests: `petty_cash/tests/test_ui_events.py`, `petty_cash/tests/test_publish.py`.
