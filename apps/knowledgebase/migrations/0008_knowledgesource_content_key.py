from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("knowledgebase", "0007_library_attachments"),
    ]

    operations = [
        migrations.AddField(
            model_name="knowledgesource",
            name="content_key",
            field=models.CharField(blank=True, max_length=100, null=True),
        ),
    ]
