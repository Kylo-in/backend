# Cost provenance for the AIModel registry + a snapshot flag on RoutingDecision.
#
# The seeded per-token prices (migration 0033) are hand-entered; several are
# estimates for unreleased models. Until someone confirms a price against a real
# provider quote, any margin computed from it is a guess. So:
#
#   • AIModel.cost_verified / cost_source — mark which prices are confirmed.
#   • RoutingDecision.cost_estimated — point-in-time snapshot so the cost
#     dashboard can split confirmed vs estimated margin.
#
# Backfill is deliberately conservative: EVERY row starts cost_verified=False
# (nobody has verified the current price yet), with a cost_source hint that
# distinguishes "real model, confirm the live rate" from "estimate, unreleased
# model". An operator ticks cost_verified in admin once a price is confirmed.
from django.db import migrations, models


# Real, released OpenAI models whose seeded price came from the published list
# (still needs a current-rate confirmation, but it isn't a fabricated number).
_REAL_MODELS = {
    "gpt-4o", "gpt-4o-mini", "gpt-4", "gpt-3.5-turbo", "gpt-4-turbo-preview",
}


def backfill(apps, schema_editor):
    AIModel = apps.get_model("chatbots", "AIModel")
    for m in AIModel.objects.all():
        if m.api_id in _REAL_MODELS:
            m.cost_source = (
                "seed price from OpenAI's published list — confirm the current "
                "rate, then tick cost_verified"
            )
        else:
            m.cost_source = (
                "estimate — unreleased/unconfirmed model; verify before trusting "
                "margins"
            )
        # cost_verified intentionally left False for ALL rows: no current price
        # has actually been confirmed yet.
        m.save(update_fields=["cost_source"])


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0040_chatbot_quality_tier_bounds"),
    ]

    operations = [
        migrations.AddField(
            model_name="aimodel",
            name="cost_verified",
            field=models.BooleanField(
                default=False,
                help_text="True only when input/output cost is confirmed against a real "
                          "provider price. False = estimate; margins built on it are flagged.",
            ),
        ),
        migrations.AddField(
            model_name="aimodel",
            name="cost_source",
            field=models.CharField(
                max_length=120, blank=True, default="",
                help_text="Where the price came from, e.g. 'openai.com/pricing 2026-06-19' "
                          "or 'estimate — unreleased model'.",
            ),
        ),
        migrations.AddField(
            model_name="routingdecision",
            name="cost_estimated",
            field=models.BooleanField(
                default=False,
                help_text="True if cost_usd was derived from an UNVERIFIED model price.",
            ),
        ),
        migrations.RunPython(backfill, noop),
    ]
