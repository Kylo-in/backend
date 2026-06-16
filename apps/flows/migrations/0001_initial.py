# Generated migration for flows app
import uuid
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ("chatbots", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="FlowDefinition",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(default="Default Flow", max_length=200)),
                ("mode", models.CharField(
                    choices=[("static", "Static — scripted flow only"),
                             ("dynamic", "Dynamic — flow + AI fallback"),
                             ("rag_only", "RAG Only — no flow")],
                    default="rag_only", max_length=20)),
                ("is_active", models.BooleanField(default=False)),
                ("nodes", models.JSONField(blank=True, default=list)),
                ("edges", models.JSONField(blank=True, default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("chatbot", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="flow_definition",
                    to="chatbots.chatbot")),
            ],
            options={"db_table": "flow_definitions"},
        ),
        migrations.CreateModel(
            name="WebhookConfig",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("node_id", models.CharField(help_text="Flow node ID that triggers this webhook", max_length=100)),
                ("trigger", models.CharField(
                    choices=[("node_enter", "On entering node"), ("node_exit", "On leaving node")],
                    default="node_enter", max_length=20)),
                ("name", models.CharField(max_length=200)),
                ("url", models.TextField(help_text="Endpoint URL. Supports {{ variable }} interpolation.")),
                ("method", models.CharField(
                    choices=[("POST", "POST"), ("GET", "GET"), ("PUT", "PUT"), ("PATCH", "PATCH")],
                    default="POST", max_length=10)),
                ("headers", models.JSONField(blank=True, default=dict)),
                ("body", models.JSONField(blank=True, default=dict)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("flow", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="webhooks",
                    to="flows.flowdefinition")),
            ],
            options={"db_table": "webhook_configs"},
        ),
        migrations.CreateModel(
            name="FlowSession",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("current_node_id", models.CharField(blank=True, max_length=100)),
                ("collected_data", models.JSONField(blank=True, default=dict)),
                ("is_complete", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("conversation", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="flow_session",
                    to="chatbots.conversation")),
                ("flow", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="sessions",
                    to="flows.flowdefinition")),
            ],
            options={"db_table": "flow_sessions"},
        ),
        migrations.CreateModel(
            name="LeadCapture",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("data", models.JSONField(default=dict)),
                ("webhook_fired", models.BooleanField(default=False)),
                ("webhook_response", models.JSONField(blank=True, default=dict)),
                ("webhook_error", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("chatbot", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="leads",
                    to="chatbots.chatbot")),
                ("conversation", models.ForeignKey(
                    blank=True, null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="leads",
                    to="chatbots.conversation")),
                ("flow", models.ForeignKey(
                    blank=True, null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="leads",
                    to="flows.flowdefinition")),
            ],
            options={"db_table": "lead_captures", "ordering": ["-created_at"]},
        ),
        migrations.CreateModel(
            name="WebhookLog",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("status", models.CharField(
                    choices=[("success", "Success"), ("failed", "Failed"), ("pending", "Pending")],
                    default="pending", max_length=20)),
                ("http_status", models.IntegerField(blank=True, null=True)),
                ("request_body", models.JSONField(blank=True, default=dict)),
                ("response_body", models.TextField(blank=True)),
                ("error", models.TextField(blank=True)),
                ("duration_ms", models.IntegerField(default=0)),
                ("fired_at", models.DateTimeField(auto_now_add=True)),
                ("lead", models.ForeignKey(
                    blank=True, null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="webhook_logs",
                    to="flows.leadcapture")),
                ("webhook", models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="logs",
                    to="flows.webhookconfig")),
            ],
            options={"db_table": "webhook_logs", "ordering": ["-fired_at"]},
        ),
        migrations.AddIndex(
            model_name="leadcapture",
            index=models.Index(fields=["chatbot", "-created_at"], name="lead_captures_chatbot_idx"),
        ),
        migrations.AddIndex(
            model_name="webhookconfig",
            index=models.Index(fields=["flow", "node_id"], name="webhook_configs_flow_node_idx"),
        ),
    ]
