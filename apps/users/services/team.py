# apps/users/services/team.py
#
# Helpers for multi-user accounts (Team feature).
#
# An "account" is identified by its owner User. A user is either:
#   • an owner  — operates on their own chatbots/conversations/analytics, and
#   • a member  — added to exactly one owner's account, with per-action
#                 permissions (create / edit / delete chatbots).
#
# `account_owner(user)` resolves the User whose data the caller should see.
# Querysets across chatbots/conversations/analytics filter by this owner so
# members transparently see the account's data.

def membership_for(user):
    """The TeamMembership for the user's *active* workspace, or None if they're
    the owner of it.

    Legacy (switcher OFF): the single membership where `user` is a member, or
    None — identical to the old `user.team_membership` behaviour, but queried as
    a FK so it's safe once `member` relaxes from OneToOne to ForeignKey.

    Switcher ON: resolves against the user's active workspace — None when the
    active workspace is their own (they're its owner), else the membership that
    grants access to the active workspace.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return None

    from apps.users.models import TeamMembership
    from apps.users.services.organizations import switcher_enabled, active_org_for

    if not switcher_enabled():
        return (
            TeamMembership.objects
            .filter(member=user)
            .select_related("owner")
            .first()
        )

    org = active_org_for(user)
    if org is None or org.owner_id == user.id:
        return None  # operating in their own workspace → owner, not a member
    return (
        TeamMembership.objects
        .filter(member=user, organization=org)
        .select_related("owner")
        .first()
    )


def account_owner(user):
    """The owner User of the account `user` belongs to (themselves if an owner)."""
    m = membership_for(user)
    return m.owner if m else user


def account_role(user):
    """'owner' or 'member'."""
    return "member" if membership_for(user) else "owner"


def can(user, action):
    """
    Whether `user` may perform `action` ('create' | 'edit' | 'delete') on the
    account's chatbots. Owners can do everything; members are gated by their
    membership flags.
    """
    m = membership_for(user)
    if m is None:
        return True  # account owner
    return bool(getattr(m, f"can_{action}", False))


def permissions_dict(user):
    """Serialisable permission snapshot for the frontend to gate UI.

    `role` stays the coarse account role ("owner" | "member") for back-compat;
    `team_role` is the granular role (owner | admin | editor | viewer).
    """
    m = membership_for(user)
    if m is None:
        return {"role": "owner", "team_role": ROLE_OWNER,
                "can_create": True, "can_edit": True, "can_delete": True}
    return {
        "role": "member",
        "team_role": m.role,
        "can_create": m.can_create,
        "can_edit": m.can_edit,
        "can_delete": m.can_delete,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Roles, permissions, seats & roster (Team foundation — Epic 1)
#
# "Workspace" == the owner's account (the existing account_owner model). A
# workspace always has exactly one Owner: the account User. Members are
# TeamMembership rows hanging off that owner, each with a role whose defaults
# seed the create/edit/delete flags (which may then diverge → "Custom").
# ─────────────────────────────────────────────────────────────────────────────

ROLE_OWNER  = "owner"
ROLE_ADMIN  = "admin"
ROLE_EDITOR = "editor"
ROLE_VIEWER = "viewer"

# Role → default chatbot permissions. Owner/Admin get everything; Editor can
# build but not delete; Viewer is read-only.
ROLE_DEFAULT_PERMS = {
    ROLE_OWNER:  {"create": True,  "edit": True,  "delete": True},
    ROLE_ADMIN:  {"create": True,  "edit": True,  "delete": True},
    ROLE_EDITOR: {"create": True,  "edit": True,  "delete": False},
    ROLE_VIEWER: {"create": False, "edit": False, "delete": False},
}

ROLE_LABELS = {ROLE_OWNER: "Owner", ROLE_ADMIN: "Admin", ROLE_EDITOR: "Editor", ROLE_VIEWER: "Viewer"}

# Roles assignable to a member (Owner is the account user, never assigned).
ASSIGNABLE_ROLES = (ROLE_ADMIN, ROLE_EDITOR, ROLE_VIEWER)


def role_default_perms(role):
    """The {create, edit, delete} defaults for a role (copy — safe to mutate)."""
    return dict(ROLE_DEFAULT_PERMS.get(role, ROLE_DEFAULT_PERMS[ROLE_EDITOR]))


def apply_role_defaults(role):
    """(can_create, can_edit, can_delete) tuple for a role's defaults."""
    d = role_default_perms(role)
    return d["create"], d["edit"], d["delete"]


