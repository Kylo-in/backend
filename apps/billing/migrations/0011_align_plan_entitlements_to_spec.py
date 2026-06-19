# Bring the live Plan rows in line with the finalized "Subscription, Routing &
# Model Architecture (v1.0)" spec. Two reconciliations:
#
#   1. KB character caps — the headline drift. Seed/DB carried the old
#      conservative caps (Free 50K, Launch 2M, Growth 10M, Scale 50M); the spec
#      raises them to Free 100K, Launch 25M, Growth 50M, Scale 100M. (The Free
#      row was already 100K in this DB; the migration is idempotent.)
#
#   2. Monthly conversation caps — the seed said Growth 5,000 / Scale 10,000,
#      but the live pricing cards (DB-driven) show 3,000 / 8,000. The spec is
#      silent on paid conversation caps, so we converge on the customer-facing
#      numbers: Growth 3,000, Scale 8,000.
#
# Deliberately NOT changed (conflict with prior frozen decisions — left for an
# explicit call): the page cap stays -1 (KB is character-governed, not page-
# capped), and the trial/Free monthly conversation budget stays 50 (migration
# 0010 set the 7-day trial budget to 50 on purpose).
#
# Enterprise (-1 / unlimited everywhere) is untouched.

from django.db import migrations

# name → fields to set. Annual SKUs mirror their monthly counterpart.
FORWARD = {
    "trial":            {"max_kb_characters": 100_000},
    "launch_v1":        {"max_kb_characters": 25_000_000},
    "launch_annual_v1": {"max_kb_characters": 25_000_000},
    "growth_v1":        {"max_kb_characters": 50_000_000, "max_conversations_per_month": 3000},
    "growth_annual_v1": {"max_kb_characters": 50_000_000, "max_conversations_per_month": 3000},
    "scale_v1":         {"max_kb_characters": 100_000_000, "max_conversations_per_month": 8000},
    "scale_annual_v1":  {"max_kb_characters": 100_000_000, "max_conversations_per_month": 8000},
}

# Prior values, for a clean rollback.
REVERSE = {
    "trial":            {"max_kb_characters": 50_000},
    "launch_v1":        {"max_kb_characters": 2_000_000},
    "launch_annual_v1": {"max_kb_characters": 2_000_000},
    "growth_v1":        {"max_kb_characters": 10_000_000, "max_conversations_per_month": 5000},
    "growth_annual_v1": {"max_kb_characters": 10_000_000, "max_conversations_per_month": 5000},
    "scale_v1":         {"max_kb_characters": 50_000_000, "max_conversations_per_month": 10000},
    "scale_annual_v1":  {"max_kb_characters": 50_000_000, "max_conversations_per_month": 10000},
}


def _apply(apps, mapping):
    Plan = apps.get_model("billing", "Plan")
    for name, fields in mapping.items():
        # update() across all versions of a SKU name; no-op if the row is absent.
        Plan.objects.filter(name=name).update(**fields)


def forwards(apps, schema_editor):
    _apply(apps, FORWARD)


def reverse(apps, schema_editor):
    _apply(apps, REVERSE)


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0010_trial_budget_to_50"),
    ]

    operations = [
        migrations.RunPython(forwards, reverse),
    ]
