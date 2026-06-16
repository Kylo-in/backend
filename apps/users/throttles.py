# apps/users/throttles.py
#
# Brute-force / abuse throttles for the unauthenticated auth endpoints.
#
# Each sensitive endpoint gets TWO throttles applied together:
#   • an IP-scoped throttle  — stops one IP hammering many accounts
#   • an account-scoped throttle (keyed on the submitted email) — stops a
#     distributed attack (many IPs) hammering ONE account
#
# Rates live in settings.DEFAULT_THROTTLE_RATES (same pattern as the existing
# change_password / two_fa_toggle scopes). All counters use the shared Redis
# cache, so limits hold across gunicorn workers.

from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle


class _EmailScopedThrottle(SimpleRateThrottle):
    """
    Throttle keyed on the `email` in the request body rather than the client IP,
    so rotating IPs can't bypass the per-account limit. If no email is present
    we return None (skip) — the companion IP throttle still applies.
    """
    def get_cache_key(self, request, view):
        email = (request.data.get("email") or "").strip().lower()
        if not email:
            return None
        return self.cache_format % {"scope": self.scope, "ident": email}


# ── Login ─────────────────────────────────────────────────────────────────────
class LoginIPThrottle(AnonRateThrottle):
    scope = "login_ip"


class LoginAccountThrottle(_EmailScopedThrottle):
    scope = "login_account"


# ── 2FA OTP verification ──────────────────────────────────────────────────────
class OTPVerifyIPThrottle(AnonRateThrottle):
    scope = "otp_ip"


class OTPVerifyAccountThrottle(_EmailScopedThrottle):
    scope = "otp_account"


# ── Password-reset request (sends an email) ───────────────────────────────────
class PasswordResetIPThrottle(AnonRateThrottle):
    scope = "pwd_reset_ip"


class PasswordResetAccountThrottle(_EmailScopedThrottle):
    scope = "pwd_reset_account"


# ── Password-reset confirm (token submission) ─────────────────────────────────
class PasswordResetConfirmThrottle(AnonRateThrottle):
    scope = "pwd_reset_confirm"


# ── Signup (mass-account-creation guard) ──────────────────────────────────────
class SignupThrottle(AnonRateThrottle):
    scope = "signup"
