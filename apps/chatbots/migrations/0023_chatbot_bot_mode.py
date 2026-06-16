# Adds Chatbot.bot_mode — chosen once in the wizard.
#
# Default 'ai_only' so existing bots keep their current behaviour unchanged.
# Users who want live-chat opt in explicitly via the wizard step / edit tab.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0022_seed_template_tools"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatbot",
            name="bot_mode",
            field=models.CharField(
                choices=[
                    ("ai_only", "AI only"),
                    ("ai_with_live_chat", "AI + Live chat"),
                ],
                default="ai_only",
                db_index=True,
                max_length=20,
                help_text=(
                    "Whether a human can step into conversations. "
                    "ai_only = pure AI. ai_with_live_chat = AI + agent inbox + handoff."
                ),
            ),
        ),
    ]
