"""
Migration 0002 — Billing v2
- Plan: add version, is_trial, requires_sales_call; remove is_free / max_whatsapp_numbers
- Subscription: add trial_messages_used, trial_messages_total; update status choices + default;
                add trial_end index
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0001_initial"),
    ]

    operations = [
        # ── Plan: new fields ────────────────────────────────────────────
        migrations.AddField(
            model_name="plan",
            name="version",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="plan",
            name="is_trial",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="plan",
            name="requires_sales_call",
            field=models.BooleanField(default=False),
        ),

        # ── Plan: remove obsolete fields ────────────────────────────────
        migrations.RemoveField(model_name="plan", name="is_free"),
        migrations.RemoveField(model_name="plan", name="max_whatsapp_numbers"),

        # ── Subscription: trial message tracking ────────────────────────
        migrations.AddField(
            model_name="subscription",
            name="trial_messages_used",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="subscription",
            name="trial_messages_total",
            field=models.PositiveIntegerField(default=700),
        ),

        # ── Subscription: update status choices + default ───────────────
        migrations.AlterField(
            model_name="subscription",
            name="status",
            field=models.CharField(
                max_length=20,
                db_index=True,
                default="trial",
                choices=[
                    ("trial",         "Trial"),
                    ("trial_expired", "Trial Expired"),
                    ("active",        "Active"),
                    ("halted",        "Halted"),
                    ("cancelled",     "Cancelled"),
                    ("pending",       "Pending"),
                    ("expired",       "Expired"),
                    ("paused",        "Paused"),
                ],
            ),
        ),

        # ── Subscription: index on trial_end ────────────────────────────
        migrations.AddIndex(
            model_name="subscription",
            index=models.Index(fields=["trial_end"], name="subscriptio_trial_end_idx"),
        ),
    ]
