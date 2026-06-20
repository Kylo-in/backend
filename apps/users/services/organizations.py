# apps/users/services/organizations.py
#
# Workspace (Organization) resolution helpers — Phase 1 of the platform plan.
#
# A workspace is anchored 1:1 to its owner User, so `account_owner` still
# returns a User and all existing product queries are unchanged. These helpers
# add: a guaranteed Personal workspace per user, access checks, and "which
# workspace is the user currently in" (active org), defaulting to Personal.
#
# Everything here is gated by WORKSPACE_SWITCHER_ENABLED (see services/team.py):
# while the flag is off, membership_for/account_owner keep their legacy
# single-membership behaviour and none of this changes how the app resolves data.

from django.conf import settings
from django.utils.text import slugify


def switcher_enabled() -> bool:
    return getattr(settings, "WORKSPACE_SWITCHER_ENABLED", False)


def workspace_name_for(user) -> str:
    return (getattr(user, "company_name", "") or "").strip() \
        or (user.full_name or "").strip() \
        or user.email.split("@")[0]


def _unique_slug(base: str) -> str:
    from apps.users.models import Organization
    base = slugify(base) or "workspace"
    candidate, i = base, 2
    while Organization.objects.filter(slug=candidate).exists():
        candidate, i = f"{base}-{i}", i + 1
    return candidate


def ensure_personal_org(user):
    """The user's own workspace, created if missing. Idempotent."""
    from apps.users.models import Organization
    org = Organization.objects.filter(owner=user).first()
    if org:
        return org
    name = workspace_name_for(user)
    return Organization.objects.create(owner=user, name=name, slug=_unique_slug(name))


def personal_org_for(user):
    return ensure_personal_org(user)


def can_access_org(user, org) -> bool:
    """Whether `user` may operate in `org` (its owner, or a member of it)."""
    from apps.users.models import TeamMembership
    if org is None or not getattr(user, "id", None):
        return False
    if org.owner_id == user.id:
        return True
    return TeamMembership.objects.filter(member=user, organization=org).exists()


def active_org_for(user):
    """The workspace the user is currently in — defaults to their Personal one.

    Falls back to Personal if the stored active org was revoked/deleted.
    """
    org = getattr(user, "active_organization", None)
    if org and can_access_org(user, org):
        return org
    return personal_org_for(user)


def plan_name_for(org):
    """Display name of the workspace owner's effective plan, or None."""
    try:
        from apps.billing.services.gates_service import get_subscription
        plan = get_subscription(org.owner).get_effective_plan()
        return plan.display_name if plan else None
    except Exception:
        return None


def _workspace_row(org, role, is_active, membership_id=None):
    return {
        "id": str(org.id),
        "name": org.name,
        "slug": org.slug,
        "role": role,                       # owner | admin | editor | viewer
        "plan": plan_name_for(org),
        "is_active": is_active,
        "membership_id": membership_id,     # None for the user's own workspace
    }


def list_workspaces(user):
    """Every workspace the user can enter: their own first, then memberships.

    Each row carries role + plan + whether it's the active one (Story 4.1).
    """
    from apps.users.models import TeamMembership
    from apps.users.services.team import ROLE_OWNER

    active = active_org_for(user)
    personal = personal_org_for(user)
    rows = [_workspace_row(personal, ROLE_OWNER, personal.id == active.id)]

    qs = (
        TeamMembership.objects
        .filter(member=user)
        .select_related("organization", "owner")
        .order_by("created_at")
    )
    for m in qs:
        org = m.organization or ensure_personal_org(m.owner)
        rows.append(_workspace_row(org, m.role, org.id == active.id, membership_id=m.id))
    return rows


class WorkspaceSwitchError(Exception):
    """Raised when a user can't switch into the requested workspace."""


def switch_workspace(user, organization_id):
    """Set the user's active workspace after validating access (Story 4.2)."""
    from apps.users.models import Organization
    org = Organization.objects.filter(id=organization_id).first()
    if org is None or not can_access_org(user, org):
        raise WorkspaceSwitchError("You don't have access to that workspace.")
    user.active_organization = org
    user.save(update_fields=["active_organization"])
    return org
