# Adds the "agent" role to Message.role for live-chat human replies.
#
# Field type is unchanged (CharField), only the choices list grows.
# This is a no-op on the database for most backends but Django still tracks
# the choices in model state, so the migration captures the intent and keeps
# `manage.py makemigrations` clean for future schema diffs.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0023_chatbot_bot_mode"),
    ]

    operations = [
        migrations.AlterField(
            model_name="message",
            name="role",
            field=models.CharField(
                choices=[
                    ("user", "User"),
                    ("assistant", "Assistant"),
                    ("system", "System"),
                    ("agent", "Agent"),
                ],
                max_length=20,
            ),
        ),
    ]
