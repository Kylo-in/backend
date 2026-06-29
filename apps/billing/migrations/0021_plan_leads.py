"""
Add the `leads` entitlement column to Plan and bring existing rows in line.

The Leads page is a paid product surface (like Analytics and the Conversations
inbox) — it's the natural companion to Conversations, since every lead is
captured inside a conversation. So the access matrix mirrors `conversations`
exactly:

    Plan         Leads
    Trial          ✗
    Free           ✗
    Launch         ✓
    Growth         ✓
    Scale          ✓
    Enterprise     ✓

AddField defaults every existing row to False; the data step then copies the
intended access from `conversations` (the same plans that grant the inbox grant
leads). Self-contained so the gate works right after `migrate`, with no
dependency on re-running `seed_plans`. Idempotent; touches only this one flag.
"""
from django.db import migrations, models


def leads_follows_conversations(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.filter(conversations=True).update(leads=True)
    Plan.objects.filter(conversations=False).update(leads=False)


def noop(apps, schema_editor):
    # Non-reversible by design — the entitlement matrix above is the source of
    # truth, mirroring 0017_sync_plan_entitlement_flags.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0020_subscription_card_expiry_month_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="leads",
            field=models.BooleanField(
                default=False,
                help_text="Access the Leads page (captured contacts, attribution, CSV export).",
            ),
        ),
        migrations.RunPython(leads_follows_conversations, noop),
    ]
