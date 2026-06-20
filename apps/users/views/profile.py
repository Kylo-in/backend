# apps/users/views/profile.py
# FILE: apps/users/views/profile.py
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import UserRateThrottle
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError

from apps.users.serializers.profile import (
    UserSerializer,
    ProfileUpdateSerializer,
    ChangePasswordSerializer,
    NotificationPreferencesSerializer,
    OnboardingSerializer,
    UserSessionSerializer,
    TeamMemberSerializer,
)
from apps.users.models import UserSession, TeamMembership
from apps.users.services.team import (
    membership_for, permissions_dict, account_role,
    roster, seat_usage, has_free_seat, can_manage_team,
    apply_role_defaults, role_default_perms, ASSIGNABLE_ROLES,
)
from apps.billing.services.gates_service import has_feature
import logging

logger = logging.getLogger(__name__)
User = get_user_model()


# ---------------------------------------------------------------------------
# Custom throttle classes
# FIX #15: Sensitive endpoints need independent rate limits so an attacker
# who holds a valid access token cannot brute-force passwords or spam 2FA
# toggles. These throttle classes are separate so they can be tuned
# individually without affecting the rest of the API.
# ---------------------------------------------------------------------------

class ChangePasswordThrottle(UserRateThrottle):
    """Allow at most 5 password-change attempts per hour per user."""
    scope = "change_password"
    # Matching entry required in settings.py:
    # REST_FRAMEWORK = {
    #     "DEFAULT_THROTTLE_RATES": {
    #         "change_password": "5/hour",
    #         "two_fa_toggle":   "10/hour",
    #     }
    # }


class TwoFAToggleThrottle(UserRateThrottle):
    """Allow at most 10 2FA toggle attempts per hour per user."""
    scope = "two_fa_toggle"


# ---------------------------------------------------------------------------
# Helper: blacklist all outstanding refresh tokens for a user
# ---------------------------------------------------------------------------

def _blacklist_user_tokens(user):
    """
    FIX #2 / #7: After a password change or account deletion, invalidate all
    outstanding refresh tokens server-side.

    Requires in settings.py:
        INSTALLED_APPS += ["rest_framework_simplejwt.token_blacklist"]
    Then run: python manage.py migrate

    Two failure modes handled separately:
      - ImportError:     package not installed at all.
      - AttributeError / ProgrammingError: app is installed but missing from
        INSTALLED_APPS or migrations haven't been run — the class imports fine
        but has no DB table, so .objects raises AttributeError. We catch broadly
        and log clearly so the operator knows exactly what to fix.
    """
    try:
        from rest_framework_simplejwt.token_blacklist.models import (
            OutstandingToken,
            BlacklistedToken,
        )
        # This line is where AttributeError surfaces when the app is present
        # as a package but not registered in INSTALLED_APPS / not migrated.
        tokens = OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now())
        count = tokens.count()
        for token in tokens:
            BlacklistedToken.objects.get_or_create(token=token)

        logger.info(
            "Blacklisted %d outstanding token(s) for user %s",
            count,
            user.email,
        )

    except ImportError:
        logger.warning(
            "simplejwt token_blacklist package is not installed. "
            "Tokens for user %s were NOT invalidated. "
            "Run: pip install djangorestframework-simplejwt[crypto]",
            user.email,
        )
    except Exception as exc:
        # Catches AttributeError (no .objects), ProgrammingError (table missing),
        # and any other unexpected DB error. We log and continue — a blacklist
        # failure must never prevent the password change from completing.
        logger.error(
            "Token blacklist failed for user %s (%s: %s). "
            "Ensure 'rest_framework_simplejwt.token_blacklist' is in INSTALLED_APPS "
            "and migrations have been run.",
            user.email,
            type(exc).__name__,
            exc,
        )


