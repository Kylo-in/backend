# Enterprise must unlock every model. Some DBs seeded the Enterprise row before
# Plan.model_tier existed, so it defaulted to "mini" (3 models) — a gating bug
# that also made the pricing surface under-report Enterprise. Align with the
# seed intent. Idempotent; reverse is a deliberate no-op (don't re-break it).
from django.db import migrations


def fix(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.filter(name="enterprise").update(model_tier="all")


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0006_alter_plan_model_tier"),
    ]

    operations = [migrations.RunPython(fix, migrations.RunPython.noop)]
