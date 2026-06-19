# Phase 1 of the quality-tier cutover (architecture doc §3 + §8).
#
# Changes:
#   1. Add Plan.allowed_quality_tiers (JSONField list of nano/standard/...).
#   2. Backfill from each plan's existing model_tier so live customers keep the
#      same model access on day 1 of the cutover.
#   3. Bump max_chatbots on Launch/Growth/Scale to the locked 1/2/5/15 ladder.
#
# What we do NOT touch:
#   - Plan.model_tier — retained as a runtime fallback in gates_service. Will
#     be retired in a follow-up migration once metrics confirm the new path.
#   - Conversation / page / document caps — those move under data-driven
#     tuning post-launch (see project memory: pricing refactor queue).

from django.db import migrations, models


# model_tier -> allowed quality tiers (architecture doc §3)
# Cumulative: each plan can use every tier at or below its ceiling.
_TIER_BACKFILL = {
    "trial": ["nano"],
    "mini":  ["standard"],
    "mixed": ["standard", "advanced"],
    "all":   ["standard", "advanced", "premium", "flagship"],
}

# display_name (case-insensitive) -> new max_chatbots.
# These match the architecture-doc ladder (1/2/5/15) and override whatever the
# seed file last wrote. Trial/Free stays at 1; Enterprise unchanged (-1 = unlimited).
_CHATBOT_CAPS = {
    "free":    1,
    "trial":   1,
    "launch":  2,
    "growth":  5,
    "scale":   15,
}


def forwards(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for plan in Plan.objects.all():
        # 1. Backfill the new field from the legacy one.
        tiers = _TIER_BACKFILL.get(plan.model_tier, ["standard"])
        # Enterprise is the only plan that should auto-include flagship; on every
        # other "all"-tier row we still want flagship in the list (the architecture
        # rule "never auto-escalate to flagship" is enforced at the router level,
        # not at the plan-allow-list level).
        plan.allowed_quality_tiers = list(tiers)

        # 2. Bump chatbot caps where the new ladder is higher.
        new_cap = _CHATBOT_CAPS.get(plan.display_name.lower())
        if new_cap is not None and plan.max_chatbots != -1 and plan.max_chatbots < new_cap:
            plan.max_chatbots = new_cap

        plan.save(update_fields=["allowed_quality_tiers", "max_chatbots"])


def reverse(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.update(allowed_quality_tiers=[])


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0007_fix_enterprise_model_tier"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="allowed_quality_tiers",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="Quality tiers this plan may use, e.g. "
                          '["standard", "advanced"]. Empty list = no AI access. '
                          "See architecture doc §3.",
            ),
        ),
        migrations.AlterField(
            model_name="plan",
            name="model_tier",
            field=models.CharField(
                choices=[
                    ("trial", "Trial — 1 cheapest"),
                    ("mini", "Launch — 3 cheapest"),
                    ("mixed", "Growth — 7 cheapest"),
                    ("all", "Scale — all models"),
                ],
                default="mini",
                help_text="LEGACY — kept for backward-compat during the quality-tier "
                          "cutover. New gating reads `allowed_quality_tiers`.",
                max_length=10,
            ),
        ),
        migrations.RunPython(forwards, reverse),
    ]
