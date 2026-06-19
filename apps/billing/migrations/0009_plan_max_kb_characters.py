# Plan.max_kb_characters — the new customer-visible KB cap.
#
# Locked ladder (from the launch pricing conversation):
#   Free       50,000      (~25 pages of text)
#   Launch     2,000,000   (~1,000 pages)
#   Growth     10,000,000  (~5,000 pages)
#   Scale      50,000,000  (~25,000 pages)
#   Enterprise -1          (unlimited)
#
# Legacy gates: `max_pages_scraped` + `max_documents` stay in the schema as
# defense in depth on Free (small numbers fire first), but we loosen them to
# -1 on every paid plan so the character cap is the effective constraint.
#
# This is a Phase-1 schema change. We do NOT drop the legacy fields here —
# the cleanup is queued behind real production data per the data-driven
# rollout pattern.

from django.db import migrations, models


# (display_name lower-case, max_kb_characters, max_pages_scraped, max_documents)
# -1 means unlimited.
_PLAN_CAPS = {
    "trial":      (50_000,     10, 1),
    "free":       (50_000,     10, 1),
    "launch":     (2_000_000,  -1, -1),
    "growth":     (10_000_000, -1, -1),
    "scale":      (50_000_000, -1, -1),
    "enterprise": (-1,         -1, -1),
}


def forwards(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    for plan in Plan.objects.all():
        caps = _PLAN_CAPS.get(plan.display_name.lower())
        if caps is None:
            # Unknown plan row — leave the field at the model default (50K)
            # so it can never silently become unlimited.
            continue
        max_chars, max_pages, max_docs = caps
        plan.max_kb_characters = max_chars
        plan.max_pages_scraped = max_pages
        plan.max_documents = max_docs
        plan.save(update_fields=[
            "max_kb_characters", "max_pages_scraped", "max_documents",
        ])


def reverse(apps, schema_editor):
    # Best-effort restore — we don't try to recover the original page/doc caps
    # because the migration runs once on rollout.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0008_plan_allowed_quality_tiers"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="max_kb_characters",
            field=models.IntegerField(default=50000),
        ),
        migrations.RunPython(forwards, reverse),
    ]
