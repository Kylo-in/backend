# apps/billing/management/commands/backfill_invoices.py
"""
One-shot backfill of GST invoices for paid subscription charges whose
`subscription.charged` webhook never arrived (e.g. the live webhook wasn't
configured yet). Reuses the same replay core as the periodic sweep, so a
backfilled invoice is identical to what the webhook would have produced.

Usage:
    python manage.py backfill_invoices --dry-run        # preview, no writes
    python manage.py backfill_invoices                  # issue missing invoices
    python manage.py backfill_invoices --limit 50       # bound the batch

Idempotent: a charge that already has an Invoice (keyed by razorpay_payment_id)
is skipped, so this is safe to run repeatedly.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.billing.services.reconcile_service import DEFAULT_LIMIT, reconcile_all


class Command(BaseCommand):
    help = "Backfill missing GST invoices for paid subscription charges (replays from Razorpay)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Show what would be issued without writing anything.",
        )
        parser.add_argument(
            "--limit", type=int, default=DEFAULT_LIMIT,
            help=f"Max subscriptions to inspect (default {DEFAULT_LIMIT}).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        limit   = options["limit"]

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN — no invoices will be written.\n"))

        summary = reconcile_all(limit=limit, dry_run=dry_run)

        for item in summary["items"]:
            verb = "would issue" if dry_run else "issued"
            self.stdout.write(
                f"  {verb}: sub {item['subscription_id']} "
                f"payment {item['payment_id']} (₹{item['amount_paise'] / 100:.2f})"
            )

        style = self.style.SUCCESS if not summary["errors"] else self.style.ERROR
        self.stdout.write(style(
            "\nDone. checked={checked} skipped={skipped} "
            "reconciled={reconciled} errors={errors}".format(**summary)
        ))
        if summary["reconciled"] and not dry_run:
            self.stdout.write(
                "\nNote: invoices reconciled here means the live Razorpay webhook "
                "isn't delivering subscription.charged. Fix the webhook config so "
                "this stops being necessary."
            )
