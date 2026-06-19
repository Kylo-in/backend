# apps/knowledgebase/management/commands/purge_failed_build_data.py
"""
Purge leftover crawl artifacts from failed / partial website builds so the
user can re-crawl from a clean slate.

A build that crashed mid-pipeline (the classic case: the `sync_to_async`
NameError at the KB-character gate, or a Postgres recovery during embed)
leaves behind:
  • a WebsiteCrawl row marked COMPLETED with success-looking page counts,
  • CrawledPage rows with status=success but is_embedded=False,
  • possibly a partial set of Embedding rows.

Those rows make the source *look* indexed in the UI, count against the
plan's page quota (check_pages_limit), and can collide with a fresh crawl's
get_or_create. This command deletes the WebsiteCrawl (which cascades to
CrawledPage and the page-linked Embeddings) plus any remaining
KnowledgeSource-scoped Embedding rows, leaving the KnowledgeSource itself
intact so the user's selection/config survives and a re-crawl starts fresh.

SAFETY — by default this only touches website sources that are NOT currently
indexed and NOT processing (i.e. failed/abandoned builds). Use the filters to
scope further, and always preview with --dry-run first.

Usage:
    python manage.py purge_failed_build_data --dry-run
    python manage.py purge_failed_build_data --url kylo.in
    python manage.py purge_failed_build_data --ks-id <uuid>
    python manage.py purge_failed_build_data --email user@example.com
    python manage.py purge_failed_build_data --include-indexed   # also reset COMPLETED-but-broken crawls
    python manage.py purge_failed_build_data --delete-source     # remove the KnowledgeSource too
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.knowledgebase.models import (
    CrawledPage,
    Embedding,
    KnowledgeSource,
    WebsiteCrawl,
)


class Command(BaseCommand):
    help = "Purge leftover crawl/page/embedding rows from failed website builds."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Preview what would be deleted without touching the DB.")
        parser.add_argument("--ks-id", default=None,
                            help="Restrict to a single KnowledgeSource (UUID).")
        parser.add_argument("--url", default=None,
                            help="Restrict to crawls whose base_url OR any page url contains this substring.")
        parser.add_argument("--email", default=None,
                            help="Restrict to one user's sources (by account email).")
        parser.add_argument("--include-indexed", action="store_true",
                            help="Also reset sources marked is_indexed=True (use when a 'completed' "
                                 "crawl is actually broken and you want to force a clean re-crawl).")
        parser.add_argument("--delete-source", action="store_true",
                            help="Delete the KnowledgeSource row as well (cascades everything). "
                                 "By default the source is kept so config/selection survives.")

    def handle(self, *args, **opts):
        dry_run         = opts["dry_run"]
        include_indexed = opts["include_indexed"]
        delete_source   = opts["delete_source"]

        # ── Build the target queryset ─────────────────────────────────────
        qs = KnowledgeSource.objects.filter(
            source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
            is_processing=False,          # never touch an in-flight build
        )
        if not include_indexed:
            qs = qs.filter(is_indexed=False)

        if opts["ks_id"]:
            qs = qs.filter(id=opts["ks_id"])
        if opts["email"]:
            qs = qs.filter(user__email__iexact=opts["email"])
        if opts["url"]:
            term = opts["url"]
            crawl_ks_ids = set(
                WebsiteCrawl.objects.filter(base_url__icontains=term)
                .values_list("knowledge_source_id", flat=True)
            )
            page_ks_ids = set(
                CrawledPage.objects.filter(url__icontains=term)
                .values_list("crawl__knowledge_source_id", flat=True)
            )
            qs = qs.filter(id__in=(crawl_ks_ids | page_ks_ids))

        sources = list(qs)
        if not sources:
            self.stdout.write(self.style.WARNING("No matching website sources found."))
            return

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN — nothing will be deleted.\n"))

        total_pages = total_embeds = total_crawls = total_sources = 0

        for ks in sources:
            crawl = WebsiteCrawl.objects.filter(knowledge_source=ks).first()
            page_count = (
                CrawledPage.objects.filter(crawl=crawl).count() if crawl else 0
            )
            embed_count = Embedding.objects.filter(knowledge_source_id=ks.id).count()

            self.stdout.write(
                f"  KS {ks.id} ({ks.title!r}, user={ks.user.email}) "
                f"→ crawl={'yes' if crawl else 'no'}, "
                f"pages={page_count}, embeddings={embed_count}"
                + ("  [+ delete source]" if delete_source else "")
            )

            total_pages   += page_count
            total_embeds  += embed_count
            total_crawls  += 1 if crawl else 0
            total_sources += 1 if delete_source else 0

            if dry_run:
                continue

            with transaction.atomic():
                # Embeddings are FK'd to both KS and CrawledPage. Deleting the
                # crawl cascades the page-linked ones; we delete by KS first to
                # also sweep any document/orphan rows mistakenly attached.
                Embedding.objects.filter(knowledge_source_id=ks.id).delete()
                if crawl:
                    crawl.delete()  # cascades CrawledPage
                if delete_source:
                    ks.delete()
                else:
                    # Reset the source's state so the UI no longer shows it as
                    # indexed and a fresh crawl starts cleanly.
                    ks.is_indexed = False
                    ks.is_processing = False
                    ks.error_message = ""
                    ks.save(update_fields=["is_indexed", "is_processing", "error_message"])

        verb = "Would purge" if dry_run else "Purged"
        self.stdout.write(self.style.SUCCESS(
            f"\n{verb}: {total_crawls} crawl(s), {total_pages} page(s), "
            f"{total_embeds} embedding(s)"
            + (f", {total_sources} source(s)" if delete_source else "")
            + f" across {len(sources)} website source(s)."
        ))
        if not dry_run and not delete_source:
            self.stdout.write("Sources reset to un-indexed — re-crawl to rebuild.")
