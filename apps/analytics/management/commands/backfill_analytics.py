# apps/analytics/management/commands/backfill_analytics.py
#
# Usage:
#   python manage.py backfill_analytics                 # last 90 days
#   python manage.py backfill_analytics --days 30
#   python manage.py backfill_analytics --start 2026-01-01 --end 2026-05-01
#
# Recomputes DailyStats from the underlying Conversation + Message tables.
# Safe to run on a live system — uses update_or_create per (user, bot, day).

from __future__ import annotations

from datetime import date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.analytics.tasks import recompute_daily_stats


def _parse(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


class Command(BaseCommand):
    help = "Recompute analytics DailyStats from raw Message/Conversation rows."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90,
                            help="How many days back from today to recompute (default 90).")
        parser.add_argument("--start", type=str,
                            help="Inclusive start date YYYY-MM-DD (overrides --days).")
        parser.add_argument("--end", type=str,
                            help="Inclusive end date YYYY-MM-DD (defaults to today).")

    def handle(self, *args, **opts):
        today = timezone.localdate()

        if opts["start"]:
            try:
                start = _parse(opts["start"])
            except ValueError:
                raise CommandError("--start must be YYYY-MM-DD")
            end = _parse(opts["end"]) if opts["end"] else today
        else:
            end   = today
            start = today - timedelta(days=opts["days"])

        if end < start:
            start, end = end, start

        days = (end - start).days + 1
        self.stdout.write(f"Recomputing analytics for {days} day(s): {start} → {end}")

        current = start
        while current <= end:
            result = recompute_daily_stats(str(current))
            self.stdout.write(f"  {current}: {result['chatbots']} bots")
            current += timedelta(days=1)

        self.stdout.write(self.style.SUCCESS(f"Done — {days} day(s) backfilled."))
