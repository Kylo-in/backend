# apps/users/services/invites.py
#
# Pending-invite lifecycle helpers (Team roadmap Epic 2 & 3).
#
# Keeps the invite mechanics — token links, email dispatch, turning an
# accepted invite into a TeamMembership — in one place so both the team
# management views (owner/admin side) and the auth/accept views (invitee
# side, incl. signup) share identical behaviour.

import logging

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email as _dj_validate_email
from django.utils import timezone

from apps.users.models import PendingInvite, TeamMembership
from apps.users.tokens import generate_token_string
from apps.users.services.team import ROLE_LABELS
from apps.users.services.email import send_team_invite_email

logger = logging.getLogger(__name__)


def email_is_valid(email: str) -> bool:
    """Server-side mirror of the client's email-format check (Epic 2.4)."""
    try:
        _dj_validate_email(email)
        return True
    except ValidationError:
        return False


def workspace_name(owner) -> str:
    """Human label for a workspace in invite emails / accept screens."""
    return owner.company_name or owner.get_full_name() or owner.email


def accept_url_for(token: str) -> str:
    base = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
    return f"{base}/invite?token={token}"


def open_invite_for(owner, email):
    """A live (pending, non-expired) invite for (owner, email), or None."""
    return PendingInvite.objects.filter(
        owner=owner,
        email__iexact=email,
        status=PendingInvite.STATUS_PENDING,
        expires_at__gt=timezone.now(),
    ).first()


def find_by_token(token: str):
    """Look up an invite by token regardless of status (caller inspects state)."""
    if not token:
        return None
    return PendingInvite.objects.filter(token=token).first()


def _send(invite, has_account: bool):
    """Best-effort dispatch — a mail failure never breaks the API call."""
    try:
        send_team_invite_email(
            email=invite.email,
            accept_url=accept_url_for(invite.token),
            workspace_name=workspace_name(invite.owner),
            inviter_name=(invite.invited_by.get_full_name() if invite.invited_by else ""),
            role_label=ROLE_LABELS.get(invite.role, "Member"),
            has_account=has_account,
        )
    except Exception as exc:  # pragma: no cover - logged, not raised
        logger.warning("Failed to send team invite email to %s: %s", invite.email, exc)


def create_invite(owner, invited_by, email, role, perms, has_account=False):
    """Create a pending invite and email the tokenised accept link."""
    invite = PendingInvite.objects.create(
        owner=owner,
        invited_by=invited_by,
        email=email,
        role=role,
        can_create=perms["create"],
        can_edit=perms["edit"],
        can_delete=perms["delete"],
        token=generate_token_string(),
    )
    _send(invite, has_account)
    return invite


def resend_invite(invite, has_account=False):
    """Refresh the token + expiry (Epic 2.6) and re-send the email.

    A fresh token is minted so the link is unambiguous and any older link is
    superseded; an expired invite is revived back to `pending`.
    """
    from datetime import timedelta
    lifetime = getattr(settings, "TEAM_INVITE_TOKEN_LIFETIME", timedelta(days=14))
    invite.token = generate_token_string()
    invite.expires_at = timezone.now() + lifetime
    invite.status = PendingInvite.STATUS_PENDING
    invite.is_used = False
    invite.responded_at = None
    invite.save(update_fields=["token", "expires_at", "status", "is_used", "responded_at"])
    _send(invite, has_account)
    return invite


def revoke_invite(invite):
    """Cancel an invite (Epic 2.7): frees the seat and kills the accept link."""
    invite.status = PendingInvite.STATUS_REVOKED
    invite.is_used = True          # is_valid() → False, so the link is dead
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "is_used", "responded_at"])
    return invite


def decline_invite(invite):
    """Invitee declines (Epic 3.3): frees the seat, link can't be reused."""
    invite.status = PendingInvite.STATUS_DECLINED
    invite.is_used = True
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "is_used", "responded_at"])
    return invite


class InviteAcceptError(Exception):
    """Raised when an invite can't be turned into a membership."""


def accept_invite(invite, user):
    """Turn an open invite into a TeamMembership for `user` (Epic 3.1 / 3.2).

    Raises InviteAcceptError with a user-facing message on any conflict.
    """
    if not invite.is_open:
        raise InviteAcceptError("This invitation is no longer valid.")

    from apps.users.services.organizations import ensure_personal_org, switcher_enabled
    owner_org = ensure_personal_org(invite.owner)

    if user.id == invite.owner_id:
        raise InviteAcceptError("You can't join your own workspace.")

    if switcher_enabled():
        # Multi-workspace: a user may belong to many workspaces; only reject a
        # second membership in the SAME workspace.
        if TeamMembership.objects.filter(member=user, organization=owner_org).exists():
            raise InviteAcceptError("You're already a member of this workspace.")
    else:
        # Legacy single-workspace behaviour (flag off): at most one membership.
        if TeamMembership.objects.filter(member=user).exists():
            raise InviteAcceptError("You're already part of a team.")
        if TeamMembership.objects.filter(owner=user).exists():
            raise InviteAcceptError("You already own a workspace and can't join another as a member.")

    membership = TeamMembership.objects.create(
        owner=invite.owner,
        member=user,
        role=invite.role,
        organization=owner_org,
        can_create=invite.can_create,
        can_edit=invite.can_edit,
        can_delete=invite.can_delete,
    )
    invite.status = PendingInvite.STATUS_ACCEPTED
    invite.is_used = True
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "is_used", "responded_at"])
    return membership
