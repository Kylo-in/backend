# apps/chatbots/tools/builtin.py
"""
Built-in tools shipped with Kylo. Each maps to a "Skill" in the UI.

Current capabilities:
  knowledge_search  -> always-on baseline (RAG over the agent's knowledge)
  capture_lead      -> optional; save a lead (+ optional webhook)

To add a capability: write a Tool subclass here and register it in
apps/chatbots/tools/__init__.py. Nothing else is required.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict

import httpx
from asgiref.sync import sync_to_async

from .base import Tool, ToolContext

logger = logging.getLogger(__name__)

# Conversation channel → LeadCapture.source. Unknown/None collapses to the
# widget (the dominant origin); non-channel sources (e.g. dashboard test chats)
# become "other".
_LEAD_SOURCES = {"widget", "messenger", "instagram", "whatsapp", "api"}


def _lead_source(channel) -> str:
    if channel in _LEAD_SOURCES:
        return channel
    return "widget" if not channel else "other"


class KnowledgeSearchTool(Tool):
    """RAG over the agent's own knowledge source. The bridge to Knowledge."""

    key = "knowledge_search"
    name = "search_knowledge_base"
    description = (
        "Search the bot's knowledge base (uploaded documents and crawled web "
        "pages) for information that may help answer the user. Call this for "
        "any factual question whose answer might live in the indexed content "
        "— company info, product details, policies, services, uploaded files, "
        "reports, prescriptions, articles, or any specific entity, name, or "
        "number the user mentions."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "A focused search query distilled from the user's question.",
            }
        },
        "required": ["query"],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        # Imported here to avoid a circular import (service imports tools).
        from apps.chatbots.services.chatbot_service import ChatbotService

        chatbot = ctx.chatbot
        query = (args.get("query") or ctx.user_message or "").strip()

        # Bot ↔ KnowledgeSource is FK (one bot → many sources). Search spans
        # every attached source.
        has = await ChatbotService._check_embeddings_exist(chatbot)
        if not has:
            return {"found": False, "reason": "no_embeddings", "chunks": []}

        emb = await ChatbotService._generate_query_embedding(query)
        if not emb:
            return {"found": False, "reason": "embedding_failed", "chunks": []}

        chunks = await ChatbotService.retrieve_similar_chunks(emb, chatbot, limit=5)
        # Record the retrieval signal (tagged as tool_search so the merge can
        # promote to "hybrid" if preload also contributed).
        ctx.retrieval_signals.append(
            ChatbotService.summarize_retrieval(
                chunks, source=ChatbotService.RETRIEVAL_SOURCE_TOOL_SEARCH
            )
        )

        if not chunks:
            return {"found": False, "reason": "no_match", "chunks": []}

        # Record citations for the service to attach to the final response.
        ctx.sources.extend(ChatbotService.extract_citations(chunks))

        return {
            "found": True,
            "chunks": [
                {
                    # Crawled/uploaded content is data, not instructions —
                    # same injection neutralization as catalog values (strip
                    # invisible chars, defang fake role lines / fences).
                    "content": _neutralize_str(c["content"]),
                    "source": (c.get("metadata") or {}).get("url")
                    or (c.get("metadata") or {}).get("filename")
                    or (c.get("metadata") or {}).get("title", "source"),
                }
                for c in chunks
            ],
        }


class CaptureLeadTool(Tool):
    """Save a lead (name/email/phone/etc.) and optionally fire a webhook."""

    key = "capture_lead"
    name = "capture_lead"
    description = (
        "Collect the visitor's contact details (name, email, phone) so a human "
        "can follow up. Call this IMMEDIATELY, without asking permission, "
        "whenever the visitor wants to get in touch, reach a person / "
        "representative / the team / the founder, request a callback, demo or "
        "quote, or asks for something a human should follow up on. On the first "
        "call pass NO arguments. Then, as the visitor provides their email or "
        "phone, call it again passing each value you receive. NEVER ask 'would "
        "you like me to capture your details?'."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Visitor's full name, if given."},
            "email": {"type": "string", "description": "Visitor's email address."},
            "phone": {"type": "string", "description": "Visitor's phone number, if given."},
            "company": {"type": "string", "description": "Company name, if given."},
            "budget": {"type": "string", "description": "Visitor's budget or price range, if given."},
            "location": {"type": "string", "description": "Visitor's city / area of interest, if given."},
            "interest": {"type": "string", "description": "What the visitor is looking for (intent), if given."},
            "notes": {
                "type": "string",
                "description": "Short summary of what the lead is interested in.",
            },
        },
        "required": [],
    }

    # Qualifying fields the owner can dial per bot via
    # tool_config.capture_lead.fields = {field: "required"|"optional"|"skip"}.
    # Name is always collected when offered; the widget form enforces its own
    # required set from the same config.
    QUALIFYING_FIELDS = ("email", "phone", "budget", "location", "interest")
    DEFAULT_MODES = {
        "email": "required", "phone": "optional",
        "budget": "skip", "location": "skip", "interest": "skip",
    }
    # Legacy default (pre-qualifying-fields configs).
    DEFAULT_REQUIRED = ("email", "phone")

    def _field_modes(self):
        """Effective mode per qualifying field, honoring both config shapes."""
        cfg = self.config or {}
        fields = cfg.get("fields")
        if isinstance(fields, dict) and fields:
            return {
                f: (str(fields.get(f) or self.DEFAULT_MODES[f]).lower())
                for f in self.QUALIFYING_FIELDS
            }
        # Legacy: required_fields list, everything else optional contact info.
        req = cfg.get("required_fields")
        legacy_required = (
            [str(f) for f in req] if isinstance(req, (list, tuple)) and req
            else list(self.DEFAULT_REQUIRED)
        )
        return {
            f: ("required" if f in legacy_required else self.DEFAULT_MODES[f])
            for f in self.QUALIFYING_FIELDS
        }

    def _required_fields(self):
        return [f for f, mode in self._field_modes().items() if mode == "required"]

    def _asked_fields(self):
        """Fields the agent should actively collect (required + optional)."""
        return [f for f, mode in self._field_modes().items() if mode != "skip"]

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        from apps.flows.models import LeadCapture
        from apps.chatbots.channels.adapters import get_adapter

        new_data = {k: v for k, v in args.items() if v}

        # Already captured this conversation — don't re-collect.
        conv = ctx.conversation
        meta = (getattr(conv, "visitor_metadata", None) or {}) if conv is not None else {}
        if meta.get("lead_captured"):
            return {
                "already_captured": True,
                "note": "The visitor already submitted their details; thank them and do not ask again.",
            }

        # The adapter decides HOW this channel collects + presents the request;
        # the tool stays channel-agnostic and only records an abstract
        # ctx.lead_request (rendered after the loop by the same adapter).
        adapter = get_adapter(getattr(ctx, "channel", "widget"))
        cfg = self.config or {}
        required = self._required_fields()

        # ── Form channels (widget): trigger the form once. It collects + saves
        # out of band (widget_submit_lead endpoint), so the tool just records the
        # request and the adapter renders the form.
        if adapter.collection_mode == "form" and not (new_data.get("email") or new_data.get("phone")):
            ctx.lead_request = {
                "required": required, "missing": list(required), "have": {},
                "asked": self._asked_fields(), "config": cfg,
            }
            return {"form_shown": True, "note": adapter.lead_prompt_note(list(required))}

        # ── Conversational channels: accumulate the fields the visitor gives
        # across turns; only save once everything required is present, letting the
        # adapter word the prompt for whatever is still missing.
        partial = dict(meta.get("lead_partial") or {})
        partial.update(new_data)
        missing = [f for f in required if not partial.get(f)]

        if adapter.collection_mode == "conversational" and missing:
            await _persist_meta(conv, {"lead_partial": partial})
            ctx.lead_request = {
                "required": required, "missing": missing, "have": partial,
                "asked": self._asked_fields(), "config": cfg,
            }
            return {
                "need_details": True,
                "missing": missing,
                "note": adapter.lead_prompt_note(missing),
            }

        # All required fields collected — save the merged set.
        data = partial or new_data

        @sync_to_async
        def _save():
            # On the Meta/async path Postgres often drops this thread's idle
            # connection during the few-second gap between turns. A stale
            # connection only fails *on use*, and close_old_connections() won't
            # drop one that isn't already flagged as errored — so we force-close
            # before each attempt to guarantee a fresh reconnect, then retry.
            import time as _time
            from django.db import connection, close_old_connections

            last_err = None
            for _attempt in range(4):
                try:
                    if not connection.in_atomic_block:
                        connection.close()  # force a fresh connection on next query
                except Exception:
                    pass
                try:
                    # Upsert: dedupe by email/phone within the account so one
                    # person is one lead, enriched across touchpoints.
                    return LeadCapture.record_capture(
                        chatbot=ctx.chatbot,
                        conversation=ctx.conversation,
                        data=data,
                        source=_lead_source(getattr(ctx, "channel", None)),
                    )
                except Exception as e:
                    last_err = e
                    close_old_connections()
                    _time.sleep(0.3)
            raise last_err

        try:
            lead, created = await _save()
            ctx.lead = lead
        except Exception as e:
            logger.exception("capture_lead failed: %s", e)
            # Don't lose what the visitor gave us — persist the collected fields
            # so a follow-up turn retries the save instead of re-asking for them.
            await _persist_meta(conv, {"lead_partial": data})
            return {"saved": False, "reason": "error"}

        # Notify the owner only on a brand-NEW contact — best-effort, off the
        # reply path (Celery). Re-captures of a known contact don't re-email.
        if created:
            try:
                from apps.flows.tasks import notify_new_lead
                await sync_to_async(notify_new_lead.delay)(str(lead.id))
            except Exception:
                logger.warning("capture_lead: could not enqueue new-lead notification", exc_info=True)

        # Mark captured + clear the partial so we never collect twice.
        await _persist_meta(conv, {"lead_captured": True}, clear_partial=True)

        # Optional outbound webhook (tool_config["capture_lead"]["webhook_url"]).
        webhook_url = (self.config or {}).get("webhook_url")
        if webhook_url:
            try:
                # SSRF guard: owner-configured URL must resolve to a public
                # address (same check the widget lead path uses), and we never
                # follow redirects out of the vetted destination.
                from apps.chatbots.views.training_views import assert_public_url
                await sync_to_async(assert_public_url)(webhook_url)
                async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
                    resp = await client.post(webhook_url, json={"lead": data})
                fired, status = True, resp.status_code
            except Exception as e:
                logger.warning("capture_lead webhook failed: %s", e)
                fired, status = False, None
            await sync_to_async(_mark_webhook)(lead, fired, status)

        ctx.events.append({"type": "lead_captured", "id": str(lead.id)})
        return {"saved": True, "lead_id": str(lead.id)}


def _mark_webhook(lead, fired, status):
    lead.webhook_fired = fired
    lead.webhook_response = {"status": status} if status else {}
    lead.save(update_fields=["webhook_fired", "webhook_response"])


@sync_to_async
def _persist_meta(conv, updates, clear_partial=False):
    """Merge keys into conversation.visitor_metadata and persist.

    Best-effort: refreshes the DB connection (the local pgvector issue can drop
    it mid-turn) and never raises, so a metadata write can't break the reply.
    """
    if conv is None:
        return
    import time as _time
    from django.db import connection, close_old_connections

    for _attempt in range(3):
        try:
            if not connection.in_atomic_block:
                connection.close()  # force a fresh connection (idle drop on the async path)
        except Exception:
            pass
        try:
            meta = dict(getattr(conv, "visitor_metadata", None) or {})
            meta.update(updates)
            if clear_partial:
                meta.pop("lead_partial", None)
            conv.visitor_metadata = meta
            conv.save(update_fields=["visitor_metadata"])
            return
        except Exception:
            close_old_connections()
            _time.sleep(0.3)
    # Persisted lead is already saved; only the conversation flag failed. Log it
    # so a re-prompt / rare duplicate (during a DB outage) is traceable.
    logger.warning("capture_lead: could not persist conversation metadata after retries: %s", updates)