def _clear_auth_cookies(response):
    """
    FIX #7: Delete both JWT cookies using matching path/samesite flags.

    NOTE: Django 5.x removed the httponly kwarg from delete_cookie() — it is
    now always handled internally. Passing it explicitly raises TypeError.
    Only path, domain, and samesite are valid kwargs in Django 5+.

    Align path/samesite/domain with however your login view sets the cookies.
    """
    cookie_kwargs = dict(
        path="/",
        samesite="Lax",
        # domain="yourdomain.com",  # uncomment if you set a domain at login
    )
    response.delete_cookie("access", **cookie_kwargs)
    response.delete_cookie("refresh", **cookie_kwargs)
    return response


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

class MeView(APIView):
    """GET /api/v1/users/me/ — return full profile of the logged-in user."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user

        # FIX #9: Even if the authentication backend issues a token before the
        # account is soft-deleted, we guard here so deleted users are always
        # rejected. is_active is already False after soft-delete, but some JWT
        # backends only check is_active at token-issue time, not on every
        # request. This explicit check closes that window.
        if getattr(user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # FIX #5: Reset the first-login flag on the first successful profile
        # fetch. We only write when necessary (avoids a pointless UPDATE on
        # every subsequent request).
        if user.is_first_login:
            user.is_first_login = False
            user.save(update_fields=["is_first_login"])

        serializer = UserSerializer(user)
        return Response(serializer.data)


class ProfileUpdateView(APIView):
    """PATCH /api/v1/users/me/update/ — update name."""

    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request):
        # FIX #9: Consistent deleted-user guard across all authenticated views.
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = ProfileUpdateSerializer(
            request.user, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        # FIX #8: Use serializer.instance (the freshly saved object) instead of
        # request.user. request.user is Django's cached instance and may not
        # reflect the just-written values if any field-level processing changed
        # the value (e.g. our strip() in validate_full_name). serializer.save()
        # returns the updated instance and also stores it on serializer.instance.
        logger.info("Profile updated for user %s", request.user.email)
        return Response(
            {
                "detail": "Profile updated.",
                "user": UserSerializer(serializer.instance).data,  # FIX #8
            }
        )


class ChangePasswordView(APIView):
    """POST /api/v1/users/me/change-password/ — change password for email-auth users."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ChangePasswordThrottle]   # FIX #15

    def post(self, request):
        # FIX #9
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Block Google-auth users — they have no usable password to change.
        if request.user.auth_provider != "email":
            return Response(
                {"detail": "Password change is not available for social login accounts."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ChangePasswordSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data["new_password"])
        request.user.save(update_fields=["password"])

        # FIX #2: Invalidate all outstanding refresh tokens so that anyone who
        # previously captured a token cannot continue using it after a password
        # change. This is the server-side half of the fix; the client should
        # also discard locally stored tokens.
        _blacklist_user_tokens(request.user)

        logger.info("Password changed for user %s", request.user.email)

        response = Response({"detail": "Password updated successfully."})
        # FIX #7: Clear httpOnly cookies on the response so the current browser
        # session is also logged out, prompting a fresh login with the new password.
        _clear_auth_cookies(response)
        return response


class TwoFAStatusView(APIView):
    """GET /api/v1/users/me/2fa/ — return current 2FA status."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        # FIX #9
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )
        # FIX #4: Now reads directly from the proper model field (no getattr fallback needed).
        return Response({"two_fa_enabled": request.user.two_fa_enabled})


class TwoFAEnableView(APIView):
    """
    POST /api/v1/users/me/2fa/enable/ — enable 2FA.

    FIX #3: Require password confirmation before toggling 2FA on/off.
    Accepting a bare POST from any holder of an access token is dangerous —
    a stolen token allows an attacker to silently disable 2FA.
    Requiring current_password re-establishes proof of identity at toggle time.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [TwoFAToggleThrottle]   # FIX #15

    def post(self, request):
        # FIX #9
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # FIX #3: Re-verify identity with current password.
        # Google-auth users have no usable password — skip this check for them
        # and rely solely on the access token (which is the best we can do for
        # passwordless accounts).
        user = request.user
        if user.auth_provider == User.AUTH_PROVIDER_EMAIL:
            current_password = request.data.get("current_password")
            if not current_password:
                return Response(
                    {"detail": "current_password is required to enable 2FA."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not user.check_password(current_password):
                return Response(
                    {"detail": "Incorrect password."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # FIX #4: Direct field access — no getattr fallback.
        if user.two_fa_enabled:
            return Response(
                {"detail": "2FA is already enabled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.two_fa_enabled = True
        user.save(update_fields=["two_fa_enabled"])

        logger.info("2FA enabled for user %s", user.email)   # FIX #13
        return Response({"detail": "Two-factor authentication enabled."})


class TwoFADisableView(APIView):
    """
    POST /api/v1/users/me/2fa/disable/ — disable 2FA.

    FIX #3: Same password-confirmation requirement as TwoFAEnableView.
    Disabling is higher risk than enabling (it downgrades security) so the
    identity re-check is especially important here.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [TwoFAToggleThrottle]   # FIX #15

    def post(self, request):
        # FIX #9
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user = request.user

        # FIX #3: Re-verify identity — mandatory for disabling 2FA.
        if user.auth_provider == User.AUTH_PROVIDER_EMAIL:
            current_password = request.data.get("current_password")
            if not current_password:
                return Response(
                    {"detail": "current_password is required to disable 2FA."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not user.check_password(current_password):
                return Response(
                    {"detail": "Incorrect password."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # FIX #4: Direct field access.
        if not user.two_fa_enabled:
            return Response(
                {"detail": "2FA is not enabled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.two_fa_enabled = False
        user.save(update_fields=["two_fa_enabled"])

        logger.info("2FA disabled for user %s", user.email)   # FIX #13
        return Response({"detail": "Two-factor authentication disabled."})


class NotificationPreferencesView(APIView):
    """
    PATCH /api/v1/users/me/notifications/ — update notification preferences.

    Frontend toggles one field at a time (NotificationsSection.jsx). Partial
    updates only; whitelisted by NotificationPreferencesSerializer so the
    endpoint cannot be abused to change unrelated fields.
    """

    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request):
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = NotificationPreferencesSerializer(
            request.user, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {
                "detail": "Notification preferences updated.",
                "user": UserSerializer(serializer.instance).data,
            }
        )


class OnboardingView(APIView):
    """
    POST /api/v1/users/me/onboarding/  — submit first-time setup answers.
    GET  /api/v1/users/me/onboarding/  — fetch current answers (so the
        frontend can resume a partially completed flow).

    On successful POST we set is_onboarded=True and stamp
    onboarding_completed_at. The frontend uses is_onboarded as the gate
    between /onboarding and /chatbots.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(UserSerializer(request.user).data)

    def post(self, request):
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Onboarding is a one-time flow. Once it's complete the gate is closed
        # for good — reject any further submissions (e.g. a direct API call or
        # a replayed request) so a finished user can never re-run setup. The
        # UI mirrors this by routing onboarded users away from /onboarding.
        if request.user.is_onboarded:
            return Response(
                {"detail": "Onboarding has already been completed."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = OnboardingSerializer(
            request.user, data=request.data, partial=False
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        # Flip the gate flag server-side — client cannot set this directly.
        user = request.user
        user.is_onboarded = True
        user.onboarding_completed_at = timezone.now()
        user.save(update_fields=["is_onboarded", "onboarding_completed_at"])

        logger.info("Onboarding completed for user %s", user.email)
        return Response(
            {
                "detail": "Onboarding complete.",
                "user": UserSerializer(user).data,
            }
        )


class DeleteAccountView(APIView):
    """
    DELETE /api/v1/users/me/delete/ — soft-delete the account.

    FIX #1:  Set deleted_at (was missing, now consistent with model.delete()).
    FIX #7:  is_active=False prevents further sign-ins at the authentication
             layer (Django's ModelBackend and simplejwt both reject inactive
             users). Combining that with token blacklisting and cookie clearing
             means the user cannot authenticate again via any path.
    FIX #14: Return HTTP 204 No Content — semantically correct for DELETE.
    """

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        # FIX #9
        if getattr(request.user, "is_deleted", False):
            return Response(
                {"detail": "This account has been deleted."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user = request.user

        # FIX #1: Mirror the model's delete() exactly so the state is
        # consistent regardless of whether someone calls view.delete() or
        # user.delete() directly.
        user.is_deleted = True
        user.is_active = False
        user.deleted_at = timezone.now()    # FIX #1
        user.save(update_fields=["is_deleted", "is_active", "deleted_at"])

        # FIX #2 / #7: Revoke all server-side tokens so the user cannot
        # authenticate again using any previously issued token, even if they
        # somehow bypass the cookie deletion on the client.
        _blacklist_user_tokens(user)

        logger.warning(                     # FIX #13: warn-level for audit trail
            "Account soft-deleted for user %s (id=%s)",
            user.email,
            user.id,
        )

        # FIX #14: 204 No Content — standard response for a successful DELETE.
        response = Response(status=status.HTTP_204_NO_CONTENT)

        # FIX #7: Clear cookies so the current browser session ends immediately.
        _clear_auth_cookies(response)
        return response


# ---------------------------------------------------------------------------
# Active sessions (Profile ▸ Security)
# ---------------------------------------------------------------------------
def _current_sid(request):
    """The `sid` claim of the access token that authenticated this request."""
    auth = getattr(request, "auth", None)
    payload = getattr(auth, "payload", None)
    if isinstance(payload, dict):
        return payload.get("sid")
    return None


def _blacklist_session(session):
    """Best-effort: blacklist the session's current refresh token by jti."""
    if not session.jti:
        return
    try:
        from rest_framework_simplejwt.token_blacklist.models import (
            OutstandingToken,
            BlacklistedToken,
        )
        for ot in OutstandingToken.objects.filter(jti=session.jti):
            BlacklistedToken.objects.get_or_create(token=ot)
    except Exception as exc:
        logger.warning("Could not blacklist token for session %s: %s", session.id, exc)


class SessionListView(APIView):
    """GET /api/v1/users/me/sessions/ — active login sessions for the user."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        sessions = UserSession.objects.filter(user=request.user, revoked=False)
        data = UserSessionSerializer(
            sessions, many=True, context={"current_sid": _current_sid(request)}
        ).data
        return Response({"sessions": data})


class SessionDetailView(APIView):
    """DELETE /api/v1/users/me/sessions/<pk>/ — revoke a single session/device."""

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, pk):
        session = UserSession.objects.filter(
            pk=pk, user=request.user, revoked=False
        ).first()
        if not session:
            return Response(
                {"detail": "Session not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        session.revoked = True
        session.save(update_fields=["revoked"])
        _blacklist_session(session)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SessionRevokeOthersView(APIView):
    """POST /api/v1/users/me/sessions/revoke-others/ — sign out every other device."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        current = _current_sid(request)
        others = UserSession.objects.filter(
            user=request.user, revoked=False
        ).exclude(sid=current)
        count = 0
        for session in others:
            session.revoked = True
            session.save(update_fields=["revoked"])
            _blacklist_session(session)
            count += 1
        return Response({"detail": f"Signed out {count} other session(s).", "revoked": count})


class SessionRevokeAllView(APIView):
    """
    POST /api/v1/users/me/sessions/revoke-all/ — sign out of EVERY device,
    including the one making this request (full global logout). All refresh
    tokens are blacklisted and the current auth cookie is cleared, so the
    caller must redirect to login afterwards.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        count = UserSession.objects.filter(
            user=request.user, revoked=False
        ).update(revoked=True)
        _blacklist_user_tokens(request.user)
        response = Response(
            {"detail": f"Signed out of {count} session(s).", "revoked": count}
        )
        _clear_auth_cookies(response)
        return response


# ---------------------------------------------------------------------------
# Team (multi-user accounts)
# ---------------------------------------------------------------------------
class TeamView(APIView):
    """
    GET  /api/v1/users/team/ — caller's role + permissions, and (owners) the
                               team roster.
    POST /api/v1/users/team/ — owner adds an existing Kylo user by email.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from apps.users.services.team import account_owner
        data = permissions_dict(request.user)
        owner = account_owner(request.user)

        # Full workspace roster (owner row first, then members) + seat meter.
        # Members and owners both see the roster (Epic 1.2); write actions are
        # gated separately by `can_manage_team`.
        from apps.users.services.team import pending_invite_rows
        data["members"]   = roster(owner, caller=request.user)
        # Pending invites only matter to managers (owner/admin); they appear
        # alongside the roster and consume seats (Epic 2.2/2.5).
        data["pending"]   = pending_invite_rows(owner) if can_manage_team(request.user) else []
        data["seats"]     = seat_usage(owner)
        data["can_manage"] = can_manage_team(request.user)
        data["owner_email"] = owner.email
        # Plan name for the seat meter ("… · Growth plan").
        try:
            from apps.billing.services.gates_service import get_subscription
            plan = get_subscription(owner).get_effective_plan()
            data["plan_name"] = plan.display_name if plan else None
        except Exception:
            data["plan_name"] = None
        return Response(data)

    def post(self, request):
        from apps.users.services.team import account_owner
        # Only the Owner or an Admin may add members.
        if not can_manage_team(request.user):
            return Response(
                {"detail": "You don't have permission to manage the team."},
                status=status.HTTP_403_FORBIDDEN,
            )
        owner = account_owner(request.user)

        # Team management is a plan entitlement (checked against the owner's
        # plan). 402 so the frontend's shared limit handler routes into upgrade.
        if not has_feature(owner, "team_management"):
            return Response(
                {"detail": "Team management isn't included in your current plan. "
                           "Upgrade to Scale to add team members.",
                 "code": "upgrade_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        # Seat gate — owner + members (+ pending invites later) can't exceed the
        # plan's seat count.
        if not has_free_seat(owner):
            su = seat_usage(owner)
            return Response(
                {"detail": f"All {su['limit']} seats on your plan are in use. "
                           "Upgrade to add more teammates.",
                 "code": "upgrade_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        from apps.users.services import invites as invite_svc

        email = (request.data.get("email") or "").strip().lower()
        if not email:
            return Response({"detail": "Email is required."}, status=status.HTTP_400_BAD_REQUEST)
        # Server-side email validation mirrors the client check (Epic 2.4).
        if not invite_svc.email_is_valid(email):
            return Response(
                {"detail": "Enter a valid email address."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Role drives the default permissions; any explicit can_* in the body
        # overrides that default (→ shows as "Custom").
        role = (request.data.get("role") or "").strip().lower()
        if role not in ASSIGNABLE_ROLES:
            role = TeamMembership.ROLE_EDITOR
        defaults = role_default_perms(role)
        perms = {
            k: (bool(request.data[f"can_{k}"]) if f"can_{k}" in request.data else defaults[k])
            for k in ("create", "edit", "delete")
        }

        target = User.objects.filter(
            email__iexact=email, is_active=True, is_deleted=False
        ).first()

        # ── Existing Kylo user → added immediately (Epic 2.1) ──────────────
        if target:
            from apps.users.services.organizations import ensure_personal_org, switcher_enabled
            owner_org = ensure_personal_org(owner)
            if target.id in (owner.id, request.user.id):
                return Response({"detail": "That person is already in this workspace."}, status=status.HTTP_400_BAD_REQUEST)
            if switcher_enabled():
                # Multi-workspace: reject only if already in THIS workspace.
                if TeamMembership.objects.filter(member=target, organization=owner_org).exists():
                    return Response(
                        {"detail": "That user is already a member of this workspace."},
                        status=status.HTTP_409_CONFLICT,
                    )
            else:
                # Legacy single-workspace behaviour (flag off).
                if TeamMembership.objects.filter(member=target).exists():
                    return Response(
                        {"detail": "That user is already part of a team."},
                        status=status.HTTP_409_CONFLICT,
                    )
                if TeamMembership.objects.filter(owner=target).exists():
                    return Response(
                        {"detail": "That user already owns a team and can't be added as a member."},
                        status=status.HTTP_409_CONFLICT,
                    )
            # Seat enforcement under a row lock: serialise concurrent invites
            # for this owner so two simultaneous adds can't both pass the seat
            # check and overshoot max_seats (TOCTOU). The has_free_seat check
            # above is a fast pre-filter; this locked re-check is authoritative.
            from django.db import transaction
            from apps.billing.services.gates_service import lock_subscription
            with transaction.atomic():
                lock_subscription(owner)   # SELECT … FOR UPDATE, held to commit
                if not has_free_seat(owner):
                    su = seat_usage(owner)
                    return Response(
                        {"detail": f"All {su['limit']} seats on your plan are in use. "
                                   "Upgrade to add more teammates.",
                         "code": "upgrade_required"},
                        status=status.HTTP_402_PAYMENT_REQUIRED,
                    )
                membership = TeamMembership.objects.create(
                    owner=owner,
                    member=target,
                    role=role,
                    organization=owner_org,
                    can_create=perms["create"],
                    can_edit=perms["edit"],
                    can_delete=perms["delete"],
                )
            return Response(TeamMemberSerializer(membership).data, status=status.HTTP_201_CREATED)

        # ── No account → pending invite with a tokenised link (Epic 2.2) ──
        # Duplicate-pending protection (Epic 2.4): offer "resend" instead of a
        # second invite.
        existing = invite_svc.open_invite_for(owner, email)
        if existing:
            return Response(
                {"detail": "There's already a pending invite for that email.",
                 "code": "already_invited",
                 "invite_id": existing.id},
                status=status.HTTP_409_CONFLICT,
            )

        # Same locked seat re-check as the immediate-add path — a pending
        # invite holds a seat too, so concurrent invites must serialise here.
        from django.db import transaction
        from apps.billing.services.gates_service import lock_subscription
        with transaction.atomic():
            lock_subscription(owner)
            if not has_free_seat(owner):
                su = seat_usage(owner)
                return Response(
                    {"detail": f"All {su['limit']} seats on your plan are in use. "
                               "Upgrade to add more teammates.",
                     "code": "upgrade_required"},
                    status=status.HTTP_402_PAYMENT_REQUIRED,
                )
            invite = invite_svc.create_invite(
                owner=owner, invited_by=request.user,
                email=email, role=role, perms=perms, has_account=False,
            )
        from apps.users.services.team import pending_invite_rows
        # Return the freshly-created invite row so the UI can render it.
        row = next((r for r in pending_invite_rows(owner) if r["id"] == invite.id), None)
        return Response(
            {"detail": "Invitation sent.", "pending": True, "invite": row},
            status=status.HTTP_201_CREATED,
        )


class TeamMemberDetailView(APIView):
    """
    PATCH  /api/v1/users/team/<pk>/ — owner updates a member's permissions.
    DELETE /api/v1/users/team/<pk>/ — owner removes a member.
    pk = TeamMembership id.
    """

    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        from apps.users.services.team import account_owner
        if not can_manage_team(request.user):
            return Response({"detail": "You don't have permission to manage the team."},
                            status=status.HTTP_403_FORBIDDEN)
        owner = account_owner(request.user)
        m = TeamMembership.objects.filter(pk=pk, owner=owner).first()
        if not m:
            return Response({"detail": "Member not found."}, status=status.HTTP_404_NOT_FOUND)

        update_fields = ["updated_at"]

        # Changing role resets create/edit/delete to that role's defaults
        # (Story 4.1). Any explicit can_* in the same request still wins below.
        new_role = (request.data.get("role") or "").strip().lower()
        if new_role and new_role in ASSIGNABLE_ROLES and new_role != m.role:
            m.role = new_role
            m.can_create, m.can_edit, m.can_delete = apply_role_defaults(new_role)
            update_fields += ["role", "can_create", "can_edit", "can_delete"]

        # Per-permission overrides → row becomes "Custom".
        for field in ("can_create", "can_edit", "can_delete"):
            if field in request.data:
                setattr(m, field, bool(request.data[field]))
                if field not in update_fields:
                    update_fields.append(field)

        m.save(update_fields=update_fields)
        return Response(TeamMemberSerializer(m).data)

    def delete(self, request, pk):
        from apps.users.services.team import account_owner
        if not can_manage_team(request.user):
            return Response({"detail": "You don't have permission to manage the team."},
                            status=status.HTTP_403_FORBIDDEN)
        owner = account_owner(request.user)
        m = TeamMembership.objects.filter(pk=pk, owner=owner).first()
        if not m:
            return Response({"detail": "Member not found."}, status=status.HTTP_404_NOT_FOUND)
        m.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Pending invites — resend (Epic 2.6) and revoke (Epic 2.7).
# Owner/Admin only. pk = PendingInvite id.
# ---------------------------------------------------------------------------
class TeamInviteResendView(APIView):
    """POST /api/v1/users/team/invites/<pk>/resend/ — resend a pending invite."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from apps.users.services.team import account_owner, pending_invite_rows
        from apps.users.services import invites as invite_svc
        from apps.users.models import PendingInvite

        if not can_manage_team(request.user):
            return Response({"detail": "You don't have permission to manage the team."},
                            status=status.HTTP_403_FORBIDDEN)
        owner = account_owner(request.user)
        invite = PendingInvite.objects.filter(
            pk=pk, owner=owner, status=PendingInvite.STATUS_PENDING
        ).first()
        if not invite:
            return Response({"detail": "Invite not found."}, status=status.HTTP_404_NOT_FOUND)

        has_account = User.objects.filter(
            email__iexact=invite.email, is_active=True, is_deleted=False
        ).exists()
        invite_svc.resend_invite(invite, has_account=has_account)
        row = next((r for r in pending_invite_rows(owner) if r["id"] == invite.id), None)
        return Response({"detail": "Invitation resent.", "invite": row})


class TeamInviteDetailView(APIView):
    """DELETE /api/v1/users/team/invites/<pk>/ — revoke a pending invite."""

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, pk):
        from apps.users.services.team import account_owner
        from apps.users.services import invites as invite_svc
        from apps.users.models import PendingInvite

        if not can_manage_team(request.user):
            return Response({"detail": "You don't have permission to manage the team."},
                            status=status.HTTP_403_FORBIDDEN)
        owner = account_owner(request.user)
        invite = PendingInvite.objects.filter(
            pk=pk, owner=owner, status=PendingInvite.STATUS_PENDING
        ).first()
        if not invite:
            return Response({"detail": "Invite not found."}, status=status.HTTP_404_NOT_FOUND)
        invite_svc.revoke_invite(invite)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Invitee side (Epic 3) — look up, accept, decline an invite by token.
# ---------------------------------------------------------------------------
def _invite_state(invite):
    """Map an invite to the friendly state the accept screen renders (Epic 3.4)."""
    if invite is None:
        return "invalid"
    if invite.status == invite.STATUS_ACCEPTED:
        return "accepted"
    if invite.status == invite.STATUS_DECLINED:
        return "declined"
    if invite.status == invite.STATUS_REVOKED:
        return "revoked"
    if invite.is_expired:
        return "expired"
    return "valid"


class InviteInfoView(APIView):
    """
    GET /api/v1/auth/invite/?token=… — public lookup for the accept screen.

    Returns the invite's state plus enough context to render it and decide
    whether the visitor should sign up or just log in to accept.
    """

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        from apps.users.services import invites as invite_svc
        from apps.users.services.team import ROLE_LABELS

        token = request.query_params.get("token", "")
        invite = invite_svc.find_by_token(token)
        state = _invite_state(invite)
        if invite is None:
            return Response({"state": "invalid"}, status=status.HTTP_404_NOT_FOUND)

        has_account = User.objects.filter(
            email__iexact=invite.email, is_active=True, is_deleted=False
        ).exists()
        return Response({
            "state": state,                       # valid|expired|revoked|accepted|declined
            "email": invite.email,
            "workspace_name": invite_svc.workspace_name(invite.owner),
            "role": invite.role,
            "role_label": ROLE_LABELS.get(invite.role, "Member"),
            "inviter_name": invite.invited_by.get_full_name() if invite.invited_by else "",
            "has_account": has_account,
        })


class InviteDeclineView(APIView):
    """POST /api/v1/auth/invite/decline/ {token} — decline an invite (Epic 3.3)."""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from apps.users.services import invites as invite_svc

        token = request.data.get("token", "")
        invite = invite_svc.find_by_token(token)
        if invite is None:
            return Response({"detail": "This invitation link is invalid."},
                            status=status.HTTP_404_NOT_FOUND)
        if not invite.is_open:
            return Response({"detail": "This invitation is no longer active.",
                             "state": _invite_state(invite)},
                            status=status.HTTP_409_CONFLICT)
        invite_svc.decline_invite(invite)
        return Response({"detail": "Invitation declined."})


class InviteAcceptView(APIView):
    """
    POST /api/v1/users/invite/accept/ {token} — the logged-in user accepts.

    For existing Kylo users (Epic 3.2). New users accept by signing up with
    the token (handled in the signup flow), which calls the same service.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from apps.users.services import invites as invite_svc

        token = request.data.get("token", "")
        invite = invite_svc.find_by_token(token)
        if invite is None:
            return Response({"detail": "This invitation link is invalid.", "state": "invalid"},
                            status=status.HTTP_404_NOT_FOUND)
        if not invite.is_open:
            return Response({"detail": "This invitation is no longer valid.",
                             "state": _invite_state(invite)},
                            status=status.HTTP_409_CONFLICT)
        # The signed-in account's email must match the invited address.
        if request.user.email.lower() != invite.email.lower():
            return Response(
                {"detail": f"This invite was sent to {invite.email}. "
                           "Sign in with that email to accept it.",
                 "code": "email_mismatch"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            invite_svc.accept_invite(invite, request.user)
        except invite_svc.InviteAcceptError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({"detail": "Invitation accepted.",
                         "workspace_name": invite_svc.workspace_name(invite.owner)})


# ---------------------------------------------------------------------------
# Workspaces — list + switch (Phase 1, Epic 4).
# ---------------------------------------------------------------------------
class WorkspaceListView(APIView):
    """GET /api/v1/users/workspaces/ — every workspace the user can enter."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from apps.users.services.organizations import list_workspaces, active_org_for
        active = active_org_for(request.user)
        return Response({
            "workspaces": list_workspaces(request.user),
            "active_id": str(active.id),
        })


class WorkspaceSwitchView(APIView):
    """POST /api/v1/users/workspaces/switch/ {organization_id} — set active."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from apps.users.services.organizations import (
            switch_workspace, WorkspaceSwitchError, plan_name_for,
        )
        from apps.users.services.team import permissions_dict

        org_id = request.data.get("organization_id")
        if not org_id:
            return Response({"detail": "organization_id is required."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            org = switch_workspace(request.user, org_id)
        except WorkspaceSwitchError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)

        # request.user is cached; re-read permissions against the new active org.
        request.user.refresh_from_db(fields=["active_organization"])
        return Response({
            "detail": f"You're now in {org.name}.",
            "active": {
                "id": str(org.id),
                "name": org.name,
                "plan": plan_name_for(org),
            },
            "permissions": permissions_dict(request.user),
        })