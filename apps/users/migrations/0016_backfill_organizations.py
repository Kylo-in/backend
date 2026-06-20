# Backfill: one Organization (Personal workspace) per User, and link every
# existing TeamMembership to the org owned by its `owner`.
#
# Phase 1, step 2 of the platform plan. Purely additive + idempotent:
#   • get_or_create avoids duplicates on re-run.
#   • Reverse is a no-op — leaving backfilled orgs in place is harmless and
#     avoids destroying data if the migration is rolled back.
from django.db import migrations
from django.utils.text import slugify


def _unique_slug(Organization, base, taken):
    base = (base or "workspace").strip() or "workspace"
    candidate = base
    i = 2
    while candidate in taken or Organization.objects.filter(slug=candidate).exists():
        candidate = f"{base}-{i}"
        i += 1
    taken.add(candidate)
    return candidate


def backfill(apps, schema_editor):
    User = apps.get_model("users", "User")
    Organization = apps.get_model("users", "Organization")
    TeamMembership = apps.get_model("users", "TeamMembership")

    taken = set()
    # One Personal workspace per user.
    for user in User.objects.all().iterator():
        if Organization.objects.filter(owner=user).exists():
            continue
        name = (
            getattr(user, "company_name", "") or "").strip() \
            or (user.full_name or "").strip() \
            or user.email.split("@")[0]
        slug = _unique_slug(Organization, slugify(name) or slugify(user.email.split("@")[0]), taken)
        Organization.objects.create(owner=user, name=name, slug=slug)

    # Link existing memberships to their owner's workspace.
    org_by_owner = {o.owner_id: o for o in Organization.objects.all()}
    for m in TeamMembership.objects.all().iterator():
        org = org_by_owner.get(m.owner_id)
        if org and m.organization_id != org.id:
            m.organization = org
            m.save(update_fields=["organization"])


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0015_organization_teammembership_organization_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
