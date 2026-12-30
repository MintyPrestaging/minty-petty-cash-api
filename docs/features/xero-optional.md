# A company keeping its books in Minty (Xero optional)

Since 2026-11-10 a company can use Minty with no Xero at all: it chooses _Use Minty independently_ in
onboarding's Accounting Setup (minty-onboarding-api `docs/features/wizard-api.md`), which stores
`entities.setup_mode = 'minty'` (minty-db v0.5's EXPAND; the design is Minty's
`docs/modernisation/xero_optional_database.md`). It made its own accounts there, written for this
API's readers too: `account_info` with its old `xero_code`/`type`/`status`, an expense account ticked
in `entity_account_xero`. The rule here is `xero_settings.minty_on_its_own(entity_id)`: `setup_mode`
is `minty` and there is no Xero organisation. A company that connects Xero later follows Xero's rules
again.

| Where | What changes for such a company |
|---|---|
| Setup Required (`GET /home`, `xero_settings.missing_slots`) | Only the five accounts daily closing uses, named as onboarding's step 4.5 names them: _Petty cash_, _Bank you deposit into_, _Cash sales_, _Paid personally_, _Cash difference_. The three Xero contacts are not asked for, and the discrepancy bank follows the petty cash account. Onboarding lets a company go live with one missing; this is where it is asked again, before the first closing |
| Accounts and suppliers on the expense screens (`GET /reports/expenses`, the report page's options, the receipt reader, the line saves and edits) | Each is named by `expenses.public_id`: its Xero id, or its own id when it is Minty's alone. `find_account` / `find_supplier` take either. Several accounts may share one Xero account (the owner, 2026-12-09; minty-db v0.28): the pickers (`picker_accounts`) offer each Xero account once - never one archived in Xero (its `account_info.status`, or the organisation's copy in `xero_account`; 2026-12-25, TESTING: it stayed offered until a sync), in code order as Petty Cash Settings, those with no code last A to Z - a new line takes the group's main (the oldest), and an edit naming the line's own Xero account keeps its account (`find_account(..., keep_id=)`). Petty Cash Settings does the same: each Xero account once in the lists (`_minty_options` `rows`), a saved slot kept on its own account, each code once in the ticks (ticked when any account on it is) |
| `POST /suppliers` | Kept in Minty (`xero_contact_sync` with no Xero id, `source = 'user'`), with no Xero call. A name the company already has, ignoring case, spaces and symbols, is that supplier, not a second one (answered `how: found`) |
| `POST /reports/{id}/publish` | 409 _This entity keeps its books in Minty and isn't connected to Xero, so there's nowhere to publish to._ - before any Xero call |

**The publish writes what it sent** (`publish._snapshot`, on every completed publish, for every
company): each expense line's `published_account_code` / `published_account_name` and
`published_contact_name` - the record of what went to Xero, never shown. No sync or later code
change rewrites them - only the next publish. The screens, the share link, the close page, the CSV and
a new publish's labels and descriptions show each line's account and supplier as the chart has them
now (the owner's decisions doc A5, 2026-11-19; the user's rule, 2026-11-24, `services/chart_view.py`):
a merged account or contact shows the one kept, and `item` in every payload is the account's name
now - the saved `item` only for a line with no account. A line whose account is gone shows no code
or name in the CSV.

Tests: `petty_cash/tests/test_minty_on_its_own.py` (both passes).

**Petty Cash Settings** (`GET/PUT /settings/xero*`, `xero_cards`): for such a company the read says
`minty: true` (and `live: false`), the mapping is its five accounts from its own active ones
(`minty_read`, named by `public_id`, each list filtered by Xero's type rules as for a Xero
company), and Xero is never asked. Saving (`minty_save`) writes the five and the discrepancy bank
(it follows the petty cash account); the account codes save as they do for a Xero company.
minty-petty-cash-web draws the same cards for it, titled _Account mapping_, with no contacts and no
"from Xero". So Setup Required's link now leads somewhere that can fix it.

**A disconnected company keeps its organisation** (2026-11-10, minty-accounts-api's disconnect). The
Xero actions here already go by `status` (publish, the Xero cards' `is_live`, a supplier at Xero
answers "reconnect"); Settings' `xero_connected` now does too (`bool(xero_org_id) and status !=
'disconnected'`). Its kept accounts and mapping keep daily closing working. A supplier linked to an existing
Xero contact - at "+ Add" while live (C5) or at publish (C1) - takes Xero's name and its bills follow
(`xero/contacts.take_xero_name`; the user, 2026-11-27). A supplier it adds is kept
in Minty and marked (`minty_changed_at`; the user, 2026-11-27: disconnected = Minty-only), so the
reconnect's matching asks about it (accounts-api `needs_matching`). An account or supplier archived in
Settings is out of the pickers (its `entity_account_xero` tick off; `suppliers` reads active rows only)
and stays on old lines - the web sends an edit's account and supplier only when they change.

**A company that banks all its sales** (onboarding 4.2's "We bank all sales",
`entities.uses_sales_cash = false`; owner's brief, 2026-11-10): its Cash method is off, so it never
records cash sales and the publish's cash-sales step never runs. `xero_settings.missing_slots`
leaves out the cash-sale account and contact (Setup Required, the dashboard and the publish gate),
and Petty Cash Settings marks both `optional` in the mapping (`xero_cards._optional`) and saves
without them, clearing them when empty. Adding Cash Sales back later is a Settings change still to
come.

## Connecting Xero later (Settings Phase 2, 2026-11-11)

A Minty company that signs in to Xero is matched first (minty-accounts-api `xero/services/matching.py`):
until Finish it keeps `setup_mode` `minty` with an organisation recorded, and publishing is refused
before any Xero call ("Finish matching your accounts to Xero first (Settings, under Integration), then
publish."). Once Xero is connected and matched, any report can be published, however old (owner,
2026-11-18: the "from before Xero was connected" cut-off is gone).

**Phase 3 of the matching (owner, 2026-11-12).** The same refusal holds every publish while
`entities.xero_matching` is `first`, `new_accounts` or `new_org`; a change of the matches (`change`)
doesn't hold it. Then a stale match is refused, one sentence an account, before anything is sent: an
account the report uses with no Xero id, or one the current organisation's copies (`xero_account`) don't
hold - "Rent (469) isn't matched to your Xero organisation. Match it in Settings, under Integration,
then publish again." - or one Xero archived - "Rent (469) is archived in Xero. Restore it in Xero or
choose another account, then publish again." Before that refusal Petty Cash asks Xero about each such
account (`GET /Accounts/{id}`): one restored in Xero since the last sync publishes, and its copy and
`account_info` read ACTIVE again (2026-11-18; the copies change only when Settings syncs). If Xero
can't be asked, the stored status answers. A company with no copies at all isn't held (older data).
Suppliers aren't held: the publish re-creates (Petty Cash) or re-publishes into the current
organisation (Payment Request) as before. Checked on production's data (local `postgres`, 2026-11-12):
4 companies have an unpublished record on an account Xero archived; no other publish changes.

**Minty's books until Finish (2026-11-11).** `minty_on_its_own` is `setup_mode = 'minty'` alone: an
organisation recorded mid-matching no longer makes the company a Xero company here (it did, and
Petty Cash Settings drew empty Xero pickers while the company was wrongly marked connected).
Matching's Finish sets `setup_mode = 'xero'`.
An archived account is no account code to offer or tick (`xero_cards.account_codes` / its save):
one onboarding archived and re-added under the same code was listed twice.
