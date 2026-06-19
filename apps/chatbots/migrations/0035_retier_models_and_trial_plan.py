# Re-tier the model catalogue onto the trial/launch/growth/scale ladder and move
# the trial pseudo-plan onto its own tier, so a free trial is capped to the
# single cheapest model (GPT-5 Nano) while Launch keeps the 3 cheapest.
#
# Tier targets (cheapest N): trial=1, Launch(mini)=3, Growth(mixed)=7, Scale=all.
# Only three rows move from the 0033 seed; the rest already sit correctly.
# Idempotent — re-running just re-applies the same min_tier / model_tier values.
from django.db import migrations

# api_id → new min_tier (only the rows that change tier).
RETIER = {
    "gpt-5-nano": "trial",  # was mini  → the sole trial-tier model
    "gpt-4o":     "all",    # was mixed → 9th-cheapest, belongs on Scale
    "gpt-5.1":    "mixed",  # was all   → 7th-cheapest, belongs on Growth
}
RETIER_REVERT = {"gpt-5-nano": "mini", "gpt-4o": "mixed", "gpt-5.1": "all"}


def apply(apps, schema_editor):
    AIModel = apps.get_model("chatbots", "AIModel")
    for api_id, tier in RETIER.items():
        AIModel.objects.filter(api_id=api_id).update(min_tier=tier)

    # Free trials get their own tier (1 model); Launch stays "mini" (3 models).
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.filter(is_trial=True).update(model_tier="trial")


def revert(apps, schema_editor):
    AIModel = apps.get_model("chatbots", "AIModel")
    for api_id, tier in RETIER_REVERT.items():
        AIModel.objects.filter(api_id=api_id).update(min_tier=tier)

    Plan = apps.get_model("billing", "Plan")
    Plan.objects.filter(is_trial=True).update(model_tier="mini")


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0034_alter_aimodel_min_tier_alter_chatbot_model"),
        ("billing", "0006_alter_plan_model_tier"),
    ]

    operations = [migrations.RunPython(apply, revert)]
