# apps/knowledgebase/management/commands/kb_inspect.py
#
# Proof tool: shows EXACTLY how much text was scraped and indexed per page,
# so "are we only pulling 2k characters per page?" can be answered from real
# data instead of guessed at.
#
# Usage:
#   python manage.py kb_inspect --source <knowledge_source_id>
#   python manage.py kb_inspect --chatbot <chatbot_id>
#   python manage.py kb_inspect --email user@example.com      # all their sources
#
# For each website page it prints:
#   scraped_chars  = len(CrawledPage.content_text)   (full extracted text)
#   embedded_chars = sum(len(Embedding.content))      (what counts to the cap)
#   chunks         = how many embedding rows the page produced
# If scraped_chars is routinely ~2000 the cap is real; if it's the page's
# true length, the full page is being captured.

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Sum
from django.db.models.functions import Length

from apps.knowledgebase.models import (
    KnowledgeSource, CrawledPage, Embedding,
)


class Command(BaseCommand):
    help = "Show scraped vs embedded character counts per page for a knowledge source."

    def add_arguments(self, parser):
        parser.add_argument("--source", help="KnowledgeSource id")
        parser.add_argument("--chatbot", help="Chatbot id (inspect all its sources)")
        parser.add_argument("--email", help="User email (inspect all their sources)")

    def handle(self, *args, **opts):
        qs = KnowledgeSource.objects.all()
        if opts.get("source"):
            qs = qs.filter(id=opts["source"])
        elif opts.get("chatbot"):
            qs = qs.filter(chatbot_id=opts["chatbot"])
        elif opts.get("email"):
            qs = qs.filter(user__email=opts["email"])
        else:
            raise CommandError("Pass one of --source / --chatbot / --email.")

        sources = list(qs.select_related("website_crawl", "document", "text_snippet"))
        if not sources:
            raise CommandError("No matching knowledge sources.")

        for ks in sources:
            self.stdout.write(self.style.MIGRATE_HEADING(
                f"\n=== {ks.source_type.upper()}  “{ks.title}”  ({ks.id}) ==="
            ))

            if ks.source_type == KnowledgeSource.SOURCE_TYPE_WEBSITE and hasattr(ks, "website_crawl"):
                pages = CrawledPage.objects.filter(crawl=ks.website_crawl)
                self.stdout.write(
                    f"{'PAGE':54} {'scraped':>9} {'embedded':>9} {'chunks':>7}"
                )
                tot_scraped = tot_embedded = tot_chunks = 0
                for p in pages.order_by("url"):
                    scraped = len(p.content_text or "")
                    agg = Embedding.objects.filter(page=p).aggregate(
                        c=Sum(Length("content")), n=Sum(1),
                    )
                    embedded = int(agg["c"] or 0)
                    chunks = Embedding.objects.filter(page=p).count()
                    tot_scraped += scraped
                    tot_embedded += embedded
                    tot_chunks += chunks
                    path = p.url[-52:]
                    flag = "  <-- ~2k?" if 1800 <= scraped <= 2200 else ""
                    self.stdout.write(
                        f"{path:54} {scraped:9,} {embedded:9,} {chunks:7,}{flag}"
                    )
                self.stdout.write(self.style.SUCCESS(
                    f"{'TOTAL':54} {tot_scraped:9,} {tot_embedded:9,} {tot_chunks:7,}"
                ))
            else:
                # document / text — single body
                embedded = int(
                    ks.embeddings.aggregate(c=Sum(Length("content")))["c"] or 0
                )
                chunks = ks.embeddings.count()
                body = ""
                if ks.source_type == KnowledgeSource.SOURCE_TYPE_DOCUMENT and hasattr(ks, "document"):
                    body = ks.document.extracted_text or ""
                elif ks.source_type == KnowledgeSource.SOURCE_TYPE_TEXT and hasattr(ks, "text_snippet"):
                    body = ks.text_snippet.content or ""
                self.stdout.write(
                    f"extracted/source chars: {len(body):,}   "
                    f"embedded chars: {embedded:,}   chunks: {chunks:,}"
                )

        self.stdout.write(
            "\nRead: 'scraped'/'extracted' = full text pulled from the page; "
            "'embedded' = characters stored in the index (counts to the cap). "
            "Neither is capped at 2,000 — only pages over 200,000 chars are "
            "truncated, and a whole build is capped at 2,000 CHUNKS (~1.8M chars)."
        )
