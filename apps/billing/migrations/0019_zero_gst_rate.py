# apps/billing/migrations/0019_zero_gst_rate.py
#
# Kylo is not GST-registered yet, so invoices must be issued at the plan price
# with NO tax added. Previously Plan.gst_rate defaulted to 18.00, which made
# every invoice total = price * 1.18 (e.g. ₹1499 → ₹1768.82) while Razorpay
# only captured the bare price — the tax document disagreed with the actual
# charge.
#
# This migration:
#   1. Brings the field default in line with the new business reality (0.00).
#   2. Zeroes gst_rate on every EXISTING Plan row (the default change alone
#      doesn't touch rows already in the DB).
#
# Reverse restores 18.00 for a clean rollback. When GST registration completes,
# add a follow-up migration (or update via admin) to set the live rate again.

from django.db import migrations, models


def zero_gst(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.update(gst_rate=0)


def restore_gst(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.update(gst_rate=18)


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0018_invoice_idempotency"),
    ]

    operations = [
        migrations.AlterField(
            model_name="plan",
            name="gst_rate",
            field=models.DecimalField(max_digits=5, decimal_places=2, default=0.00),
        ),
        migrations.RunPython(zero_gst, restore_gst),
    ]
