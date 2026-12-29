"""Put the receipts Xero never got on published reports' expense transactions: the one-off repair for
publishes before 2026-12-24, when a receipt that did not reach Xero (a B2 read cut off, Xero's rate
limit) left its transaction without it while the report read published (Noodle Town, Pecorino SW,
Jeon Po Jardine's Bazaar, Seoul Noodles TST).

    python manage.py attach_missing_xero_receipts                         # list only: reads Xero, sends nothing
    python manage.py attach_missing_xero_receipts --since 2026-11-06      # reports of that day on
    python manage.py attach_missing_xero_receipts --entity <id> ...       # one company (repeatable)
    python manage.py attach_missing_xero_receipts --apply                 # attach them

Reports published before 2026-12-29 kept no Xero file id for a receipt, so the list asks Xero:
for each recorded expense transaction of a published report whose line has receipts, the files on
it (one call each, in the organisation's budget, waiting out Xero's limit). A transaction holding
fewer files than its line has receipts is listed (since 2026-12-29 every receipt of a line goes to
Xero, Payment Request's rule; before, only the first). ``--apply`` sends the line's receipts as a
publish does (``receipts.attach_receipts``: each in its own name slot, read from the bucket, a HEIC
made a JPEG; a file Xero already holds by name and size is kept, not sent again); the transaction
itself is never sent again and nothing is deleted. A company not connected to Xero, or whose token can't be
had, is skipped and named; a report recorded for another Xero organisation is left out. Ends in an
error when a receipt it tried, or a transaction it could not check, is still missing. Production
only on the owner's yes.
"""

from __future__ import annotations

import datetime
import logging
import uuid
from dataclasses import dataclass, field

from django.core.management.base import BaseCommand, CommandError
from minty_db.models import Entity, Report, ReportExpense
from minty_shared import ratelimit
from minty_shared.django import xero_gate

from core import xero_tokens
from petty_cash.xero import publish_record, receipts
from petty_cash.xero.steps import Run

logger = logging.getLogger(__name__)

#: Seconds the whole run may spend waiting for Xero (the organisation's budget included).
REPAIR_WAIT_BUDGET = 6 * 3600


def _receipts(n: int) -> str:
    return "1 receipt" if n == 1 else f"{n} receipts"


@dataclass
class _Missing:
    report: Report
    line: ReportExpense
    transaction_id: str
    receipts: int = 1  # the line's receipts
    held: int = 0  # the files Xero holds on its transaction


@dataclass
class _Company:
    entity: Entity
    run: Run | None = None
    missing: list[_Missing] = field(default_factory=list)
    unchecked: list[_Missing] = field(default_factory=list)  # Xero didn't say
    skipped: str = ""


