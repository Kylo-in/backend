"""
Permanently delete chatbots that have been soft-deleted longer than the
retention window. Mirrors the Celery beat task of the same name so operators
can run it (or preview it) by hand.

Usage::

    # Preview — list what would be purged, delete nothing.
    python manage.py purge_soft_deleted_chatbots --dry-run

    # Use a custom window instead of settings.SOFT_DELETE_RETENTION_DAYS.
    python manage.py purge_soft_deleted_chatbots --days 7 --dry-run

    # Actually purge using the configured retention window.
    python manage.py purge_soft_deleted_chatbots
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.chatbots.models import Chatbot
from apps.chatbots.tasks import hard_delete_chatbot, purge_soft_deleted_chatbots


class Command(BaseCommand):
    help = "Hard-delete chatbots soft-deleted past the retention window."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days", type=int, default=None,
            help="Override retention window (default: "
                 "settings.SOFT_DELETE_RETENTION_DAYS).",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="List what would be purged without deleting anything.",
        )

    def handle(self, *args, **opts):
        days = (
            opts["days"]
            if opts["days"] is not None
            else getattr(settings, "SOFT_DELETE_RETENTION_DAYS", 30)
        )
        cutoff = timezone.now() - timedelta(days=days)

        if opts["dry_run"]:
            qs = Chatbot.objects.filter(
                is_deleted=True, deleted_at__isnull=False, deleted_at__lt=cutoff,
            ).order_by("deleted_at")
            self.stdout.write(self.style.NOTICE(
                f"[dry-run] {qs.count()} chatbot(s) soft-deleted before "
                f"{cutoff.isoformat()} (>{days}d) would be purged:"
            ))
            for bot in qs:
                self.stdout.write(
                    f"  • {bot.id}  {bot.name!r}  user={bot.user_id}  "
                    f"deleted_at={bot.deleted_at}"
                )
            if not qs.exists():
                self.stdout.write(self.style.SUCCESS("Nothing to purge."))
            return

        result = purge_soft_deleted_chatbots(older_than_days=days)
        self.stdout.write(self.style.SUCCESS(
            f"Purged {result['purged']} chatbot(s) "
            f"(cutoff {result['cutoff']}, retention {result['retention_days']}d)."
        ))
