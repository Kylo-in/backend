# apps/users/views/auth.py
# FILE: apps/users/views/auth.py
# (your existing views.py — cleaned up + ContactForm removed)

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.db import transaction
from django.conf import settings
from rest_framework import generics, status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import AnonRateThrottle
from apps.users.models import PasswordResetToken, EmailVerificationToken
from apps.users.serializers.auth import (
    RegisterSerializer,
    LoginSerializer,
    GoogleAuthSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    EmailVerificationSerializer,
)
from apps.users.tokens import generate_token_string
from apps.users.utils import (
    issue_jwt_for_user,
    set_refresh_cookie,
    clear_refresh_cookie,
    REFRESH_COOKIE_NAME,
)
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.exceptions import TokenError, InvalidToken
from rest_framework_simplejwt.tokens import RefreshToken
from apps.users.services.email import (
    send_password_reset_email,
    send_email_verification,
    send_welcome_email,
    send_two_fa_otp_email,
)
from apps.users.services.otp_service import create_otp_for_user, verify_otp_for_user
from apps.users.services.google_service import verify_google_id_token
from apps.users.throttles import (
    LoginIPThrottle, LoginAccountThrottle,
    OTPVerifyIPThrottle, OTPVerifyAccountThrottle,
    PasswordResetIPThrottle, PasswordResetAccountThrottle,
    PasswordResetConfirmThrottle, SignupThrottle,
)
import logging

logger = logging.getLogger(__name__)
User = get_user_model()


