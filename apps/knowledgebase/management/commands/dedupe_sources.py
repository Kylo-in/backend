# apps/knowledgebase/management/commands/dedupe_sources.py
#
# Merge duplicate knowledge sources within each account. Dry-run by default;
# pass --apply to actually merge. Mirrors the one-time migration 0009 but is
# safe to re-run any time (e.g. to reconcile groups that were flagged for
# manual review, or duplicates created before the unique constraint existed).
#
#   python manage.py dedupe_sources                 # report only (all accounts)
#   python manage.py dedupe_sources --apply         # merge, all accounts
#   python manage.py dedupe_sources --user a@b.com  # scope to one account
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Merge duplicate knowledge sources (same content_key) per account."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true",
            help="Actually merge. Without this it's a dry run.",
        )
        parser.add_argument(
            "--user", default=None,
            help="Limit to one account owner (id or email).",
        )

    def handle(self, *args, **opts):
        from django.contrib.auth import get_user_model
        from apps.knowledgebase.services.dedupe_service import merge_account_duplicates

        owner = None
        if opts["user"]:
            User = get_user_model()
            ident = opts["user"]
            owner = User.objects.filter(email=ident).first()
            if owner is None and ident.isdigit():
                owner = User.objects.filter(pk=ident).first()
            if owner is None:
                raise CommandError(f"No user matching {ident!r}")

        apply = opts["apply"]
        report = merge_account_duplicates(owner=owner, apply=apply)

        mode = "APPLIED" if apply else "DRY RUN"
        self.stdout.write(self.style.MIGRATE_HEADING(f"[dedupe_sources] {mode}"))
        for d in report["details"]:
            tag = "MERGE " if d["action"] == "merge" else "FLAG  "
            self.stdout.write(
                f"  {tag} key={d['content_key'][:24]}… survivor={d['survivor'][:8]} "
                f"losers={len(d['losers'])} frees={d['chars_freed']:,} chars "
                f"({'kept for manual review' if d['action'] != 'merge' else d['survivor_title'][:40]})"
            )
        verb = "Merged" if apply else "Would merge"
        self.stdout.write(self.style.SUCCESS(
            f"{report['groups']} duplicate group(s) across {report['accounts']} account(s): "
            f"{verb} {report['merged_sources']} source(s), "
            f"freeing {report['chars_freed']:,} characters. "
            f"{report['flagged_groups']} group(s) flagged for manual review."
        ))
        if not apply and (report["groups"] - report["flagged_groups"]) > 0:
            self.stdout.write("Re-run with --apply to perform the merge.")
