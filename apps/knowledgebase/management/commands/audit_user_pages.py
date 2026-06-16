"""
Diagnostic — print the exact breakdown of a user's `CrawledPage` rows so
we can see where the "phantom 10 pages" against the plan quota actually
live. Read-only.

The Knowledge tab is bot-scoped (sources from other bots and orphans
with `chatbot_id IS NULL` are filtered out of the list), but the
page-limit gate counts CrawledPages joined through KnowledgeSource.
When those two disagree — the UI shows 0 sources but the gate refuses
to add more pages — it's almost always one of:

    1. A KS still tied to a *different* bot the user owns.
    2. A KS with `chatbot_id IS NULL` (orphan).
    3. A KS tied to a soft-deleted bot (`Chatbot.is_deleted=True`).
    4. CrawledPage rows whose parent crawl/KS row was deleted via raw SQL
       or a partial transaction — actual DB orphans.

Usage::

    python manage.py audit_user_pages <email>

Prints a per-bot count, a "hidden" bucket explaining each row's
visibility issue, and a final user-wide total that matches what
`check_pages_limit` sees.
"""

from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count

from apps.knowledgebase.models import CrawledPage, KnowledgeSource
from apps.users.models import User


class Command(BaseCommand):
    help = "Show exactly where a user's successful CrawledPage rows live across their chatbots."

    def add_arguments(self, parser):
        parser.add_argument("email", help="Email of the user to audit.")

    def handle(self, *args, **opts):
        email = opts["email"].strip().lower()
        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            raise CommandError(f"No user with email '{email}'.")

        self.stdout.write(self.style.NOTICE(f"\nUser: {user.email} (id={user.id})"))

        # ── Plan summary ───────────────────────────────────────────────
        try:
            from apps.billing.services.gates_service import get_subscription
            sub = get_subscription(user)
            plan = sub.get_effective_plan()
        except Exception as exc:
            plan = None
            self.stdout.write(self.style.WARNING(f"Couldn't load plan: {exc}"))

        if plan is not None:
            cap = plan.max_pages_scraped
            cap_text = "unlimited" if cap == -1 else str(cap)
            self.stdout.write(f"Plan: {plan.display_name} (page cap: {cap_text})")
        else:
            self.stdout.write("Plan: (none)")

        # ── All successful pages owned by this user ────────────────────
        pages = (
            CrawledPage.objects
            .filter(crawl__knowledge_source__user=user, status="success")
            .select_related("crawl__knowledge_source__chatbot")
        )
        total = pages.count()
        self.stdout.write(self.style.NOTICE(
            f"\nTotal successful pages (account-wide): {total}"
        ))
        if plan and plan.max_pages_scraped != -1 and total >= plan.max_pages_scraped:
            self.stdout.write(self.style.ERROR(
                f"⚠ At or over the plan cap of {plan.max_pages_scraped}.\n"
            ))

        # ── Bucket by bot visibility ───────────────────────────────────
        # Each KS is tagged with how it shows up in the Knowledge tab:
        #   • "visible <bot name>" — bot exists and is not soft-deleted
        #   • "deleted-bot <bot id>" — chatbot.is_deleted=True
        #   • "orphan (no chatbot)" — chatbot_id IS NULL
        buckets = defaultdict(lambda: {"sources": 0, "pages": 0})
        per_source = []
        sources = (
            KnowledgeSource.objects
            .filter(user=user)
            .select_related("chatbot")
        )
        for ks in sources:
            page_count = pages.filter(crawl__knowledge_source=ks).count()
            if ks.chatbot is None:
                bucket = "orphan (no chatbot)"
            elif getattr(ks.chatbot, "is_deleted", False):
                bucket = f"deleted-bot ({ks.chatbot_id})"
            else:
                bucket = f"visible: {ks.chatbot.name or ks.chatbot_id}"
            buckets[bucket]["sources"] += 1
            buckets[bucket]["pages"]   += page_count
            per_source.append((bucket, ks, page_count))

        self.stdout.write(self.style.NOTICE("\nBreakdown by chatbot visibility:"))
        for label, agg in sorted(buckets.items()):
            self.stdout.write(
                f"  {label:40s}  sources={agg['sources']:>3d}  pages={agg['pages']:>4d}"
            )

        # ── Per-source detail (most pages first) ───────────────────────
        per_source.sort(key=lambda t: (-t[2], t[1].created_at))
        if per_source:
            self.stdout.write(self.style.NOTICE("\nPer source (largest first):"))
            for label, ks, page_count in per_source:
                self.stdout.write(
                    f"  • ks={ks.id}  type={ks.source_type:8s}  pages={page_count:>4d}  "
                    f"is_active={ks.is_active} is_indexed={ks.is_indexed}  {label}"
                )
                self.stdout.write(f"      title: {ks.title}")

        # ── True DB orphans (CrawledPage whose KS join fails) ──────────
        # An INNER JOIN through knowledge_source would silently drop these,
        # but they shouldn't exist because of CASCADE constraints. Print
        # any that exist as a red flag.
        accounted_pages = sum(b["pages"] for b in buckets.values())
        if accounted_pages < total:
            self.stdout.write(self.style.ERROR(
                f"\n⚠ {total - accounted_pages} CrawledPage rows are owned by this user "
                f"but couldn't be traced to any KnowledgeSource. These are true DB "
                f"orphans and should be cleaned up with `cleanup_orphan_pages`."
            ))

        # ── Quick remediation hints ────────────────────────────────────
        self.stdout.write(self.style.NOTICE("\nNext steps:"))
        if any("orphan" in k or "deleted-bot" in k for k in buckets):
            self.stdout.write(
                "  → Some sources are hidden from the UI but counted against the quota.\n"
                "    Run `python manage.py cleanup_orphan_pages <email>` to safely delete them."
            )
        elif accounted_pages == 0:
            self.stdout.write("  → No tracked pages found. The block may be a frontend cache issue; ask the user to refresh.")
        else:
            self.stdout.write(
                "  → All pages belong to visible bots. The user can delete a source to free room.\n"
            )
