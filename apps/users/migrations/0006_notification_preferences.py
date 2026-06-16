# Generated for notification preferences fields.
#
# Adds four BooleanFields on User. Defaults are picked to match the UI's
# initial-state assumption in NotificationsSection.jsx so existing users
# don't get marketing email turned on retroactively.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0005_twofaotptoken"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="notif_security_alerts",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="user",
            name="notif_product_updates",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="user",
            name="notif_weekly_digest",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="user",
            name="notif_marketing",
            field=models.BooleanField(default=False),
        ),
    ]