class Command(BaseCommand):
    help = "List, or with --apply attach, the receipts Xero never got for published Petty Cash reports."

    def add_arguments(self, parser):
        parser.add_argument("--entity", action="append", default=[], help="a company's id (repeatable)")
        parser.add_argument("--since", help="only reports of this day (YYYY-MM-DD) or later")
        parser.add_argument("--apply", action="store_true", help="attach them; without it, list only")

    def handle(self, *args, **options):
        try:
            entity_ids = [str(uuid.UUID(e)) for e in options["entity"]]
        except ValueError:
            raise CommandError("--entity takes a company id (a UUID).") from None
        try:
            since = datetime.date.fromisoformat(options["since"]) if options["since"] else None
        except ValueError:
            raise CommandError("--since takes a day as YYYY-MM-DD.") from None
        try:
            # a repair of many companies waits as long as it takes (2026-12-29: 180 s in all ran out)
            with ratelimit.patient(budget=REPAIR_WAIT_BUDGET, longest=60):
                companies = self._companies(entity_ids, since)
                self._list(companies)
                todo = [c for c in companies if not c.skipped]
                count = sum(m.receipts - m.held for c in todo for m in c.missing)
                unchecked = sum(len(c.unchecked) for c in todo)
                self.stdout.write(f"\n{_receipts(count)} to attach.")
                if unchecked:
                    self.stdout.write(f"{unchecked} transaction(s) Xero didn't answer for (not checked).")
                if not options["apply"]:
                    self.stdout.write("Nothing was sent (list only). Add --apply to attach them.")
                    return
                self._apply(todo, unchecked)
        finally:
            xero_gate.close()

    def _companies(self, entity_ids: list[str], since) -> list[_Company]:
        reports = Report.objects.filter(status="published").order_by("entity_id", "transaction_date")
        if entity_ids:
            reports = reports.filter(entity_id__in=entity_ids)
        if since:
            reports = reports.filter(transaction_date__gte=since)
        by_entity: dict[str, list[Report]] = {}
        for report in reports:
            by_entity.setdefault(str(report.entity_id), []).append(report)
        entities = {str(e.id): e for e in Entity.objects.filter(id__in=list(by_entity))}
        companies = []
        for entity_id, company_reports in by_entity.items():
            company = _Company(entities[entity_id])
            candidates = self._candidates(company.entity, company_reports)
            if not candidates:
                continue
            companies.append(company)
            if company.entity.status != "connected" or not company.entity.xero_org_id:
                company.skipped = f"not connected to Xero ({_receipts(len(candidates))} not checked)"
                continue
            try:
                token = xero_tokens.xero_token(entity_id)
            except xero_tokens.XeroTokenUnavailable as unavailable:
                why = "its Xero connection needs reconnecting" if unavailable.reconnect else "no Xero token"
                company.skipped = f"{why} ({_receipts(len(candidates))} not checked)"
                continue
            company.run = Run(entity=company.entity, access_token=token.access_token,
                              org=str(token.xero_org_id or company.entity.xero_org_id), currency=None)
            for item in candidates:
                files = receipts._associations(company.run, item.transaction_id)
                if files is None:
                    company.unchecked.append(item)
                elif len(files) < item.receipts:
                    item.held = len(files)
                    company.missing.append(item)
        return [c for c in companies if c.skipped or c.missing or c.unchecked]

    def _candidates(self, entity: Entity, reports: list[Report]) -> list[_Missing]:
        """Each recorded expense transaction (this organisation's) whose line has receipts."""
        found = []
        for report in reports:
            record = publish_record.load_record(report.id, entity.xero_org_id)
            ids = publish_record.recorded_expense_ids(record)
            if not ids:
                continue
            for line in ReportExpense.objects.filter(report_id=report.id, id__in=list(ids)):
                count = len(receipts.receipts_of(line))
                if count:
                    found.append(_Missing(report, line, str(ids[str(line.id)]), receipts=count))
        return found

    def _list(self, companies: list[_Company]) -> None:
        for company in companies:
            head = f"{company.entity.name} ({company.entity.id})"
            if company.skipped:
                self.stdout.write(f"{head}: skipped, {company.skipped}")
                continue
            self.stdout.write(head)
            for item in company.missing:
                self.stdout.write(f"  {item.report.transaction_date}  {item.line.description or item.line.item}"
                                  f"  transaction {item.transaction_id}  ({item.held} of {item.receipts} in Xero)")
            for item in company.unchecked:
                self.stdout.write(f"  {item.report.transaction_date}  {item.line.description or item.line.item}"
                                  f"  transaction {item.transaction_id}  (Xero didn't answer)")

    def _apply(self, todo: list[_Company], unchecked: int) -> None:
        attached = 0
        problems: list[str] = []
        for company in todo:
            for item in company.missing:
                try:
                    outcome = receipts.attach_receipts(company.run, item.line, item.transaction_id, prune=False)
                    ok = outcome is not None and not outcome.failed
                except Exception:  # noqa: BLE001 - logged and counted; the next receipt still goes
                    logger.exception("attach_missing_xero_receipts: line %s failed", item.line.id)
                    ok = False
                if ok:
                    attached += item.receipts - item.held
                    logger.info("attach_missing_xero_receipts: line=%s transaction=%s attached",
                                item.line.id, item.transaction_id)
                else:
                    problems.append(f"{company.entity.name} {item.report.transaction_date} "
                                    f"{item.line.description or item.line.item}: not attached")
        self.stdout.write(f"{_receipts(attached)} now in Xero.")
        left = len(problems) + unchecked
        if left:
            for problem in problems:
                self.stdout.write(f"  {problem}")
            raise CommandError(f"{left} receipt(s) still not in Xero or not checked.")
