# Two things in one migration:
#
#   1. Plan feature flags — add white_label / team_management / api_access /
#      priority_support booleans (non-limit entitlements) and set them per the
#      finalized launch line-up:
#        • white_label      → Growth, Scale, Enterprise
#        • team_management  → Scale, Enterprise
#        • api_access       → Scale, Enterprise
#        • priority_support → Scale, Enterprise
#
#   2. KB-character recalibration — migration 0011 inflated the caps
#      (Launch 25M / Growth 50M / Scale 100M). Bring them back to the launch
#      ladder: Launch 2M / Growth 10M / Scale 50M. Free stays 100K, Enterprise
#      unlimited. Conversation caps are already correct (Free 50 / Launch 1,000
#      / Growth 3,000 / Scale 8,000) and untouched here.
#
#   Also pins the AI quality tiers so the live DB matches the spec regardless of
#   history: Scale = standard+advanced+premium (NO flagship — flagship is
#   Enterprise's differentiator); Enterprise = +flagship.
from django.db import migrations, models


# name → fields to set forward. Annual SKUs mirror their monthly counterpart.
FORWARD = {
    "trial":            {"max_kb_characters": 100_000},
    "launch_v1":        {"max_kb_characters": 2_000_000},
    "launch_annual_v1": {"max_kb_characters": 2_000_000},
    "growth_v1": {
        "max_kb_characters": 10_000_000,
        "white_label": True,
    },
    "growth_annual_v1": {
        "max_kb_characters": 10_000_000,
        "white_label": True,
    },
    "scale_v1": {
        "max_kb_characters": 50_000_000,
        "allowed_quality_tiers": ["standard", "advanced", "premium"],
        "white_label": True,
        "team_management": True,
        "api_access": True,
        "priority_support": True,
    },
    "scale_annual_v1": {
        "max_kb_characters": 50_000_000,
        "allowed_quality_tiers": ["standard", "advanced", "premium"],
        "white_label": True,
        "team_management": True,
        "api_access": True,
        "priority_support": True,
    },
    "enterprise": {
        "allowed_quality_tiers": ["standard", "advanced", "premium", "flagship"],
        "white_label": True,
        "team_management": True,
        "api_access": True,
        "priority_support": True,
    },
}

# Restore the KB caps to migration 0011's forward values on rollback. Feature
# flag columns are dropped by the AddField reversals that run after this, so we
# only need to undo the numeric/tier reconciliation here.
REVERSE = {
    "trial":            {"max_kb_characters": 100_000},
    "launch_v1":        {"max_kb_characters": 25_000_000},
    "launch_annual_v1": {"max_kb_characters": 25_000_000},
    "growth_v1":        {"max_kb_characters": 50_000_000},
    "growth_annual_v1": {"max_kb_characters": 50_000_000},
    "scale_v1":         {"max_kb_characters": 100_000_000},
    "scale_annual_v1":  {"max_kb_characters": 100_000_000},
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
        ("billing", "0011_align_plan_entitlements_to_spec"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="white_label",
            field=models.BooleanField(
                default=False,
                help_text="Allow hiding the 'Powered by Kylo' widget branding.",
            ),
        ),
        migrations.AddField(
            model_name="plan",
            name="team_management",
            field=models.BooleanField(
                default=False,
                help_text="Allow adding team members to the account.",
            ),
        ),
        migrations.AddField(
            model_name="plan",
            name="api_access",
            field=models.BooleanField(
                default=False,
                help_text="Grants access to the developer API (gate is wired at the API-key issuance endpoint when that ships).",
            ),
        ),
        migrations.AddField(
            model_name="plan",
            name="priority_support",
            field=models.BooleanField(
                default=False,
                help_text="Marketing/SLA flag — priority support queue. No in-product code path; surfaced as a pricing bullet only.",
            ),
        ),
        migrations.RunPython(forwards, reverse),
    ]
