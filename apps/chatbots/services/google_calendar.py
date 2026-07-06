# apps/chatbots/services/google_calendar.py
"""
Thin client for Google Calendar (book_meeting skill) — plain `requests`,
no Google SDK. Mirrors the meta_client style: every network helper is
best-effort (returns None / {"ok": False, ...}, never raises to the caller).

Responsibilities:
  - build_auth_url / exchange_code / refresh_access_token: the OAuth dance.
    We store ONLY the refresh token (encrypted, on ChannelConnection) and
    mint short-lived access tokens on demand, cached ~50 min.
  - get_busy: freeBusy lookup for the connected calendar.
  - compute_slots: pure function — turn availability config + busy intervals
    into concrete offerable slots in the configured timezone.
  - create_event: book the meeting (+ invite the visitor when we have an
    email).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import uuid
from datetime import datetime, time, timedelta, timezone as dt_timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"

# calendar.events → create the booking; calendar.freebusy → read availability;
# openid email → learn WHICH Google account connected (the connection's id).
SCOPES = (
    "https://www.googleapis.com/auth/calendar.events "
    "https://www.googleapis.com/auth/calendar.freebusy "
    "openid email"
)

# Default availability when the bot owner hasn't configured the skill:
# 30-minute meetings, next 7 days, 10:00–19:00 IST, Monday–Saturday.
DEFAULT_SLOT_CONFIG: Dict[str, Any] = {
    "duration_min": 30,
    "days_ahead": 7,
    "hours": {"start": "10:00", "end": "19:00"},
    "work_days": [0, 1, 2, 3, 4, 5],   # Mon=0 … Sat=5
    "timezone": "Asia/Kolkata",
    "min_notice_min": 120,
    "max_slots_per_day": 6,
}

_ACCESS_TOKEN_TTL = 50 * 60   # Google issues 60-min tokens; cache for 50.


# ── OAuth ────────────────────────────────────────────────────────────────────

def build_auth_url(state: str, redirect_uri: str | None = None) -> str:
    """The consent-screen URL the bot owner is sent to. `state` is a signed
    blob carrying {chatbot_id, user_id} back to our callback."""
    params = {
        "client_id": getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "") or "",
        "redirect_uri": redirect_uri or getattr(settings, "GOOGLE_OAUTH_REDIRECT_URI", ""),
        "response_type": "code",
        "scope": SCOPES,
        # offline + consent → Google returns a refresh token every time, so a
        # reconnect can't silently leave us without one.
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def _email_from_id_token(id_token: str) -> str:
    """Decode the id_token's payload segment for the account email. No
    signature verification needed: the token came straight from Google's
    token endpoint over TLS, not from the client."""
    try:
        seg = (id_token or "").split(".")[1]
        seg += "=" * (-len(seg) % 4)   # restore stripped base64 padding
        payload = json.loads(base64.urlsafe_b64decode(seg))
        return (payload.get("email") or "").strip().lower()
    except Exception:
        return ""


def exchange_code(code: str, redirect_uri: str | None = None) -> Optional[Dict[str, str]]:
    """Exchange the callback's auth code for tokens.
    Returns {access_token, refresh_token, email} or None on any failure."""
    try:
        r = requests.post(TOKEN_URL, data={
            "code": code,
            "client_id": getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "") or "",
            "client_secret": getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "") or "",
            "redirect_uri": redirect_uri or getattr(settings, "GOOGLE_OAUTH_REDIRECT_URI", ""),
            "grant_type": "authorization_code",
        }, timeout=10)
        if r.status_code >= 400:
            logger.warning("gcal exchange_code failed %s: %s", r.status_code, r.text[:300])
            return None
        d = r.json() or {}
    except Exception as e:
        logger.warning("gcal exchange_code error: %s", e)
        return None

    access_token = d.get("access_token") or ""
    refresh_token = d.get("refresh_token") or ""
    if not (access_token and refresh_token):
        logger.warning("gcal exchange_code: missing token(s) in response")
        return None
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "email": _email_from_id_token(d.get("id_token") or ""),
    }


def refresh_access_token(refresh_token: str) -> Optional[str]:
    """Mint a short-lived access token from the stored refresh token, cached
    per-connection for ~50 min so a busy bot doesn't hammer Google."""
    if not refresh_token:
        return None
    cache_key = "gcal_access:" + hashlib.sha256(refresh_token.encode()).hexdigest()[:32]
    cached = cache.get(cache_key)
    if cached:
        return cached
    try:
        r = requests.post(TOKEN_URL, data={
            "refresh_token": refresh_token,
            "client_id": getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "") or "",
            "client_secret": getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "") or "",
            "grant_type": "refresh_token",
        }, timeout=10)
        if r.status_code >= 400:
            logger.warning("gcal refresh failed %s: %s", r.status_code, r.text[:300])
            return None
        token = (r.json() or {}).get("access_token")
    except Exception as e:
        logger.warning("gcal refresh error: %s", e)
        return None
    if token:
        cache.set(cache_key, token, _ACCESS_TOKEN_TTL)
    return token or None


