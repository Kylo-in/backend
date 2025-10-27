# apps/users/utils.py
from datetime import timedelta
from django.conf import settings
from rest_framework_simplejwt.tokens import RefreshToken
from django.utils import timezone
import re

# issue_jwt_for_user issues JWT tokens for a given user.
# If a response object is provided, it sets the tokens as secure HTTP-only cookies.
def issue_jwt_for_user(user, response=None):
    refresh = RefreshToken.for_user(user)
    access_token = str(refresh.access_token)
    refresh_token = str(refresh)

    # If no response passed, just return tokens
    if response is None:
        return {"access": access_token, "refresh": refresh_token}

    # Otherwise set cookies securely
    access_expiry = timezone.now() + timedelta(minutes=5)
    refresh_expiry = timezone.now() + timedelta(days=7)

    response.set_cookie(
        key="access",
        value=access_token,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        expires=access_expiry,
    )

    response.set_cookie(
        key="refresh",
        value=refresh_token,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        expires=refresh_expiry,
    )

    return {"access": access_token, "refresh": refresh_token}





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