import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def create_attachments(apps, schema_editor):
    """One attachment row per existing (chatbot, source) ownership pair.

    The source-level is_active (old per-bot pause, since sources were
    bot-owned) maps onto the attachment; the source-level flag is reset to
    True so the library never hides a source globally by accident.
    """
    KnowledgeSource = apps.get_model("knowledgebase", "KnowledgeSource")
    Attachment = apps.get_model("knowledgebase", "ChatbotSourceAttachment")

    rows = []
    for ks in KnowledgeSource.objects.exclude(chatbot__isnull=True).only(
        "id", "chatbot_id", "is_active", "user_id"
    ):
        rows.append(Attachment(
            id=uuid.uuid4(),
            chatbot_id=ks.chatbot_id,
            source_id=ks.id,
            is_active=ks.is_active,
            attached_by_id=ks.user_id,
        ))
    Attachment.objects.bulk_create(rows, ignore_conflicts=True)
    KnowledgeSource.objects.filter(is_active=False).update(is_active=True)


def drop_attachments(apps, schema_editor):
    Attachment = apps.get_model("knowledgebase", "ChatbotSourceAttachment")
    Attachment.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0001_initial"),
        ("knowledgebase", "0006_alter_knowledgesource_source_type_textsnippet"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="knowledgesource",
            name="chatbot",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="knowledge_sources",
                to="chatbots.chatbot",
            ),
        ),
        migrations.CreateModel(
            name="ChatbotSourceAttachment",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("is_active", models.BooleanField(db_index=True, default=True)),
                ("attached_at", models.DateTimeField(auto_now_add=True)),
                ("chatbot", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="source_attachments", to="chatbots.chatbot")),
                ("source", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="attachments", to="knowledgebase.knowledgesource")),
                ("attached_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"db_table": "chatbot_source_attachments"},
        ),
        migrations.AddConstraint(
            model_name="chatbotsourceattachment",
            constraint=models.UniqueConstraint(fields=("chatbot", "source"), name="uniq_attachment_per_pair"),
        ),
        migrations.AddIndex(
            model_name="chatbotsourceattachment",
            index=models.Index(fields=["chatbot", "is_active"], name="kb_attach_bot_active_idx"),
        ),
        migrations.RunPython(create_attachments, drop_attachments),
    ]
