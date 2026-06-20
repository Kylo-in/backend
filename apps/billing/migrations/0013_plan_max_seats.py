# Team seats per plan (Team & Permissions — Epic 1/6).
#
# Seats count the owner + active members + pending invites. Launch ladder:
#   Free/Trial 1 · Launch 2 · Growth 7 · Scale 15 · Enterprise unlimited (-1)
#
# NOTE: these seat counts are an initial product call, not derived from a
# confirmed pricing sheet — adjust in admin / seed if the packaging changes.
from django.db import migrations, models


FORWARD = {
    "trial":            1,
    "launch_v1":        2,
    "launch_annual_v1": 2,
    "growth_v1":        7,
    "growth_annual_v1": 7,
    "scale_v1":         15,
    "scale_annual_v1":  15,
    "enterprise":       -1,
}


def set_seats(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for name, seats in FORWARD.items():
        Plan.objects.filter(name=name).update(max_seats=seats)


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0012_plan_feature_flags_and_kb_recalibration"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="max_seats",
            field=models.IntegerField(
                default=1,
                help_text="Team seats incl. owner + pending invites. -1 = unlimited.",
            ),
        ),
        migrations.RunPython(set_seats, noop),
    ]
