"""
Sync per-plan entitlement flags (analytics / conversations / team_management)
on EXISTING Plan rows.

Why this is needed
------------------
Migration 0014 added the `analytics` and `conversations` boolean columns with
default=False, so every plan row that already existed got both set to False.
`seed_plans` deliberately freezes existing rows (it only refreshes
razorpay_plan_id / is_active / billing_period), so those False values were never
corrected even though the seed's PLANS list marks Launch/Growth/Scale as
analytics=True, conversations=True. Result: a paying Scale customer was gated
OUT of Analytics and Conversations.

These flags are ENTITLEMENTS (business-controlled), not per-subscriber frozen
limits, so it's correct to bring every existing row in line with the intended
access matrix:

    Plan         Analytics  Conversations  Team management
    Trial            ✗            ✗              ✗
    Free             ✗            ✗              ✗
    Launch           ✓            ✓              ✗
    Growth           ✓            ✓              ✗
    Scale            ✓            ✓              ✓
    Enterprise       ✓            ✓              ✓

Keyed by display_name so monthly + yearly + every version of a plan are all
covered. Idempotent; only touches these three flags (limits/prices untouched).
"""
from django.db import migrations

# display_name -> (analytics, conversations, team_management)
ENTITLEMENTS = {
    "Trial":      (False, False, False),
    "Free":       (False, False, False),
    "Launch":     (True,  True,  False),
    "Growth":     (True,  True,  False),
    "Scale":      (True,  True,  True),
    "Enterprise": (True,  True,  True),
}


def apply_entitlements(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for display_name, (analytics, conversations, team_management) in ENTITLEMENTS.items():
        Plan.objects.filter(display_name=display_name).update(
            analytics=analytics,
            conversations=conversations,
            team_management=team_management,
        )


def noop(apps, schema_editor):
    # Non-reversible by design: we can't know the prior (drifted) values, and
    # the entitlement matrix above is the intended source of truth.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0016_migrate_trials_to_free"),
    ]

    operations = [
        migrations.RunPython(apply_entitlements, noop),
    ]
