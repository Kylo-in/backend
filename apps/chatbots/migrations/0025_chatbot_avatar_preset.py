from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Adds Chatbot.avatar_preset.

    Depends on BOTH 0024_message_role_agent (the real chatbots leaf) and the
    no-op stub 0008_chatbot_avatar_preset (an earlier mis-numbered attempt
    that left an orphan branch in the migration graph). Listing both parents
    here turns this into a merge migration: Django collapses the two leaves
    into one and the graph becomes linear again.
    """

    dependencies = [
        ("chatbots", "0024_message_role_agent"),
        ("chatbots", "0008_chatbot_avatar_preset"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatbot",
            name="avatar_preset",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Frontend preset id when no custom Avatar is attached.",
                max_length=32,
            ),
        ),
    ]
