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
                    "content": c["content"],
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


def _record_catalog_interest(ctx, cards):
    """Leads tie-in: persist which catalog items the visitor was shown.

    Visitors usually browse BEFORE leaving contact details, so shown items are
    stashed on conversation.visitor_metadata["catalog_interests"]; every lead
    save path drains that stash inside LeadCapture.record_capture(). If a lead
    was already captured in this conversation, "asked about" events are
    appended straight onto its timeline (and lead.data) instead.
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
        # Lead exists → straight onto its timeline, deduped by sku so a
        # visitor re-narrowing over the same items doesn't spam events.
        seen = {
            t.get("sku")
            for t in (lead.touchpoints or [])
            if t.get("event") == "catalog_view"
        }
        events = [
            {
                "event": "catalog_view",
                "item": e["title"],
                "sku": e["sku"],
                "source": _lead_source(getattr(ctx, "channel", None)),
                "at": e["at"],
                "agent": getattr(ctx.chatbot, "name", "") or "",
                "conversation_id": str(conv.id),
            }
            for e in entries
            if e["sku"] not in seen
        ]
        if events:
            lead.touchpoints = list(lead.touchpoints or []) + events
            data = dict(lead.data or {})
            titles = [e["item"] for e in events if e["item"]]
            data["catalog_interests"] = list(
                dict.fromkeys(list(data.get("catalog_interests") or []) + titles)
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
        "`filters` (field key -> desired value). Call with no filters to see "
        "what's available and which fields can narrow results. If too many "
        "items match, ask ONE narrowing question at a time using the "
        "`qualifying_fields` in the result. Only items this tool returns "
        "exist — NEVER describe, name or price a property it did not return. "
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
        },
        "required": [],
    }

    def is_configured(self) -> bool:
        return bool(self.config.get("catalog_id"))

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
        applied: Dict[str, Any] = {}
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
                # row for a visitor).
                f = next(
                    (x for x in fields
                     if x.type == "range" and _coverage(x.key, items) > 0),
                    None,
                )
            if f is None:
                # Truly unresolvable key: the constraint was NOT applied.
                # Silently dropping it makes every item "match" — the model
                # must be told loudly (see guidance below).
                unknown_keys.append(key)
                continue
            if f.key != key:
                filters[f.key] = want   # canonical key for downstream lookups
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
                    vals = v if isinstance(v, list) else [v]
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

        matched = [i for i in items if _matches(i, applied)]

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
            chips = []
            for slot in ("chip1", "chip2", "chip3"):
                v = _slot_value(item, slot)
                if v is None:
                    continue
                chips.extend(v if isinstance(v, list) else [str(v)])
            return {
                "sku": item.sku,
                "color": item.color or "#6366F1",
                "title": _slot_value(item, "title"),
                "subtitle": _slot_value(item, "subtitle"),
                "price": _slot_value(item, "price"),
                "chips": chips[:3],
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
        if not item_query and filters:
            titles = {
                _norm_token(str(_slot_value(i, "title") or "")) for i in items
            }
            titles.discard("")
            for v in filters.values():
                nv = _norm_token(v)
                if nv and any(
                    nv == t or (len(nv) > 4 and (nv in t or t in nv))
                    for t in titles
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
                return {
                    "found": False, "reason": "item_not_found", "items": [],
                    "guidance": (
                        f"No catalog item is named '{item_query}'. Say so "
                        f"honestly and offer the real options ({sample}). "
                        "NEVER invent details."
                    ),
                }

            def _fmt(f, v):
                if v in (None, "", []):
                    return None
                if f.type == "range" and isinstance(v, dict):
                    from apps.catalog.services import format_range_half
                    lo = format_range_half(f, v.get("min", ""))
                    hi = format_range_half(f, v.get("max", ""))
                    return f"{lo} – {hi}".strip(" –")
                if isinstance(v, list):
                    return ", ".join(str(x) for x in v)
                return str(v)

            details = {}
            for f in fields:
                fv = _fmt(f, (found_item.values or {}).get(f.key))
                if fv is not None:
                    details[f.name] = fv

            try:
                await sync_to_async(_record_catalog_interest)(
                    ctx, [_card(found_item)]
                )
            except Exception:
                pass

            return {
                "found": True,
                "mode": "detail",
                "item": {"sku": found_item.sku, "name": _item_name(found_item),
                         "details": details,
                         "link": _slot_value(found_item, "link")},
                "guidance": (
                    "The visitor wants details about this specific item. "
                    "Answer conversationally from `details` — cover the "
                    "facts they'd care about in a few short lines. The item's "
                    "card was already shown, so do NOT repeat a one-line "
                    "'take a look below' reply and do NOT just restate the "
                    "card's title/price. If a `link` exists you may offer it. "
                    "Only mention facts present in `details` — NEVER invent."
                ),
            }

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
            if q["key"] not in applied and _coverage(q["key"], matched) > 0
        ]
        should_narrow = len(matched) > max_cards and bool(unused)
        narrow_field = unused[0] if should_narrow else None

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
                vals = v if isinstance(v, list) else ([v] if v not in (None, "", []) else [])
                for x in vals:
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
        if should_narrow:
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
                "Nothing matched these constraints. Say so honestly. You may "
                "relax ONE constraint and call again to offer the closest "
                "alternatives — tell the visitor you're doing that. NEVER "
                "invent or describe a property yourself: only items returned "
                "by this tool exist."
            )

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

        # Blanket rule appended to every path — the model must never state a
        # name, price, location or any detail that isn't in `items` verbatim.
        guidance += (
            " STRICT: every property fact you state (name, price, location) "
            "must come verbatim from `items` in a tool result — a missing "
            "value (e.g. no price) must be described as unavailable, never "
            "guessed or filled with the visitor's own numbers."
        )

        return {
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
            "guidance": guidance,
        }
