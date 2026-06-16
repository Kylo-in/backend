# Adds the multi-select primary goals captured by the redesigned step 3
# ("What it should do") of the onboarding flow. Stored as a JSON list since
# the card grid lets users pick more than one goal.
#
# Optional at the DB level (default=list) so existing users created before
# this migration aren't blocked on backfill; the serializer decides what's
# required for is_onboarded to flip.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0009_onboarding_v2_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="goals",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
