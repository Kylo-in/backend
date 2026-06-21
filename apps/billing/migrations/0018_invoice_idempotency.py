# apps/billing/migrations/0018_invoice_idempotency.py
#
# Charge-scoped invoice idempotency: a Razorpay payment id + source tag on
# Invoice, plus a PARTIAL unique constraint so one capture maps to exactly one
# tax invoice. Backfill-safe — every existing Invoice has a blank
# razorpay_payment_id and is excluded by the constraint's condition, so this
# migration cannot fail on historical data.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0017_sync_plan_entitlement_flags"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="razorpay_payment_id",
            field=models.CharField(blank=True, db_index=True, max_length=100),
        ),
        migrations.AddField(
            model_name="invoice",
            name="source",
            field=models.CharField(
                blank=True,
                choices=[
                    ("webhook", "Webhook"),
                    ("reconciler", "Reconciler"),
                    ("backfill", "Backfill"),
                    ("upgrade", "Upgrade"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="invoice",
            constraint=models.UniqueConstraint(
                fields=["razorpay_payment_id"],
                condition=models.Q(razorpay_payment_id__gt=""),
                name="uniq_invoice_razorpay_payment_id_nonblank",
            ),
        ),
    ]
