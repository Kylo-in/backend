# Migration — adds rating + rating_comment to Message model

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0018_rename_chatbot_tmpl_active_order_idx_chatbot_tem_is_acti_2405e4_idx_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="message",
            name="rating",
            field=models.CharField(
                max_length=4,
                choices=[("up", "Thumbs Up"), ("down", "Thumbs Down")],
                null=True,
                blank=True,
                db_index=True,
                help_text="Visitor rating on this assistant message. Null = not rated.",
            ),
        ),
        migrations.AddField(
            model_name="message",
            name="rating_comment",
            field=models.TextField(
                blank=True,
                default="",
                help_text="Optional free-text comment left when visitor rates thumbs-down.",
            ),
        ),
    ]