# ── Availability ─────────────────────────────────────────────────────────────

def get_busy(access_token: str, time_min: str, time_max: str,
             calendar_id: str = "primary") -> Optional[List[Dict[str, str]]]:
    """freeBusy lookup. Returns [{"start": iso, "end": iso}, …] or None on
    error (callers must treat None as 'availability unknown', not 'free')."""
    if not access_token:
        return None
    try:
        r = requests.post(
            FREEBUSY_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            json={"timeMin": time_min, "timeMax": time_max, "items": [{"id": calendar_id}]},
            timeout=10,
        )
        if r.status_code >= 400:
            logger.warning("gcal freeBusy failed %s: %s", r.status_code, r.text[:300])
            return None
        cals = (r.json() or {}).get("calendars") or {}
        cal = cals.get(calendar_id) or (next(iter(cals.values())) if cals else {})
        return list(cal.get("busy") or [])
    except Exception as e:
        logger.warning("gcal freeBusy error: %s", e)
        return None


def _parse_iso(value: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=dt_timezone.utc)
        return dt
    except Exception:
        return None


def _parse_hhmm(value: str, fallback: str) -> time:
    try:
        h, m = str(value).split(":")[:2]
        return time(int(h), int(m))
    except Exception:
        h, m = fallback.split(":")
        return time(int(h), int(m))


def slot_config(raw: Dict[str, Any] | None) -> Dict[str, Any]:
    """Merge the bot's tool_config['book_meeting'] over the defaults."""
    cfg = dict(DEFAULT_SLOT_CONFIG)
    for k, v in (raw or {}).items():
        if v not in (None, "", []):
            cfg[k] = v
    return cfg


