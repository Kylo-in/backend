# Adds the extra fields captured by the redesigned 5-step onboarding flow
# (see frontend/src/features/onboarding/OnboardingPage.jsx):
#
#   primary_language        — "Languages & scale" step, chip selector.
#   monthly_volume_estimate — same step, chip selector.
#   deployment_channels     — "What it should do" step, multi-select chips
#                             (Website / WhatsApp / Instagram / …).
#
# All three are optional at the DB level so existing users created before
# this migration aren't blocked on backfill; the serializer decides what's
# required for `is_onboarded` to flip.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0008_onboarding_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="primary_language",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="user",
            name="monthly_volume_estimate",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="user",
            name="deployment_channels",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