class RegisterView(generics.CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [SignupThrottle]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        # Provision the user's subscription immediately on registration. New
        # signups land on the standing FREE plan (the 7-day trial is retired).
        from apps.billing.services.gates_service import get_subscription as _provision_subscription
        _provision_subscription(user)

        token = generate_token_string()
        EmailVerificationToken.objects.create(user=user, token=token)

        frontend_url = getattr(settings, "FRONTEND_URL", "http://localhost:3000")
        verification_url = f"{frontend_url}/verify-email?token={token}"

        try:
            send_email_verification(user.email, verification_url, user.full_name)
        except Exception as e:
            logger.warning(f"Failed to send verification email to {user.email}: {e}")

        # New user accepting a team invite (Epic 3.1): if a valid invite token
        # was carried through signup and it matches this email, turn it into a
        # membership now. The user still verifies their email as normal; the
        # membership simply resolves their workspace once they log in.
        joined_workspace = None
        invite_token = (request.data.get("invite_token") or "").strip()
        if invite_token:
            from apps.users.services import invites as invite_svc
            invite = invite_svc.find_by_token(invite_token)
            if invite and invite.is_open and invite.email.lower() == user.email.lower():
                try:
                    membership = invite_svc.accept_invite(invite, user)
                    joined_workspace = invite_svc.workspace_name(invite.owner)
                    # Every new user goes through onboarding (we do NOT skip it
                    # for invitees). We still set their active workspace to the
                    # one they joined, so once onboarding is done they land in
                    # the invited workspace rather than their empty Personal one.
                    user.active_organization = membership.organization
                    user.save(update_fields=["active_organization"])
                except invite_svc.InviteAcceptError as e:
                    logger.warning("Invite accept on signup failed for %s: %s", user.email, e)

        response = Response(
            {
                "user": {"email": user.email, "full_name": user.full_name},
                "message": "Account created. Verification email sent.",
                "joined_workspace": joined_workspace,
            },
            status=status.HTTP_201_CREATED,
        )
        tokens = issue_jwt_for_user(user, response, request)
        response.data["tokens"] = tokens
        return response


class LoginView(generics.GenericAPIView):
    serializer_class = LoginSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [LoginIPThrottle, LoginAccountThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]

        # ── 2FA check ──────────────────────────────────────────────────────
        if user.two_fa_enabled:
            otp = create_otp_for_user(user)
            try:
                send_two_fa_otp_email(user.email, otp, user.full_name)
            except Exception as e:
                logger.warning(f"Failed to send 2FA OTP to {user.email}: {e}")

            # Don't issue tokens yet — return a signal to the frontend
            return Response(
                {
                    "two_fa_required": True,
                    "email": user.email,
                    "message": "OTP sent to your email. Valid for 15 minutes.",
                },
                status=status.HTTP_200_OK,
            )

        # ── Normal login ───────────────────────────────────────────────────
        user.last_login = timezone.now()
        user.last_login_ip = request.META.get("REMOTE_ADDR")
        user.save(update_fields=["last_login", "last_login_ip"])

        response = Response(
            {"user": {"email": user.email, "full_name": user.full_name}},
            status=status.HTTP_200_OK,
        )
        tokens = issue_jwt_for_user(user, response, request)
        response.data["tokens"] = tokens
        return response


class LogoutView(APIView):
    # AllowAny: a user with an expired access token must still be able to clear
    # their refresh cookie. We authenticate the logout via the refresh cookie,
    # not the access header.
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        response = Response({"detail": "Logged out successfully."})

        # Best-effort: blacklist the refresh token so it can't be reused even
        # if it was captured. Requires token_blacklist app (installed).
        refresh = request.COOKIES.get(REFRESH_COOKIE_NAME)
        if refresh:
            try:
                RefreshToken(refresh).blacklist()
            except TokenError:
                pass  # already expired/blacklisted — fine

        clear_refresh_cookie(response)
        return response


class CookieTokenRefreshView(TokenRefreshView):
    """
    POST /auth/token/refresh/

    Reads the refresh token from the httpOnly cookie (NOT the request body),
    rotates it (ROTATE_REFRESH_TOKENS + BLACKLIST_AFTER_ROTATION), writes the
    new refresh token back as a cookie, and returns ONLY the new access token
    in the body. This keeps the refresh token out of JavaScript entirely.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request, *args, **kwargs):
        refresh = request.COOKIES.get(REFRESH_COOKIE_NAME)
        if not refresh:
            return Response(
                {"detail": "No refresh token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Read the session id from the incoming refresh token and reject the
        # refresh outright if this session was signed out elsewhere. Best-effort:
        # a malformed token just falls through to the serializer's own check.
        sid = None
        try:
            sid = RefreshToken(refresh).payload.get("sid")
        except Exception:
            sid = None

        if sid:
            from apps.users.models import UserSession
            if UserSession.objects.filter(sid=sid, revoked=True).exists():
                resp = Response(
                    {"detail": "This session has been signed out."},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
                clear_refresh_cookie(resp)
                return resp

        serializer = self.get_serializer(data={"refresh": refresh})
        try:
            serializer.is_valid(raise_exception=True)
        except (TokenError, InvalidToken):
            resp = Response(
                {"detail": "Invalid or expired refresh token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )
            clear_refresh_cookie(resp)
            return resp

        data = serializer.validated_data  # {"access": ...} (+ "refresh" if rotated)
        access_token = data["access"]
        new_refresh = data.get("refresh")

        # Rotation drops custom claims, so re-attach `sid` to the rotated pair
        # and keep the session's last_seen / current jti in sync. If the
        # incoming token has NO sid (a login that predates session tracking),
        # back-fill a session now so the device shows up in the list and can be
        # revoked — no re-login required. The new refresh keeps its jti; we only
        # add the claim back.
        if new_refresh:
            try:
                from apps.users.models import UserSession
                from apps.users.services.sessions import (
                    new_sid, get_client_ip, parse_device,
                )
                rotated = RefreshToken(new_refresh)

                if sid:
                    rotated["sid"] = sid
                    UserSession.objects.filter(sid=sid, revoked=False).update(
                        jti=rotated.payload.get("jti", ""),
                        last_seen=timezone.now(),
                        ip=get_client_ip(request),
                    )
                else:
                    sid = new_sid()
                    rotated["sid"] = sid
                    ua = (request.META.get("HTTP_USER_AGENT") or "")[:1000]
                    UserSession.objects.create(
                        user_id=rotated.payload.get("user_id"),
                        sid=sid,
                        jti=rotated.payload.get("jti", ""),
                        ip=get_client_ip(request),
                        user_agent=ua,
                        device=parse_device(ua),
                    )

                access_token = str(rotated.access_token)
                new_refresh = str(rotated)
            except Exception:
                pass

        resp = Response({"access": access_token}, status=status.HTTP_200_OK)
        if new_refresh:
            set_refresh_cookie(resp, new_refresh)
        return resp


class GoogleLoginView(generics.GenericAPIView):
    serializer_class = GoogleAuthSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [LoginIPThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            info = verify_google_id_token(serializer.validated_data["id_token"])
        except Exception:
            return Response({"detail": "Invalid Google token."}, status=400)

        email = info.get("email", "").lower()
        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {"detail": "No account found. Please sign up first."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Refresh the cached Google avatar on every login. Cheap, and means a
        # user who changes their Google photo sees it everywhere on next sign-in
        # without us having to poll Google.
        new_picture = info.get("picture", "") or ""
        if new_picture and user.profile_picture_url != new_picture:
            user.profile_picture_url = new_picture
            user.save(update_fields=["profile_picture_url"])

        response = Response({
            "user": {"email": user.email, "full_name": user.full_name},
        })
        response.data["tokens"] = issue_jwt_for_user(user, response, request)
        return response


class GoogleSignupView(generics.GenericAPIView):
    serializer_class = GoogleAuthSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [SignupThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            info = verify_google_id_token(serializer.validated_data["id_token"])
        except Exception as e:
            logger.error(f"Google token verification failed: {e}")
            return Response({"detail": "Invalid Google token."}, status=400)

        email = info.get("email", "").lower()
        if User.objects.filter(email=email).exists():
            return Response(
                {"detail": "Account already exists. Please sign in instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.create(
            email=email,
            auth_provider=User.AUTH_PROVIDER_GOOGLE,
            google_id=info.get("sub"),
            full_name=info.get("name"),
            # Persist the Google profile picture so the UI never has to make
            # a second round-trip to Google to render the avatar. Blank-safe
            # if Google ever omits the claim.
            profile_picture_url=info.get("picture", "") or "",
            is_email_verified=True,
            is_active=True,
        )

        from apps.billing.services.gates_service import get_subscription
        get_subscription(user)  # same thing

        try:
            send_welcome_email(user.email, user.full_name)
        except Exception as e:
            logger.warning(f"Failed to send welcome email to {user.email}: {e}")

        response = Response({
            "user": {"email": user.email, "full_name": user.full_name},
        }, status=status.HTTP_201_CREATED)
        response.data["tokens"] = issue_jwt_for_user(user, response, request)
        return response


class PasswordResetRequestView(generics.GenericAPIView):
    serializer_class = PasswordResetRequestSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetIPThrottle, PasswordResetAccountThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].lower()

        user = User.objects.filter(email=email, is_active=True).first()
        if user:
            token = generate_token_string()
            PasswordResetToken.objects.create(user=user, token=token)
            frontend_url = getattr(settings, "FRONTEND_URL", "http://localhost:3000")
            reset_link = f"{frontend_url}/reset-password?token={token}"
            try:
                send_password_reset_email(email, reset_link)
            except Exception as e:
                logger.warning(f"Failed to send password reset email to {email}: {e}")

        return Response(
            {"message": "If that email exists, a reset link has been sent."},
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(generics.GenericAPIView):
    serializer_class = PasswordResetConfirmSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetConfirmThrottle]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        token_obj = PasswordResetToken.objects.filter(
            token=serializer.validated_data["token"], is_used=False
        ).first()

        if not token_obj or not token_obj.is_valid():
            return Response({"detail": "Invalid or expired token."}, status=400)

        user = token_obj.user
        user.set_password(serializer.validated_data["new_password"])
        user.save()
        token_obj.is_used = True
        token_obj.save()

        return Response({"detail": "Password reset successful."})


class EmailVerificationView(generics.GenericAPIView):
    serializer_class = EmailVerificationSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        token_obj = EmailVerificationToken.objects.filter(
            token=serializer.validated_data["token"], is_used=False
        ).first()

        if not token_obj or not token_obj.is_valid():
            return Response({"detail": "Invalid or expired token."}, status=400)

        user = token_obj.user
        user.is_email_verified = True
        user.is_active = True
        user.save(update_fields=["is_email_verified", "is_active"])
        token_obj.is_used = True
        token_obj.save()

        try:
            send_welcome_email(user.email, user.full_name)
        except Exception as e:
            logger.warning(f"Failed to send welcome email to {user.email}: {e}")

        return Response({"detail": "Email successfully verified."})


class FirstLoginCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        request.user.is_first_login = False
        request.user.save(update_fields=["is_first_login"])
        return Response({"detail": "First login marked complete."})




class TwoFAVerifyView(generics.GenericAPIView):
    """
    POST /auth/2fa/verify/
    Body: { "email": "...", "otp": "123456" }
    Issues JWT tokens if OTP is valid.
    """
    permission_classes = [permissions.AllowAny]
    throttle_classes = [OTPVerifyIPThrottle, OTPVerifyAccountThrottle]

    def post(self, request):
        email = request.data.get("email", "").lower().strip()
        otp   = request.data.get("otp", "").strip()

        if not email or not otp:
            return Response(
                {"detail": "Email and OTP are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(email=email, is_active=True).first()
        if not user:
            return Response(
                {"detail": "Invalid request."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not verify_otp_for_user(user, otp):
            return Response(
                {"detail": "Invalid or expired OTP."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # OTP valid — issue tokens
        user.last_login = timezone.now()
        user.last_login_ip = request.META.get("REMOTE_ADDR")
        user.save(update_fields=["last_login", "last_login_ip"])

        response = Response(
            {"user": {"email": user.email, "full_name": user.full_name}},
            status=status.HTTP_200_OK,
        )
        tokens = issue_jwt_for_user(user, response, request)
        response.data["tokens"] = tokens
        return response


# ─── Admin impersonation ──────────────────────────────────────────────────────
# A superuser clicks "Open in app" on the Django admin users table. The admin
# view (apps/users/admin.py) mints a short-lived signed token and redirects to
# FRONTEND_URL/impersonate?token=…  The frontend POSTs that token here and, if
# valid, receives a normal JWT session for the target user (access in body,
# refresh in the httpOnly cookie) — bypassing password/2FA on purpose.

IMPERSONATION_SALT = "admin.impersonate"
IMPERSONATION_MAX_AGE = 60  # seconds — link is consumed immediately


class ImpersonateConsumeView(APIView):
    """Exchange a one-time admin impersonation token for a JWT session."""
    permission_classes = [permissions.AllowAny]
    throttle_classes = [AnonRateThrottle]

    def post(self, request):
        from django.core import signing
        from django.core.cache import cache

        token = (request.data.get("token") or "").strip()
        if not token:
            return Response({"detail": "Token is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            payload = signing.loads(
                token, salt=IMPERSONATION_SALT, max_age=IMPERSONATION_MAX_AGE
            )
        except signing.SignatureExpired:
            return Response({"detail": "Impersonation link expired."}, status=status.HTTP_400_BAD_REQUEST)
        except signing.BadSignature:
            return Response({"detail": "Invalid impersonation token."}, status=status.HTTP_400_BAD_REQUEST)

        # Single use — burn the nonce.
        nonce_key = f"impersonate:{payload.get('nonce')}"
        if not cache.add(nonce_key, 1, timeout=IMPERSONATION_MAX_AGE * 2):
            return Response({"detail": "Impersonation link already used."}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(pk=payload.get("uid"), is_active=True, is_deleted=False).first()
        if not user:
            return Response({"detail": "User not found."}, status=status.HTTP_400_BAD_REQUEST)

        logger.info(
            "Admin impersonation: staff user id=%s logged in as user id=%s (%s)",
            payload.get("by"), user.pk, user.email,
        )

        response = Response(
            {
                "user": {"email": user.email, "full_name": user.full_name},
                "impersonated": True,
            },
            status=status.HTTP_200_OK,
        )
        tokens = issue_jwt_for_user(user, response, request)
        response.data["tokens"] = tokens
        return response