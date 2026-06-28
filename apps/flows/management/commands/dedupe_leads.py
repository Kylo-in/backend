# apps/flows/management/commands/dedupe_leads.py
#
# One-time (idempotent, re-runnable) cleanup: merge duplicate leads that share an
# email within the same account into a single contact — the same dedupe the
# capture paths now do going forward. Keeps the earliest row as the contact,
# folds the rest in (fill blanks, merge data, accumulate sources + count, point
# at the most recent conversation) and deletes the duplicates.
#
#   python manage.py dedupe_leads            # apply
#   python manage.py dedupe_leads --dry-run  # report only

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.flows.models import LeadCapture


class Command(BaseCommand):
    help = "Merge duplicate leads (same email within an account) into one contact."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Report what would be merged without changing anything.")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]

        groups = defaultdict(list)
        qs = (LeadCapture.objects
              .exclude(email="")
              .select_related("chatbot")
              .order_by("created_at"))
        for lead in qs:
            groups[(lead.chatbot.user_id, (lead.email or "").strip().lower())].append(lead)

        merged_groups = 0
        removed_rows = 0

        for (_owner_id, email), leads in groups.items():
            if len(leads) < 2:
                continue

            primary, dupes = leads[0], leads[1:]

            srcs = list(primary.sources or [])
            if primary.source and primary.source not in srcs:
                srcs.append(primary.source)

            merged_data = dict(primary.data or {})
            count = primary.capture_count or 1
            merged_tps = list(primary.touchpoints or [])
            latest_conv = primary.conversation_id
            latest_at = primary.last_seen_at or primary.created_at

            for d in dupes:
                for k, v in (d.data or {}).items():
                    if v:
                        merged_data.setdefault(k, v)
                primary.name = primary.name or d.name
                primary.email = primary.email or d.email
                primary.phone = primary.phone or d.phone
                primary.company = primary.company or d.company
                for s in (d.source, *(d.sources or [])):
                    if s and s not in srcs:
                        srcs.append(s)
                count += (d.capture_count or 1)
                merged_tps.extend(d.touchpoints or [])
                d_at = d.last_seen_at or d.created_at
                if d.conversation_id and d_at and d_at > latest_at:
                    latest_conv, latest_at = d.conversation_id, d_at

            primary.data = merged_data
            primary.sources = srcs
            primary.capture_count = count
            # Combine the timelines, oldest first.
            primary.touchpoints = sorted(merged_tps, key=lambda t: t.get("at") or "")
            if latest_conv:
                primary.conversation_id = latest_conv

            self.stdout.write(f"  {email}: keep 1, merge {len(dupes)} ({primary.chatbot.name})")

            if not dry:
                with transaction.atomic():
                    primary.save()
                    LeadCapture.objects.filter(id__in=[d.id for d in dupes]).delete()

            merged_groups += 1
            removed_rows += len(dupes)

        prefix = "[dry-run] " if dry else ""
        self.stdout.write(self.style.SUCCESS(
            f"{prefix}Merged {merged_groups} contact group(s); "
            f"{'would remove' if dry else 'removed'} {removed_rows} duplicate row(s)."
        ))
