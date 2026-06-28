# apps/chatbots/services/meta_client.py
"""
Thin client for Meta's Graph API (Messenger + Instagram messaging).

Responsibilities:
  - verify_signature: validate the X-Hub-Signature-256 on inbound webhooks.
  - iter_message_events: normalize a webhook payload into simple message events.
  - send_text: send a reply via the Send API (same endpoint for both platforms).
"""
from __future__ import annotations

import hashlib
import hmac
import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)
_warned_no_secret = False


def _graph_base() -> str:
    version = getattr(settings, "META_GRAPH_VERSION", "v21.0")
    return f"https://graph.facebook.com/{version}"


def verify_signature(raw_body: bytes, header: str | None) -> bool:
    """
    Verify the webhook's X-Hub-Signature-256 header: HMAC-SHA256 of the raw
    request body keyed with the app secret. Constant-time compare. Without a
    configured app secret we fail closed (reject), so a misconfigured deploy
    can't accept spoofed events.
    """
    secret = getattr(settings, "META_APP_SECRET", "") or ""
    if not secret:
        global _warned_no_secret
        if not _warned_no_secret:
            logger.error("META_APP_SECRET is not set — all Meta webhooks will be rejected.")
            _warned_no_secret = True
        return False
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), raw_body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def iter_message_events(payload: dict):
    """
    Yield normalized inbound message events from a Meta webhook payload.

    Messenger (object='page') and Instagram (object='instagram') both deliver
    entry[].messaging[] with the same shape. Non-message events (delivery, read,
    postbacks) are skipped for v1.

    Yields: {platform, recipient_id, sender_id, text, mid, is_echo}
    """
    obj = (payload or {}).get("object")
    platform = "instagram" if obj == "instagram" else "messenger"
    for entry in (payload or {}).get("entry", []) or []:
        for ev in entry.get("messaging", []) or []:
            msg = ev.get("message") or {}
            if not msg:
                continue
            yield {
                "platform": platform,
                "recipient_id": str((ev.get("recipient") or {}).get("id") or ""),
                "sender_id": str((ev.get("sender") or {}).get("id") or ""),
                "text": (msg.get("text") or "").strip(),
                "mid": msg.get("mid") or "",
                "is_echo": bool(msg.get("is_echo")),
            }


def send_text(access_token: str, recipient_id: str, text: str, quick_replies=None) -> dict:
    """
    Send a text reply via the Send API (`POST /me/messages`). Works for both
    Messenger and Instagram — the platform is determined by the token. Best-effort:
    returns {ok: bool, ...} and never raises.

    `quick_replies` (Messenger only) is a list of Meta quick-reply dicts, e.g.
    [{"content_type": "user_email"}, {"content_type": "user_phone_number"}].
    Meta allows at most 13.
    """
    if not (access_token and recipient_id and text):
        return {"ok": False, "error": "missing_params"}
    url = f"{_graph_base()}/me/messages"
    message = {"text": text[:2000]}  # Meta text cap ~2000 chars
    if quick_replies:
        message["quick_replies"] = quick_replies[:13]
    payload = {
        "recipient": {"id": recipient_id},
        "messaging_type": "RESPONSE",
        "message": message,
    }
    try:
        resp = requests.post(url, params={"access_token": access_token}, json=payload, timeout=10)
        if resp.status_code >= 400:
            logger.warning("Meta send_text failed %s: %s", resp.status_code, resp.text[:300])
            return {"ok": False, "status": resp.status_code, "error": resp.text[:300]}
        return {"ok": True, "result": resp.json()}
    except Exception as e:
        logger.warning("Meta send_text error: %s", e)
        return {"ok": False, "error": str(e)}


def get_user_profile(access_token: str, user_id: str, platform: str = "messenger") -> dict:
    """
    Fetch a messaging user's public profile from Meta.

    Messenger returns first_name/last_name/profile_pic for the page-scoped id;
    Instagram returns name/username/profile_pic for the IG-scoped id. Email and
    phone are NOT available — Meta does not expose them for messaging users, so
    we only enrich the visitor's display name + photo. Best-effort: returns {}
    on any error so a profile miss never blocks the reply.
    """
    if not (access_token and user_id):
        return {}
    fields = (
        "name,username,profile_pic" if platform == "instagram"
        else "first_name,last_name,profile_pic"
    )
    try:
        r = requests.get(
            f"{_graph_base()}/{user_id}",
            params={"fields": fields, "access_token": access_token},
            timeout=8,
        )
        if r.status_code >= 400:
            logger.info("Meta user-profile fetch failed %s: %s", r.status_code, r.text[:200])
            return {}
        d = r.json() or {}
    except Exception as e:
        logger.info("Meta user-profile fetch error: %s", e)
        return {}

    name = (d.get("name") or " ".join(
        p for p in (d.get("first_name"), d.get("last_name")) if p
    )).strip()
    return {
        "name": name,
        "username": d.get("username") or "",
        "profile_pic": d.get("profile_pic") or "",
    }


# ── OAuth connect helpers ───────────────────────────────────────────────────

def exchange_long_lived_user_token(short_token: str) -> str | None:
    """Exchange a short-lived user token (from the FB JS SDK) for a long-lived one."""
    try:
        r = requests.get(f"{_graph_base()}/oauth/access_token", params={
            "grant_type": "fb_exchange_token",
            "client_id": getattr(settings, "META_APP_ID", ""),
            "client_secret": getattr(settings, "META_APP_SECRET", ""),
            "fb_exchange_token": short_token,
        }, timeout=10)
        r.raise_for_status()
        return r.json().get("access_token")
    except Exception as e:
        logger.warning("exchange_long_lived_user_token failed: %s", e)
        return None


def list_pages(user_token: str) -> list:
    """List the user's Pages with page tokens + any linked Instagram business account."""
    try:
        r = requests.get(f"{_graph_base()}/me/accounts", params={
            "fields": "id,name,access_token,instagram_business_account{id,username}",
            "access_token": user_token,
        }, timeout=10)
        r.raise_for_status()
        return r.json().get("data", []) or []
    except Exception as e:
        logger.warning("list_pages failed: %s", e)
        return []


def subscribe_page(page_id: str, page_token: str) -> bool:
    """Subscribe the app to the Page's messaging webhook fields."""
    try:
        r = requests.post(f"{_graph_base()}/{page_id}/subscribed_apps", params={
            "subscribed_fields": "messages,messaging_postbacks",
            "access_token": page_token,
        }, timeout=10)
        return r.ok
    except Exception as e:
        logger.warning("subscribe_page failed: %s", e)
        return False
