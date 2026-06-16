"""
Migration 0004 — Billing v1 schema additions.

Adds the foundation for invoice-aware checkout, GST handling, dunning, and
webhook idempotency. Plan SKUs (Launch / Growth / Scale) are NOT changed by
this migration — that happens in a follow-up 0005 once the new Razorpay
plans are provisioned.

Highlights:
  - Plan.max_messages_per_month  →  Plan.max_conversations_per_month
    Existing integer values are divided by 6 (≈ messages per conversation).
  - New Plan fields: gst_rate, hsn_code, model_tier.
  - New Subscription fields: dunning (last/next/retry), GST (number + state),
    pending_plan (deferred downgrade), past_due status.
  - New models: WebhookEvent (idempotency by Razorpay event_id),
    Invoice (GST tax invoice), InvoiceCounter (gapless numbering).
"""

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


# ─────────────────────────────────────────────────────────────────────────────
# Data conversion: messages → conversations (÷ 6, ceiling at 1 for paid plans)
# ─────────────────────────────────────────────────────────────────────────────

def _scale_messages_to_conversations(apps, schema_editor):
    """
    Pre-migration row values were in messages (e.g. Starter=3000). Divide by
    6 to land on conversation counts (Starter=500). Skip the sentinel -1
    (unlimited) and 0 (trial). Round up so a 3000-msg plan doesn't degrade to
    499 conv.
    """
    Plan = apps.get_model("billing", "Plan")
    for plan in Plan.objects.all():
        v = plan.max_conversations_per_month
        if v in (-1, 0):
            continue
        # Ceiling division
        plan.max_conversations_per_month = (v + 5) // 6
        plan.save(update_fields=["max_conversations_per_month"])


