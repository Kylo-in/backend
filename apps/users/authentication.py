# apps/users/authentication.py
#
# JWT authentication that also honours per-session revocation.
#
# Each login mints a UserSession and embeds its stable `sid` claim in the
# access token. When a user revokes a device (Profile ▸ Security ▸ Active
# sessions), we flag that session `revoked=True`; this class then rejects any
# access token carrying that `sid` immediately — without waiting for the
# 30-minute access-token lifetime to expire.
#
# Tokens issued before session tracking existed have no `sid` claim and are
# accepted unchanged, so this is fully backward compatible.

from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed


class SessionAwareJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)

        try:
            sid = validated_token.payload.get("sid")
        except Exception:
            sid = None

        if sid:
            try:
                from apps.users.models import UserSession
                revoked = UserSession.objects.filter(
                    sid=sid, revoked=True
                ).exists()
            except Exception:
                # Never hard-fail auth because of a session-table problem.
                revoked = False
            if revoked:
                raise AuthenticationFailed(
                    "This session has been signed out.",
                    code="session_revoked",
                )

        return user
