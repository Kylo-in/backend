# Create the RoutingDecision table — one row per assistant message capturing
# the upstream retrieval signal and what the router decided.
#
# Lean V1 per "Kylo — Routing Observability & Optimization" §2.2. Shadow
# routing, escalation reasons, and A/B fields are deliberately deferred — they
# get added once real traffic has shown which threshold cuts actually matter.
#
# Writes are async (Celery task fired on transaction.on_commit). The model is
# self-contained: no other table changes, no backfill, no data loss risk.

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0036_chatbot_model_fk"),
    ]

    operations = [
        migrations.CreateModel(
            name="RoutingDecision",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "similarity_score",
                    models.FloatField(
                        blank=True,
                        null=True,
                        help_text="Top cosine-similarity match from the knowledge base "
                                  "(1.0 = perfect, 0 = orthogonal). Null when no retrieval ran.",
                    ),
                ),
                (
                    "chunk_ids",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text="IDs of every KB chunk seen this turn — used to debug routing "
                                  "when an answer rates poorly.",
                    ),
                ),
                (
                    "retrieval_source",
                    models.CharField(
                        choices=[
                            ("rag", "Plain RAG"),
                            ("tool_search", "Tool search"),
                            ("hybrid", "RAG preload + tool search"),
                            ("none", "No retrieval"),
                        ],
                        default="none",
                        max_length=16,
                    ),
                ),
                (
                    "selected_tier",
                    models.CharField(
                        blank=True,
                        max_length=16,
                        help_text="Quality tier the router landed on (nano | standard | "
                                  "advanced | premium | flagship). Backfilled when "
                                  "AIModel.quality_tier lands; reads AIModel.min_tier today "
                                  "as a stopgap.",
                    ),
                ),
                (
                    "selected_model",
                    models.CharField(
                        blank=True,
                        max_length=64,
                        help_text="api_id of the model that actually ran (e.g. 'gpt-4o-mini').",
                    ),
                ),
                ("latency_ms", models.PositiveIntegerField(default=0)),
                ("input_tokens", models.PositiveIntegerField(default=0)),
                ("output_tokens", models.PositiveIntegerField(default=0)),
                (
                    "cost_usd",
                    models.DecimalField(decimal_places=6, default=0, max_digits=10),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                (
                    "chatbot",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="routing_decisions",
                        to="chatbots.chatbot",
                    ),
                ),
                (
                    "conversation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="routing_decisions",
                        to="chatbots.conversation",
                    ),
                ),
                (
                    "message",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="routing_decision",
                        to="chatbots.message",
                    ),
                ),
            ],
            options={
                "db_table": "routing_decisions",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["chatbot", "-created_at"],
                        name="routing_dec_chatbot_d50abb_idx",
                    ),
                    models.Index(
                        fields=["selected_tier", "-created_at"],
                        name="routing_dec_selecte_a5b6ce_idx",
                    ),
                    models.Index(
                        fields=["retrieval_source", "-created_at"],
                        name="routing_dec_retriev_c8d934_idx",
                    ),
                ],
            },
        ),
    ]