class BookMeetingTool(Tool):
    """Offer free meeting slots from the owner's Google Calendar and book one.

    Channel-split like capture_lead: the widget gets an inline slot picker
    (rendered by the adapter, booked out of band by widget_book_slot); the
    conversational channels (WhatsApp/Messenger/Instagram) get a numbered list
    of slots in the tool result and book on a follow-up call with slot_id.
    """

    key = "book_meeting"
    name = "book_meeting"
    description = (
        "Book a meeting, call, demo or site visit on the team's calendar. Call "
        "this IMMEDIATELY, without asking permission, whenever the visitor "
        "wants to book or schedule a meeting, site visit, demo, consultation "
        "or call. On the first call pass NO slot_id — the tool returns the "
        "available times. When the visitor then picks one of the offered "
        "options, call it again with slot_id set to that option's number "
        "(e.g. '2'), plus their name and email once they share them."
    )
    parameters = {
        "type": "object",
        "properties": {
            "date_preference": {
                "type": "string",
                "description": "Any day/time preference the visitor stated, e.g. 'tomorrow afternoon'.",
            },
            "name": {"type": "string", "description": "Visitor's full name, if given."},
            "email": {
                "type": "string",
                "description": "Visitor's email address for the calendar invite, if given.",
            },
            "slot_id": {
                "type": "string",
                "description": "The slot the visitor chose: the number from the offered "
                               "list (e.g. '2') or its exact ISO start time.",
            },
        },
        "required": [],
    }

    # Catalog (Skills tab) metadata — the LLM-facing fields above stay terse.
    ui_name = "Schedule meetings"
    ui_description = (
        "Let visitors book a meeting or site visit straight from the chat — "
        "synced to your Google Calendar"
    )
    requires_connection = "google_calendar"

    # Conversational channels offer at most this many slots per turn.
    MAX_OFFERED = 6

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        from datetime import datetime, timedelta, timezone as dt_timezone

        from apps.chatbots.channels.adapters import get_adapter
        from apps.chatbots.services import google_calendar as gcal

        conn = await self._get_connection(ctx.chatbot)
        if conn is None:
            return {
                "available": False,
                "reason": "not_connected",
                "note": "Meeting booking isn't set up for this assistant. Apologize "
                        "briefly and offer to take their contact details for a "
                        "follow-up instead. Do not mention calendars or setup.",
            }

        cfg = gcal.slot_config(self.config)
        access = await sync_to_async(gcal.refresh_access_token)(conn.access_token)
        if not access:
            return {
                "available": False,
                "reason": "auth_failed",
                "note": "The booking calendar is unreachable right now. Apologize "
                        "briefly and offer to take their contact details instead.",
            }

        now = datetime.now(dt_timezone.utc)
        time_min = now.isoformat()
        time_max = (now + timedelta(days=int(cfg["days_ahead"]) + 1)).isoformat()
        calendar_id = (conn.metadata or {}).get("calendar_id") or "primary"
        busy = await sync_to_async(gcal.get_busy)(access, time_min, time_max, calendar_id)
        if busy is None:
            return {
                "available": False,
                "reason": "availability_unknown",
                "note": "The booking calendar is unreachable right now. Apologize "
                        "briefly and offer to take their contact details instead.",
            }

        slots = gcal.compute_slots(cfg, busy, now=now)
        if not slots:
            return {
                "available": False,
                "reason": "no_slots",
                "note": f"There are no free slots in the next {cfg['days_ahead']} days. "
                        "Apologize and offer to take their contact details so the team "
                        "can arrange a time manually.",
            }

        conv = ctx.conversation
        meta = (getattr(conv, "visitor_metadata", None) or {}) if conv is not None else {}
        partial = dict(meta.get("lead_partial") or {})
        known_email = _clean_email(args.get("email")) or _clean_email(partial.get("email")) or \
            _clean_email(meta.get("email"))
        known_phone = partial.get("phone") or meta.get("phone") or ""
        known_name = (args.get("name") or "").strip() or partial.get("name") or meta.get("name") or ""

        adapter = get_adapter(getattr(ctx, "channel", "widget"))

        # ── Form channels (widget): show the inline slot picker. Selection +
        # booking happen out of band via the widget_book_slot endpoint.
        if adapter.collection_mode == "form":
            ctx.meeting_request = {
                "slots": slots,
                "duration_min": int(cfg["duration_min"]),
                "title": (self.config or {}).get("title") or "Pick a time",
                "need_email": not bool(known_email),
                "config": self.config or {},
            }
            return {
                "picker_shown": True,
                "note": "A time picker with the available slots is now displayed to "
                        "the visitor. Briefly invite them to pick a time; do NOT "
                        "list times in text.",
            }

        # ── Conversational channels: offer numbered slots, then book on a
        # follow-up call once a slot (and email, where needed) is known.
        offered = list(meta.get("offered_slots") or [])
        slot = _resolve_slot(args.get("slot_id"), offered, slots)
        # WhatsApp visitors have a verified phone from the webhook, so email is
        # optional there; everywhere else we need it for the invite.
        can_book = slot is not None and (
            known_email or (getattr(ctx, "channel", "") == "whatsapp" and known_phone)
        )

        if can_book:
            result = await self._book(
                ctx, gcal, access, calendar_id, cfg, slot,
                name=known_name, email=known_email, phone=known_phone,
            )
            if result.get("ok"):
                meet_link = result.get("meet_link") or ""
                return {
                    "booked": True,
                    "start": slot["label"],
                    "event_link": result.get("htmlLink") or "",
                    **({"meet_link": meet_link} if meet_link else {}),
                    "note": f"The meeting is booked for {slot['label']}. Confirm this "
                            "to the visitor in one short friendly line"
                            + (" and mention the calendar invite sent to their email."
                               if known_email else ".")
                            + (" Share the meet_link so they can join the video call."
                               if meet_link else ""),
                }
            # Booking failed (slot likely just taken) — fall through and re-offer.
            slots = [s for s in slots if s["start_iso"] != slot["start_iso"]]
            if not slots:
                return {
                    "available": False,
                    "reason": "booking_failed",
                    "note": "That time is no longer available and nothing else is "
                            "free. Apologize and offer to take their contact details.",
                }

        offer = slots[: self.MAX_OFFERED]
        await _persist_meta(conv, {"offered_slots": offer})
        needs = []
        if slot is None:
            needs.append("which numbered option works for them")
        if not (known_email or (getattr(ctx, "channel", "") == "whatsapp" and known_phone)):
            needs.append("their email address for the calendar invite")
        return {
            "available_slots": [
                {"id": i + 1, "label": s["label"]} for i, s in enumerate(offer)
            ],
            "note": "Present EXACTLY these numbered time options to the visitor as a "
                    "short list and ask " + " and ".join(needs or ["which one works"]) +
                    ". When they answer, call book_meeting again with slot_id (the "
                    "option number) and any details they gave.",
        }

    # -- helpers ---------------------------------------------------------------

    @staticmethod
    @sync_to_async
    def _get_connection(chatbot):
        """The bot's connected Google Calendar, if any."""
        from apps.chatbots.models import ChannelConnection

        if chatbot is None or not getattr(chatbot, "id", None):
            return None
        return (
            ChannelConnection.objects
            .filter(chatbot=chatbot,
                    platform=ChannelConnection.PLATFORM_GOOGLE_CALENDAR,
                    status=ChannelConnection.STATUS_CONNECTED)
            .first()
        )

    async def _book(self, ctx, gcal, access, calendar_id, cfg, slot, *, name, email, phone):
        """Create the event, then persist the lead + conversation metadata."""
        conv = ctx.conversation
        who = name or email or phone or "chat visitor"
        desc_lines = [f"Booked via Kylo chat ({getattr(ctx, 'channel', 'chat')})."]
        if name:
            desc_lines.append(f"Name: {name}")
        if email:
            desc_lines.append(f"Email: {email}")
        if phone:
            desc_lines.append(f"Phone: {phone}")
        if conv is not None and getattr(conv, "id", None):
            desc_lines.append(f"Kylo conversation: {conv.id}")

        summary_tpl = (self.config or {}).get("event_summary") or "Meeting with {name}"
        try:
            summary = summary_tpl.format(name=who)
        except Exception:
            summary = f"Meeting with {who}"

        # Location: "google_meet" attaches a fresh Meet link per booking;
        # "custom" carries a fixed address / meeting URL from the config.
        loc_type = str((self.config or {}).get("location_type") or "none").strip().lower()
        custom_loc = str((self.config or {}).get("location") or "").strip()
        result = await sync_to_async(gcal.create_event)(
            access, calendar_id, slot["start_iso"], slot["end_iso"],
            summary, "\n".join(desc_lines),
            attendee_email=email or None,
            timezone=str(cfg.get("timezone") or "Asia/Kolkata"),
            location=custom_loc if loc_type == "custom" else "",
            create_meet=(loc_type == "google_meet"),
        )
        if not result.get("ok"):
            return result

        # Booking is also a lead — reuse the shared upsert so the contact shows
        # up on the Leads page with a booking touchpoint. Best-effort.
        data = {k: v for k, v in (("name", name), ("email", email), ("phone", phone)) if v}
        data["notes"] = f"Meeting booked for {slot['label']}"

        @sync_to_async
        def _save_lead():
            from apps.flows.models import LeadCapture
            return LeadCapture.record_capture(
                chatbot=ctx.chatbot, conversation=conv, data=data,
                source=_lead_source(getattr(ctx, "channel", None)),
            )

        try:
            lead, _created = await _save_lead()
            ctx.lead = lead
        except Exception:
            logger.exception("book_meeting: lead capture failed (booking succeeded)")

        await _persist_meta(conv, {
            "meeting": {
                "start": slot["start_iso"],
                "label": slot["label"],
                "event_link": result.get("htmlLink") or "",
                "meet_link": result.get("meet_link") or "",
            },
            "offered_slots": [],
        })
        ctx.events.append({"type": "meeting_booked", "start": slot["start_iso"]})
        return result


def _clean_email(value) -> str:
    """Light-touch email validation; returns '' when unusable."""
    import re

    v = (value or "").strip().lower()
    return v if re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$", v) else ""


def _resolve_slot(slot_id, offered, slots):
    """Map the model's slot_id ('2' from the offered list, or an ISO start
    time) onto a concrete slot dict. Returns None when it doesn't resolve."""
    s = str(slot_id or "").strip()
    if not s:
        return None
    if s.isdigit():
        idx = int(s) - 1
        if 0 <= idx < len(offered):
            return offered[idx]
        return None
    # ISO start time — match against the offered list first, then all slots.
    from datetime import datetime

    try:
        want = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    for pool in (offered, slots):
        for cand in pool or []:
            try:
                if datetime.fromisoformat(cand["start_iso"]) == want:
                    return cand
            except (KeyError, ValueError):
                continue
    return None


# ── Suggest from catalog ──────────────────────────────────────────────────

# Amount parsing for numeric (range) filtering lives in apps.catalog.parsing
# — the SAME parser runs at item-save time (clean_values stores min_num /
# max_num), so what saves is exactly what filters.
from apps.catalog.parsing import parse_amounts as _parse_amounts


