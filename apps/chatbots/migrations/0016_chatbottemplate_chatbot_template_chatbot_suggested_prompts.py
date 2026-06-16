# Generated manually — ChatbotTemplate + Chatbot.template FK + Chatbot.suggested_prompts

import uuid
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0015_alter_chatbot_unique_together_and_more"),
    ]

    operations = [
        # ── 1. Create chatbot_templates table ────────────────────────────────
        migrations.CreateModel(
            name="ChatbotTemplate",
            fields=[
                ("id",          models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("slug",        models.CharField(
                    max_length=50,
                    unique=True,
                    choices=[
                        ("customer_support", "Customer Support"),
                        ("sales_assistant",  "Sales Assistant"),
                        ("hr_onboarding",    "HR / Onboarding"),
                        ("lead_gen",         "Lead Generation"),
                    ],
                    help_text="Stable machine identifier. Never change after launch.",
                )),
                ("name",        models.CharField(max_length=100,
                                help_text="Human-readable name shown in the template picker.")),
                ("description", models.TextField(
                                help_text="Short description shown in the template picker UI.")),
                ("icon",        models.CharField(max_length=50, blank=True,
                                help_text="Emoji or icon key shown in the picker.")),
                ("category",    models.CharField(max_length=50, blank=True,
                                help_text="Optional grouping label.")),

                # Default fields that get copied to Chatbot at creation
                ("default_system_prompt",       models.TextField(
                    help_text="Pre-filled system prompt. Supports {bot_name} and {business_context} placeholders."
                )),
                ("default_system_instructions", models.TextField(blank=True, default="")),
                ("default_initial_greeting",    models.CharField(max_length=300)),
                ("default_personality",         models.CharField(max_length=20)),
                ("default_temperature",         models.FloatField(default=0.7)),
                ("default_suggested_prompts",   models.JSONField(
                    default=list,
                    help_text="Clickable starter questions shown in the chat widget.",
                )),

                # Informational guardrails (shown in setup UI)
                ("guardrails", models.JSONField(default=list)),

                # Post-creation setup checklist
                ("setup_checklist", models.JSONField(default=list)),

                # Admin controls
                ("is_active",  models.BooleanField(default=True)),
                ("sort_order", models.PositiveSmallIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "chatbot_templates",
                "ordering": ["sort_order", "created_at"],
            },
        ),
        migrations.AddIndex(
            model_name="chatbottemplate",
            index=models.Index(fields=["is_active", "sort_order"], name="chatbot_tmpl_active_order_idx"),
        ),

        # ── 2. Add Chatbot.suggested_prompts ─────────────────────────────────
        migrations.AddField(
            model_name="chatbot",
            name="suggested_prompts",
            field=models.JSONField(
                default=list,
                blank=True,
                help_text=(
                    "Clickable starter questions shown in the widget. "
                    "Pre-filled from template; user can customise after creation."
                ),
            ),
        ),

        # ── 3. Add Chatbot.template FK ────────────────────────────────────────
        migrations.AddField(
            model_name="chatbot",
            name="template",
            field=models.ForeignKey(
                to="chatbots.ChatbotTemplate",
                on_delete=django.db.models.deletion.SET_NULL,
                null=True,
                blank=True,
                related_name="chatbots",
                help_text="Template this chatbot was created from. Null = started from scratch.",
            ),
        ),
    ]
