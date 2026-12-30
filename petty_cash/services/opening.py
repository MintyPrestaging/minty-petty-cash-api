"""The report wizard's Opening step - Flask's ``blueprints/report/services/opening.py``, ported.

Flask's rules, quirks included: the opening chains off the previous report WHATEVER its status
(its closing balance, else its counted cash); a FIRST report (nothing submitted before) opens at,
and is saved at, the onboarding balance and may not be dated before onboarding's start date; a
save on a draft does not recompute its closing balance; Save & Next moves an advanced draft back
to Sales. A new day goes one at a time after the last submitted report. "Today" is the entity's
(``days.today``; Hong Kong's for everyone until 2026-12-12).

The first report = the start date (the user, 2026-12-12): while nothing is submitted, a new report is
accepted ONLY for ``start_date`` (422 ``FIRST_DAY_ONLY`` for any other day - an old page or a direct
call included) and opens at ``opening_balance``; a start date after the entity's today opens that
day (409 ``opens_on``). With no start date (onboarding skipped it, or an entity reporting before
onboarding asked) today's rules stay: no report until the starting cash is set when there is none at
all (``OPENING_NOT_SET``), else any day up to today.

Two people starting the same day (owner's decisions doc R1, 2026-11-19): the first creates the report;
the second is refused with ``REPORT_STARTED`` and nothing of theirs is written - whether the report
was there when the save began (their page was read before it existed) or it lands between the
check and the insert (the ``report_entity_date_key`` unique key turns the insert away).

The starting cash (the user, 2026-11-26): onboarding may skip the opening balance, which then stays
NOT SET (``start_date`` and ``opening_balance`` NULL - never 0). A company with no report and nothing
set may not start a report (``OPENING_NOT_SET``); ``set_first_opening`` saves the date and the amount
first. Two people at once: the decision is made on the LOCKED settings row, so the second is told
what the first saved (``OpeningAlreadySet``) and overwrites nothing. The hub's Petty Cash Settings
(the user, 2026-12-11) overwrites both with ``update_opening`` until a report is SUBMITTED - its
opening has then been carried forward (``opening_carried``, 409). A draft alone (the user, 2026-12-12)
is removed, but only when the save says so (``remove_drafts``; else ``DraftsInTheWay``). Every change
writes ``pettycash_settings_history`` (who, when, old -> new; ``record_change``). The first report's
question (``set_first_opening``) still needs no report at all (``opening_locked``).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from minty_db.enums import ReportStatus
from minty_db.models import (
    EntityPettycashSettings,
    PettycashSettingsHistory,
    Report,
    XeroBankTransaction,
    XeroBankTransfer,
    XeroReportSync,
)

from petty_cash.days import today
from petty_cash.money import cents
from petty_cash.services.reports import (
    NOT_SENT,
    check_version,
    find_draft,
    first_report_defaults,
    future_date_error,
    last_submitted,
    live_drafts,
    log_history,
    mark_saved,
    previous_report,
    submitted_report_for,
    till_total,
    update_draft_progress,
)

NEGATIVE = "Hmm, it looks like your cash balance is negative. Could you fix that first?"
REPORT_STARTED = "A report for this date has already been started"
OPENING_NOT_SET = "Set your starting cash before your first report."
OPENING_SET = "The starting cash was just set by someone else."
OPENING_TOO_LATE = "Your first report has already started, so the starting cash can't be set here."
#: a new report before anything is submitted, on another day than the start date (422)
FIRST_DAY_ONLY = (
    "Your first report must be for your start date, {day}. "
    "To start from another day, change the start date in Settings."
)
#: the start date is after the entity's today (409, to the dashboard)
OPENS_ON = "Your first report opens on {day}, your start date."
#: Settings, once a report is submitted (409 REPORT_EXISTS)
OPENING_CARRIED = (
    "A report has already been submitted, so your opening balance has been carried forward. "
    "The start date and opening balance can't be changed any more."
)
#: Settings with a draft that a save would remove, sent without ``remove_drafts`` (409 DRAFT_EXISTS)
DRAFT_IN_THE_WAY = (
    "Your draft report for {day} was started from the current start date and opening balance. "
    "Saving removes it."
)


def long_day(day) -> str:
    """"3 Dec 2026" - the app's day format."""
    return f"{day.day} {day:%b %Y}"


class OpeningRefused(Exception):
    """A save the date rules refuse, with the sentence and where the app goes (``to``)."""

    def __init__(self, message: str, *, to: str = "dashboard", status: int = 409):
        super().__init__(message)
        self.message = message
        self.to = to
        self.status = status


class ReportStarted(Exception):
    """Someone else started the day's report first (R1): ``report`` is theirs."""

    def __init__(self, report: Report):
        super().__init__(REPORT_STARTED)
        self.message = REPORT_STARTED
        self.report = report