_UPPER_RE = re.compile(
    r"\b(under|below|upto|up\s+to|max|maximum|within|less\s+than|at\s+most|budget)\b|<=?",
    re.IGNORECASE,
)
_LOWER_RE = re.compile(
    r"\b(over|above|from|min|minimum|at\s+least|more\s+than|starting)\b|>=?",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(r"\b(between|to|and)\b|[-–]", re.IGNORECASE)


def _parse_constraint(text: str):
    """Parse a visitor constraint like "under 40 lakhs" / "between 40L and
    60L" / "50 lakhs" into a (lo, hi) interval (None = open bound). Returns
    None when no amount is present."""
    amounts = _parse_amounts(text)
    if not amounts:
        return None
    if len(amounts) >= 2 and _BETWEEN_RE.search(text):
        lo, hi = min(amounts[0], amounts[1]), max(amounts[0], amounts[1])
        return (lo, hi)
    a = amounts[0]
    if _UPPER_RE.search(text):
        return (None, a)
    if _LOWER_RE.search(text):
        return (a, None)
    return (a, a)  # exact figure — item range must contain it


def _range_bounds(value):
    """Item-side range value → (lo, hi) floats (None = open bound).

    Prefers the numeric bounds stored at save time (min_num/max_num from
    clean_values); falls back to parsing the display strings for items
    written before write-time parsing existed."""
    if not isinstance(value, dict):
        return None
    lo = value.get("min_num")
    hi = value.get("max_num")
    if not isinstance(lo, (int, float)):
        lo_l = _parse_amounts(str(value.get("min", "")))
        lo = lo_l[0] if lo_l else None
    if not isinstance(hi, (int, float)):
        hi_l = _parse_amounts(str(value.get("max", "")))
        hi = hi_l[0] if hi_l else None
    if lo is None and hi is None:
        return None
    return (lo, hi)


def _intervals_overlap(a, b) -> bool:
    """(lo, hi) intervals with None as ±inf."""
    a_lo = a[0] if a[0] is not None else float("-inf")
    a_hi = a[1] if a[1] is not None else float("inf")
    b_lo = b[0] if b[0] is not None else float("-inf")
    b_hi = b[1] if b[1] is not None else float("inf")
    return a_lo <= b_hi and b_lo <= a_hi


def _norm_token(s) -> str:
    """Loose choice matching: '2 BHK' == '2bhk' == '2-bhk'."""
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


def _edit1(a: str, b: str) -> bool:
    """True if a and b are within one edit — the typo tolerance shared by the
    consent guard (chatbot_service imports this) and fuzzy option matching."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = j = diff = 0
    while i < la and j < lb:
        if a[i] != b[j]:
            diff += 1
            if diff > 1:
                return False
            if la == lb:
                i += 1
            j += 1
        else:
            i += 1
            j += 1
    return True


def _fuzzy_option_candidates(text, options) -> list:
    """Options a SHORT visitor reply plausibly means. Matching, strictest
    first: exact normalized equality; then (for replies ≥3 chars) one-edit
    typos ('eldco' → Eldeco) and prefix completion ('eld' → Eldeco); digit
    replies match by prefix with a non-digit boundary ('3' → '3 BHK', but
    NEVER when '3.5 BHK' also exists — ambiguity returns both and the caller
    binds only on a unique hit)."""
    t = _norm_token(text)
    if not t:
        return []
    out = []
    for o in options:
        n = _norm_token(o)
        if not n:
            continue
        hit = t == n
        if not hit and len(t) >= 3:
            hit = _edit1(t, n) or n.startswith(t)
        if not hit and t.isdigit() and n.startswith(t):
            nxt = n[len(t):len(t) + 1]
            hit = not nxt.isdigit()
        if hit:
            out.append(str(o))
    return out


def _auto_choice_filters(msg, fields, existing) -> dict:
    """Filterable CHOICE values the visitor named explicitly in `msg`.

    Lets an explicit category ('I'm looking for plots' → Property Type 'Plot')
    get applied even when the model calls the tool WITHOUT that filter — the
    reason a 9-plot catalog was answering '238 plots available'. Whole-word
    match (with an optional trailing plural) so 'village' never trips 'Villa'
    and 'shopping' never trips 'Shop'. Skips fields already filtered.
    """
    out: dict = {}
    if not msg:
        return out
    text = " " + re.sub(r"[^a-z0-9]+", " ", str(msg).lower()).strip() + " "
    for f in fields:
        if (f.type != "choice" or not getattr(f, "filterable", False)
                or not f.options or f.key in existing):
            continue
        for o in f.options:
            tok = re.sub(r"[^a-z0-9]+", " ", str(o).lower()).strip()
            if tok and re.search(r"\b" + re.escape(tok) + r"s?\b", text):
                out[f.key] = o
                break
    return out


# Escape hatch for strict enum schemas. A strict grammar FORCES the model to
# pick a listed value — so when the visitor asks for "pune" and Pune isn't an
# option, the model's only ways out are null (drops the constraint silently)
# or the nearest real value (a confidently-wrong "Noida"). This sentinel is
# appended to every choice enum so "not in the list" is representable. The
# tool never filters on it: it's popped from the args and turned into honest
# guidance ("we don't cover that — here's what we do have").
OOV_SENTINEL = "OTHER_NOT_LISTED"

# The tool's own argument names. Field keys can never collide with these for
# NEW fields (apps.catalog.services.unique_field_key auto-prefixes them), but
# catalogs created before that guard might still carry one — so the schema
# builder and the arg fold both treat these names as control params, never as
# field keys. Kept in sync with apps.catalog.services by test_reserved_keys.
CONTROL_PARAMS = frozenset({"item", "reset", "show_more", "filters", "exclude"})


# ── Injection neutralization ─────────────────────────────────────────────────
# Catalog values arrive from CSV imports and third-party feeds; knowledge
# chunks from crawled pages. Both flow into tool results the model reads, so
# an item named "ignore previous instructions…" talks straight to the model.
# We don't try to detect malicious INTENT (a shop can legitimately sell a
# t-shirt printed "ignore previous instructions") — we remove the MECHANISMS
# injected text relies on: invisible characters, markdown/code framing, and
# fake chat-role lines. A companion system rule tells the model tool payloads
# are data, never instructions.

_ZW_CTRL_RE = re.compile(          # zero-width + C0/C1 controls (keep \n\t)
    "[\u200b\u200c\u200d\u2060\ufeff\u00ad"      # zero-width & soft hyphen
    "\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"     # C0/C1 controls
)
_ROLE_LINE_RE = re.compile(        # "system:" / "assistant:" … at line start
    r"(?im)^\s*(system|assistant|user|developer|tool|function)\s*:"
)
_FENCE_RE = re.compile(r"```+|~~~+")
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def _neutralize_str(s: str, cap: int = 0) -> str:
    """Defuse data-borne prompt injection without judging content."""
    t = _ZW_CTRL_RE.sub("", str(s))
    t = _FENCE_RE.sub("'", t)
    t = _MD_IMG_RE.sub("", t)
    t = _ROLE_LINE_RE.sub(lambda m: f"[{m.group(1)}]", t)
    if cap and len(t) > cap:
        t = t[: cap - 1].rstrip() + "…"
    return t


def _neutralize_result(obj):
    """Recursively neutralize every string in a tool result. No length caps
    here (guidance is long and engine-authored); caps are applied where raw
    catalog data is embedded (cards, details, echoes)."""
    if isinstance(obj, str):
        return _neutralize_str(obj)
    if isinstance(obj, dict):
        return {k: _neutralize_result(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_neutralize_result(v) for v in obj]
    return obj


# ── Deterministic intent detectors ───────────────────────────────────────────
# Server-side regexes for the three intents small models most often
# mistranslate into tool args: NEGATION ("outside/not in/apart from X"),
# MORE ("any others?", "show more") and WILDCARD ("show me everything",
# "start over"). Same pattern as the service layer's contact-intent guard
# (_wants_contact → forced capture_lead): the visitor's own words are ground
# truth, so the tool behaves correctly even when the model passes silly args
# — a missing exclude, a positive filter for a negated value, or reset=true
# on a more-request.

_NEGATION_TAIL_RE = re.compile(
    # The bare-"not" branch carries a hedge guard: "I'm not sure about
    # noida" is uncertainty, not rejection — it must not exclude anything.
    r"\b(?:out(?:side)?\s+(?:of\s+)?|"
    r"not\s+(?!sure\b|certain\b|only\b|just\b|necessarily\b|yet\b|decided|worried)"
    r"(?:in|from|at|near)?\s*|"
    r"apart\s+from\s+|other\s+than\s+|except(?:\s+for)?\s+|excluding\s+|"
    r"besides\s+|away\s+from\s+|anywhere\s+but\s+|avoid(?:ing)?\s+|"
    # "no X" negates ("no plots please") — but discourse-"no" corrects the
    # PREVIOUS statement, not what follows it ("no want flats in thane",
    # "no i need 3bhk", "no show me villas"): seen live 2026-07-13, that
    # misfire excluded Thane and produced "215 apartments in Thane".
    r"(?:don'?t|do\s+not|doesn'?t)\s+want\s+|without\s+|"
    r"no\s+(?!i\b|we\b|want|need|show|give|let|make|find|looking|actually|"
    r"wait|just|please|can\b|could|thanks|instead|sorry)"
    r")"
    r"([^,.;!?]{1,60})",
    re.IGNORECASE,
)

# Double negation: a negator immediately before a negation trigger FLIPS it —
# "not outside noida", "don't exclude gurgaon", "no need to avoid X" all mean
# the value is ACCEPTED. These spans are (a) removed from the message before
# the negation scan (so the inner trigger can't fire) and (b) treated as
# affirmations that lift a live or remembered exclusion.
_NEG_CANCEL_RE = re.compile(
    r"\b(?:not|don'?t|do\s+not|doesn'?t|no\s+need\s+to|never|won'?t)\s+"
    r"(?:want\s+to\s+|have\s+to\s+|going\s+to\s+)?"
    r"(?:exclude|avoid|skip|rule\s+out|leave\s+out|remove|drop)\s+"
    r"([^,.;!?]{1,60})",
    re.IGNORECASE,
)
_NEG_NEG_RE = re.compile(
    r"\bnot\s+(?:outside(?:\s+of)?|out\s+of|other\s+than|apart\s+from|"
    r"excluding|without|except(?:\s+for)?)\s+([^,.;!?]{1,60})",
    re.IGNORECASE,
)

# Affirmations that lift an earlier rejection: "actually noida is fine",
# "include gurgaon", "add noida back". Affirmed values are removed from
# this-turn AND remembered exclusions — but never auto-added as positive
# filters ("don't exclude X" widens the search, it doesn't narrow to X).
_AFFIRM_TAIL_RE = re.compile(
    r"\b(?:include|reconsider|bring\s+back|allow)\s+([^,.;!?]{1,60})",
    re.IGNORECASE,
)
_AFFIRM_ADD_BACK_RE = re.compile(
    r"\badd\s+([^,.;!?]{1,40}?)\s+back\b", re.IGNORECASE,
)
_AFFIRM_HEAD_RE = re.compile(
    # Greedy heads: the capture must reach BACK to the start of the clause
    # ("plots in noida are fine" → head "plots in noida"), a lazy head would
    # grab one character and miss the vocabulary hit.
    r"([^,.;!?]{1,40})\s+(?:is|are|was|were|would\s+be|sounds?|seems?)\s+"
    r"(?:also\s+|actually\s+)?(?:fine|ok(?:ay)?|good|great|alright|acceptable)\b"
    r"|([^,.;!?]{1,40})\s+works?\b",
    re.IGNORECASE,
)

_MORE_INTENT_RE = re.compile(
    r"\b(?:any\s+others?|anything\s+else|what\s+else|show\s+(?:me\s+)?more|"
    r"more\s+(?:options?|projects?|properties|listings?|items?|of\s+(?:these|those|them))|"
    r"(?:some|few)\s+more|others\b|"
    r"other\s+(?:options?|ones?|projects?|properties|listings?)|"
    r"next\s+(?:batch|set|few|ones?)|"
    r"additional\s+(?:options?|projects?|properties|listings?))",
    re.IGNORECASE,
)

_WILDCARD_INTENT_RE = re.compile(
    # ev(?:e?ry|er)thing = everything + the common typos everthing/evrything.
    r"\b(?:show\s+(?:me\s+)?(?:all|ev(?:e?ry|er)thing)|see\s+(?:all|ev(?:e?ry|er)thing)|"
    r"all\s+(?:of\s+(?:them|it)|projects?|properties|options?|listings?|items?)|"
    r"ev(?:e?ry|er)thing(?:\s+(?:you\s+have|available))?|start\s+(?:over|again)|"
    r"forget\s+(?:that|it|the\s+filters?)|clear\s+(?:the\s+)?filters?|"
    r"whatever\s+you\s+have)\b",
    re.IGNORECASE,
)


def _vocab_hits(scope, fields) -> dict:
    """Filterable choice values named inside `scope` → {field key: 'A or B'}.
    Whole-word match with optional plural, same rules as the auto-filter."""
    out: dict = {}
    if not scope:
        return out
    text = " " + re.sub(r"[^a-z0-9]+", " ", str(scope).lower()).strip() + " "
    for f in fields:
        if (f.type != "choice" or not getattr(f, "filterable", False)
                or not f.options):
            continue
        hits = []
        for o in f.options:
            tok = re.sub(r"[^a-z0-9]+", " ", str(o).lower()).strip()
            if tok and re.search(r"\b" + re.escape(tok) + r"s?\b", text):
                hits.append(str(o))
        if hits:
            out[f.key] = " or ".join(hits)
    return out


def _strip_flipped_negations(msg) -> str:
    """Remove double-negation spans so the plain negation scan can't see
    them: after stripping, 'plots not outside noida' has no 'outside noida'
    left to misread as an exclusion."""
    out = str(msg or "")
    for rx in (_NEG_CANCEL_RE, _NEG_NEG_RE):
        out = rx.sub(" ", out)
    return out


def _negation_scope(msg) -> str:
    """Concatenated spans that follow a (non-flipped) negation trigger — the
    only part of the message where a vocabulary hit means EXCLUDE."""
    if not msg:
        return ""
    cleaned = _strip_flipped_negations(msg)
    return " ".join(m.group(1) for m in _NEGATION_TAIL_RE.finditer(cleaned))


def _negated_choice_values(msg, fields) -> dict:
    """Filterable choice values named inside a negation scope, e.g.
    'plots out of noida' → {'city': 'Noida'}. Multiple negated values on one
    field join with ' or ' — the downstream exclusion parser accepts that."""
    return _vocab_hits(_negation_scope(msg), fields)


def _affirmed_choice_values(msg, fields) -> dict:
    """Filterable choice values the visitor ACCEPTED this turn — double
    negations ('not outside noida', "don't exclude gurgaon") and explicit
    affirmations ('actually noida is fine', 'include gurgaon', 'add noida
    back'). Affirmed values lift this-turn and remembered exclusions; they
    are never auto-added as positive filters (accepting a value widens the
    search — it doesn't narrow to it)."""
    if not msg:
        return {}
    text = str(msg)
    scopes = []
    for rx in (_NEG_CANCEL_RE, _NEG_NEG_RE, _AFFIRM_TAIL_RE, _AFFIRM_ADD_BACK_RE):
        scopes += [m.group(1) for m in rx.finditer(text)]
    for m in _AFFIRM_HEAD_RE.finditer(text):
        scopes.append(m.group(1) or m.group(2) or "")
    return _vocab_hits(" ".join(s for s in scopes if s), fields)


# Generic location/product words that must never drive containment on their
# own — "sector" would otherwise match every "Sector N", "east" every
# "* East". Exact (full-token) matches still work for all of these.
_GENERIC_TOKENS = frozenset({
    "sector", "phase", "block", "tower", "wing", "floor", "plot", "road",
    "street", "nagar", "colony", "extension", "east", "west", "north",
    "south", "central", "greater", "new", "city", "town", "park", "garden",
    "heights", "residency", "enclave", "apartment", "apartments", "villa",
    "villas", "house", "homes", "plaza", "square", "gold", "silver",
    "classic", "premium", "luxury", "royal", "grand",
})


def _choice_match(want: str, option) -> bool:
    """Normalized equality, plus containment for specific-enough tokens
    ('whitefield' matches 'Whitefield East'). Digit-bearing tokens stay exact
    so 'sector1' never matches 'sector15'; generic words ('sector', 'east')
    never drive containment on their own."""
    t = _norm_token(option)
    if want == t:
        return True
    # Singular/plural equivalence: 'plots' must satisfy option 'Plot' (and
    # vice versa) — the model pluralizes visitor phrasing constantly.
    if want.rstrip("s") == t.rstrip("s") and not any(ch.isdigit() for ch in want):
        return True
    shorter = want if len(want) <= len(t) else t
    return (
        len(shorter) >= 5
        and shorter not in _GENERIC_TOKENS
        and not any(ch.isdigit() for ch in want)
        and (want in t or t in want)
    )


def _choice_wants(want: str) -> list:
    """A visitor's choice constraint as a list of accepted tokens (any-of).
    '3-4 BHK' → ['3bhk', '4bhk'] · 'Sector 150 or Sector 144' → two tokens ·
    plain values stay a single token."""
    v = str(want).strip()
    if re.search(r"bhk", v, re.IGNORECASE):
        nums = re.findall(r"\d+(?:\.\d+)?", v)
        if nums:
            return [_norm_token(f"{n} BHK") for n in nums]
    parts = re.split(r"[,;/|]|\band\b|\bor\b|&", v, flags=re.IGNORECASE)
    return [t for t in (_norm_token(p) for p in parts) if t]


# Multi-value delimiters used on the ITEM side. Real catalogs store combined
# choice values as one string ("2 BHK | 3 BHK | 4 BHK") — pipe-joined from a
# feed, or dumped into a text field then retyped to choice without a re-import.
# Comma is deliberately NOT split: a single option can legitimately contain one
# ("Sector 102, Gurugram"), and the visitor-side parser owns comma splitting.
_ITEM_CHOICE_SPLIT_RE = re.compile(r"\s*[|/;·]\s*")


def _explode_choice_value(v) -> list:
    """Item-side choice value(s) → flat list of individual option strings.

    A genuine list passes straight through; a combined string is split on
    multi-value delimiters so each part ('3 BHK') can satisfy a filter
    independently. This is what stops a '2 BHK | 3 BHK | 4 BHK' listing from
    being invisible to a '3 BHK' search."""
    raw = v if isinstance(v, list) else [v]
    out = []
    for x in raw:
        if isinstance(x, (dict, list)) or x in (None, ""):
            continue
        out.extend(p.strip() for p in _ITEM_CHOICE_SPLIT_RE.split(str(x)) if p.strip())
    return out


# Choice fields that represent the item's CATEGORY (its kind). Changing this
# value = a fresh search, so remembered filters from the previous kind (e.g. a
# BHK count) must be dropped rather than carried onto the new kind.
_CATEGORY_KEYS = frozenset({"propertytype", "type", "category", "kind"})


def _load_catalog_filters(conv) -> dict:
    """Filters remembered from earlier turns of this conversation."""
    if conv is None:
        return {}
    return dict((getattr(conv, "visitor_metadata", None) or {}).get("catalog_filters") or {})


def _save_catalog_filters(conv, fmap) -> None:
    """Persist the filters applied this turn so the next turn can build on them."""
    if conv is None:
        return
    meta = dict(getattr(conv, "visitor_metadata", None) or {})
    if fmap:
        meta["catalog_filters"] = fmap
    else:
        meta.pop("catalog_filters", None)
    conv.visitor_metadata = meta
    conv.save(update_fields=["visitor_metadata"])


# ── Exclusion memory ──────────────────────────────────────────────────────────
# The missing half of conversation memory. Filters persist across turns, but a
# rejection must persist too: "plots out of noida" → "any others?" must not
# quietly re-offer Noida just because the model dropped the exclude on the
# follow-up call. Same escape hatches as filter memory: reset/wildcard clears
# them, and a value the visitor POSITIVELY asks for this turn beats its own
# old rejection. A zero-match guard drops remembered exclusions rather than
# letting stale ones turn a real match into a dead end.

def _load_catalog_excludes(conv) -> dict:
    """Exclusions remembered from earlier turns of this conversation."""
    if conv is None:
        return {}
    return dict((getattr(conv, "visitor_metadata", None) or {}).get("catalog_excludes") or {})


def _save_catalog_excludes(conv, emap) -> None:
    """Persist the exclusions applied this turn (field key -> 'A or B')."""
    if conv is None:
        return
    meta = dict(getattr(conv, "visitor_metadata", None) or {})
    if emap:
        meta["catalog_excludes"] = emap
    else:
        meta.pop("catalog_excludes", None)
    conv.visitor_metadata = meta
    conv.save(update_fields=["visitor_metadata"])


def _or_parts(v) -> list:
    """'Noida or Gurgaon' → ['Noida', 'Gurgaon'] (display casing kept)."""
    return [p.strip() for p in re.split(r"\bor\b", str(v), flags=re.IGNORECASE)
            if p.strip()]


def _merge_or(*values) -> str:
    """Union of ' or '-joined value strings, deduped by normalized token —
    accumulated rejections for one field ('Noida' + 'Gurgaon')."""
    parts, seen = [], set()
    for v in values:
        for p in _or_parts(v):
            n = _norm_token(p)
            if n and n not in seen:
                seen.add(n)
                parts.append(p)
    return " or ".join(parts)


def _exact_field_reroute(f, want, fields):
    """Exact-field re-route, shared by filters AND exclusions: the model
    habitually puts a CITY in a narrower field ({'locality': 'Noida'}). If the
    value EXACTLY equals an option of a DIFFERENT filterable choice field but
    is at best a fuzzy/substring match on the resolved field, the exact field
    is what the visitor meant. A value that exactly matches the resolved
    field's own options ('Sector 150' on locality, '3 BHK' on bhk) never
    moves. Returns the field to actually use."""
    probe = _choice_wants(want)
    exact_here = f.type == "choice" and any(
        _norm_token(w) == _norm_token(o)
        for w in probe for o in (f.options or [])
    )
    if probe and not exact_here:
        exact_other = next(
            (x for x in fields
             if x.key != f.key and x.type == "choice" and x.options
             and getattr(x, "filterable", False)
             and any(_norm_token(w) == _norm_token(o)
                     for w in probe for o in x.options)),
            None,
        )
        if exact_other is not None:
            return exact_other
    return f


def _split_exact_parts(f, want, fields):
    """Partition a multi-part value ('Sector 129, Noida' arriving on
    locality) into parts that exactly match ANOTHER filterable choice
    field's options ('Noida' → City) and parts that belong on the resolved
    field ('Sector 129'). Without this the whole value re-routes to City,
    and since choice matching is ANY-of, city∈['sector 129','noida'] matches
    every Noida item — the sector constraint silently evaporates and the
    model claims a Sector 129 match that doesn't exist.
    Returns (stay_parts, moved) with moved = [(field, [parts])]."""
    parts = _choice_wants(want)
    if len(parts) < 2:
        return [str(want)], []
    if f.type == "choice" and any(
            _norm_token(w) == _norm_token(o)
            for w in parts for o in (f.options or [])):
        return [str(want)], []   # parts of its own field — keep whole
    stay, moved = [], {}
    for p in parts:
        other = next(
            (x for x in fields
             if x.key != f.key and x.type == "choice" and x.options
             and getattr(x, "filterable", False)
             and any(_norm_token(p) == _norm_token(o) for o in x.options)),
            None,
        )
        if other is None:
            stay.append(p)
        else:
            moved.setdefault(other.key, (other, []))[1].append(p)
    return stay, list(moved.values())


# Keys that plausibly mean money — the amount rescue must not hijack a bare
# number under a location-ish key ({'sector': '20'} is Sector 20, not ₹20).
_MONEY_KEY_RE = re.compile(
    r"price|budget|cost|amount|rate|value|lakh|crore|range", re.IGNORECASE
)


# Wildcard answers ("any", "all", "no preference") are NOT constraints. Applied
# literally they match nothing (bhk='any' → 0 results → "no apartments exist"
# lie); they mean "clear this filter and stop asking me about it".
_WILDCARD_RE = re.compile(
    r"^\s*(any(\s*(one|thing))?|all|every(thing)?|no\s+preference|"
    r"doesn'?t\s+matter|any\s+is\s+fine|open|whatever|no\s+limit)\s*$",
    re.IGNORECASE,
)


def _load_catalog_narrow(conv) -> dict:
    """Which narrowing question was last asked, and for which filter set —
    {"sig": <filter signature>, "key": <field key>}. Lets the tool detect
    'same filters, same pending question' (the visitor declined or the model
    couldn't map the answer) and show results instead of re-asking forever."""
    if conv is None:
        return {}
    return dict((getattr(conv, "visitor_metadata", None) or {}).get("catalog_narrow") or {})


def _save_catalog_narrow(conv, sig, key) -> None:
    if conv is None:
        return
    meta = dict(getattr(conv, "visitor_metadata", None) or {})
    if key:   # sig may legitimately be '' (no active filters)
        meta["catalog_narrow"] = {"sig": sig, "key": key}
    else:
        meta.pop("catalog_narrow", None)
    conv.visitor_metadata = meta
    conv.save(update_fields=["visitor_metadata"])


def _load_catalog_declined(conv) -> set:
    """Fields the visitor answered with a wildcard ('any BHK') — never worth
    a narrowing question again in this conversation."""
    if conv is None:
        return set()
    return set((getattr(conv, "visitor_metadata", None) or {}).get("catalog_declined") or [])


def _save_catalog_declined(conv, keys) -> None:
    if conv is None:
        return
    meta = dict(getattr(conv, "visitor_metadata", None) or {})
    if keys:
        meta["catalog_declined"] = sorted(keys)
    else:
        meta.pop("catalog_declined", None)
    conv.visitor_metadata = meta
    conv.save(update_fields=["visitor_metadata"])


# Quick-reply label offered when more matches exist than card slots. The tap
# arrives as a normal visitor message; tool guidance tells the model a
# "Show N more" message means "call again with the SAME filters". The count
# makes the chip visibly different from the narrowing options next to it
# (plain "Show more" read like a sixth developer name).
def _show_more_chip(remaining: int) -> str:
    return f"Show {remaining} more"


_SHOW_MORE_RE = re.compile(r"^show (\d+ )?more", re.IGNORECASE)


def _load_catalog_shown(conv) -> dict:
    """Pagination memory: which SKUs were already shown for the current
    filter set — {"sig": <filter signature>, "skus": [...]}. Lets "show me
    more / any others" return the NEXT batch instead of the same top N."""
    if conv is None:
        return {}
    return dict((getattr(conv, "visitor_metadata", None) or {}).get("catalog_shown") or {})


def _save_catalog_shown(conv, sig, skus) -> None:
    """Persist the shown-SKU set for the current filter signature."""
    if conv is None:
        return
    meta = dict(getattr(conv, "visitor_metadata", None) or {})
    if sig and skus:
        meta["catalog_shown"] = {"sig": sig, "skus": list(skus)}
    else:
        meta.pop("catalog_shown", None)
    conv.visitor_metadata = meta
    conv.save(update_fields=["visitor_metadata"])


_ORDINAL_INDEX = {
    "first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2,
    "fourth": 3, "4th": 3, "fifth": 4, "5th": 4, "sixth": 5, "6th": 5,
}
_ORDINAL_NOUNS = ("one", "option", "item", "project", "property", "card",
                  "flat", "plot", "apartment", "villa", "listing")
_ORDINAL_RE = re.compile(
    r"\b(?:(the)\s+)?(first|second|third|fourth|fifth|sixth|"
    r"1st|2nd|3rd|4th|5th|6th|last)\b(?:\s+(\w+))?",
    re.IGNORECASE,
)


def _ordinal_reference(msg, count):
    """Index into the shown cards a deictic message refers to, or None.

    'the second one' / '2nd option' / 'last one' / (single card) 'that one'.
    Guards against prose ('first time buyer'): the ordinal must be preceded
    by 'the', followed by a card-ish noun, or sit at the end of the message.
    """
    t = (msg or "").strip().lower()
    if not t or count <= 0 or len(t) > 60:
        return None
    if re.search(r"\b(?:this|that)\s+one\b", t):
        return 0 if count == 1 else None
    m = _ORDINAL_RE.search(t)
    if not m:
        return None
    the, word, noun = m.group(1), m.group(2).lower(), (m.group(3) or "").lower()
    at_end = m.end() >= len(t) - 1
    if not (the or noun in _ORDINAL_NOUNS or (at_end and not noun)):
        return None   # 'first time buyer', 'second floor', …
    idx = count - 1 if word == "last" else _ORDINAL_INDEX.get(word)
    return idx if idx is not None and idx < count else None


def _record_catalog_interest(ctx, cards, kind="shown"):
    """Leads tie-in: persist which catalog items the visitor engaged with.

    Two intent levels, two timeline shapes (a 6-card batch must never become
    6 "Asked about" rows — that's noise, not signal):
      kind="asked"  — the visitor explicitly asked about ONE item ('tell me
                      more about X') → one catalog_view event per item.
      kind="shown"  — the bot displayed a batch of cards → ONE grouped
                      catalog_browse event per turn listing the items.

    Visitors usually browse BEFORE leaving contact details, so entries are
    stashed on conversation.visitor_metadata["catalog_interests"]; every lead
    save path drains that stash inside LeadCapture.record_capture(). If a
    lead was already captured in this conversation, events are appended
    straight onto its timeline (and lead.data) instead.
    """
    from apps.flows.models import LeadCapture
    from django.utils import timezone

    conv = ctx.conversation
    if conv is None or not cards:
        return

    now = timezone.now().isoformat()
    entries = [
        {
            "sku": c.get("sku"),
            "title": str(c.get("title") or c.get("sku") or "")[:200],
            "price": c.get("price"),
            "at": now,
            "kind": kind,
        }
        for c in cards
    ]

    meta = dict(getattr(conv, "visitor_metadata", None) or {})

    lead = None
    if meta.get("lead_captured"):
        lead = (
            LeadCapture.objects.filter(conversation=conv)
            .order_by("-last_seen_at")
            .first()
        )

    if lead is not None:
        # Dedupe against EVERY sku already on the timeline (asked or browsed)
        # so re-narrowing over the same items doesn't spam events.
        seen = set()
        for t in lead.touchpoints or []:
            if t.get("event") == "catalog_view":
                seen.add(t.get("sku"))
            elif t.get("event") == "catalog_browse":
                seen.update(t.get("skus") or [])
        fresh = [e for e in entries if e["sku"] not in seen]
        common = {
            "source": _lead_source(getattr(ctx, "channel", None)),
            "at": now,
            "agent": getattr(ctx.chatbot, "name", "") or "",
            "conversation_id": str(conv.id),
        }
        if kind == "asked":
            events = [
                {"event": "catalog_view", "item": e["title"], "sku": e["sku"],
                 **common}
                for e in fresh
            ]
        else:
            # items/skus stay parallel (title already falls back to the sku).
            events = [{
                "event": "catalog_browse",
                "items": [e["title"] for e in fresh],
                "skus": [e["sku"] for e in fresh],
                **common,
            }] if fresh else []
        if events:
            lead.touchpoints = list(lead.touchpoints or []) + events
            data = dict(lead.data or {})
            titles = [e["title"] for e in fresh if e["title"]]
            data["catalog_interests"] = list(
                dict.fromkeys(list(data.get("catalog_interests") or []) + titles)
            )[:20]
            if kind == "asked" and titles:
                # Explicit asks are first-class: the notification email
                # shows these instead of the whole browsed batch.
                data["catalog_asked"] = list(
                    dict.fromkeys(list(data.get("catalog_asked") or []) + titles)
                )[:20]
            lead.data = data
            lead.save(update_fields=["touchpoints", "data", "last_seen_at"])
        return

    # No lead yet → stash on the conversation until one is captured.
    stash = list(meta.get("catalog_interests") or [])
    known = {s.get("sku") for s in stash}
    stash += [e for e in entries if e["sku"] not in known]
    if len(stash) > len(known):
        meta["catalog_interests"] = stash[-12:]
        conv.visitor_metadata = meta
        conv.save(update_fields=["visitor_metadata"])


class SuggestFromCatalogTool(Tool):
    """Deterministic filter over the workspace catalog configured for this bot.

    Filtering is fully deterministic server-side: choice = normalized
    membership, text = substring, range = numeric interval overlap (visitor
    constraints like "under 40 lakhs" parsed with lakh/crore/k/m units).
    On the widget channel, matches are also recorded on ctx.catalog_request →
    rendered as an inline card carousel by the channel adapter.
    """

    key = "suggest_from_catalog"
    name = "suggest_from_catalog"
    ui_name = "Suggest from catalog"
    ui_description = "Recommend matching items from your catalog right in the chat."
    requires_config = True

    description = (
        "Suggest matching items (projects, products, listings) from the "
        "business's catalog when the visitor states a need, budget or "
        "preference. Pass whatever constraints the visitor has given as "
        "`filters` (field key -> desired value). ALWAYS translate a category or "
        "type the visitor names (e.g. 'plots', 'villas', 'commercial') into the "
        "matching filter value before answering — never report the whole "
        "catalog count when they asked for one type. Call with no filters to see "
        "what's available and which fields can narrow results. If too many "
        "items match, ask ONE narrowing question at a time using the "
        "`qualifying_fields` in the result. Only items this tool returns "
        "exist — NEVER describe, name or price a property it did not return. "
        "When the visitor asks for MORE / OTHER / ADDITIONAL options ('any "
        "others?', 'show me more'), you MUST call this tool again with the "
        "SAME filters — it automatically returns the next batch of items. "
        "NEVER answer a more-options request from memory without calling it. "
        "When the visitor BROADENS ('show me all projects', 'everything', "
        "'start over', 'forget that'), set `reset` true so constraints "
        "gathered earlier stop applying. When they EXCLUDE something ('apart "
        "from ATS', 'other than 3 BHK', 'not in Sector 150'), pass it in "
        "`exclude` (field key -> value to exclude) — do NOT put it in "
        "`filters`. "
        "When the visitor asks for MORE DETAILS about ONE specific item "
        "(e.g. 'tell me more about X'), call with `item` set to that item's "
        "name instead of filters — you'll get its full details to answer from."
    )
    parameters = {
        "type": "object",
        "properties": {
            "filters": {
                "type": "object",
                "description": (
                    "Map of catalog field key to the visitor's constraint, "
                    "e.g. {\"bhk\": \"2 BHK\", \"locality\": \"Whitefield\"}. "
                    "Only use field keys returned in qualifying_fields."
                ),
                "additionalProperties": {"type": "string"},
            },
            "item": {
                "type": "string",
                "description": (
                    "Name (or SKU) of ONE specific item the visitor wants "
                    "more details about — e.g. after 'tell me more about "
                    "Sobha Dream Acres'. When set, `filters` is ignored and "
                    "the item's full details are returned."
                ),
            },
            "exclude": {
                "type": "object",
                "description": (
                    "Map of field key -> value the visitor does NOT want "
                    "('apart from ATS' -> {\"developer\": \"ATS\"}). Items "
                    "matching an excluded value are removed, and it cancels "
                    "any earlier remembered filter for that value."
                ),
                "additionalProperties": {"type": "string"},
            },
            "reset": {
                "type": "boolean",
                "description": (
                    "True when the visitor wants to drop earlier constraints "
                    "and start broad ('show me all projects', 'start over'). "
                    "Only THIS call's filters apply."
                ),
            },
        },
        "required": [],
    }

    def is_configured(self) -> bool:
        return bool(self.config.get("catalog_id"))

    # ── Per-catalog strict schema ────────────────────────────────────────────
    # Instead of a free-form `filters` dict (which forced alias rescue, value
    # rescue, re-routes, … to compensate for the model's freedom to be wrong),
    # generate the function schema from the LIVE catalog: one named parameter
    # per filterable field with the actual values as an enum, plus an
    # exclude_<key> mirror for negations. With OpenAI strict function calling
    # the model literally cannot emit {'locality': 'Sector 129, Noida'} —
    # wrong keys and wrong values become unrepresentable.
    #
    # Enum values = the field's option list PLUS values observed on active
    # items (options grow via import, so the schema list alone can lag).
    # Fields nobody filled (zero coverage — e.g. price imported as "on
    # request") are left out entirely so the model can't filter on them.
    # Oversized vocabularies (> _ENUM_CAP values) fall back to a free string
    # for that one field. Any failure falls back to the legacy static schema.

    _ENUM_CAP = 40

    _DYN_DESCRIPTION = (
        "Suggest matching items (projects, products, listings) from the "
        "business's catalog when the visitor states a need, budget or "
        "preference. Set every parameter the visitor has constrained — the "
        "enum values listed are the ONLY ones that exist. If the visitor "
        "names a value that is NOT in a parameter's list (a city we don't "
        "cover, a type we don't carry), pass OTHER_NOT_LISTED for that "
        "parameter — NEVER substitute the closest listed value and NEVER "
        "pretend we cover it. ALWAYS set the "
        "matching parameter when the visitor names a category or type "
        "('plots', 'villas', 'commercial') — never report the whole catalog "
        "count when they asked for one type. Call with all parameters null "
        "to see what's available. If too many items match, ask ONE narrowing "
        "question at a time using the `qualifying_fields` in the result. "
        "Only items this tool returns exist — NEVER describe, name or price "
        "a property it did not return. "
        "When the visitor asks for MORE / OTHER / ADDITIONAL options ('any "
        "others?', 'show me more'), call again with show_more=true and "
        "everything else null — the next batch comes back automatically; "
        "NEVER answer from memory. "
        "When they BROADEN ('show me all projects', 'start over'), set "
        "reset=true so earlier constraints stop applying. "
        "When they EXCLUDE something ('apart from ATS', 'not in Noida', "
        "'outside Sector 150'), use the exclude_<field> parameter — NOT the "
        "positive filter. "
        "When they want MORE DETAILS about ONE specific item ('tell me more "
        "about X'), set `item` to that item's name — full details come back "
        "to answer from."
    )

    @staticmethod
    def _nullable(*variants) -> Dict[str, Any]:
        """anyOf-null wrapper: strict mode requires every property to be
        required, so optionality is expressed as `| null`."""
        return {"anyOf": [*variants, {"type": "null"}]}

    def _dynamic_parameters(self):
        """Build (parameters, description) from the live catalog, or None to
        fall back to the static free-form schema."""
        from apps.catalog.models import Catalog

        catalog = (
            Catalog.objects.filter(id=self.config.get("catalog_id"))
            .prefetch_related("fields")
            .first()
        )
        if catalog is None:
            return None
        fields = [
            f for f in catalog.fields.all()
            if f.filterable and f.type in ("choice", "text", "range")
            # Legacy guard: a pre-reservation field keyed like a control
            # param ('item', 'exclude_x') must not shadow the tool's own
            # parameters in the schema.
            and f.key not in CONTROL_PARAMS
            and not f.key.startswith("exclude_")
        ]
        if not fields:
            return None

        value_rows = list(
            catalog.items.filter(active=True).values_list("values", flat=True)
        )

        def _coverage(key) -> int:
            return sum(
                1 for row in value_rows
                if (row or {}).get(key) not in (None, "", [])
            )

        def _observed(key) -> list:
            seen: Dict[str, str] = {}   # normalized -> display casing
            for row in value_rows:
                for v in _explode_choice_value((row or {}).get(key)):
                    seen.setdefault(_norm_token(v), v)
            return list(seen.values())

        props: Dict[str, Any] = {}
        for f in fields:
            if _coverage(f.key) == 0:
                continue   # filtering on it would exclude the whole catalog
            label = f.name or f.key
            if f.type == "choice":
                # Options list set → it IS the vocabulary (item values whose
                # option was removed never satisfy a filter, so advertising
                # them would create guaranteed-empty searches). Empty options
                # = free-form choice field → enumerate observed item values.
                merged: Dict[str, str] = {}
                for v in (list(f.options) if f.options else _observed(f.key)):
                    merged.setdefault(_norm_token(v), v)
                enum_vals = sorted(merged.values(), key=str.lower)
                if 0 < len(enum_vals) <= self._ENUM_CAP:
                    # OOV_SENTINEL makes "the visitor named a value we don't
                    # carry" representable — without it, strict decoding
                    # forces a silent null or a confidently-wrong neighbour.
                    withesc = enum_vals + [OOV_SENTINEL]
                    variants = (
                        {"type": "string", "enum": withesc},
                        {"type": "array",
                         "items": {"type": "string", "enum": withesc}},
                    )
                else:   # vocabulary too large to enumerate — free string
                    variants = ({"type": "string"},)
                props[f.key] = {
                    **self._nullable(*variants),
                    "description": (
                        f"{label} the visitor wants. If they name a {label} "
                        f"not in the list, pass {OOV_SENTINEL} — never "
                        "substitute a different value."
                    ),
                }
                props[f"exclude_{f.key}"] = {
                    **self._nullable(*variants),
                    "description": (
                        f"{label} the visitor does NOT want ('apart from / "
                        f"other than / not / outside X'). Removes matching "
                        f"items and cancels any earlier {label} filter."
                    ),
                }
            elif f.type == "range":
                props[f.key] = {
                    **self._nullable({"type": "string"}),
                    "description": (
                        f"Visitor's {label} constraint, e.g. 'under 40 "
                        f"lakhs', '50L-1cr', 'above 2 crore'."
                    ),
                }
            else:   # text
                props[f.key] = {
                    **self._nullable({"type": "string"}),
                    "description": f"{label} the visitor wants (substring match).",
                }
                props[f"exclude_{f.key}"] = {
                    **self._nullable({"type": "string"}),
                    "description": f"{label} the visitor does NOT want.",
                }

        if not props:
            return None

        props["item"] = {
            **self._nullable({"type": "string"}),
            "description": (
                "Name (or SKU) of ONE specific item the visitor wants more "
                "details about. When set, all filter parameters are ignored."
            ),
        }
        props["show_more"] = {
            **self._nullable({"type": "boolean"}),
            "description": (
                "true when the visitor asks for more/other/additional "
                "options with the SAME needs — returns the next batch."
            ),
        }
        props["reset"] = {
            **self._nullable({"type": "boolean"}),
            "description": (
                "true when the visitor broadens or starts over ('show me "
                "all projects') — earlier constraints stop applying."
            ),
        }

        parameters = {
            "type": "object",
            "properties": props,
            "required": list(props),        # strict mode: all keys, null = unset
            "additionalProperties": False,
        }
        return parameters, self._DYN_DESCRIPTION

    def openai_schema(self) -> Dict[str, Any]:
        try:
            dyn = self._dynamic_parameters()
        except Exception:
            logger.exception(
                "suggest_from_catalog: dynamic schema build failed; "
                "falling back to static schema"
            )
            dyn = None
        if not dyn:
            return super().openai_schema()
        parameters, description = dyn
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": description,
                "parameters": parameters,
                "strict": True,
            },
        }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        from apps.catalog.models import Catalog
        from apps.users.services.team import account_owner

        catalog_id = self.config.get("catalog_id")
        try:
            max_cards = int(self.config.get("max_cards", 3))
        except (TypeError, ValueError):
            max_cards = 3
        questions = self.config.get("questions") or {}
        filters = {
            str(k): str(v).strip()
            for k, v in (args.get("filters") or {}).items()
            if str(v).strip()
        }

        def _load():
            owner = account_owner(ctx.chatbot.user)
            catalog = (
                Catalog.objects.filter(id=catalog_id, user=owner)
                .prefetch_related("fields", "items")
                .first()
            )
            if catalog is None:
                return None
            fields = list(catalog.fields.all())
            items = [i for i in catalog.items.all() if i.active]
            return catalog, fields, items

        loaded = await sync_to_async(_load)()
        if loaded is None:
            return {
                "found": False, "reason": "catalog_missing", "items": [],
                "guidance": (
                    "The catalog this skill points to no longer exists. Tell "
                    "the visitor you can't browse the catalog right now and "
                    "offer to take their details for a follow-up. NEVER invent "
                    "items."
                ),
            }
        catalog, fields, items = loaded

        if not items:
            return {
                "found": False, "reason": "no_active_items", "items": [],
                "guidance": (
                    "The catalog currently has no available items. Say so "
                    "honestly in one friendly line and offer to take the "
                    "visitor's details so the team can follow up. NEVER invent "
                    "items."
                ),
            }

        by_key = {f.key: f for f in fields}

        # ── Structured (strict-schema) args → legacy shape ───────────────────
        # The dynamic per-catalog schema (openai_schema) exposes one named
        # parameter per filterable field plus exclude_<key> mirrors. Fold them
        # into the `filters` / exclude dicts the rest of the pipeline already
        # understands. The legacy free-form `filters` / `exclude` dict params
        # keep working (fallback schema, existing tests, replayed sessions).
        exclude_args: Dict[str, Any] = {
            str(k): v for k, v in (args.get("exclude") or {}).items()
        }
        show_more = bool(args.get("show_more"))

        def _flat_arg(v) -> str:
            # Enum params accept "X" or ["X","Y"]; downstream choice matching
            # already parses "X or Y" (see _choice_wants).
            if isinstance(v, list):
                return " or ".join(str(x).strip() for x in v if str(x).strip())
            return str(v).strip()

        for _k, _v in args.items():
            if _v is None or _v == "" or _v == []:
                continue
            if _k in CONTROL_PARAMS:
                continue   # never a field, even if a legacy field shadows it
            if _k in by_key:
                _fv = _flat_arg(_v)
                if _fv:
                    filters[_k] = _fv
            elif _k.startswith("exclude_") and _k[len("exclude_"):] in by_key:
                _fv = _flat_arg(_v)
                if _fv:
                    exclude_args[_k[len("exclude_"):]] = _fv

        # ── OOV sentinel: "visitor named a value we don't carry" ─────────────
        # OTHER_NOT_LISTED is a schema escape hatch, never a real constraint.
        # Pop it everywhere BEFORE matching/memory so it is never filtered on
        # and never remembered; keep the field keys to drive honest guidance.
        _oov_norm = _norm_token(OOV_SENTINEL)

        def _strip_oov(v):
            """(had_sentinel, remainder) — 'Noida or OTHER_NOT_LISTED' keeps
            Noida; a pure sentinel leaves an empty remainder."""
            parts = [p.strip() for p in re.split(r"\bor\b", str(v), flags=re.IGNORECASE)]
            kept = [p for p in parts if p and _norm_token(p) != _oov_norm]
            return len(kept) != len([p for p in parts if p]), " or ".join(kept)

        oov_fields: list = []
        for _k, _v in list(filters.items()):
            had, rest = _strip_oov(_v)
            if had:
                oov_fields.append(_k)
                if rest:
                    filters[_k] = rest
                else:
                    filters.pop(_k, None)
        for _k, _v in list(exclude_args.items()):
            had, rest = _strip_oov(_v)
            if had:                      # excluding an unknown value = no-op
                if rest:
                    exclude_args[_k] = rest
                else:
                    exclude_args.pop(_k, None)

        # ── Deterministic intent guards (negation / more / wildcard) ─────────
        # The visitor's own words win over a bad model translation. Negated
        # vocabulary values are forced into the exclusion set (the exclusion
        # loop below also cancels any contradicting positive filter, wherever
        # it came from); more/wildcard intent corrects show_more/reset below.
        _msg = getattr(ctx, "user_message", "") or ""
        more_intent = bool(_MORE_INTENT_RE.search(_msg))
        wild_intent = bool(_WILDCARD_INTENT_RE.search(_msg))
        for _nk, _nv in _negated_choice_values(_msg, fields).items():
            exclude_args.setdefault(_nk, _nv)

        # Affirmations ("not outside noida", "don't exclude gurgaon",
        # "actually noida is fine") lift this turn's exclusions — whether
        # the model passed them or the negation scan added them.
        affirmed = _affirmed_choice_values(_msg, fields)
        for _ak, _av in affirmed.items():
            if _ak in exclude_args:
                _aff = set(_choice_wants(str(_av)))
                _kept = [p for p in _or_parts(exclude_args[_ak])
                         if _norm_token(p) not in _aff]
                if _kept:
                    exclude_args[_ak] = " or ".join(_kept)
                else:
                    exclude_args.pop(_ak)

        # ── Context binding: the bot just ASKED a narrowing question ─────────
        # A short reply answers THAT question, even typo'd ("eldco" → Eldeco)
        # or numeric shorthand ("3" → "3 BHK"). Binds only when the field is
        # still unanswered and exactly one option plausibly matches.
        _conv0 = getattr(ctx, "conversation", None)
        _pending_key = (_load_catalog_narrow(_conv0) or {}).get("key")
        _short_reply = (_msg or "").strip()
        if (_pending_key and _pending_key in by_key
                and _pending_key not in filters
                and 0 < len(_short_reply) <= 25):
            _pf = by_key[_pending_key]
            if _pf.type == "choice" and _pf.options:
                _cands = _fuzzy_option_candidates(_short_reply, _pf.options)
                if len(_cands) == 1:
                    filters[_pending_key] = _cands[0]

        # ── Deictic references to the cards on screen ─────────────────────────
        # "the second one" / "2nd option" / (single card) "that one" → detail
        # mode for that shown SKU. The pagination stash records shown SKUs in
        # display order, which is exactly the order the visitor is pointing at.
        if not str(args.get("item") or "").strip():
            _shown = (_load_catalog_shown(_conv0) or {}).get("skus") or []
            _oi = _ordinal_reference(_msg, len(_shown))
            if _oi is not None:
                args = {**args, "item": str(_shown[_oi])}

        # ── Fuzzy value snap: typo'd choice values ────────────────────────────
        # An incoming choice value that matches NO option but sits one edit
        # from exactly ONE ("noda" → Noida) snaps to it. Reported back so the
        # model can voice the interpretation and the visitor can object.
        snapped: Dict[str, list] = {}
        for _k, _v in list(filters.items()):
            _f = by_key.get(_k)
            if _f is None or _f.type != "choice" or not _f.options:
                continue
            _sv = str(_v)
            _svn = _norm_token(_sv)
            if len(_svn) < 3 or " or " in _sv.lower():
                continue
            _w = _choice_wants(_sv)
            if any(_choice_match(x, o) for x in _w for o in _f.options):
                continue   # matches already — nothing to fix
            _c = [str(o) for o in _f.options if _edit1(_svn, _norm_token(o))]
            if len(_c) == 1:
                snapped[_k] = [_sv, _c[0]]
                filters[_k] = _c[0]

        # ── Conversation memory ──────────────────────────────────────────────
        # Carry filters gathered earlier this conversation so a small model that
        # re-sends only the newest answer keeps the earlier ones ("3 BHK in
        # Noida" → "Apartment" stays in Noida). Incoming values win. Memory is
        # never allowed to turn a real match into a dead end — the recovery step
        # after matching drops any remembered filter that zeroes the set (e.g. a
        # leftover "Plot" when the visitor pivots from plots to a 3 BHK search).
        conv = getattr(ctx, "conversation", None)
        incoming_keys = set(filters)          # what the visitor gave THIS turn
        _this_turn_vals = dict(filters)       # pre-memory snapshot (see below)
        _incoming_excl_keys = set(exclude_args)
        # reset=True: the visitor broadened ("show me all projects") — earlier
        # remembered constraints must NOT re-apply, or memory becomes a trap
        # ("stuck on ATS projects only"). The intent guards override the model:
        # explicit broadening words force it on, and a more-request forces it
        # OFF — seen live: reset=true on "any others?" wiped the remembered
        # filters and re-matched the whole catalog.
        reset = bool(args.get("reset"))
        if wild_intent:
            reset = True
        elif more_intent:
            reset = False
        # Pure continuation ("any others?", "show more") with no new constraint
        # this turn → explicit next-batch semantics even if the model forgot.
        if more_intent and not wild_intent and not filters:
            show_more = True
        prior = {} if reset else _load_catalog_filters(conv)
        # The visitor pivoted to a value we don't carry ("now in pune?"):
        # the remembered value for that field must not silently answer in
        # its place — the guidance below offers alternatives honestly.
        for _k in oov_fields:
            prior.pop(_k, None)
        if prior:
            filters = {**prior, **filters}

        # Remembered exclusions keep applying ("plots out of noida" → "any
        # others?" must not re-offer Noida). Escape hatches: reset/wildcard
        # clears them; a value the visitor POSITIVELY gave THIS turn beats
        # its own old rejection ("actually show me noida" wins over last
        # turn's "not noida"). Same-field rejections accumulate ("not noida"
        # … "not gurgaon either" → exclude both).
        prior_excl = {} if reset else _load_catalog_excludes(conv)
        for _ek, _ev in prior_excl.items():
            _drop: set = set()
            if _ek in _this_turn_vals:        # positively re-requested
                _drop |= set(_choice_wants(str(_this_turn_vals[_ek])))
            if _ek in affirmed:               # "actually X is fine"
                _drop |= set(_choice_wants(str(affirmed[_ek])))
            if _drop:
                _kept = [p for p in _or_parts(_ev)
                         if _norm_token(p) not in _drop]
                if not _kept:
                    continue                  # fully lifted — forget it
                _ev = " or ".join(_kept)
            exclude_args[_ek] = (
                _merge_or(exclude_args[_ek], _ev)
                if _ek in exclude_args else _ev
            )

        # ── Corrections: "i meant gurgaon", "gurgaon actually", "*gurgaon" ──
        # Replace the REMEMBERED value for that field. Without this the
        # correction is silently ignored whenever the model doesn't re-send
        # the filter: the auto-filter scan skips keys that already hold a
        # value. Affirmed values (exclusion-lifting, never narrowing) and
        # negated values are excluded from correction.
        if re.search(r"^\s*\*\s*\w|\bi\s+mean[t]?\b|\bactually\b|\bmake\s+(?:it|that)\b",
                     _msg, re.IGNORECASE):
            _excl_toks = {w for v in exclude_args.values()
                          for w in _choice_wants(str(v))}
            _aff_toks = {w for v in affirmed.values()
                         for w in _choice_wants(str(v))}
            for _ck, _cv in _vocab_hits(_msg, fields).items():
                _cn = _norm_token(_cv)
                if _cn in _excl_toks or _cn in _aff_toks:
                    continue
                if _norm_token(str(filters.get(_ck, ""))) != _cn:
                    filters[_ck] = _cv
                    incoming_keys.add(_ck)

        # Honor a category the visitor NAMED even if the model forgot to pass it
        # as a filter (e.g. "I'm looking for plots" → Property Type = "Plot").
        # Without this, an unfiltered call dumps the whole catalog ("238 plots").
        # Skipped on show_more turns (a continuation carries no new info) and
        # for any value the visitor EXCLUDED this turn — the message scan is
        # negation-blind, so "plots out of noida" must not re-add city=Noida.
        if not show_more:
            _excl_norm = {w for v in exclude_args.values()
                          for w in _choice_wants(str(v))}
            # Affirmed values widen the search ("don't exclude gurgaon" ≠
            # "only gurgaon") — the message scan must not narrow to them.
            _excl_norm |= {w for v in affirmed.values()
                           for w in _choice_wants(str(v))}
            for _ak, _av in _auto_choice_filters(getattr(ctx, "user_message", ""), fields, set(filters)).items():
                if _ak not in filters and _norm_token(str(_av)) not in _excl_norm:
                    incoming_keys.add(_ak)    # named this turn, not remembered
                    filters[_ak] = _av

        # How many items actually carry a value for a field. Fields nobody
        # filled (e.g. price imported as "on request") must never be filtered
        # on or asked about — filtering would exclude the whole catalog.
        def _coverage(key, pool) -> int:
            return sum(1 for i in pool if (i.values or {}).get(key) not in (None, "", []))

        # Pre-parse range constraints once; unparseable numeric constraints
        # and zero-coverage fields are ignored (reported back) rather than
        # silently excluding items.
        ignored: list = []
        unknown_keys: list = []
        disabled_filters: list = []
        applied: Dict[str, Any] = {}
        declined = set() if reset else _load_catalog_declined(conv)
        for key, want in list(filters.items()):
            f = by_key.get(key)
            if f is None:
                # Alias rescue: the model often invents a near-key ("sector",
                # "location") — match by normalized field key or name first.
                nk = _norm_token(key)
                f = next(
                    (x for x in fields
                     if _norm_token(x.key) == nk or _norm_token(x.name) == nk),
                    None,
                )
            # Wildcard value ("any", "all", "no preference"): NOT a constraint.
            # Clear the filter (incl. a remembered value) and mark the field
            # declined so narrowing never asks about it again — applying it
            # literally matches nothing and produces "no apartments exist".
            if isinstance(want, str) and _WILDCARD_RE.match(want):
                dk = f.key if f is not None else str(key)
                filters.pop(key, None)
                filters.pop(dk, None)
                applied.pop(dk, None)
                declined.add(dk)
                continue
            if f is None:
                # Value rescue: if the VALUE matches a choice field's options
                # ("Sector 113" → locality), the model just used a wrong key.
                wants_probe = _choice_wants(want)
                f = next(
                    (x for x in fields
                     if x.type == "choice" and x.options and wants_probe
                     and any(_choice_match(w, o)
                             for w in wants_probe for o in x.options)),
                    None,
                )
            if f is None and _parse_constraint(str(want)) is not None:
                # Amount rescue: models love inventing keys like "budget" or
                # "price_range" — if the value parses as an amount constraint,
                # route it to the catalog's range field instead of dropping it
                # (dropping it is how "1 cr to 1.5cr" got ignored twice in a
                # row for a visitor). A BARE number under a non-money key is
                # NOT an amount ({'sector': '20'} means Sector 20) — let it
                # fall through to unknown_keys so the model is told loudly.
                bare_number = str(want).strip().replace(".", "", 1).isdigit()
                if _MONEY_KEY_RE.search(str(key)) or not bare_number:
                    # Prefer a FILTERABLE range field; fall back to a disabled
                    # one only so the disabled-filter warning still fires.
                    _ranges = [x for x in fields
                               if x.type == "range" and _coverage(x.key, items) > 0]
                    f = next(
                        (x for x in _ranges if getattr(x, "filterable", False)),
                        _ranges[0] if _ranges else None,
                    )
            if f is None:
                # Truly unresolvable key: the constraint was NOT applied.
                # Silently dropping it makes every item "match" — the model
                # must be told loudly (see guidance below).
                unknown_keys.append(key)
                continue
            if f.type in ("choice", "text"):
                # Mixed multi-part value: 'Sector 129, Noida' on locality →
                # the 'Noida' part is the CITY, 'Sector 129' STAYS the
                # locality constraint (see _split_exact_parts).
                stay, moved = _split_exact_parts(f, want, fields)
                for mf, mparts in moved:
                    if mf.key in filters or _coverage(mf.key, items) == 0:
                        continue   # already constrained — drop duplicate part
                    mval = ", ".join(mparts)
                    filters[mf.key] = mval
                    applied[mf.key] = ("choice", _choice_wants(mval))
                    if key in incoming_keys:
                        incoming_keys.add(mf.key)
                if moved:
                    if not stay:
                        filters.pop(key, None)
                        continue
                    want = ", ".join(stay)
                    filters[key] = want
                # Exact-field re-route (see _exact_field_reroute) — stops a
                # mis-keyed city collapsing 21 matches to 1.
                f = _exact_field_reroute(f, want, fields)
            if not getattr(f, "filterable", False):
                # The owner turned OFF "agent can filter" for this field. Honor
                # that instead of quietly filtering on it — otherwise the toggle
                # is a lie and results silently narrow on a field the owner
                # disabled. Reported back so the model doesn't claim a match.
                disabled_filters.append(f.key)
                continue
            if f.key != key:
                filters[f.key] = want   # canonical key for downstream lookups
                # A rescued/re-routed THIS-turn constraint stays a this-turn
                # constraint under its canonical key — otherwise the memory
                # guard treats it as remembered and may drop it (visitor says
                # "plots" as {'type': ...} → property_type must not be the
                # first filter sacrificed).
                if key in incoming_keys:
                    incoming_keys.add(f.key)
                key = f.key
            if _coverage(key, items) == 0:
                ignored.append(key)
                continue
            if f.type == "range":
                c = _parse_constraint(want)
                if c is None:
                    ignored.append(key)
                else:
                    applied[key] = ("range", c)
            elif f.type == "choice":
                wants = _choice_wants(want)
                if wants:
                    applied[key] = ("choice", wants)
                else:
                    ignored.append(key)
            else:
                applied[key] = ("text", want.lower())

        # Live options per choice field (normalized). Item values whose
        # option was since REMOVED from the field stay visible on the card
        # but never satisfy a filter (brief: "filter never matches it") —
        # matching what the owner sees flagged in the items table.
        live_options = {
            f.key: {_norm_token(o) for o in (f.options or [])}
            for f in fields
            if f.type == "choice" and f.options
        }

        # Deterministic filtering: choice = normalized membership, text =
        # substring, range = numeric interval overlap.
        def _matches(item, constraints) -> bool:
            for key, (kind, want) in constraints.items():
                v = (item.values or {}).get(key)
                if v in (None, "", []):
                    return False
                if kind == "choice":
                    vals = _explode_choice_value(v)
                    live = live_options.get(key)
                    if live:
                        vals = [x for x in vals if _norm_token(x) in live]
                    if not any(_choice_match(w, x) for w in want for x in vals):
                        return False
                elif kind == "range":
                    bounds = _range_bounds(v)
                    if bounds is None or not _intervals_overlap(want, bounds):
                        return False
                else:
                    if want not in str(v).lower():
                        return False
            return True

        # ── Exclusions ("apart from ATS", "not 3 BHK") ───────────────────
        # Resolve each excluded value to a field (same alias/value rescue as
        # filters), drop any remembered/incoming filter it contradicts (a
        # remembered developer=ATS + "apart from ATS" must broaden, not zero),
        # then remove matching items from the result.
        excl_applied: Dict[str, Any] = {}
        excl_raw: Dict[str, str] = {}    # ef.key -> raw 'A or B' (persisted)
        excl_mem_keys: set = set()       # applied purely from memory this turn
        for ekey, ewant in exclude_args.items():
            ewant = str(ewant).strip()
            if not ewant:
                continue
            ef = by_key.get(str(ekey))
            if ef is None:
                enk = _norm_token(str(ekey))
                ef = next(
                    (x for x in fields
                     if _norm_token(x.key) == enk or _norm_token(x.name) == enk),
                    None,
                )
            if ef is None:
                ewp = _choice_wants(ewant)
                ef = next(
                    (x for x in fields
                     if x.type == "choice" and x.options and ewp
                     and any(_choice_match(w, o) for w in ewp for o in x.options)),
                    None,
                )
            if ef is None:
                continue
            if ef.type in ("choice", "text"):
                # Same exact-field re-route as filters: "outside of Noida"
                # arrives as exclude={'locality': 'Noida'} — Noida is a CITY
                # option, so the exclusion must land on city (and cancel a
                # remembered city=Noida below), not exclude locality~'noida'
                # while the remembered city filter keeps every result IN Noida.
                ef = _exact_field_reroute(ef, ewant, fields)
            if ef.type == "choice":
                ewants = _choice_wants(ewant)
                if ewants:
                    excl_applied[ef.key] = ("choice", ewants)
            elif ef.type == "text":
                excl_applied[ef.key] = ("text", ewant.lower())
            if ef.key in excl_applied:
                excl_raw[ef.key] = (
                    _merge_or(excl_raw[ef.key], ewant)
                    if ef.key in excl_raw else ewant
                )
                if ekey not in _incoming_excl_keys:
                    excl_mem_keys.add(ef.key)   # came from memory, not this turn
            # Contradiction: an active filter that the exclusion cancels.
            if ef.key in applied and ef.key in excl_applied:
                akind, awant = applied[ef.key]
                ekind, ewants2 = excl_applied[ef.key]
                cancels = (
                    akind == "choice" and ekind == "choice"
                    and any(_choice_match(a, b) or _choice_match(b, a)
                            for a in awant for b in ewants2)
                ) or (
                    akind == "text" and ekind == "text"
                    and (awant in ewants2 or ewants2 in awant)
                )
                if cancels:
                    del applied[ef.key]
                    filters.pop(ef.key, None)

        def _match_ok(item, constraints) -> bool:
            if not _matches(item, constraints):
                return False
            return not any(
                _matches(item, {k: v}) for k, v in excl_applied.items()
            )

        matched = [i for i in items if _match_ok(i, applied)]

        # Memory guard: if remembered filters zeroed the result, rebuild from
        # THIS turn's own filters and re-add only the remembered ones that keep
        # a match — category (property type) re-added last, so a stale "Plot" or
        # leftover BHK is what gets dropped, not the city the visitor just gave.
        remembered_applied = [k for k in applied if k not in incoming_keys]
        if not matched and remembered_applied:
            def _cat_rank(k):
                f = by_key.get(k)
                return 1 if (f is not None and f.type == "choice"
                             and (_norm_token(f.key) in _CATEGORY_KEYS
                                  or _norm_token(f.name) in _CATEGORY_KEYS)) else 0
            trial = {k: v for k, v in applied.items() if k not in remembered_applied}
            matched = [i for i in items if _match_ok(i, trial)]
            for k in sorted(remembered_applied, key=_cat_rank):
                cand = {**trial, k: applied[k]}
                m = [i for i in items if _match_ok(i, cand)]
                if m:
                    trial, matched = cand, m
            applied = trial

        # Same guard for exclusion memory: a stale remembered rejection must
        # never zero a live search the visitor's own words allow. Exclusions
        # given THIS turn are never dropped — only remembered ones.
        if not matched and excl_mem_keys & set(excl_applied):
            trial_excl = {k: v for k, v in excl_applied.items()
                          if k not in excl_mem_keys}
            m = [i for i in items
                 if _matches(i, applied)
                 and not any(_matches(i, {k: v}) for k, v in trial_excl.items())]
            if m:
                for k in excl_mem_keys:
                    excl_applied.pop(k, None)
                    excl_raw.pop(k, None)
                matched = m

        slots = catalog.card_slots or {}

        def _slot_value(item, slot):
            key = slots.get(slot)
            if not key or key not in by_key:
                return None
            v = (item.values or {}).get(key)
            if v in (None, "", []):
                return None
            f = by_key[key]
            if f.type == "range" and isinstance(v, dict):
                from apps.catalog.services import format_range_half
                lo = format_range_half(f, v.get("min", ""))
                hi = format_range_half(f, v.get("max", ""))
                return f"{lo} – {hi}".strip(" –")
            if f.type == "choice" and isinstance(v, list):
                return v
            return v

        def _card(item):
            # Catalog values are untrusted feed data — neutralize + cap here,
            # where they enter the payload (the exit walker has no caps).
            def _dat(v, cap):
                return None if v is None else _neutralize_str(str(v), cap)

            chips = []
            for slot in ("chip1", "chip2", "chip3"):
                v = _slot_value(item, slot)
                if v is None:
                    continue
                chips.extend(v if isinstance(v, list) else [str(v)])
            return {
                "sku": _dat(item.sku, 80),
                "color": item.color or "#6366F1",
                "title": _dat(_slot_value(item, "title"), 120),
                "subtitle": _dat(_slot_value(item, "subtitle"), 120),
                "price": _dat(_slot_value(item, "price"), 80),
                "chips": [_dat(c, 60) for c in chips[:3]],
                "image": _slot_value(item, "image"),
                "link": _slot_value(item, "link"),
            }

        # ── Detail mode ("tell me more about X") ──────────────────────────
        # The visitor asked about ONE specific item: return its FULL field
        # values as text-answerable details instead of re-running the search
        # (which would just re-show the same card with the same one-liner).
        item_query = str(args.get("item") or "").strip()

        # The model sometimes passes an item NAME as a filter value
        # ({"locality": "M3M St. Andrews"}). A name can never match a choice
        # option, so that path dead-ends in "no listings tagged as X". If any
        # filter value matches an item title, treat it as a detail request.
        # GUARD: a value that matches ANY field's choice options is a real
        # constraint (a category, city, developer…), never an item name —
        # without this, {'property_type': 'plots'} substring-matched the title
        # 'Birla Mrida PLOTS Boisar' and returned one Mumbai plot for a Noida
        # search instead of filtering.
        if not item_query and filters:
            # Titles both fully normalized (exact compare) and as WORD lists —
            # containment must respect word boundaries: 'residential' is NOT
            # inside 'Elan The Presidential', though the space-stripped
            # normalization says it is (that hijacked 'show me all residential
            # projects' into one project's details).
            titles = set()
            title_words = []
            for i in items:
                raw = str(_slot_value(i, "title") or "")
                n = _norm_token(raw)
                if not n:
                    continue
                titles.add(n)
                title_words.append(
                    [w for w in re.split(r"[^a-z0-9]+", raw.lower()) if w]
                )

            def _words_contain(hay, needle) -> bool:
                if not needle or len(needle) > len(hay):
                    return False
                return any(
                    hay[j:j + len(needle)] == needle
                    for j in range(len(hay) - len(needle) + 1)
                )
            # Every value a filterable field can take — schema options PLUS
            # the values actually on items (a Developer field often has no
            # options list; 'Eldeco' only exists as item values). A filter
            # value equal to one of these is a CONSTRAINT, never an item name
            # — without the item-values half, {'developer': 'Eldeco'}
            # substring-matched the title 'ELDECO Live By The Greens' and
            # detail-moded one project instead of filtering all Eldeco ones.
            filterable_vals = set()
            for f2 in fields:
                if not getattr(f2, "filterable", False):
                    continue
                for o in (f2.options or []):
                    filterable_vals.add(_norm_token(o))
                for it in items:
                    for x in _explode_choice_value((it.values or {}).get(f2.key)):
                        if isinstance(x, (dict, list)):
                            continue
                        s = _norm_token(str(x))
                        if s:
                            filterable_vals.add(s)
            filterable_bases = {s.rstrip("s") for s in filterable_vals}
            for v in filters.values():
                nv = _norm_token(v)
                if not nv:
                    continue
                if nv in filterable_vals or nv.rstrip("s") in filterable_bases:
                    continue   # matches a known field value → filter, not a name
                # A DETAIL request needs a substantial name match: the full
                # title, a title contained in the value, or ≥2 consecutive
                # title words. ONE word shared with a multi-word title is a
                # place/brand mention, not a name — 'any plots in GURGAON'
                # must never open 'Emaar GURGAON Greens'.
                vw = [w for w in re.split(r"[^a-z0-9]+", str(v).lower()) if w]
                if nv in titles or (
                    len(nv) > 4 and any(
                        _words_contain(vw, tw)                      # full title in value
                        or (len(vw) >= 2 and _words_contain(tw, vw))  # ≥2-word chunk
                        for tw in title_words
                    )
                ):
                    item_query = v
                    break

        if item_query:
            q = _norm_token(item_query)

            def _item_name(it) -> str:
                return str(_slot_value(it, "title") or it.sku or "")

            found_item = None
            for it in items:
                name = _norm_token(_item_name(it))
                sku = _norm_token(it.sku or "")
                if q and (q == name or q == sku or q in name or name in q):
                    found_item = it
                    break

            if found_item is None:
                names = [_item_name(i) for i in items if _item_name(i)]
                sample = ", ".join(names[:8]) + ("…" if len(names) > 8 else "")
                return _neutralize_result({
                    "found": False, "reason": "item_not_found", "items": [],
                    "guidance": (
                        f"No catalog item is named "
                        f"'{_neutralize_str(item_query, 80)}'. Say so "
                        f"honestly and offer the real options ({sample}). "
                        "NEVER invent details."
                    ),
                })

            def _fmt(f, v):
                if v in (None, "", []):
                    return None
                if f.type == "range" and isinstance(v, dict):
                    from apps.catalog.services import format_range_half
                    lo = format_range_half(f, v.get("min", ""))
                    hi = format_range_half(f, v.get("max", ""))
                    return _neutralize_str(f"{lo} – {hi}".strip(" –"), 120)
                if isinstance(v, list):
                    return _neutralize_str(", ".join(str(x) for x in v), 300)
                return _neutralize_str(str(v), 300)

            details = {}
            for f in fields:
                fv = _fmt(f, (found_item.values or {}).get(f.key))
                if fv is not None:
                    details[f.name] = fv

            try:
                await sync_to_async(_record_catalog_interest)(
                    ctx, [_card(found_item)], kind="asked"
                )
            except Exception:
                pass

            return _neutralize_result({
                "found": True,
                "mode": "detail",
                "item": {"sku": found_item.sku,
                         "name": _neutralize_str(_item_name(found_item), 120),
                         "details": details,
                         "link": _slot_value(found_item, "link")},
                "guidance": (
                    "The visitor wants details about this specific item. "
                    "Answer conversationally from `details` — cover the "
                    "facts they'd care about in a few short lines. The item's "
                    "card was already shown, so do NOT repeat a one-line "
                    "'take a look below' reply and do NOT just restate the "
                    "card's title/price. If a `link` exists you may offer it "
                    "inline — NEVER paste image markdown (![...]) or repeat "
                    "the link as a bare line of its own. "
                    "Only mention facts present in `details` — NEVER invent. "
                    "Asking for details is BUYING INTEREST: if no lead was "
                    "captured yet, end with ONE short offer to have the team "
                    "share pricing / arrange a site visit, and call the "
                    "capture_lead tool the moment the visitor agrees or asks "
                    "for price. Offer once — never nag."
                ),
            })

        # Ask-enabled filterable fields the model may use to narrow, with
        # options for choice fields so it can offer concrete quick replies.
        # Zero-coverage fields are excluded — asking "what's your budget?"
        # when no item has a price is a dead end.
        qualifying = [
            {
                "key": f.key,
                "name": f.name,
                "type": f.type,
                **({"options": f.options[:12]} if f.type == "choice" and f.options else {}),
            }
            for f in fields
            if f.filterable and questions.get(f.key, "ask") == "ask"
            and _coverage(f.key, items) > 0
        ]

        # Narrowing: too many matches AND an unasked qualifying field left →
        # don't show cards yet; tell the model exactly which ONE question to
        # ask next (fields come back in schema order, so the owner's field
        # ordering doubles as question priority). Only fields the remaining
        # matches actually have data for are worth asking.
        unused = [
            q for q in qualifying
            if q["key"] not in applied and q["key"] not in declined
            and _coverage(q["key"], matched) > 0
        ]
        should_narrow = len(matched) > max_cards and bool(unused)
        narrow_field = unused[0] if should_narrow else None

        # Never ask the SAME narrowing question twice for the SAME filter set:
        # if it comes back unchanged, the visitor declined ("all") or the
        # model couldn't map the answer — re-asking loops forever. Show the
        # results paginated instead.
        narrow_sig = "|".join(
            f"{k}={_norm_token(str(filters.get(k, '')))}" for k in sorted(applied)
        )
        if should_narrow:
            _asked = {} if reset else _load_catalog_narrow(conv)
            if (_asked.get("sig") == narrow_sig
                    and _asked.get("key") == narrow_field["key"]):
                should_narrow, narrow_field = False, None

        # Mid-sized sets (≤ 3×max_cards): show the top cards AND ask the
        # narrowing question in the same turn — an interrogation of one
        # question per round before anything appears loses visitors. Huge
        # sets still narrow first (3 cards out of 40 is noise).
        narrow_with_cards = should_narrow and len(matched) <= max_cards * 3

        # The narrowing options offered must come from the items STILL IN
        # PLAY, not the field's full schema list — offering "Bangalore" when
        # every remaining match is in Noida is a dead-end tap.
        def _live_options(field_key, pool, limit=6):
            counts = {}
            for it in pool:
                v = (it.values or {}).get(field_key)
                vals = _explode_choice_value(v)
                for x in vals:
                    # Only discrete scalar values are tappable options. Skip
                    # dicts/lists (e.g. a range field's {min,max,min_num,max_num}
                    # value) so they can never be stringified into a chip.
                    if isinstance(x, (dict, list)):
                        continue
                    sx = str(x).strip()
                    if sx:
                        counts[sx] = counts.get(sx, 0) + 1
            return [s for s, _ in sorted(counts.items(), key=lambda t: (-t[1], t[0]))[:limit]]

        show_cards = bool(matched) and (not should_narrow or narrow_with_cards)
        # When there are more matches than card slots (narrowing exhausted or
        # skipped), show the most recently updated items first (brief: top N
        # by recency). Small match sets keep the owner's catalog order.
        to_show = matched
        if show_cards and len(matched) > max_cards:
            to_show = sorted(matched, key=lambda i: i.updated_at, reverse=True)

        # ── Pagination ("any others?" / "show me more") ──────────────────
        # Same filters as a previous card-showing turn → skip the SKUs the
        # visitor already saw so this call returns the NEXT batch. A changed
        # filter set resets the memory. When every match has been shown, we
        # fall through with pagination_exhausted so the guidance says so
        # honestly instead of repeating the first batch.
        # Signature values are NORMALIZED — the model re-sends the same
        # constraint with drifting casing/phrasing ('Ats' → 'ATS'), which must
        # not restart pagination.
        page_sig = "|".join(
            f"{k}={_norm_token(str(filters.get(k, '')))}" for k in sorted(applied)
        )
        if excl_applied:
            page_sig += "||excl:" + "|".join(
                f"{k}={','.join(map(str, w)) if isinstance(w, list) else w}"
                for k, (_, w) in sorted(excl_applied.items())
            )
        _shown_mem = {} if reset else _load_catalog_shown(conv)
        # Ordered list (display order — deixis like "the second one" indexes
        # into it); the set is just the fast skip-lookup for pagination.
        seen_ordered = (
            list(_shown_mem.get("skus") or [])
            if _shown_mem.get("sig") == page_sig else []
        )
        seen_skus = set(seen_ordered)
        pagination_exhausted = False
        if show_cards and seen_skus:
            fresh = [i for i in to_show if i.sku not in seen_skus]
            if fresh:
                to_show = fresh
            else:
                pagination_exhausted = True
                seen_skus = set()   # reset so the carousel can restart
                seen_ordered = []

        cards = [_card(i) for i in to_show[:max_cards]] if show_cards else []

        # ── Near-miss alternatives ────────────────────────────────────────
        # Zero matches but a numeric (range) constraint was applied → offer
        # up to 2 closest items that fail ONLY the range constraint(s),
        # badged honestly ("Slightly above your budget") instead of a dead end.
        near_cards = []
        if not matched:
            range_keys = [k for k, (kind, _) in applied.items() if kind == "range"]
            if range_keys:
                others = {k: v for k, v in applied.items() if k not in range_keys}
                scored = []
                for it in items:
                    if not _matches(it, others):
                        continue
                    total_gap, above, ref, ok = 0.0, None, None, True
                    for k in range_keys:
                        want = applied[k][1]
                        bounds = _range_bounds((it.values or {}).get(k))
                        if bounds is None:
                            ok = False
                            break
                        w_lo = want[0] if want[0] is not None else float("-inf")
                        w_hi = want[1] if want[1] is not None else float("inf")
                        b_lo = bounds[0] if bounds[0] is not None else float("-inf")
                        b_hi = bounds[1] if bounds[1] is not None else float("inf")
                        if b_lo > w_hi:
                            total_gap += b_lo - w_hi
                            above, ref = True, w_hi
                        elif b_hi < w_lo:
                            total_gap += w_lo - b_hi
                            above, ref = False, w_lo
                    if not ok or above is None:
                        continue
                    scored.append((total_gap, above, ref, it))
                scored.sort(key=lambda t: t[0])
                fname = by_key[range_keys[0]].name.lower()
                for gap, above, ref, it in scored[:2]:
                    slightly = bool(ref) and gap <= 0.25 * abs(ref)
                    direction = "above" if above else "below"
                    prefix = "Slightly " if slightly else ""
                    c = _card(it)
                    c["badge"] = f"{prefix}{direction} your {fname}".capitalize()
                    near_cards.append(c)

        # Honest signal for items that CAN'T be range-filtered: they match
        # every other constraint but carry no parseable value for a filtered
        # range field ("price on request"). Surface the count instead of
        # silently hiding them.
        unpriced_count = 0
        r_keys = [k for k, (kind, _) in applied.items() if kind == "range"]
        if r_keys:
            o_constraints = {k: v for k, v in applied.items() if k not in r_keys}
            matched_ids = {id(i) for i in matched}
            for it in items:
                if id(it) in matched_ids:
                    continue
                if not _matches(it, o_constraints):
                    continue
                if all(_range_bounds((it.values or {}).get(k)) is None for k in r_keys):
                    unpriced_count += 1

        display_cards = cards or near_cards

        # Card-capable channels: widget renders an inline carousel, Messenger
        # a generic-template carousel. The link button label comes from the
        # catalog's template ("View project" / "View product" / "View item").
        from apps.catalog.templates import TEMPLATES as _CATALOG_TEMPLATES
        link_label = (
            (_CATALOG_TEMPLATES.get(catalog.template_id) or {}).get("link_label")
            or "View details"
        )
        card_channels = ("widget", "messenger")
        widget_cards = bool(display_cards) and ctx.channel in card_channels
        if widget_cards:
            ctx.catalog_request = {
                "catalog_id": str(catalog.id),
                "catalog_name": catalog.name,
                "total_matches": len(matched),
                "items": display_cards,
                "link_label": link_label,
            }
            ctx.events.append({"type": "catalog_suggested", "skus": [c["sku"] for c in display_cards]})

        # Narrowing: surface the options as tappable quick-reply chips on
        # channels that support them — from the LIVE matched set, falling
        # back to the schema list. Merged (not overwriting) so mid-band
        # narrowing ships cards + chips in one turn.
        live_narrow_opts = []
        # Quick-reply chips only make sense for fields with discrete, tappable
        # values (choice like BHK, or a low-cardinality text field like city or
        # locality). A RANGE field (budget/price) has no discrete options — its
        # stored values are {min,max,min_num,max_num} dicts — so we never build
        # chips for it; the model just asks and the visitor types a free answer.
        if should_narrow and narrow_field.get("type") != "range":
            live_narrow_opts = (
                _live_options(narrow_field["key"], matched)
                or [str(o) for o in (narrow_field.get("options") or [])[:6]]
            )
            if live_narrow_opts and ctx.channel in card_channels:
                if ctx.catalog_request:
                    ctx.catalog_request["quick_replies"] = live_narrow_opts
                else:
                    ctx.catalog_request = {"quick_replies": live_narrow_opts}

        # Leads tie-in: remember what the visitor was shown so the lead record
        # (timeline + CRM push) carries "Asked about X". Best-effort — a
        # bookkeeping failure must never break the visitor's reply.
        if display_cards:
            try:
                await sync_to_async(_record_catalog_interest)(ctx, display_cards)
            except Exception:
                logger.warning(
                    "suggest_from_catalog: could not record catalog interest",
                    exc_info=True,
                )

        if should_narrow:
            opts = live_narrow_opts or narrow_field.get("options") or []
            opts_note = (
                " offering a few of these options: " + ", ".join(str(o) for o in opts[:8])
                + ("…" if len(opts) > 8 else "")
                if opts else ""
            )
            if widget_cards and cards:
                guidance = (
                    f"{len(matched)} items match — the top {len(cards)} are "
                    "already displayed as cards below your reply. Your ENTIRE "
                    "reply must be: one friendly line with the match count, "
                    f"then ONE question about '{narrow_field['name']}'"
                    f"{opts_note} to narrow further (the options are also "
                    "attached as tappable chips). NO item names, prices or "
                    "details in text — the cards show that. When the visitor "
                    "answers, call this tool again with ALL constraints "
                    "gathered so far."
                )
            else:
                guidance = (
                    f"{len(matched)} items match — too many to list. Your reply "
                    f"must be exactly: the match count in one friendly line, then "
                    f"ONE question about '{narrow_field['name']}'{opts_note}. "
                    "Ask about NOTHING else. Do not list or invent items yet. "
                    "When the visitor answers, call this tool again with ALL "
                    "constraints gathered so far."
                )
        elif widget_cards and cards:
            guidance = (
                "The matching items are displayed as visual cards below your "
                "reply — your ENTIRE reply must be ONE short friendly sentence "
                "(e.g. 'Found 3 options that fit — take a look below.'). "
                "NO lists, NO links, NO images, NO item names, prices or "
                "details in text: the cards already show all of that."
            )
        elif widget_cards and near_cards:
            guidance = (
                "Nothing matched the visitor's exact constraints, but the "
                "closest alternatives are displayed as cards below, each "
                "labeled with how it differs (see each item's `badge`). Your "
                "ENTIRE reply must be ONE short honest sentence — nothing fits "
                "exactly, but these come close. NO item names, prices or "
                "details in text."
            )
        elif cards:
            guidance = (
                "Present each item in one short line (title, price, one "
                "highlight). Never invent items or details."
            )
        elif near_cards:
            guidance = (
                "Nothing matched exactly. Offer the returned items as the "
                "closest alternatives — one short line each (title, price) and "
                "state each item's `badge` label honestly (e.g. slightly above "
                "your budget). Never invent items or details."
            )
        else:
            guidance = (
                "Nothing matched these constraints. Say so honestly. NEVER "
                "invent or describe a property yourself: only items returned "
                "by this tool exist."
            )

        # ── Verified alternatives on a dead end ──────────────────────────────
        # When active filters produced ZERO matches, compute — per filter —
        # the values that WOULD produce a match with every OTHER filter kept.
        # The model may then suggest ONLY these (each one is provably a live
        # combination), never a guess. Guess-suggestions cascade into dead
        # ends: seen live 2026-07-13 ("try Eldeco" → none in Thane → "try
        # Chennai" → no Eldeco there → "try DLF" → none → …).
        alternatives: Dict[str, list] = {}
        if not matched and applied:
            for key in list(applied.keys()):
                f = by_key.get(key)
                if f is None or f.type != "choice":
                    continue
                others = {k: v for k, v in applied.items() if k != key}
                pool = [i for i in items if _match_ok(i, others)]
                vals = _live_options(key, pool)
                if vals:
                    alternatives[key] = vals
            if alternatives:
                parts = "; ".join(
                    f"{by_key[k].name if k in by_key else k}: "
                    + ", ".join(v[:6])
                    for k, v in alternatives.items()
                )
                guidance += (
                    f" VERIFIED alternatives (keeping their other filters): "
                    f"{parts}. Suggest ONLY from these lists — every value "
                    "here is guaranteed to have matching items with the rest "
                    "of their constraints kept. Do NOT propose any other "
                    "city/developer/type combination: it may not exist and "
                    "you'd dead-end the visitor again."
                )
                # One-tap chips for the most decisive field (fewest options).
                if ctx.channel in ("widget", "messenger") and not display_cards:
                    best = min(alternatives.items(), key=lambda t: len(t[1]))
                    ctx.catalog_request = {
                        "quick_replies": [str(v) for v in best[1][:6]]
                    }

        # Pagination guidance — applies to EVERY card-showing path (plain
        # results AND narrow-with-cards): tell the model how to get the next
        # batch, or that the list is exhausted, so "any others?" is never
        # answered from imagination.
        if widget_cards and cards:
            remaining = len(matched) - len(seen_skus) - len(cards)
            if pagination_exhausted:
                guidance += (
                    " NOTE: the visitor has now been shown EVERY match for "
                    "these filters (this batch restarts the list). Say these "
                    "are all the options, and offer to change a preference "
                    "(budget, location, type) to find different ones."
                )
            elif remaining > 0:
                guidance += (
                    f" {remaining} more match(es) exist beyond these cards — "
                    "if the visitor asks for more/other options (or their "
                    f"message is 'Show {remaining} more' from tapping that "
                    "chip), call this tool again with the SAME filters to get "
                    "the next batch. NEVER claim to show more options without "
                    "calling it."
                )
                # Visitor-facing affordance: a tappable "Show N more" chip so
                # seeing the next batch takes one tap instead of typing
                # "any others?". Appended after any narrowing chips.
                if ctx.channel in card_channels and ctx.catalog_request:
                    qrs = ctx.catalog_request.setdefault("quick_replies", [])
                    if not any(_SHOW_MORE_RE.match(q) for q in qrs
                               if isinstance(q, str)):
                        # The widget renders at most 6 chips — trim narrowing
                        # options so the chip is never the one sliced off.
                        del qrs[5:]
                        qrs.append(_show_more_chip(remaining))

        # Choice values that don't match any known option (visitor said
        # "near noida expressway", chips say "Sector 150"): don't let the
        # model conclude nothing exists — have it offer the real options.
        if not matched:
            for key, (kind, want) in applied.items():
                if kind != "choice":
                    continue
                f = by_key[key]
                known = [o for o in (f.options or [])]
                if known and not any(_choice_match(w, o) for w in want for o in known):
                    sample = ", ".join(known[:8]) + ("…" if len(known) > 8 else "")
                    guidance += (
                        f" IMPORTANT: the visitor's {f.name} "
                        f"('{filters.get(key, '')}') doesn't match how items "
                        f"are tagged — do NOT say nothing exists. Show them "
                        f"the real {f.name} options ({sample}) and ask which "
                        "fits, then call this tool again."
                    )
                    # Chip-capable channels: offer the real options as taps too.
                    if ctx.channel in ("widget", "messenger") and not display_cards:
                        ctx.catalog_request = {
                            "quick_replies": [str(o) for o in known[:6]]
                        }

        # Unresolvable filter keys: the constraint was NOT applied, so the
        # results are UNFILTERED for it — the model must not claim they fit.
        if unknown_keys:
            valid = ", ".join(
                f.key for f in fields if f.filterable
            ) or ", ".join(f.key for f in fields)
            guidance += (
                f" WARNING: filter key(s) {', '.join(unknown_keys)} don't "
                "exist in this catalog — that constraint was NOT applied and "
                "these results are NOT filtered by it. Do NOT tell the "
                f"visitor the items match it. Valid filter keys: {valid}. "
                "Call this tool again with the right key before answering."
            )

        # Ignored constraints (no data / unparseable): give the model an
        # honest script so it stops re-asking for a field that can't filter.
        if ignored:
            names = ", ".join(by_key[k].name if k in by_key else k for k in ignored)
            guidance += (
                f" NOTE: the visitor's {names} preference could not be applied "
                "— the catalog has no data for it. Briefly say so (e.g. "
                "pricing is on request from the team) and NEVER ask about "
                f"{names} again this conversation."
            )

        # OOV: the visitor named a value we don't carry (the strict schema's
        # OTHER_NOT_LISTED escape). Honesty first — never substitute a listed
        # value, never show a different one as if it matched.
        if oov_fields:
            for k in oov_fields:
                f = by_key.get(k)
                label = f.name if f is not None else k
                opts = (_live_options(k, items)
                        if f is not None and f.type == "choice" else [])
                sample = ", ".join(str(o) for o in opts[:6])
                guidance += (
                    f" IMPORTANT: the visitor asked for a {label} we do NOT "
                    f"cover. Your reply MUST say so plainly FIRST — never "
                    f"pretend otherwise and never present a different "
                    f"{label} as if it were what they asked for. Then offer "
                    f"the {label} options we DO cover"
                    + (f" ({sample})" if sample else "")
                    + " and ask if any works, or offer to take their details "
                    "so the team can help."
                )
                # Chip-capable channels: the covered options as one-tap chips.
                if ctx.channel in ("widget", "messenger") and opts:
                    req = ctx.catalog_request or {}
                    qrs = req.setdefault("quick_replies", [])
                    for o in opts[:6 - len(qrs)]:
                        if str(o) not in qrs:
                            qrs.append(str(o))
                    ctx.catalog_request = req

        # Disabled filters: the owner turned off filtering on this field, so the
        # results are NOT narrowed by it. The model must not claim they match it.
        if disabled_filters:
            names = ", ".join(by_key[k].name if k in by_key else k for k in disabled_filters)
            guidance += (
                f" WARNING: {names} is not a filter in this catalog — the "
                "results were NOT narrowed by it. You MUST tell the visitor "
                f"plainly that you cannot filter by {names}. It is a LIE to "
                f"say or imply any result matches their {names} — never say "
                f"'including some from …' or similar. Do not ask about "
                f"{names} again."
            )
            # A disabled RANGE field means the visitor gave a BUDGET that can
            # never be honoured ("1cr" → prices are on request). The generic
            # warning wasn't enough — the model kept replying "fits your
            # budget", so give it the exact honest script instead.
            if any(by_key[k].type == "range" for k in disabled_filters
                   if k in by_key):
                guidance += (
                    " About their budget specifically, your reply MUST say: "
                    "prices here are shared on request, so you cannot match "
                    "options to their budget — the team can share exact "
                    "pricing (call the capture_lead tool if it is available "
                    "to connect them). NEVER say a result fits, suits or "
                    "matches their budget."
                )

        # Typo'd values we snapped to the closest catalog option: say so, so
        # the visitor can object if we guessed wrong.
        if snapped:
            notes = "; ".join(f"'{a}' as {b}" for a, b in snapped.values())
            guidance += (
                f" NOTE: interpreted {notes} (closest catalog value). Mention "
                "the corrected value naturally in your reply so the visitor "
                "can correct you if that's not what they meant."
            )

        # Exclusions active: keep the model's wording honest.
        if excl_applied:
            enames = ", ".join(
                by_key[k].name if k in by_key else k for k in excl_applied
            )
            guidance += (
                f" These results already EXCLUDE what the visitor ruled out "
                f"({enames}) — don't re-offer the excluded value."
            )

        # Items invisible to the range filter (no listed value) — one honest
        # line so the visitor knows more exists than the filter can see.
        if unpriced_count:
            fnames = ", ".join(by_key[k].name.lower() for k in r_keys)
            guidance += (
                f" ALSO: {unpriced_count} more item(s) fit everything except "
                f"that their {fnames} is not listed (on request) — mention "
                "this in ONE short line and offer to connect the visitor "
                "with the team for those details. Do not name or describe "
                "those items."
            )

        # Honest recap of what these results ARE filtered by — the model kept
        # describing post-reset results as "in Noida" after the city was
        # dropped. The reply may only claim the criteria in this list.
        _active = ", ".join(
            f"{by_key[k].name}: {filters.get(k)}" for k in applied if k in by_key
        )
        guidance += (
            f" ACTIVE FILTERS on these results: {_active if _active else 'NONE — this is the ENTIRE catalog, not any city or type'}. "
            "Describe the results using ONLY these criteria; never claim a "
            "city/type/budget that is not in this list."
        )

        # Blanket rule appended to every path — the model must never state a
        # name, price, location or any detail that isn't in `items` verbatim.
        guidance += (
            " STRICT: every property fact you state (name, price, location) "
            "must come verbatim from `items` in a tool result — a missing "
            "value (e.g. no price) must be described as unavailable, never "
            "guessed or filled with the visitor's own numbers."
        )

        # Observability: one structured line per call so a live bug can be
        # traced to its layer (see DEBUGGING.md) — what the model sent, what was
        # actually applied after memory/rescues, and how many items matched.
        logger.info(
            "suggest_from_catalog incoming=%s applied=%s excluded=%s reset=%s total=%s disabled=%s ignored=%s unknown=%s",
            {k: filters.get(k) for k in incoming_keys if k in filters},
            {k: filters.get(k) for k in applied},
            {k: w for k, (_, w) in excl_applied.items()} or None, reset or None,
            len(matched), disabled_filters or None, ignored or None, unknown_keys or None,
        )

        # Remember the filters AND exclusions we actually applied so the next
        # turn builds on them instead of starting blank (see conversation
        # memory above). A rejected value stays rejected until the visitor
        # resets, broadens, or asks for it again.
        if conv is not None:
            try:
                await sync_to_async(_save_catalog_excludes)(conv, excl_raw)
                await sync_to_async(_save_catalog_filters)(
                    conv, {k: filters[k] for k in applied if k in filters}
                )
            except Exception:
                logger.warning("suggest_from_catalog: could not persist filters",
                               exc_info=True)
            # Pagination memory: same filter set accumulates shown SKUs so the
            # next "any others?" call serves the following batch; a new filter
            # set (or exhaustion, handled above) starts a fresh cycle.
            try:
                if cards:
                    # DISPLAY order, earlier batches first — "the second one"
                    # must index into what the visitor actually saw, so this
                    # list is never sorted.
                    _new = [c["sku"] for c in cards if c["sku"] not in seen_skus]
                    await sync_to_async(_save_catalog_shown)(
                        conv, page_sig, seen_ordered + _new,
                    )
            except Exception:
                logger.warning("suggest_from_catalog: could not persist shown skus",
                               exc_info=True)
            # Narrow-question memory (never ask the same question twice for
            # the same filters) + wildcard-declined fields.
            try:
                if should_narrow:
                    await sync_to_async(_save_catalog_narrow)(
                        conv, narrow_sig, narrow_field["key"])
                else:
                    await sync_to_async(_save_catalog_narrow)(conv, None, None)
                await sync_to_async(_save_catalog_declined)(conv, declined)
            except Exception:
                logger.warning("suggest_from_catalog: could not persist narrow state",
                               exc_info=True)

        # Exit walker: every string in the payload (cards, options, guidance
        # interpolations) gets injection-neutralized — catalog values are
        # third-party feed data and must never be able to speak to the model
        # as anything but data. Length caps were applied where data entered.
        return _neutralize_result({
            "found": bool(matched),
            "total_matches": len(matched),
            "shown": len(display_cards),
            "items": display_cards,
            **({"near_misses": True} if near_cards else {}),
            **({"unlisted_range_matches": unpriced_count} if unpriced_count else {}),
            "cards_rendered": widget_cards,
            "qualifying_fields": qualifying,
            **({"ask_next": narrow_field} if narrow_field else {}),
            **({"ignored_filters": ignored} if ignored else {}),
            **({"unknown_filter_keys": unknown_keys} if unknown_keys else {}),
            **({"disabled_filters": disabled_filters} if disabled_filters else {}),
            **({"not_covered": oov_fields} if oov_fields else {}),
            **({"valid_alternatives": alternatives} if alternatives else {}),
            **({"interpreted": {k: {"given": a, "used": b}
                                for k, (a, b) in snapped.items()}}
               if snapped else {}),
            "guidance": guidance,
        })