def compute_slots(config: Dict[str, Any], busy: List[Dict[str, str]],
                  now: datetime | None = None) -> List[Dict[str, str]]:
    """
    Pure function: expand the availability config into concrete bookable
    slots, excluding busy overlaps and anything before now + min_notice.

    config: {duration_min, days_ahead, hours: {start, end}, work_days
            [0-6, Mon=0], timezone, min_notice_min, max_slots_per_day}
    Returns [{start_iso, end_iso, label, day_label, time_label}, …] in the
    config timezone, chronological.
    """
    cfg = slot_config(config)
    try:
        tz = ZoneInfo(str(cfg.get("timezone") or "Asia/Kolkata"))
    except Exception:
        tz = ZoneInfo("Asia/Kolkata")
    duration = max(5, int(cfg.get("duration_min") or 30))
    days_ahead = max(1, min(60, int(cfg.get("days_ahead") or 7)))
    hours = cfg.get("hours") or {}
    day_start = _parse_hhmm(hours.get("start"), "10:00")
    day_end = _parse_hhmm(hours.get("end"), "19:00")
    work_days = {int(d) for d in (cfg.get("work_days") or [0, 1, 2, 3, 4, 5])}
    min_notice = int(cfg.get("min_notice_min") or 120)
    max_per_day = max(1, int(cfg.get("max_slots_per_day") or 6))

    now = now or datetime.now(dt_timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt_timezone.utc)
    earliest = now + timedelta(minutes=min_notice)

    busy_intervals = []
    for iv in busy or []:
        s, e = _parse_iso(iv.get("start")), _parse_iso(iv.get("end"))
        if s and e and e > s:
            busy_intervals.append((s, e))

    slots: List[Dict[str, str]] = []
    today = now.astimezone(tz).date()
    for offset in range(days_ahead + 1):
        day = today + timedelta(days=offset)
        if day.weekday() not in work_days:
            continue
        cursor = datetime.combine(day, day_start, tzinfo=tz)
        end_of_day = datetime.combine(day, day_end, tzinfo=tz)
        taken = 0
        while cursor + timedelta(minutes=duration) <= end_of_day and taken < max_per_day:
            start, end = cursor, cursor + timedelta(minutes=duration)
            cursor = end
            if start < earliest:
                continue
            if any(bs < end and be > start for bs, be in busy_intervals):
                continue
            day_label = start.strftime("%a %d %b")
            time_label = start.strftime("%I:%M %p").lstrip("0")
            slots.append({
                "start_iso": start.isoformat(),
                "end_iso": end.isoformat(),
                "day_label": day_label,
                "time_label": time_label,
                "label": f"{day_label}, {time_label}",
            })
            taken += 1
    return slots


# ── Booking ──────────────────────────────────────────────────────────────────

def create_event(access_token: str, calendar_id: str, start_iso: str, end_iso: str,
                 summary: str, description: str = "", attendee_email: str | None = None,
                 timezone: str = "Asia/Kolkata", location: str = "",
                 create_meet: bool = False) -> Dict[str, Any]:
    """Create the calendar event (+ invite the visitor when we have their
    email). Best-effort: returns {ok: bool, ...} and never raises.

    location     — free-text event location (address or a static meeting URL).
    create_meet  — ask Google to attach a fresh Meet link to this event
                   (requires conferenceDataVersion=1). The generated link is
                   returned as `meet_link` and lands in both invites.
    """
    if not (access_token and start_iso and end_iso):
        return {"ok": False, "error": "missing_params"}
    body: Dict[str, Any] = {
        "summary": summary or "Meeting",
        "description": description or "",
        "start": {"dateTime": start_iso, "timeZone": timezone},
        "end": {"dateTime": end_iso, "timeZone": timezone},
    }
    if attendee_email:
        body["attendees"] = [{"email": attendee_email}]
    if location:
        body["location"] = str(location)[:1024]
    params: Dict[str, Any] = {"sendUpdates": "all"}
    if create_meet:
        body["conferenceData"] = {
            "createRequest": {
                "requestId": uuid.uuid4().hex,  # must be unique per event
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        }
        params["conferenceDataVersion"] = 1
    try:
        r = requests.post(
            EVENTS_URL.format(calendar_id=calendar_id or "primary"),
            headers={"Authorization": f"Bearer {access_token}"},
            params=params,
            json=body,
            timeout=10,
        )
        if r.status_code >= 400:
            logger.warning("gcal create_event failed %s: %s", r.status_code, r.text[:300])
            return {"ok": False, "status": r.status_code, "error": r.text[:300]}
        d = r.json() or {}
        # Meet link: hangoutLink is the stable shortcut; fall back to the
        # video entry point in conferenceData.
        meet_link = d.get("hangoutLink") or ""
        if not meet_link:
            for ep in ((d.get("conferenceData") or {}).get("entryPoints") or []):
                if ep.get("entryPointType") == "video" and ep.get("uri"):
                    meet_link = ep["uri"]
                    break
        return {"ok": True, "id": d.get("id"), "htmlLink": d.get("htmlLink"),
                "meet_link": meet_link}
    except Exception as e:
        logger.warning("gcal create_event error: %s", e)
        return {"ok": False, "error": str(e)}
