# Add a role to TeamMembership and backfill it from existing can_* permissions.
#
# Roles (member-side; the Owner is the account User itself):
#   admin  → create + edit + delete
#   editor → create + edit            (no delete)
#   viewer → none
#
# Backfill heuristic for rows created before roles existed: infer the closest
# role from the stored permissions; anything that doesn't match a clean role
# default falls back to "editor" (the historical default), and the can_* flags
# are left untouched so it simply shows as "Custom" in the UI.
from django.db import migrations, models


def backfill_roles(apps, schema_editor):
    TeamMembership = apps.get_model("users", "TeamMembership")
    for m in TeamMembership.objects.all():
        c, e, d = m.can_create, m.can_edit, m.can_delete
        if c and e and d:
            m.role = "admin"
        elif not c and not e and not d:
            m.role = "viewer"
        else:
            m.role = "editor"   # create+edit (or any partial) → editor; can_* unchanged
        m.save(update_fields=["role"])


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0012_teammembership"),
    ]

    operations = [
        migrations.AddField(
            model_name="teammembership",
            name="role",
            field=models.CharField(
                max_length=10,
                default="editor",
                choices=[("admin", "Admin"), ("editor", "Editor"), ("viewer", "Viewer")],
                help_text="Member's role. Sets the default chatbot permissions; the "
                          "can_* flags may override them (surfaced as 'Custom').",
            ),
        ),
        migrations.RunPython(backfill_roles, noop),
    ]
