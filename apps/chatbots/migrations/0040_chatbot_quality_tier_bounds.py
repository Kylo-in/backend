# Per-bot quality-tier bounds (architecture §6).
# Additive: both default to "auto", so existing bots keep current routing
# behaviour (router clamped only by the plan) until a user narrows the range.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0039_aimodel_quality_tier"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatbot",
            name="minimum_quality_tier",
            field=models.CharField(
                max_length=16,
                default="auto",
                choices=[
                    ("auto", "Automatic"),
                    ("nano", "Nano AI"),
                    ("standard", "Standard AI"),
                    ("advanced", "Advanced AI"),
                    ("premium", "Premium AI"),
                    ("flagship", "Flagship AI"),
                ],
                help_text="Lowest quality tier the router may use for this bot. 'auto' = no floor.",
            ),
        ),
        migrations.AddField(
            model_name="chatbot",
            name="maximum_quality_tier",
            field=models.CharField(
                max_length=16,
                default="auto",
                choices=[
                    ("auto", "Automatic"),
                    ("nano", "Nano AI"),
                    ("standard", "Standard AI"),
                    ("advanced", "Advanced AI"),
                    ("premium", "Premium AI"),
                    ("flagship", "Flagship AI"),
                ],
                help_text="Highest quality tier the router may use for this bot (still capped by the plan). 'auto' = up to the plan max.",
            ),
        ),
    ]
