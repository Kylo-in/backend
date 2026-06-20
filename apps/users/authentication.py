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

import logging

from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed

logger = logging.getLogger(__name__)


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
            except Exception as exc:
                # Fail CLOSED. super().get_user() above just read this same DB
                # to load the user, so a failure HERE is anomalous (a bug or a
                # partial outage), not a routine blip. Honouring the token
                # anyway would make a revoked-device sign-out bypassable
                # whenever this query hiccups, so we deny instead.
                logger.warning(
                    "Session revocation check failed for sid=%s; denying auth. %s",
                    sid, exc,
                )
                raise AuthenticationFailed(
                    "Could not verify session state.",
                    code="session_check_failed",
                )
            if revoked:
                raise AuthenticationFailed(
                    "This session has been signed out.",
                    code="session_revoked",
                )

        return user
