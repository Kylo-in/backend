from django.db import migrations, models


class Migration(migrations.Migration):
    """Enforce one source per identity per account. Safe to add now: 0009 has
    already merged/disambiguated every duplicate content_key."""

    dependencies = [
        ("knowledgebase", "0009_backfill_and_dedupe_sources"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="knowledgesource",
            constraint=models.UniqueConstraint(
                fields=("user", "content_key"),
                name="uniq_source_identity_per_account",
            ),
        ),
    ]
