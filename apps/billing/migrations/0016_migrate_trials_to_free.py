# Retire the 7-day trial: ensure a standing Free plan exists, then move every
# trial / trial-expired / pending subscription onto it as an ACTIVE free sub.
#
# Idempotent + self-sufficient: if seed_plans already created the Free plan we
# reuse it; otherwise we clone the existing Trial plan (guaranteed-valid field
# values) into a Free plan. Reverse is a no-op (we don't recreate trials).
from django.db import migrations


def migrate_trials_to_free(apps, schema_editor):
    from django.utils import timezone

    Plan = apps.get_model("billing", "Plan")
    Subscription = apps.get_model("billing", "Subscription")

    free = Plan.objects.filter(is_free=True).first()
    if free is None:
        # Clone the trial plan so all required columns get valid values.
        trial = Plan.objects.filter(is_trial=True).order_by("version").first()
        if trial is not None:
            free = Plan.objects.get(pk=trial.pk)
            free.pk = None
            free.id = None
            free.name = "free"
            free.display_name = "Free"
            free.is_trial = False
            free.is_free = True
            free.is_active = True
            free.sort_order = 0
            free.max_conversations_per_month = 50
            free.razorpay_plan_id = ""
            free.save()

    if free is None:
        # No trial plan to clone and no Free seeded — nothing to migrate.
        return

    now = timezone.now()
    Subscription.objects.filter(
        status__in=["trial", "trial_expired", "pending"]
    ).update(
        plan=free,
        status="active",
        trial_end=None,
        current_period_start=now,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0015_plan_is_free"),
    ]

    operations = [
        migrations.RunPython(migrate_trials_to_free, migrations.RunPython.noop),
    ]