class OpeningAlreadySet(Exception):
    """Someone set the starting cash first: what they saved."""

    def __init__(self, start_date, opening_balance: Decimal):
        super().__init__(OPENING_SET)
        self.start_date = start_date
        self.opening_balance = opening_balance


class OpeningTooLate(Exception):
    """The company already has a report: the starting cash is the first report's, too late here."""


class OpeningCarried(Exception):
    """A report is submitted: its opening has been carried forward, nothing changes it."""


class DraftsInTheWay(Exception):
    """Only drafts exist and the save did not say to remove them: their days."""

    def __init__(self, days: list):
        super().__init__(DRAFT_IN_THE_WAY)
        self.days = days


def opening_not_set(entity_id) -> bool:
    """No start date and no report at all: the first report must ask for the starting cash. A
    company that already reports (older ones have no start date) is never asked."""
    if first_report_defaults(entity_id)[1] is not None:
        return False
    return not opening_locked(entity_id)


def record_change(entity_id, user, row: EntityPettycashSettings, start_date, opening_balance: Decimal) -> int:
    """One ``pettycash_settings_history`` row per field that changes (who, when, old -> new; the
    user, 2026-12-12) - the day as YYYY-MM-DD, the amount with two places, None = not set. How
    many changed."""
    old_day, old_amount = row.start_date, (cents(row.opening_balance) if row.opening_balance is not None else None)
    changes = []
    if old_day != start_date:
        changes.append(("start_date", old_day.isoformat() if old_day else None, start_date.isoformat()))
    if old_amount != opening_balance:
        changes.append(("opening_balance", str(old_amount) if old_amount is not None else None, str(opening_balance)))
    PettycashSettingsHistory.objects.bulk_create([
        PettycashSettingsHistory(entity_id=entity_id, user_id=user.id if user else None, field=field,
                                 old_value=old, new_value=new)
        for field, old, new in changes
    ])
    return len(changes)


@transaction.atomic
def set_first_opening(entity_id, start_date, opening_balance: Decimal, user=None) -> None:
    """Save the starting cash, once. The row is created if missing (``entity_id`` is its key, so two
    creates cannot both land), then locked: the check is made on what the lock sees."""
    EntityPettycashSettings.objects.get_or_create(entity_id=entity_id)
    row = EntityPettycashSettings.objects.select_for_update().get(entity_id=entity_id)
    if row.start_date is not None:
        raise OpeningAlreadySet(row.start_date, cents(row.opening_balance))
    if opening_locked(entity_id):
        raise OpeningTooLate()
    record_change(entity_id, user, row, start_date, opening_balance)
    row.opening_balance = opening_balance
    row.start_date = start_date
    row.opening_skipped_at = None
    row.save(update_fields=["opening_balance", "start_date", "opening_skipped_at"])


def opening_locked(entity_id) -> bool:
    """The company has a report - ANY status, a draft too: the first report's question
    (``set_first_opening``) is too late then."""
    return Report.objects.filter(entity_id=entity_id).exists()


def opening_carried(entity_id) -> bool:
    """A report beyond a draft exists - submitted, published, anything not a draft (the user,
    2026-12-12): the opening balance has been carried forward, so Settings may not change it. A draft
    that was in Xero (a published report reopened: its publish record or a Xero entry is kept) counts
    too - removing it would leave its entries in Xero (the user, 2026-12-30: refuse the change)."""
    reports = Report.objects.filter(entity_id=entity_id)
    if reports.exclude(status=ReportStatus.DRAFT).exists():
        return True
    drafts = reports.values("id")
    return (XeroReportSync.objects.filter(report_id__in=drafts).exists()
            or XeroBankTransfer.objects.filter(sync_report_id__in=drafts).exists()
            or XeroBankTransaction.objects.filter(sync_report_id__in=drafts).exists())


def draft_days(entity_id) -> list:
    """The days of the entity's drafts, oldest first."""
    return list(Report.objects.filter(entity_id=entity_id, status=ReportStatus.DRAFT)
                .order_by("transaction_date").values_list("transaction_date", flat=True))


