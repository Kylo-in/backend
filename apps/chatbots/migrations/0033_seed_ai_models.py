# Seed the AIModel registry with the June 2026 OpenAI-hosted lineup.
# Idempotent (update_or_create by api_id) so it's safe on existing DBs and
# can be re-applied. Prices are USD per 1M tokens (standard tier).
#
# (api_id, label, description, min_tier, is_reasoning, input$, output$, sort, active)
from decimal import Decimal
from django.db import migrations

SEED = [
    ("gpt-5.5",             "GPT-5.5",      "Flagship · most capable", "all",   True,  "5.00",  "30.00",  10,  True),
    ("gpt-5.4",             "GPT-5.4",      "Top reasoning & coding",  "all",   True,  "2.50",  "15.00",  20,  True),
    ("gpt-5.4-mini",        "GPT-5.4 Mini", "Fast mini reasoning",     "mixed", True,  "0.75",  "4.50",   30,  True),
    ("gpt-5.4-nano",        "GPT-5.4 Nano", "Cheapest 5.4-class",      "mini",  True,  "0.20",  "1.25",   40,  True),
    ("gpt-5.2",             "GPT-5.2",      "Previous frontier",       "all",   True,  "1.75",  "14.00",  50,  True),
    ("gpt-5.1",             "GPT-5.1",      "Prior generation",        "all",   True,  "1.25",  "10.00",  60,  True),
    ("gpt-5",               "GPT-5",        "Prior generation",        "all",   True,  "1.25",  "10.00",  70,  True),
    ("gpt-5-mini",          "GPT-5 Mini",   "Economical reasoning",    "mixed", True,  "0.25",  "2.00",   80,  True),
    ("gpt-5-nano",          "GPT-5 Nano",   "Ultra-low cost",          "mini",  True,  "0.05",  "0.40",   90,  True),
    ("o4-mini",             "o4 Mini",      "Compact reasoning",       "mixed", True,  "0.55",  "2.20",  100,  True),
    ("gpt-4o",              "GPT-4o",       "Versatile multimodal",    "mixed", False, "2.50",  "10.00", 110,  True),
    ("gpt-4o-mini",         "GPT-4o Mini",  "Fast & economical",       "mini",  False, "0.15",  "0.60",  120,  True),
    # Legacy — kept valid for old bots but hidden from the picker (is_active=False).
    ("gpt-4-turbo-preview", "GPT-4 Turbo",  "",                        "all",   False, "10.00", "30.00", 200, False),
    ("gpt-4",               "GPT-4",        "",                        "all",   False, "30.00", "60.00", 210, False),
    ("gpt-3.5-turbo",       "GPT-3.5 Turbo","",                        "all",   False, "0.50",  "1.50",  220, False),
]


def seed(apps, schema_editor):
    AIModel = apps.get_model("chatbots", "AIModel")
    for api_id, label, desc, tier, reasoning, cin, cout, order, active in SEED:
        AIModel.objects.update_or_create(
            api_id=api_id,
            defaults=dict(
                label=label,
                description=desc,
                provider="openai",
                min_tier=tier,
                is_reasoning=reasoning,
                input_cost_per_mtok=Decimal(cin),
                output_cost_per_mtok=Decimal(cout),
                sort_order=order,
                is_active=active,
            ),
        )


def unseed(apps, schema_editor):
    AIModel = apps.get_model("chatbots", "AIModel")
    AIModel.objects.filter(api_id__in=[row[0] for row in SEED]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0032_aimodel"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
