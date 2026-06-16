# Generated for onboarding flow (first-time user setup).
#
# Adds the fields captured by the multi-step OnboardingPage on first login:
#   - is_onboarded / onboarding_completed_at — gate that redirects unfinished
#     users back to /onboarding instead of /chatbots.
#   - role / company_name / team_size / business_type / use_case
#     / referral_source / product_website — the answers themselves.
#
# All fields are nullable / blank-able so existing users (created before this
# migration) don't block on backfill. The serializer enforces required fields
# at the API boundary, not the DB.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0007_user_profile_picture_url"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="is_onboarded",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="user",
            name="onboarding_completed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="user",
            name="role",
            field=models.CharField(blank=True, max_length=120),
        ),
        migrations.AddField(
            model_name="user",
            name="company_name",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name="user",
            name="team_size",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="user",
            name="business_type",
            field=models.CharField(blank=True, max_length=120),
        ),
        migrations.AddField(
            model_name="user",
            name="use_case",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="user",
            name="referral_source",
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name="user",
            name="product_website",
            field=models.URLField(blank=True, max_length=512),
        ),
    ]
