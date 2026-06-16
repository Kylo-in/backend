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

from django.core.exceptions import ObjectDoesNotExist


def membership_for(user):
    """The TeamMembership where `user` is a member, or None if they're an owner."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    try:
        return user.team_membership
    except (ObjectDoesNotExist, AttributeError):
        return None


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
    """Serialisable permission snapshot for the frontend to gate UI."""
    m = membership_for(user)
    if m is None:
        return {"role": "owner", "can_create": True, "can_edit": True, "can_delete": True}
    return {
        "role": "member",
        "can_create": m.can_create,
        "can_edit": m.can_edit,
        "can_delete": m.can_delete,
    }
