# apps/users/utils.py
from django.conf import settings
from rest_framework_simplejwt.tokens import RefreshToken
import re

# ── Refresh-cookie config ─────────────────────────────────────────────────────
# Auth model (see issue_jwt_for_user): the long-lived REFRESH token lives ONLY
# in an httpOnly, Secure cookie so JavaScript (and therefore XSS) can never read
# it. The short-lived ACCESS token is returned in the JSON body and held in
# memory by the SPA, then sent as a Bearer header. The cookie is scoped to the
# auth URL prefix so it's only ever sent to /refresh and /logout — never on
# normal API calls.
REFRESH_COOKIE_NAME = "refresh"
REFRESH_COOKIE_PATH = "/api/v1/auth/"
REFRESH_COOKIE_MAX_AGE = int(
    getattr(settings, "SIMPLE_JWT", {}).get("REFRESH_TOKEN_LIFETIME").total_seconds()
) if getattr(settings, "SIMPLE_JWT", {}).get("REFRESH_TOKEN_LIFETIME") else 7 * 24 * 3600


def set_refresh_cookie(response, refresh_token):
    """Store the refresh token in an httpOnly, Secure, SameSite cookie."""
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=str(refresh_token),
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        max_age=REFRESH_COOKIE_MAX_AGE,
        path=REFRESH_COOKIE_PATH,
    )


def clear_refresh_cookie(response):
    """Remove the refresh cookie (logout / invalid refresh)."""
    response.delete_cookie(REFRESH_COOKIE_NAME, path=REFRESH_COOKIE_PATH)
    # Also clear the legacy access cookie from the old (pre in-memory) auth model.
    response.delete_cookie("access")


# issue_jwt_for_user mints a JWT pair for `user`.
#
# With a `response`: sets the refresh token as an httpOnly cookie and returns
# ONLY {"access": ...} in the body (the SPA keeps access in memory). Without a
# `response` (internal/test callers): returns both tokens so existing callers
# and tests keep working.
#
# When `request` is passed, a tracked UserSession is created and its stable id
# is embedded as the `sid` claim on BOTH tokens (the access token copies it
# from the refresh token). This powers Profile ▸ Security ▸ Active sessions and
# lets individual devices be revoked. Session tracking is best-effort: any
# failure is swallowed so login can never break because of it.
def issue_jwt_for_user(user, response=None, request=None):
    refresh = RefreshToken.for_user(user)

    if request is not None:
        try:
            from apps.users.models import UserSession
            from apps.users.services.sessions import (
                new_sid, get_client_ip, parse_device,
            )
            sid = new_sid()
            refresh["sid"] = sid  # set BEFORE access_token so it copies the claim
            ua = (request.META.get("HTTP_USER_AGENT") or "")[:1000]
            UserSession.objects.create(
                user=user,
                sid=sid,
                jti=refresh.payload.get("jti", ""),
                ip=get_client_ip(request),
                user_agent=ua,
                device=parse_device(ua),
            )
        except Exception:
            pass  # never let session tracking break login

    access_token = str(refresh.access_token)
    refresh_token = str(refresh)

    if response is None:
        return {"access": access_token, "refresh": refresh_token}

    set_refresh_cookie(response, refresh_token)
    return {"access": access_token}





# Disposable email domain detection utility
# default denylist of known disposable email domains
DEFAULT_DENYLIST = {
    "yopmail.com", "yopmail.fr", "yopmail.net",
    "cool.fr.nf", "jetable.fr.nf", "nospam.ze.tc", "courriel.fr.nf",
    "mailinator.com", "maildrop.cc", "guerrillamail.com", "sharklasers.com",
    "10minutemail.com", "tempmail.com", "tempmail.dev", "trashmail.com",
    "throwawaymail.com", "getnada.com", "dispostable.com",
}

def normalize_domain(domain: str) -> str:
    domain = domain.strip().lower().rstrip(".")
    # collapse multiple dots and spaces
    domain = re.sub(r"\s+", "", domain)
    domain = re.sub(r"\.+", ".", domain)
    return domain

def is_disposable_email(email: str, extra_denylist=None) -> bool:
    """
    Returns True if email belongs to a known disposable domain.
    Matches both exact domains and obvious subdomains, e.g. a.b.yopmail.com
    """
    try:
        local, domain = email.rsplit("@", 1)
    except ValueError:
        return True  # invalid email -> treat as blocked here; DRF will also catch format

    domain = normalize_domain(domain)

    deny = set(DEFAULT_DENYLIST)
    if extra_denylist:
        deny |= {normalize_domain(d) for d in extra_denylist}

    # Exact match
    if domain in deny:
        return True

    # Subdomain of denylisted domain
    for d in deny:
        if domain.endswith("." + d):
            return True

    return False