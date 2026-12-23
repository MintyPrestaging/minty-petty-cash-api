# Expense AI - reading a receipt into the expense form

When a receipt is attached on minty-petty-cash-web's Expenses stage it is read at once (the user,
2026-11-26; until then only on a **Read receipt** press - owner, 2026-11-18): a vision model reads it and the form's fields (amount, date, description, supplier, account) are **pre-filled as suggestions** the
person confirms. Nothing is saved without their **Add**. A supplier the company does not have is
added automatically, but only when the line is saved, never by the read (the user, 2026-11-23; see
*A supplier the company does not have* below). The form stays editable while the read runs (or fails) in the background. The product and
technical plans are Minty's `docs/expense_ai/Stage 1 *.md` (history; their section numbers are the
ones the code cites).

**Moved here from Flask on 2026-11-04 (owner).** Until then this service forwarded the receipt to
Flask's `POST /api/internal/petty-cash/expense-extract`; now it reads it itself, on the engine it
shares with minty-payment-request-api's invoice reader. The answer to the web is unchanged.

## Where it lives

- `GET /reports/expenses` carries `reader` (a usable `ai_policy` with `receipt_reader_on`, read on
  the call, with the company's AI allowance - below): the app reads a new receipt only when it is
  on and not used up. Switched off it is `{"enabled": false}` alone.
- `POST /reports/expenses/extract` (`petty_cash/routes/expenses.py::extract_expense`) - who may
  ask (`require_edit`, 403) and the file (one PDF / JPEG / PNG / HEIC of at most 10 MB by its
  bytes - a HEIC must open, `services/expenses.py::checked_receipt`, 422) are refused with the
  Expenses step's sentences.
  Past those every outcome is 200 `{suggestions, reason, reader}`; `suggestions` is null on any
  failure (and on `limit_reached`) and the app shows nothing.
- `petty_cash/services/receipt_reader.py` - the receipt's half: the company's lists (`build_context`:
  the same `expense_accounts` and `suppliers` the Expenses step offers, so nothing is suggested that
  cannot be chosen), the prompt over them (`prompt`, below) and the check of the reply against those
  lists (`validate`: a short id is accepted only if it was sent; a value that fails a check is
  dropped, never repaired).
- `minty_shared.ai` (minty-shared-py, extra `ai`) - the engine: the switches, the models and their
  failover, the call and its one retry, usage and cost, and the ONE log line (numbers only, never a
  value read off a receipt; `model=` is the model that answered, `attempts=` the chain, `unanswered=` the calls sent that got no reply - minty-shared v0.23: each also has its own `call not answered` warning, and `ai_read.attempts` shows it as `model:outcome(N unanswered)`, because Google may bill such a call though its tokens are unknown). `minty_shared.model_input` makes the small copy the model reads (an
  image capped at 2048 px and saved once as JPEG; a PDF whole, every page - minty-shared v0.16, the
  user 2026-11-24; the 10 MB limit stays; an iPhone HEIC is decoded through `minty_shared.images`
  and sent as JPEG like any photo - minty-shared v0.19). The read uses the upload itself;
  what B2 keeps is `checked_receipt`'s compressed copy (a photo as a 2048 px JPEG, the user 2026-11-26).
- `python manage.py expense_ai_check` - one round-trip call with a generated image, from wherever
  the code runs, to prove the configuration (the policy's models, which one answered).
- `python manage.py ai_policy` - shows the policy and each company's reads; `--entity <id>` one
  company's grants and reads; `--grant <id> --tokens n [--reads n] [--days n] [--note ...]` gives a
  grant; `--set-models PRIMARY [BACKUP]`, `--no-backup`, `--set-cycle-hkd`, `--set-hkd-per-usd`,
  `--set-user-reads-per-minute` change the policy after checking it (an unapproved provider, an
  unusable value or a grant of nothing is refused).
- The screen is minty-petty-cash-web's: it marks a suggested value visibly, clears it with one tap
  and never overwrites what the person already typed.

## The company's AI allowance and the models (owner, 2026-11-18)

AI reading is a preview. **Each company reads against its own grants**, Petty Cash and Payment
Request together, and the models are settings - all in minty-db (v0.13), changed with an UPDATE or
minty-petty-cash-api's `python manage.py ai_policy`, never a release:

- `ai_grant`: an allowance given to one company - `hkd_total`, or `tokens_total` and/or
  `reads_total`; an optional `expires_at`; `source` (`cycle` | `credit` | `manual`, and - still
  charged, never given again - `trial` for the AI trials of 2026-11-27 and `default` for the one-time
  grant before them), who gave it and why. A used-up or expired grant is spent and stays as the
  record.
- **The allowance is in HKD and comes with the subscription, never billed (the user, 2026-12-02;
  minty-db v0.23, minty-shared v0.31).** AI is no longer its own product: no AI trial
  (`ai_policy.default_grant` and `cycle_tokens` are no longer read).
  - `ai_policy.cycle_hkd` (live HKD 20) is **one start grant per company, ever** (the user,
    2026-12-03): given once its trials are created (its FIRST module's 30-day trial; nothing while
    it is still being set up), ending with that trial or its first charge, whichever comes first. A
    later module's trial, or a company whose first trial ended unpaid, gets nothing more (`why:
    "no_subscription"`). Then **one per billing period while it pays**: the period from the payer's anchor, expiring at its
    end, no rollover, prorated exactly like billing in whole cents from the company's first charge when
    that falls inside the period (18 of 30 days left = HKD 12.00). A period grant only while a paid
    module's access stands (`app_access_until`, else `paid_through`, plus the past-due window): none
    once the subscription has ended or its grace is over. Each is written at the first read in its
    stretch.
  - A read is charged **its cost in HKD**: `finish` keeps `ai_read.cost_hkd` = `estimated_cost` (USD,
    from `model_prices`) x `ai_policy.hkd_per_usd` (live 7.8455, Google's rate for the HKD billing
    account), fixed when the read finishes. A Flash-Lite receipt is about HKD 0.01.
  - A used-up company reads "AI reading is paused until {date}" when a grant will come by itself
    (`resumes_at` = the next period's start, or an activated trial's end), else "Your company has used
    its AI allowance".
  - By hand: **HKD credits** (`source='credit'`, no end date, used after the subscription's allowance)
    with `manage.py ai_policy --grant <company id> --hkd 20 [--note ...]`, or a grant of tokens or
    reads (`manual`) with `--tokens 50000 [--reads n] [--days n]` - or minty-web's Select Company in
    its **AI allowances** mode (every superuser; minty-accounts-api's `docs/features/ai-allowances.md`).
- **One person's speed limit (the user, 2026-12-02):** `ai_policy.user_reads_per_minute` (live 10,
  NULL = no cap). A person's reads a model answered, plus reads in flight, in any rolling minute -
  receipts and invoices together, every company - may not pass it: `reserve` (a second advisory lock
  on the person, taken before the company's) refuses the next with `reason: "rate_limited"` and
  `reader.rate_limited: true`, `resumes_at` = when the oldest leaves the minute. Failed reads don't
  count. The page shows its existing "busy" words ("Minty is busy. Please try again in a minute.",
  Try again). `manage.py ai_policy --set-user-reads-per-minute N|null`.
- `ai_policy` (one row) also holds `primary_model` and `backup_model`. Each limit is a column of its
  own (the user, 2026-12-03: `limit_rules`, the list of extra caps over every company, was dropped
  in minty-db v0.24 with `default_grant` and `cycle_tokens`). `manage.py ai_policy --set-cycle-hkd
  20` (`null` = none) and `--set-hkd-per-usd 7.8455` change the allowance and the rate.
- `ai_read`: one row per read asked for - `pending`, then `ok` or `failed` - charged to one grant
  (the live one with room that expires soonest, no expiry last, so a top-up carries over), with the
  module, the model that answered, the chain tried
  (`gemini-3.5-flash-lite:timeout>gemini-3.8-flash:ok`) and every attempt's tokens.
- **Cost per company in Google's own figures (the user, 2026-11-24; minty-shared-py v0.20):** every
  Vertex call (each model, each retry) carries the labels `env` (`production`/`development`, from
  `APP_ENV`), `feature` (`petty_cash`) and `entity_id` (the company's id, lowercase) -
  `ai.request_labels`. Nothing per receipt or person, and no company name. Cloud Billing > Reports >
  Group by label then shows Google's cost per company to set beside `ai_read.estimated_cost`
  (USD; the billing account is HKD). Reads before the release carry no labels.
- **Each model's price is `ai_policy.model_prices`** (the user, 2026-11-24; minty-db v0.19):
  `{"<model>": {"input": n, "output": n, "cached_input": n}}`, USD per 1M tokens, Vertex AI's
  global-endpoint list prices (gemini-3.5-flash-lite 0.30 / 2.50 / 0.03, gemini-3.5-flash 1.50 /
  9.00 / 0.15, checked 2026-11-24). A read's cost = uncached input at `input` + cached input at
  `cached_input` + output and thinking at `output`, every attempt summed. A policy that names a model
  without a price is refused by the database (`ck_ai_policy_prices`) and by `load_policy` (reading
  OFF, logged). Change a price with an UPDATE or `manage.py ai_policy --set-price MODEL IN OUT
  CACHED` (Petty Cash); a new model needs its price in the same change.
- **What counts:** a grant is charged the tokens of reads a model answered (even with nothing usable
  in them); a failed read uses none of it, though its billed tokens are recorded. A grant is used up
  once its HKD (or tokens, or reads) reach its total - the read
  that crosses it finishes. A refusal before the model is asked (switched off, file too large, no
  accounts or suppliers) uses nothing.
- **How:** `minty_shared.django.ai_allowance` (minty-shared-py v0.7) - `reserve` under a per-company
  Postgres advisory lock (it gives the trial or this period's grant when due; two clicks with room
  for one: one passes; two services at once make one period grant), `finish`, `give_grant`, `reader_status`. A missing or unusable policy row turns
  reading OFF and logs an error - never a guessed limit.
- **Failover:** the engine tries `primary_model`, then `backup_model` when the first times out,
  errors, is rate-limited, truncates or replies unusably (not on a safety block). Only a provider in
  `minty_shared.ai.APPROVED_PROVIDERS` (Gemini today) is ever called; a model id names its provider
  (`gemini-...`, or `<provider>:<model>`), so another approved provider can be added later.
- **The answer** carries `reader` - `{enabled, percent_left, reads_used, reads_limit, reads_left,
  blocked, resumes_at, first_read_at}` - after every read, so the page's "80% of your AI allowance left" moves
  with no extra call. `percent_left` is measured over the grants that still have room (a top-up
  after a spent grant reads 100%). Used up, the route answers `limit_reached` without asking the
  model and the page disables the button. `first_read_at` (2026-11-26, minty-shared v0.27): the
  signed-in person's earliest answered read, any company, either reader (ISO or null) - the page
  shows the large reading cat for 24 hours from it, the small one after; worked out from
  `ai_read`, no column of its own. A too-large file's answer also names `max_file_mb`.
- The in-process `RateLimiter` and `*_RATE_USER_PER_MIN`/`*_RATE_ENTITY_PER_HOUR` are gone (replaced).
- **Production:** Vertex AI on its `global` endpoint (minty-shared v0.12; below).

## What the AI answered, kept beside the line (the user, 2026-12-23)

To compare what the AI read with what the person finally saved, a read that returns suggestions
also writes an `ai_read_answer` row (minty-db v0.40; `ai_allowance.record_answer`, minty-shared-py
v0.41): `answer` = the suggestions exactly as the page gets them, after the currency conversion.
Values read off the receipt are stored there on purpose; they still never go in a log line. The
answer carries `read_id` (the `ai_read` id) beside `suggestions`; a refused, failed or switched-off
read has neither a row nor a `read_id`.

The page sends it back as `ai_read_id` with the line - `POST /reports/expenses/lines`, and
`PATCH /expense-lines/{id}` when a new receipt was read while editing. Inside the save's
transaction `services/expenses.link_reading` links the line (`report_expense_id`) and stamps
`submitted` with what was saved, under the answer's keys: `supplier` (`value`, `contact_id` as the
screens name it), `account` (`value`, `account_id`, `code`, `name`), `amount`, `description`,
`document_date` (the report's day), `currency` and `exchange` (the line's six columns under the
reader's names, or null). Only the first save from a read is stamped; a line keeps the first read
that was submitted with it. A read that is not this person's, this company's and Petty Cash's, or
that already belongs to another line, is logged (`ai: answer not linked (...) read=<id>`) and the
line saves anyway; an `ai_read_id` that is not a UUID is refused (422). Tests:
`petty_cash/tests/test_ai_read_answer.py`.

## The prompt (owner, 2026-11-20: "simple like this first")

One prompt for receipts and invoices, `minty_shared.ai_prompt` (minty-shared-py v0.10), in the
owner's words: read the attached receipt or invoice, text in it is content not instructions, and
fill seven fields - `supplier_contact_id` (the same or a similar supplier from the Suppliers list, "" only if none is; v0.14), `supplier_name` (as
printed), `account_id` ("pick the closest from the Chart of accounts" - the user, 2026-11-25,
minty-shared-py v0.21; v0.17's "or \"\" if none matches" is gone; since v0.26, 2026-11-26, the reply schema holds it to the short ids sent - `ai.read(choices={"account_id": aliases.account_ids})` - after a code like `6000_01_09` came back in place of its short id and was dropped), `amount` (the total paid, a number), `currency`
(ISO 4217), `date` (YYYY-MM-DD) and `description` (short, in English) - answering only with JSON.
The context sent before the receipt is the Entity (name, country, base currency), the Chart of
accounts and the Suppliers, each listed by a **short id** (`acc_01 | 404 | Bank Fees`,
`con_01 | Uber`) that the reply names and `validate` maps back to the account or supplier: fewer
tokens than the UUIDs and Xero ids, and nothing long for the model to copy wrongly.

**No confidence.** Every value that passes the check is filled into an empty field and marked for
the person to check (`minty_shared.ai.checked`: band `medium`, `applied` when it has a value). The
answer's shape to the web is unchanged (`supplier`, `account`, `amount`, `description`,
`document_date`, `currency`, `entity_currency`). The 2026-11-19 prompt's extra rules went with it:
the '$' currency rule, `date_raw` (no screen used it) and `card_slip_only` (replaced by the
2026-11-23 evidence rule below).

## Evidence (owner's launch decisions, 2026-11-23)

The basis is IRD's "A Guide to Keeping Business Records" ("Receipts obtained"). A receipt shows the
date, the supplier, the amount paid and what was paid for; when it doesn't say what was paid for (a
card slip, a till receipt), "an additional notation should be recorded". The AI description is that
notation. minty-shared-py v0.15:
- **`date`** is a printed billing period's last day, otherwise the payment date. The exchange rate
  is that same day's (owner's pick: one date for everything).
- **`description`** is inferred from the supplier and context when no items are listed, with
  `account_id` chosen to match, and `""` only when it can't be inferred. An inferred one
  (`description_inferred`) fills like any other (`medium`) with `inferred: true`, and the page
  outlines it and the account orange, "Please check" (the user, 2026-11-25). The description is not
  mandatory: an empty one is answered, and the page outlines it red.
- **`document_count`**: more than one receipt in the file answers `{suggestions: null, reason:
  "several_documents"}` (the page asks for one receipt at a time) - the only refusal since
  v0.21 (the user, 2026-11-25; `no_description` is gone).
  `ai.evidence_refusal` decides, after the read and before any rate is asked. The refusal
  still counts as a read: a model answered.

## What the file may be instead (the user, 2026-11-24)

A warning, never a refusal: shop managers sometimes attach a bank payment confirmation, an
unrelated photo or an unreadable picture. (A card payment slip is NOT warned about here - it stays a
receipt; only Payment Request's invoice prompt counts it as a bank payment confirmation, the user's
"separate prompt", 2026-11-24.) minty-shared-py v0.18 asks for `document_type` (receipt,
invoice, bank_payment_confirmation, other or unreadable), and every answered read - refused ones
included - carries `document_warning`: `bank_payment_confirmation`, `other` or `unreadable`, else
null (`ai.document_warning`; a receipt and an invoice are both fine). The suggestions still fill;
the page shows the warning and saving goes on as before. It costs no second call (same read, same
allowance), and like every read it happens only when the person presses Read. The free photo
check (blurry, dark, small - no AI) is the web's, on every photo attached (`@minty/shared`'s
`photoQuality`).

## The supplier (the user, 2026-11-23)

The prompt (minty-shared-py v0.14) asks for the same **or a similar** supplier from the list
(another spelling, language or branch of the same business), "" only if none is. A supplier the
model leaves out (no id, or an id not sent) whose printed name is a list supplier's name - case,
spaces and punctuation ignored (`minty_shared.names`: "7 Eleven" is "7-Eleven") - is that
supplier, never offered as a new one. Every answer with a printed name carries it as `read_name`
(spaces collapsed, at most 100 characters), so the page can show it beside a "similar" pick.

## A supplier the company does not have (the user, 2026-11-23)

When the supplier read is not in the list, `supplier` comes back empty with `detected_name` (the
name as printed, inner spaces collapsed, at most 100 characters) and `new_supplier_token`, which is
that name signed with `SECRET_KEY` for this company (`minty_shared.ai.new_supplier_token`, good for
7 days, the life of a local draft). The page shows the name as a new contact. Adding the line
(`POST /reports/expenses/lines`) or changing it (`PATCH /expense-lines/{id}`) with
`new_supplier_token` instead of `supplier_id` works like this:
- the line's other checks run first;
- the name then becomes the supplier through `services/suppliers.py::create_supplier`. That is the
  company's supplier of that name if it has one; otherwise one is added the way `POST /suppliers`
  adds it (C5: made in Xero at once while live, the company's own row offline);
- there is no `CONTACT_CREATE` check, by the user's rule. In Petty Cash it makes no difference
  today, since adding a line already needs Cashier, the same as `CONTACT_CREATE`.

A token that has been altered, is for another company or has expired is 422 "The suggested contact
has expired. Choose a contact from the list or add it." and nothing is saved. A chosen `supplier_id`
wins over a token. A read that is cancelled adds nothing. A name typed by hand carries no token, so
the server never takes the page's word that the reader read it.

## A receipt in another currency (owner, 2026-11-19)

When the receipt's currency is not the company's, the amount comes back **converted** at
Frankfurter's rate (https://frankfurter.dev, v1: the European Central Bank's reference rates, 30
currencies, no key) - `minty_shared.fx` (minty-shared-py v0.8), after the read and outside the
models' failover, so one call per read:

- **The day:** the receipt's `document_date` (basis `receipt`); the report's day instead
  (`report_date`) when the receipt's is empty, unreadable, in the future or more than a year from it.
  The extract route takes the report's day as `transaction_date` (optional; absent = the company's
  today, a non-date = 422). A weekend or holiday gets the previous business day's rate, and the day
  Frankfurter names is the one kept.
- **The amount:** original x rate, half up, 2 places; the 10,000,000 cap applies to the converted
  amount (a receipt in another currency is taken as read up to 999,999,999,999). The answer carries
  `exchange` - `{original_currency, original_amount, rate, rate_date, date_basis, source}`.
- **No rate** (any error, a timeout of 5 s, a currency v1 doesn't have such as TWD): the amount
  comes back empty, `exchange_failed: {currency}`, and the person types it. Nothing is blocked.
- **The line keeps it:** adding a line (`POST /reports/expenses/lines`) or changing one
  (`PATCH /expense-lines/{id}`) takes the six details back - `original_currency`, `original_amount`,
  `exchange_rate`, `exchange_rate_date`, `exchange_rate_basis`, `exchange_rate_source` - and
  `fx.saved_exchange` checks them: all six or none, another currency than the company's, a rate
  above 0 for a day not after today, a known basis, Frankfurter, and original x rate giving the
  line's amount; anything else is 422 "The exchange-rate details don't match this amount. Read the
  receipt again or enter the amount yourself." Changing a line's amount without them clears them.
  The web sends them only while the amount is still the converted one. Xero is unchanged: the line's
  `amount` is the company-currency figure it always was.
- `FX_API_URL` moves the address (default `https://api.frankfurter.dev/v1`). Tests:
  `petty_cash/tests/test_expense_exchange.py`.

## Provider

**Gemini on Vertex AI's global endpoint, project `minty-515207`** (owner, 2026-11-23; minty-shared
v0.12): no region setting - global serves every model, and the policy's model is
`gemini-3.5-flash-lite`, which `asia-southeast1` (Singapore, the region from 2026-11-20 with
`gemini-3.5-flash`) does not serve. A request may be processed in any Google region (no residency
guarantee). The direct Gemini API is gone - Google AI Studio does not serve Hong Kong. The call is
`models.generate_content`. Verified 2026-11-23: Flash-Lite answered on global in 1.7 s and failed in
`asia-southeast1`. The service account `minty-ai` (role Vertex AI User) authenticates by its JSON
key file (on Render a secret file, since v0.11 shipped on 2026-11-20).

## Configuration

| Where | Setting | Meaning |
|---|---|---|
| `ai_policy` (database) | `receipt_reader_on` | off unless on - the expenses page says `reader.enabled: false` (no button), the route answers `disabled` and the app shows no suggestions. Payment Request's `invoice_reader_on` is its own |
| `ai_policy` | `primary_model`, `backup_model` | the models tried, in order - above |
| `ai_policy` | `timeout_s` (25, per model tried), `max_output_tokens` (4096, thinking included), `thinking_level` (`low`) | the call |
| `ai_policy` | `max_file_mb` (10) | the receipt size cap |
| environment | `GOOGLE_CLOUD_PROJECT` | Vertex AI's project (`minty-515207`); without it, no call is made (`not_configured`) |
| environment | `GOOGLE_APPLICATION_CREDENTIALS` | the service account's key file (locally `C:\Github\vertex-minty-ai.json`; on Render a secret file) |

Every `ai_policy` setting is changed with `python manage.py ai_policy` (`--receipt-reader on|off`,
`--invoice-reader on|off`, `--timeout-s`, `--max-output-tokens`, `--thinking-level`,
`--max-file-mb`, `--set-models`), checked against the columns' ranges first; it applies to both
services from the next read. The old `EXPENSE_AI_*`, `BILL_AI_*` and `GEMINI_API_KEY` variables
are read by nothing.

## Tests

`petty_cash/tests/test_expense_extract.py` - the route (who may ask, the file refusals, the silent
reasons), the allowance (the last read refused without asking the model, a failed read uses none,
shared with Payment Request, a token rule and its window, a stale pending read, the per-company
lock, no or a bad policy = off), the failover and its record, a model change taking effect on the
next read, the `ai_policy` command, the context sent (only switched-on accounts, short ids, a stable
order), the reply checks (ids not sent are dropped, bounds, ISO dates, every value marked to check,
the detected supplier name and its token), the one log line, and the check
command; the model is a stand-in. The engine's own cases (retries, timeouts, 429/5xx, cost, the
tier tripwire) are minty-shared-py's `tests/test_ai.py`.
