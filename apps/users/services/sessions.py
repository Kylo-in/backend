# apps/users/services/sessions.py
#
# Helpers for the Active Sessions feature (Profile ▸ Security).
# Intentionally dependency-free — no GeoIP / UA-parser packages are
# installed, so device detection is a small heuristic over the
# User-Agent string and "location" is the client IP.

import uuid


def new_sid() -> str:
    """Stable, opaque session id embedded as the JWT `sid` claim."""
    return uuid.uuid4().hex


def get_client_ip(request):
    """Best-effort client IP, honouring a single proxy hop via XFF."""
    if request is None:
        return None
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def parse_device(user_agent: str) -> str:
    """Turn a User-Agent string into a friendly 'Browser on OS' label."""
    ua = user_agent or ""

    if "Edg/" in ua:
        browser = "Edge"
    elif "OPR/" in ua or "Opera" in ua:
        browser = "Opera"
    elif "Chrome/" in ua and "Chromium" not in ua:
        browser = "Chrome"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Safari/" in ua and "Chrome/" not in ua:
        browser = "Safari"
    else:
        browser = "Browser"

    if "Windows" in ua:
        os_name = "Windows"
    elif "Mac OS X" in ua or "Macintosh" in ua:
        os_name = "macOS"
    elif "Android" in ua:
        os_name = "Android"
    elif "iPhone" in ua or "iPad" in ua or "iPod" in ua:
        os_name = "iOS"
    elif "Linux" in ua:
        os_name = "Linux"
    else:
        os_name = "device"

    return f"{browser} on {os_name}"