def _scale_conversations_to_messages(apps, schema_editor):
    """Reverse: multiply by 6. Lossy for any value not divisible by 6."""
    Plan = apps.get_model("billing", "Plan")
    for plan in Plan.objects.all():
        v = plan.max_conversations_per_month
        if v in (-1, 0):
            continue
        plan.max_conversations_per_month = v * 6
        plan.save(update_fields=["max_conversations_per_month"])


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0003_alter_plan_options_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # ── Plan: rename limit field + apply value scaling ──────────────────
        migrations.RenameField(
            model_name="plan",
            old_name="max_messages_per_month",
            new_name="max_conversations_per_month",
        ),
        migrations.AlterField(
            model_name="plan",
            name="max_conversations_per_month",
            field=models.IntegerField(default=500),
        ),
        migrations.RunPython(
            _scale_messages_to_conversations,
            _scale_conversations_to_messages,
        ),

        # ── Plan: new GST + model-tier fields ───────────────────────────────
        migrations.AddField(
            model_name="plan",
            name="gst_rate",
            field=models.DecimalField(decimal_places=2, default=18.00, max_digits=5),
        ),
        migrations.AddField(
            model_name="plan",
            name="hsn_code",
            field=models.CharField(default="998314", max_length=10),
        ),
        migrations.AddField(
            model_name="plan",
            name="model_tier",
            field=models.CharField(
                choices=[
                    ("mini",  "Mini only"),
                    ("mixed", "Mini + GPT-4o"),
                    ("all",   "All models"),
                ],
                default="mini",
                max_length=10,
            ),
        ),

        # ── Subscription: dunning + GST + deferred downgrade ────────────────
        migrations.AddField(
            model_name="subscription",
            name="last_payment_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="subscription",
            name="next_payment_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="subscription",
            name="retry_count",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="subscription",
            name="gst_number",
            field=models.CharField(blank=True, max_length=15),
        ),
        migrations.AddField(
            model_name="subscription",
            name="billing_state_code",
            field=models.CharField(blank=True, max_length=2),
        ),
        migrations.AddField(
            model_name="subscription",
            name="pending_plan",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="pending_subscriptions",
                to="billing.plan",
            ),
        ),

        # ── Subscription: status choices gain past_due ──────────────────────
        migrations.AlterField(
            model_name="subscription",
            name="status",
            field=models.CharField(
                choices=[
                    ("trial",         "Trial"),
                    ("trial_expired", "Trial Expired"),
                    ("active",        "Active"),
                    ("past_due",      "Past Due"),
                    ("halted",        "Halted"),
                    ("cancelled",     "Cancelled"),
                    ("pending",       "Pending"),
                    ("expired",       "Expired"),
                    ("paused",        "Paused"),
                ],
                db_index=True,
                default="trial",
                max_length=20,
            ),
        ),

        # ── WebhookEvent — idempotency by Razorpay event_id ─────────────────
        migrations.CreateModel(
            name="WebhookEvent",
            fields=[
                ("id",         models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_id",   models.CharField(max_length=100, unique=True)),
                ("event_type", models.CharField(max_length=50)),
                ("status", models.CharField(
                    choices=[
                        ("received",  "Received"),
                        ("processed", "Processed"),
                        ("failed",    "Failed"),
                        ("ignored",   "Ignored"),
                    ],
                    db_index=True,
                    default="received",
                    max_length=20,
                )),
                ("raw_payload",  models.JSONField()),
                ("error",        models.TextField(blank=True)),
                ("received_at",  models.DateTimeField(auto_now_add=True)),
                ("processed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "webhook_events",
                "indexes": [
                    models.Index(
                        fields=["event_type", "status"],
                        name="webhook_eve_event_t_15f970_idx",
                    ),
                    models.Index(
                        fields=["received_at"],
                        name="webhook_eve_receive_efc95e_idx",
                    ),
                ],
            },
        ),

        # ── InvoiceCounter — gapless numbering per fiscal year ──────────────
        migrations.CreateModel(
            name="InvoiceCounter",
            fields=[
                ("id",          models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("fiscal_year", models.CharField(max_length=7, unique=True)),
                ("last_number", models.PositiveIntegerField(default=0)),
                ("updated_at",  models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "invoice_counters",
            },
        ),

        # ── Invoice — Indian GST tax invoice ───────────────────────────────
        migrations.CreateModel(
            name="Invoice",
            fields=[
                ("id",              models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("invoice_number",  models.CharField(max_length=30, unique=True)),
                ("issued_at",       models.DateTimeField(default=django.utils.timezone.now)),
                ("period_start",    models.DateField()),
                ("period_end",      models.DateField()),
                ("subtotal_inr",    models.DecimalField(decimal_places=2, max_digits=10)),
                ("cgst_inr",        models.DecimalField(decimal_places=2, default=0, max_digits=10)),
                ("sgst_inr",        models.DecimalField(decimal_places=2, default=0, max_digits=10)),
                ("igst_inr",        models.DecimalField(decimal_places=2, default=0, max_digits=10)),
                ("total_inr",       models.DecimalField(decimal_places=2, max_digits=10)),
                ("gstin",           models.CharField(blank=True, max_length=15)),
                ("place_of_supply", models.CharField(max_length=2)),
                ("hsn_code",        models.CharField(default="998314", max_length=10)),
                ("pdf_url",         models.URLField(blank=True)),
                ("status", models.CharField(
                    choices=[
                        ("draft",    "Draft"),
                        ("issued",   "Issued"),
                        ("paid",     "Paid"),
                        ("void",     "Void"),
                        ("refunded", "Refunded"),
                    ],
                    db_index=True,
                    default="draft",
                    max_length=20,
                )),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("payment", models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="invoices",
                    to="billing.payment",
                )),
                ("subscription", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="invoices",
                    to="billing.subscription",
                )),
            ],
            options={
                "db_table": "invoices",
                "indexes": [
                    models.Index(
                        fields=["subscription", "issued_at"],
                        name="invoices_subscri_96891d_idx",
                    ),
                    models.Index(
                        fields=["status"],
                        name="invoices_status_07776b_idx",
                    ),
                ],
            },
        ),
    ]
