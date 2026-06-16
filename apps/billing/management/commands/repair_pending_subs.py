"""
One-off repair: revert PENDING subscriptions whose plan FK got swapped to the
target paid plan before payment landed. After the views were patched to use
`pending_plan` for the in-flight target, existing PENDING rows still point at
the paid plan they never paid for — this command moves them back.

Usage:
    python manage.py repair_pending_subs            # show + apply
    python manage.py repair_pending_subs --dry-run  # show only
"""
from django.core.management.base import BaseCommand
from apps.billing.models import Plan, Subscription


class Command(BaseCommand):
    help = "Move PENDING subscriptions back to the trial plan FK; stash target in pending_plan."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]

        trial = Plan.objects.filter(is_trial=True, is_active=True).first()
        if not trial:
            self.stderr.write(self.style.ERROR(
                "No active trial plan found. Run `seed_plans` first."
            ))
            return

        broken = Subscription.objects.filter(
            status=Subscription.STATUS_PENDING,
        ).exclude(plan=trial)

        count = broken.count()
        if not count:
            self.stdout.write("No broken PENDING subscriptions found.")
            return

        self.stdout.write(self.style.WARNING(
            f"Found {count} PENDING subscription(s) with non-trial plan FK."
        ))

        for sub in broken:
            self.stdout.write(
                f"  • user={sub.user.email}  plan={sub.plan.display_name} "
                f"→ pending_plan={sub.plan.display_name}, plan=Trial"
            )
            if dry_run:
                continue
            # Don't overwrite an existing pending_plan (e.g. a queued downgrade).
            if sub.pending_plan_id is None:
                sub.pending_plan_id = sub.plan_id
            sub.plan = trial
            sub.save(update_fields=["plan", "pending_plan", "updated_at"])

        if dry_run:
            self.stdout.write(self.style.WARNING(
                f"\n[DRY RUN] Would repair {count} row(s). Re-run without --dry-run to apply."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f"\nRepaired {count} subscription row(s)."
            ))