def perms_for(m):
    """{create, edit, delete} dict for a membership row."""
    return {"create": m.can_create, "edit": m.can_edit, "delete": m.can_delete}


def is_custom(m):
    """True if a member's permissions diverge from their role's defaults."""
    return perms_for(m) != ROLE_DEFAULT_PERMS.get(m.role, {})


def can_manage_team(user):
    """Whether `user` may invite / change roles / remove members.
    Owners and Admins can; Editors/Viewers cannot."""
    m = membership_for(user)
    if m is None:
        return True            # account owner
    return m.role == ROLE_ADMIN


def _seat_limit(owner):
    """Plan seat limit for the owner's workspace (-1 = unlimited, 1 on error)."""
    try:
        from apps.billing.services.gates_service import get_subscription
        sub = get_subscription(owner)
        plan = sub.get_effective_plan()
        return plan.max_seats if plan and plan.max_seats is not None else 1
    except Exception:
        return 1


def open_invites(owner):
    """Queryset of live (pending, not-expired) invites for the workspace."""
    from django.utils import timezone
    from apps.users.models import PendingInvite
    return PendingInvite.objects.filter(
        owner=owner,
        status=PendingInvite.STATUS_PENDING,
        expires_at__gt=timezone.now(),
    )


def seat_usage(owner):
    """Seats consumed vs the plan limit for the owner's workspace.

    A seat is occupied by the Owner, every active member, and every live
    pending invite (Epic 2.5). An expired invite is dead until resent, so it
    doesn't hold a seat. -1 limit = unlimited.
    """
    from apps.users.models import TeamMembership
    members = TeamMembership.objects.filter(owner=owner).count()
    invites = open_invites(owner).count()
    return {"used": 1 + members + invites, "limit": _seat_limit(owner)}


def has_free_seat(owner):
    """True if the workspace can take one more member/invite right now."""
    su = seat_usage(owner)
    return su["limit"] == -1 or su["used"] < su["limit"]


def _last_active(u):
    return u.last_login.isoformat() if getattr(u, "last_login", None) else None


def roster(owner, caller=None):
    """Full roster for the owner's workspace: the Owner row first, then each
    member. `caller` marks the 'you' row so the UI can label it."""
    from apps.users.models import TeamMembership
    caller_id = getattr(caller, "id", None)

    rows = [{
        "id": "owner",
        "name": owner.get_full_name(),
        "email": owner.email,
        "role": ROLE_OWNER,
        "is_you": owner.id == caller_id,
        "last_active": _last_active(owner),
        "perms": dict(ROLE_DEFAULT_PERMS[ROLE_OWNER]),
        "is_custom": False,
        "locked": True,
    }]
    for m in TeamMembership.objects.filter(owner=owner).select_related("member"):
        u = m.member
        rows.append({
            "id": m.id,
            "name": u.get_full_name(),
            "email": u.email,
            "role": m.role,
            "is_you": u.id == caller_id,
            "last_active": _last_active(u),
            "perms": perms_for(m),
            "is_custom": is_custom(m),
            "locked": False,
        })
    return rows


def _invite_perms(inv):
    return {"create": inv.can_create, "edit": inv.can_edit, "delete": inv.can_delete}


def invite_is_custom(inv):
    """True if an invite's permissions diverge from its role's defaults."""
    return _invite_perms(inv) != ROLE_DEFAULT_PERMS.get(inv.role, {})


def pending_invite_rows(owner):
    """Pending/expired invites for the workspace, newest first, for the UI.

    Only invites that are still awaiting a response are surfaced (pending,
    whether live or expired). Accepted invites have become members; declined
    and revoked ones are gone from the roster.
    """
    from apps.users.models import PendingInvite
    rows = []
    qs = PendingInvite.objects.filter(
        owner=owner, status=PendingInvite.STATUS_PENDING
    ).order_by("-created_at")
    for inv in qs:
        rows.append({
            "id": inv.id,
            "email": inv.email,
            "role": inv.role,
            "perms": _invite_perms(inv),
            "is_custom": invite_is_custom(inv),
            "status": "expired" if inv.is_expired else "pending",
            "created_at": inv.created_at.isoformat() if inv.created_at else None,
            "expires_at": inv.expires_at.isoformat() if inv.expires_at else None,
        })
    return rows