@transaction.atomic
def update_opening(entity_id, start_date, opening_balance: Decimal, user=None, *, remove_drafts=False) -> list:
    """The hub's Petty Cash Settings save (the user, 2026-12-11): overwrites the start date and
    opening balance until a report is submitted (``OpeningCarried``). Decided on the LOCKED settings
    row, as ``set_first_opening``. A change while only drafts exist (the user, 2026-12-12) removes
    them - they opened from the old values - when ``remove_drafts`` says the person confirmed it,
    else ``DraftsInTheWay``. Nothing changed writes nothing and removes nothing. The removed
    drafts' days."""
    EntityPettycashSettings.objects.get_or_create(entity_id=entity_id)
    row = EntityPettycashSettings.objects.select_for_update().get(entity_id=entity_id)
    if opening_carried(entity_id):
        raise OpeningCarried()
    old_amount = cents(row.opening_balance) if row.opening_balance is not None else None
    if row.start_date == start_date and old_amount == opening_balance:
        return []
    drafts = list(Report.objects.filter(entity_id=entity_id, status=ReportStatus.DRAFT).order_by("-transaction_date"))
    if drafts and not remove_drafts:
        raise DraftsInTheWay(sorted(d.transaction_date for d in drafts))
    if drafts:
        from petty_cash.services.report_actions import (
            remove_draft,  # it imports reports, as this does
        )

        for draft in drafts:
            remove_draft(draft)
    record_change(entity_id, user, row, start_date, opening_balance)
    row.opening_balance = opening_balance
    row.start_date = start_date
    row.opening_skipped_at = None
    row.save(update_fields=["opening_balance", "start_date", "opening_skipped_at"])
    return sorted(d.transaction_date for d in drafts)


def first_day_problem(entity_id, day) -> str | None:
    """The first report (nothing submitted yet) is for the start date and no other day (the user,
    2026-12-12) - 422 for the caller. None when the entity has a submitted report, no start date,
    or ``day`` is it."""
    if last_submitted(entity_id) is not None:
        return None
    start = first_report_defaults(entity_id)[1]
    if start is None or day == start:
        return None
    return FIRST_DAY_ONLY.format(day=long_day(start))


def first_report_date_error(day, today_, entity_id) -> str | None:
    """Before any submitted report: on the start date, which must have come (``OPENS_ON``); with no
    start date, any day up to today (today's rule for entities onboarding never asked)."""
    start = first_report_defaults(entity_id)[1]
    if start is not None:
        if day != start:
            return FIRST_DAY_ONLY.format(day=long_day(start))
        if start > today_:
            return OPENS_ON.format(day=long_day(start))
        return None
    return future_date_error(day, today_)


def _sequence_error(entity_id, day, today_) -> str | None:
    """After a submitted report only the next day; before any, the first-report rule."""
    last = last_submitted(entity_id)
    if last is not None:
        expected = last.transaction_date + timedelta(days=1)
        if expected > today_:
            return f"Transaction date cannot be in the future. You can only create reports for dates up to {today_:%d %b %Y}."
        if day != expected:
            return (
                f"Reports go one day at a time - this one needs to be {expected}, "
                f"the day after your last submitted report ({last.transaction_date})."
            )
        return None
    return first_report_date_error(day, today_, entity_id)


def new_report_date_problem(entity_id, day) -> str | None:
    """The date rules a new day's report must pass (after ``first_day_problem``'s 422). The
    sentence to show, or None."""
    today_ = today(entity_id)
    if last_submitted(entity_id) is None:
        return first_report_date_error(day, today_, entity_id)
    return future_date_error(day, today_) or _sequence_error(entity_id, day, today_)


def first_report_opening(entity_id, day) -> Decimal | None:
    """The onboarding balance when ``day``'s report is the company's FIRST (onboarding gave a start
    date and nothing is dated before ``day``), else None - read on the server, never trusted."""
    opening, start = first_report_defaults(entity_id)
    if start and not Report.objects.filter(entity_id=entity_id, transaction_date__lt=day).exists():
        return opening
    return None


def _closing(report) -> Decimal:
    return cents(report.closing_balance) if report and report.closing_balance is not None else Decimal("0.00")


def _safebox(report) -> Decimal:
    return cents(report.safe_box_balance) if report and report.safe_box_balance is not None else Decimal("0.00")


def opening_state(entity_id, selected_date) -> dict:
    """What the Opening page shows for a day: the day's draft when there is one, else what the day
    opens from. With no ``selected_date`` the latest LIVE draft of the last 7 days stands in (a
    stale one, dated before the last submitted day, never does)."""
    draft = find_draft(entity_id, selected_date) if selected_date else None
    if draft is None and not selected_date:
        draft = (
            live_drafts(entity_id)
            .filter(transaction_date__gte=today(entity_id) - timedelta(days=7))
            .order_by("-transaction_date")
            .first()
        )

    if draft is not None:
        yesterday = previous_report(entity_id, draft.transaction_date)
        withdrawal = draft.cash_addition_type or "personal"
        return {
            "draft": draft,
            "opening_balance": cents(draft.opening_balance),
            "yesterday_closing_balance": _closing(yesterday),
            "safebox_balance": _safebox(yesterday),
            "cash_addition": cents(draft.cash_addition),
            "withdrawal": withdrawal,
            "next_transaction_date": draft.transaction_date,
        }

    if selected_date:
        last = last_submitted(entity_id, before=selected_date)
        previous = previous_report(entity_id, selected_date)
    else:
        last = previous = Report.objects.filter(entity_id=entity_id).order_by("-transaction_date").first()

    if previous is not None:
        if previous.closing_balance is not None:
            opening = cents(previous.closing_balance)
        else:
            counted = till_total(previous)
            opening = counted if counted is not None else Decimal("0.00")
    else:
        opening = first_report_defaults(entity_id)[0]

    if selected_date:
        next_day = selected_date
    else:
        next_day = (last.transaction_date + timedelta(days=1)) if last else first_report_defaults(entity_id)[1]

    is_first = last is None
    return {
        "draft": None,
        "opening_balance": opening,
        # A first report shows (and saves) the opening worked out above - the onboarding one.
        "yesterday_closing_balance": (
            cents(last.closing_balance)
            if last is not None and last.closing_balance is not None
            else (opening if is_first else Decimal("0.00"))
        ),
        "safebox_balance": _safebox(last),
        "cash_addition": Decimal("0.00"),
        "withdrawal": "personal",
        "next_transaction_date": next_day,
    }


