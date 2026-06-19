# Drop the trial budget from 700 → 50 so the trial period reads as a 7-day
# preview of Free (Nano AI, 50 conversations) rather than a generous loss-
# leader followed by a 14× cliff to the Free plan.
#
# Two changes:
#   1. AlterField — model default goes 700 → 50. New trial subscriptions
#      created in the future inherit the lower budget.
#   2. RunPython — clamp existing trial subscriptions that still have the old
#      700 budget down to 50. Subscriptions that have already consumed more
#      than 50 messages are left alone (no clawback — we don't yank a budget
#      a user has been using). Anyone NOT on trial is untouched.

from django.db import migrations, models


def forwards(apps, schema_editor):
    Subscription = apps.get_model("billing", "Subscription")
    # Only clamp trial rows that are clearly running on the old 700 budget
    # AND haven't already used more than the new cap (don't yank from users
    # who've already been issued the larger budget mid-trial).
    Subscription.objects.filter(
        status="trial",
        trial_messages_total=700,
        trial_messages_used__lte=50,
    ).update(trial_messages_total=50)


def reverse(apps, schema_editor):
    Subscription = apps.get_model("billing", "Subscription")
    # Best-effort: re-inflate any 50-budget trial rows. Won't be perfect if
    # a customer had a different historical budget — that's fine for a
    # rollback of a single migration.
    Subscription.objects.filter(
        status="trial", trial_messages_total=50,
    ).update(trial_messages_total=700)


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0009_plan_max_kb_characters"),
    ]

    operations = [
        migrations.AlterField(
            model_name="subscription",
            name="trial_messages_total",
            field=models.PositiveIntegerField(default=50),
        ),
        migrations.RunPython(forwards, reverse),
    ]
