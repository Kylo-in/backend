# Add the customer-visible quality_tier ladder + routing_priority to AIModel.
#
# This is the architecture-doc §4.1 schema change. We add both fields with safe
# defaults, then backfill from the known model lineup. min_tier is left in
# place for backward-compat during cutover and will be retired in a follow-up.
#
# The backfill mapping mirrors "Kylo — Model Quality Tiers, Routing & Budget
# Architecture" §2 — any api_id not in the table keeps the default (standard,
# priority 1) so a stray model can never silently become free or flagship.

from django.db import migrations, models


# api_id -> (quality_tier, routing_priority)
_TIER_MAP = {
    # nano
    "gpt-5-nano":     ("nano",     1),
    # standard
    "gpt-4o-mini":    ("standard", 1),
    "gpt-5.4-nano":   ("standard", 2),
    # advanced
    "gpt-5-mini":     ("advanced", 1),
    "o4-mini":        ("advanced", 2),
    # premium
    "gpt-5.4-mini":   ("premium",  1),
    # flagship
    "gpt-5.5":        ("flagship", 1),
    "gpt-5.4":        ("flagship", 2),
    "gpt-5.1":        ("flagship", 3),
    "gpt-5.2":        ("flagship", 3),
    "gpt-5":          ("flagship", 3),
}


def backfill(apps, schema_editor):
    AIModel = apps.get_model("chatbots", "AIModel")
    for m in AIModel.objects.all():
        mapped = _TIER_MAP.get(m.api_id)
        if mapped is None:
            # Default for any unmapped model: standard, priority 1. Admin can
            # always override in the catalog page. Erring toward the cheap end
            # avoids surprise flagship rows.
            continue
        m.quality_tier, m.routing_priority = mapped
        m.save(update_fields=["quality_tier", "routing_priority"])


def reverse(apps, schema_editor):
    # Best-effort restore — nothing relies on these fields being present,
    # so a reverse just drops them via the schema operations below.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0038_routing_decision_fixup"),
    ]

    operations = [
        migrations.AddField(
            model_name="aimodel",
            name="quality_tier",
            field=models.CharField(
                choices=[
                    ("nano", "Nano AI"),
                    ("standard", "Standard AI"),
                    ("advanced", "Advanced AI"),
                    ("premium", "Premium AI"),
                    ("flagship", "Flagship AI"),
                ],
                default="standard",
                help_text="Quality tier the customer sees — Plan.allowed_quality_tiers "
                          "filters models by this. See architecture doc §2.",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="aimodel",
            name="routing_priority",
            field=models.PositiveSmallIntegerField(
                default=1,
                help_text="Lower wins within a tier. The router picks the lowest-priority "
                          "active model for each quality tier.",
            ),
        ),
        migrations.AlterField(
            model_name="aimodel",
            name="min_tier",
            field=models.CharField(
                choices=[
                    ("trial", "Trial (every plan incl. free trial)"),
                    ("mini", "Launch (and up)"),
                    ("mixed", "Growth (and up)"),
                    ("all", "Scale only"),
                ],
                default="all",
                help_text="Cheapest plan tier allowed to use this model. LEGACY — kept "
                          "for backward-compat during cutover; new code reads "
                          "`quality_tier` + Plan.allowed_quality_tiers instead.",
                max_length=10,
            ),
        ),
        migrations.RunPython(backfill, reverse),
    ]
