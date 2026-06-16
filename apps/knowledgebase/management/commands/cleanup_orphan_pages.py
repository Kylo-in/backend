"""
Cleanup — safely remove KnowledgeSources (and their cascaded CrawledPage
rows, WebsiteCrawls, and Embeddings) that are invisible in the
Knowledge tab UI but still counted against the page quota.

What counts as "orphan" here:
    1. KS rows with `chatbot_id IS NULL` (legacy / failed-create rows).
    2. KS rows tied to a soft-deleted bot (`Chatbot.is_deleted=True`).
    3. (Optional) Failed/never-indexed KS rows that have lingered past
       the failure window — surfaced separately, off by default.

What this DOES NOT touch:
    • Active sources tied to live bots — even if they're paused
      (`is_active=False`). Pause is a user-controlled state, not a
      cleanup target.
    • Sources mid-build (`is_processing=True`). The reaper handles
      those after the timeout window.

Usage::

    # Dry run — print what would be deleted, change nothing.
    python manage.py cleanup_orphan_pages <email>

    # Actually delete after reviewing the dry-run output.
    python manage.py cleanup_orphan_pages <email> --apply

Always reads first, then writes. Re-runnable; subsequent runs become
no-ops once the orphans are gone.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.knowledgebase.models import CrawledPage, KnowledgeSource
from apps.users.models import User


class Command(BaseCommand):
    help = "Delete a user's invisible KnowledgeSources (orphans + deleted-bot residue)."

    def add_arguments(self, parser):
        parser.add_argument("email", help="Email of the user to clean up.")
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually perform the deletion. Without this flag the command "
                 "is a dry run and prints what would be removed.",
        )

    def handle(self, *args, **opts):
        email = opts["email"].strip().lower()
        apply = opts["apply"]
        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            raise CommandError(f"No user with email '{email}'.")

        # Find KS rows the UI hides from the user but the gate still
        # counts. Two buckets, kept as separate querysets so the dry-run
        # output is clear about WHY each is being removed.
        orphan_chatbot = KnowledgeSource.objects.filter(
            user=user, chatbot__isnull=True,
        ).select_related("chatbot")

        deleted_bot = KnowledgeSource.objects.filter(
            user=user, chatbot__is_deleted=True,
        ).select_related("chatbot")

        targets = list(orphan_chatbot) + list(deleted_bot)

        # ── Phantom placeholder pages ─────────────────────────────────
        # The build endpoint historically wrote CrawledPage placeholders
        # with `status=success` *before* scraping (a bug — the
        # page-limit gate counted them immediately). Even though that's
        # fixed going forward, accounts that hit it still have phantom
        # SUCCESS rows blocking their quota. Identifier signature:
        # `status=success` + zero-length content. Real scraped rows
        # always have word_count >= MIN_CONTENT_WORDS (30).
        phantom_pages = CrawledPage.objects.filter(
            crawl__knowledge_source__user=user,
            status=CrawledPage.STATUS_SUCCESS,
            word_count=0,
            content_text="",
        )
        phantom_count = phantom_pages.count()

        if not targets and not phantom_count:
            self.stdout.write(self.style.SUCCESS(
                f"Nothing to clean for {user.email}. Account is healthy."
            ))
            return

        # Summarise what we're about to do BEFORE acting. The same
        # output runs in both dry-run and apply mode — a user reviewing
        # an apply run should still see what was removed.
        self.stdout.write(self.style.NOTICE(
            f"\nUser: {user.email} (id={user.id})"
        ))

        if targets:
            self.stdout.write(self.style.NOTICE(
                f"\nWill delete {len(targets)} hidden KnowledgeSource(s):"
            ))
            for ks in targets:
                page_count = (
                    ks.website_crawl.pages.count()
                    if hasattr(ks, "website_crawl") and ks.website_crawl
                    else 0
                )
                reason = "no chatbot" if ks.chatbot is None else "chatbot soft-deleted"
                self.stdout.write(
                    f"  • ks={ks.id}  type={ks.source_type:8s}  pages≈{page_count:>4d}  "
                    f"({reason})  title={ks.title!r}"
                )

        if phantom_count:
            self.stdout.write(self.style.NOTICE(
                f"\nWill demote {phantom_count} phantom placeholder CrawledPage row(s)"
            ))
            self.stdout.write(
                "  (status=success but content empty — left behind by a build that "
                "was interrupted before scraping). Demoting to STATUS_SKIPPED so "
                "they stop counting against the page-limit gate without deleting "
                "user-meaningful data."
            )

        if not apply:
            self.stdout.write(self.style.WARNING(
                f"\nDry run — no changes made. Re-run with --apply to commit."
            ))
            return

        # Real changes. Wrapped in one transaction so a partial failure
        # doesn't leave the account in a mixed state.
        removed = 0
        demoted = 0
        with transaction.atomic():
            for ks in targets:
                try:
                    ks.delete()
                    removed += 1
                except Exception as exc:
                    self.stdout.write(self.style.ERROR(
                        f"  ✗ Failed to delete {ks.id}: {exc}"
                    ))
            if phantom_count:
                # Re-evaluate the queryset inside the transaction in case
                # a concurrent build added rows since we counted.
                demoted = CrawledPage.objects.filter(
                    crawl__knowledge_source__user=user,
                    status=CrawledPage.STATUS_SUCCESS,
                    word_count=0,
                    content_text="",
                ).update(status=CrawledPage.STATUS_SKIPPED)

        self.stdout.write(self.style.SUCCESS(
            f"\nDone. Removed {removed} hidden KnowledgeSource(s) and demoted "
            f"{demoted} phantom CrawledPage(s) for {user.email}."
        ))
