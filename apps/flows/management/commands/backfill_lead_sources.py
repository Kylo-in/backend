# apps/flows/management/commands/backfill_lead_sources.py
#
# Repair leads captured by older code. Idempotent. For every lead it:
#   1. fills the email/phone/name/company COLUMNS from the raw `data` bag when
#      blank (so dedupe, which matches on columns, can merge split rows);
#   2. ensures `sources` includes the primary source + the conversation channel;
#   3. seeds / upgrades the touchpoint timeline (agent + conversation link).
#
# Run this BEFORE `dedupe_leads` to catch leads whose email lived only in `data`.
#
#   python manage.py backfill_lead_sources --dry-run
#   python manage.py backfill_lead_sources

from django.core.management.base import BaseCommand

from apps.flows.models import LeadCapture

_KNOWN = {"widget", "messenger", "instagram", "api"}


class Command(BaseCommand):
    help = "Ensure each lead's `sources` includes its conversation channel."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Report what would change without saving.")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        fixed = 0

        for lead in LeadCapture.objects.select_related("conversation", "chatbot").iterator():
            data = lead.data if isinstance(lead.data, dict) else {}
            fields = []

            # Fill the denormalized contact columns from the raw `data` bag when
            # blank. Critical for dedupe: it matches on the email/phone COLUMNS,
            # so a lead whose email lived only in `data` would otherwise never
            # merge and would split into a separate row that keeps its own count.
            _COLS = {
                "email":   ("email", "user_email"),
                "phone":   ("phone", "user_phone_number", "phone_number"),
                "name":    ("name",),
                "company": ("company",),
            }
            _LIM = {"email": 320, "phone": 40, "name": 200, "company": 200}
            for col, keys in _COLS.items():
                if not getattr(lead, col):
                    val = next((str(data[k]) for k in keys if data.get(k)), "")
                    if val:
                        setattr(lead, col, val[:_LIM[col]])
                        fields.append(col)

            srcs = list(lead.sources or [])
            before = list(srcs)

            if lead.source and lead.source not in srcs:
                srcs.append(lead.source)

            conv_source = getattr(lead.conversation, "source", None)
            if conv_source in _KNOWN and conv_source not in srcs:
                srcs.append(conv_source)

            if srcs != before:
                lead.sources = srcs
                fields.append("sources")
            agent = getattr(lead.chatbot, "name", "") or ""
            conv_id = str(lead.conversation_id) if lead.conversation_id else None

            if not (lead.touchpoints or []):
                at = (lead.created_at.isoformat() if lead.created_at else None)
                lead.touchpoints = [
                    {"source": s, "at": at, "agent": agent, "conversation_id": conv_id}
                    for s in (srcs or [lead.source])
                ]
                fields.append("touchpoints")
            else:
                # Upgrade older touchpoints that predate the agent / conversation
                # link fields, so the timeline shows them for existing leads too.
                tps, changed_tp = [], False
                for tp in lead.touchpoints:
                    tp = dict(tp)
                    if not tp.get("agent") and agent:
                        tp["agent"] = agent
                        changed_tp = True
                    if not tp.get("conversation_id") and conv_id:
                        tp["conversation_id"] = conv_id
                        changed_tp = True
                    tps.append(tp)
                if changed_tp:
                    lead.touchpoints = tps
                    fields.append("touchpoints")

            if fields:
                self.stdout.write(f"  {lead.email or lead.id}: {', '.join(fields)}")
                if not dry:
                    lead.save(update_fields=fields)
                fixed += 1

        self.stdout.write(self.style.SUCCESS(
            f"{'[dry-run] ' if dry else ''}Updated {fixed} lead(s)."
        ))
