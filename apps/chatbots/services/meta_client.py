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
import re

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
    entry[].messaging[] with the same shape. WhatsApp Cloud API
    (object='whatsapp_business_account') delivers entry[].changes[].value with
    messages[]/contacts[]/metadata. Non-message events (delivery, read,
    postbacks, statuses) are skipped for v1.

    Yields: {platform, recipient_id, sender_id, text, mid, is_echo,
             profile_name?, display_phone?}
    For WhatsApp, recipient_id is the phone-number ID (ChannelConnection
    external_id) and sender_id is the visitor's wa_id (their phone number).
    """
    obj = (payload or {}).get("object")

    if obj == "whatsapp_business_account":
        yield from _iter_whatsapp_events(payload)
        return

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


def _wa_message_text(msg: dict) -> str:
    """Extract usable text from a WhatsApp message across common types."""
    mtype = msg.get("type")
    if mtype == "text":
        return ((msg.get("text") or {}).get("body") or "").strip()
    if mtype == "button":  # template quick-reply button tap
        return ((msg.get("button") or {}).get("text") or "").strip()
    if mtype == "interactive":  # list/button reply
        inter = msg.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        return (reply.get("title") or "").strip()
    return ""  # media/location/etc. — unsupported in v1


def _iter_whatsapp_events(payload: dict):
    for entry in (payload or {}).get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            if change.get("field") != "messages" or not value.get("messages"):
                continue  # statuses/read receipts/etc.
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
            # wa_id → profile name, from the contacts block Meta sends along.
            names = {
                str(c.get("wa_id") or ""): ((c.get("profile") or {}).get("name") or "").strip()
                for c in (value.get("contacts") or [])
            }
            for msg in value.get("messages") or []:
                sender = str(msg.get("from") or "")
                yield {
                    "platform": "whatsapp",
                    "recipient_id": phone_number_id,
                    "sender_id": sender,
                    "text": _wa_message_text(msg),
                    "mid": msg.get("id") or "",
                    "is_echo": False,  # Cloud API doesn't echo our own sends here
                    "profile_name": names.get(sender, ""),
                }


# The LLM emits Markdown (**bold**, [text](url), bullets, headings) that the
# website widget renders — but Messenger/Instagram show it literally. Strip it to
# clean plain text for all Meta replies.
_MD_LINK   = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD   = re.compile(r"\*\*(.+?)\*\*|__(.+?)__", re.DOTALL)
_MD_STRIKE = re.compile(r"~~(.+?)~~", re.DOTALL)
_MD_CODE   = re.compile(r"`([^`]+)`")
_MD_HEAD   = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_MD_BULLET = re.compile(r"^(\s*)[-*+]\s+", re.MULTILINE)
_MD_ITALIC = re.compile(
    r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])"
    r"|(?<![\w_])_(?=\S)(.+?)(?<=\S)_(?![\w_])",
    re.DOTALL,
)


def to_plain_text(text: str) -> str:
    """Strip Markdown so replies read cleanly on Messenger/Instagram."""
    if not text:
        return text or ""
    t = _MD_LINK.sub(r"\1 (\2)", text)               # [text](url) -> text (url)
    t = _MD_BOLD.sub(lambda m: m.group(1) or m.group(2) or "", t)
    t = _MD_STRIKE.sub(r"\1", t)
    t = _MD_CODE.sub(r"\1", t)                        # `code` -> code
    t = _MD_HEAD.sub("", t)                           # ## Heading -> Heading
    t = _MD_BULLET.sub(r"\1• ", t)                    # - item -> • item
    t = _MD_ITALIC.sub(lambda m: m.group(1) or m.group(2) or "", t)
    return t.strip()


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
    message = {"text": to_plain_text(text)[:2000]}  # plain text (no Markdown) + Meta ~2000 cap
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


def catalog_elements(cards: list, link_label: str = "View details") -> list:
    """suggest_from_catalog card dicts → Messenger generic-template elements.

    Fixed anatomy maps naturally: title → title; subtitle/price/chips/badge
    → the 80-char subtitle line; image → image_url; link → a web_url button
    labeled from the catalog template ("View project" / "View product")."""
    els = []
    for c in cards[:10]:                      # Meta caps a carousel at 10
        title = str(c.get("title") or "").strip()[:80]
        if not title:
            continue
        bits = []
        if c.get("subtitle"):
            bits.append(str(c["subtitle"]))
        if isinstance(c.get("price"), str) and c["price"].strip():
            bits.append(c["price"].strip())
        chips = [str(x) for x in (c.get("chips") or []) if str(x).strip()]
        if chips:
            bits.append(" · ".join(chips[:3]))
        if c.get("badge"):                    # honest near-miss label
            bits.append(str(c["badge"]))
        el = {"title": title}
        subtitle = " · ".join(bits)[:80]
        if subtitle:
            el["subtitle"] = subtitle
        img = c.get("image")
        if isinstance(img, str) and img.startswith(("http://", "https://")):
            el["image_url"] = img
        link = c.get("link")
        if isinstance(link, str) and link.startswith(("http://", "https://")):
            el["default_action"] = {"type": "web_url", "url": link}
            el["buttons"] = [{
                "type": "web_url", "url": link,
                "title": str(link_label or "View details")[:20],
            }]
        els.append(el)
    return els


def send_generic_template(access_token: str, recipient_id: str, elements: list) -> dict:
    """Send a Messenger generic-template carousel (`POST /me/messages`).
    Best-effort like send_text: returns {ok: bool, ...}, never raises."""
    if not (access_token and recipient_id and elements):
        return {"ok": False, "error": "missing_params"}
    url = f"{_graph_base()}/me/messages"
    payload = {
        "recipient": {"id": recipient_id},
        "messaging_type": "RESPONSE",
        "message": {
            "attachment": {
                "type": "template",
                "payload": {
                    "template_type": "generic",
                    "image_aspect_ratio": "horizontal",
                    "elements": elements[:10],
                },
            },
        },
    }
    try:
        resp = requests.post(url, params={"access_token": access_token}, json=payload, timeout=10)
        if resp.status_code >= 400:
            logger.warning("Meta send_generic_template failed %s: %s", resp.status_code, resp.text[:300])
            return {"ok": False, "status": resp.status_code, "error": resp.text[:300]}
        return {"ok": True, "result": resp.json()}
    except Exception as e:
        logger.warning("Meta send_generic_template error: %s", e)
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


# ── WhatsApp Cloud API ──────────────────────────────────────────────────────

def send_whatsapp_text(access_token: str, phone_number_id: str, to: str, text: str) -> dict:
    """
    Send a WhatsApp text via the Cloud API (`POST /{phone_number_id}/messages`).
    Free-form text is only deliverable inside the 24h customer-service window —
    always true when replying to an inbound message. Best-effort: returns
    {ok: bool, ...} and never raises.
    """
    if not (access_token and phone_number_id and to and text):
        return {"ok": False, "error": "missing_params"}
    url = f"{_graph_base()}/{phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        # WhatsApp renders *bold* etc. natively, but our Markdown uses **…** —
        # strip to plain text like the other Meta channels. 4096-char body cap.
        "text": {"preview_url": True, "body": to_plain_text(text)[:4096]},
    }
    try:
        resp = requests.post(
            url, headers={"Authorization": f"Bearer {access_token}"}, json=payload, timeout=10,
        )
        if resp.status_code >= 400:
            logger.warning("WhatsApp send failed %s: %s", resp.status_code, resp.text[:300])
            return {"ok": False, "status": resp.status_code, "error": resp.text[:300]}
        return {"ok": True, "result": resp.json()}
    except Exception as e:
        logger.warning("WhatsApp send error: %s", e)
        return {"ok": False, "error": str(e)}


def whatsapp_mark_read(access_token: str, phone_number_id: str, message_id: str) -> bool:
    """Mark an inbound WhatsApp message as read (blue ticks). Best-effort."""
    if not (access_token and phone_number_id and message_id):
        return False
    try:
        r = requests.post(
            f"{_graph_base()}/{phone_number_id}/messages",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"messaging_product": "whatsapp", "status": "read", "message_id": message_id},
            timeout=8,
        )
        return r.ok
    except Exception:
        return False


def get_whatsapp_number(access_token: str, phone_number_id: str) -> dict | None:
    """
    Validate WhatsApp credentials by fetching the phone number object.
    Returns {id, display_phone_number, verified_name, quality_rating} or None
    if the credentials are bad.
    """
    if not (access_token and phone_number_id):
        return None
    try:
        r = requests.get(
            f"{_graph_base()}/{phone_number_id}",
            params={"fields": "id,display_phone_number,verified_name,quality_rating"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        if r.status_code >= 400:
            logger.info("WhatsApp number validation failed %s: %s", r.status_code, r.text[:200])
            return None
        return r.json() or None
    except Exception as e:
        logger.warning("WhatsApp number validation error: %s", e)
        return None


def subscribe_waba(waba_id: str, access_token: str) -> bool:
    """
    Subscribe our app to the customer's WhatsApp Business Account so its
    message webhooks are delivered to us. Analogous to subscribe_page().
    """
    if not (waba_id and access_token):
        return False
    try:
        r = requests.post(
            f"{_graph_base()}/{waba_id}/subscribed_apps",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        if not r.ok:
            logger.warning("subscribe_waba failed %s: %s", r.status_code, r.text[:200])
        return r.ok
    except Exception as e:
        logger.warning("subscribe_waba error: %s", e)
        return False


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
    """List every Page the user can manage, with a page token + linked IG account.

    `/me/accounts` only returns Pages the user holds a *classic personal* role on
    — Pages owned by a Business portfolio come back empty there. So we also walk
    the user's businesses (`/me/businesses` → `owned_pages` + `client_pages`,
    needs the `business_management` permission) and merge everything, deduped by
    id. Page tokens missing on the business edges are fetched per-page.
    """
    fields = "id,name,access_token,instagram_business_account{id,username}"
    base = _graph_base()
    by_id: dict = {}

    def _collect(url, params):
        try:
            r = requests.get(url, params=params, timeout=10)
            r.raise_for_status()
            for p in (r.json().get("data") or []):
                pid = p.get("id")
                # Add new pages; let an entry that has a token win over one without.
                if pid and (pid not in by_id or (p.get("access_token") and not by_id[pid].get("access_token"))):
                    by_id[pid] = {**by_id.get(pid, {}), **p}
        except Exception as e:
            logger.warning("list_pages: %s failed: %s", url, e)

    # 1) Personally-managed Pages.
    _collect(f"{base}/me/accounts",
             {"fields": fields, "access_token": user_token, "limit": 100})

    # 2) Business-portfolio Pages (owned + client).
    try:
        rb = requests.get(f"{base}/me/businesses",
                          params={"fields": "id", "access_token": user_token, "limit": 100}, timeout=10)
        rb.raise_for_status()
        for biz in (rb.json().get("data") or []):
            bid = biz.get("id")
            if not bid:
                continue
            for edge in ("owned_pages", "client_pages"):
                _collect(f"{base}/{bid}/{edge}",
                         {"fields": fields, "access_token": user_token, "limit": 100})
    except Exception as e:
        logger.warning("list_pages: /me/businesses failed (need business_management?): %s", e)

    # 3) Fill page tokens missing from the business edges (needs a role on the Page).
    for pid, p in list(by_id.items()):
        if not p.get("access_token"):
            try:
                r = requests.get(f"{base}/{pid}",
                                 params={"fields": fields, "access_token": user_token}, timeout=10)
                if r.ok:
                    by_id[pid] = {**p, **(r.json() or {})}
            except Exception:
                pass

    # Only Pages we actually have a send token for are usable.
    pages = [p for p in by_id.values() if p.get("access_token")]
    logger.info("list_pages: %d usable page(s): %s", len(pages), [p.get("name") for p in pages])
    return pages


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