def starting_cash_balance(state: dict) -> Decimal:
    """The "Starting Cash Balance" - and what is saved as the opening balance: yesterday's closing
    when there is one, else the draft's own opening, else 0."""
    draft = state["draft"]
    return state["yesterday_closing_balance"] or (
        cents(draft.opening_balance) if draft is not None and draft.opening_balance else Decimal("0.00")
    )


def _history_number(value: Decimal) -> str:
    """Flask wrote these amounts as Python floats ("1000.0") in the history line."""
    return str(float(value))


@transaction.atomic
def save_opening(entity_id, user, day, opening_balance: Decimal, cash_addition: Decimal, withdrawal,
                 action_type: str, opened=NOT_SENT) -> Report:
    """Write the Opening step onto the day's draft, creating it (after the date rules) when there
    is none. ``opened`` is the ``edit_version`` the page was read at - None when the day had no
    report then. Raises ``OpeningRefused``, ``ReportStarted`` (R1) and ``StepAlreadySaved`` (R2).
    One transaction, history included."""
    opening_balance, cash_addition = cents(opening_balance), cents(cash_addition)
    adjusted = opening_balance + cash_addition
    draft = find_draft(entity_id, day)
    created = draft is None
    if draft is not None:
        if opened is None:
            raise ReportStarted(draft)
        draft = Report.objects.select_for_update().get(id=draft.id)
        check_version(draft, opened, user)
        draft.created_by = user.id  # Flask's ``uploaded_by = username``: the last editor
        draft.opening_balance = opening_balance
        draft.cash_addition = cash_addition
        draft.adjusted_opening_balance = adjusted
        draft.next_transaction_date = day + timedelta(days=1)
    else:
        if submitted_report_for(entity_id, day):
            raise OpeningRefused(f"A report for {day} already exists. Please delete it first.")
        wrong_day = first_day_problem(entity_id, day)
        if wrong_day:
            raise OpeningRefused(wrong_day, status=422)
        problem = _sequence_error(entity_id, day, today(entity_id))
        if problem:
            raise OpeningRefused(problem)
        # Every Python-side default Flask's Report(...) applied, spelled out (rule 0).
        draft = Report(
            entity_id=entity_id,
            transaction_date=day,
            next_transaction_date=day + timedelta(days=1),
            status=ReportStatus.DRAFT,
            opening_balance=opening_balance,
            cash_addition=cash_addition,
            adjusted_opening_balance=adjusted,
            cashsale_total=Decimal("0.00"),
            nocashsale_total=Decimal("0.00"),
            total_sales=Decimal("0.00"),
            expense_total=Decimal("0.00"),
            bank_deposit=Decimal("0.00"),
            discrepancy_amount=Decimal("0.00"),
            xero_integrated=False,
            closing_balance=adjusted,
            current_section="opening",
            completed_sections=[],
            created_by=user.id,
            cash_addition_type=withdrawal,
            edit_version=0,
        )
    if withdrawal:
        draft.cash_addition_type = withdrawal
    update_draft_progress(draft, action_type, "opening", "sales")
    mark_saved(draft, user)
    if created:
        try:
            with transaction.atomic():
                draft.save()
        except IntegrityError:
            # Someone else's report for the day landed after the check (report_entity_date_key).
            theirs = Report.objects.filter(entity_id=entity_id, transaction_date=day).first()
            if theirs is None:
                raise
            raise ReportStarted(theirs) from None
    else:
        draft.save()
    log_history(
        draft,
        user,
        action="created" if created else "updated",
        field_changed="opening_entry",
        old_value="None" if created else "previous_opening_state",
        new_value=(
            f"Opening: {_history_number(opening_balance)}, Addition: {_history_number(cash_addition)}, "
            f"Adjusted: {_history_number(adjusted)}"
        ),
    )
    return draft
