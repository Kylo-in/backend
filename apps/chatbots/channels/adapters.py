# apps/chatbots/channels/adapters.py
"""
Channel adapters — isolate per-channel lead-capture *presentation* from the
channel-agnostic agent core.

The core (the capture_lead tool + ChatbotService.generate_with_tools) decides
WHEN to capture a lead and WHICH fields are required, then records an abstract
``lead_request`` on the ToolContext. Each adapter turns that abstract request
into the concrete UX for its channel:

  • widget     → an inline HTML form (all fields at once; saved out of band by
                 the widget_submit_lead endpoint)
  • messenger  → Meta one-tap email/phone quick replies (collected across turns)
  • instagram  → conversational (collected across turns, no rich UI)
  • <future>   → add an adapter class + register it; the core never changes.

Adding a channel == add an adapter + register it. The core never grows another
``if channel == ...`` branch, and a change to one channel's UX can't affect any
other channel.

Each adapter exposes three presentation hooks and one mode:

  collection_mode      "form"  → fields gathered in one shot via a rendered form
                       "conversational" → fields gathered turn-by-turn by the tool
  system_nudge()       system-prompt guidance: how to capture on this channel
  lead_prompt_note()   tool-result note that steers the model's wording this turn
  render_lead_request()outbound payload merged into the reply (lead_form / quick_replies / …)
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# Default widget form fields when the bot has no custom config.
_DEFAULT_FIELDS = [
    {"key": "name",  "label": "Name",         "type": "text",  "required": False},
    {"key": "email", "label": "Email",        "type": "email", "required": True},
    {"key": "phone", "label": "Phone number", "type": "tel",   "required": True},
]

# Label + input type for each known lead field key. Used to turn the tool's
# {field: mode} config into the {key,label,type,required} objects the widget
# form renders.
_FIELD_META = {
    "name":     {"label": "Full name",        "type": "text"},
    "email":    {"label": "Email",            "type": "email"},
    "phone":    {"label": "Phone number",     "type": "tel"},
    "company":  {"label": "Company",          "type": "text"},
    "budget":   {"label": "Budget",           "type": "text"},
    "location": {"label": "Location / City",  "type": "text"},
    "interest": {"label": "Interest",         "type": "text"},
    "notes":    {"label": "Notes",            "type": "text"},
}

# ── Canonical lead-config resolution ───────────────────────────────────────
# tool_config.capture_lead.fields is a DICT {field: "required"|"optional"|
# "skip"} over the qualifying fields below. `name` is NOT a qualifying field —
# it is always offered (optional). This is the SINGLE source of truth used by
# BOTH the widget form renderer and the widget_submit_lead server validator, so
# they can never disagree (that mismatch caused the empty form + the 500).
_QUALIFYING_FIELDS = ("email", "phone", "budget", "location", "interest")
_DEFAULT_MODES = {
    "email": "required", "phone": "optional",
    "budget": "skip", "location": "skip", "interest": "skip",
}


def _lead_field_modes(cfg: Dict[str, Any]) -> Dict[str, str]:
    """Effective mode per qualifying field, honoring both config shapes
    (new {field: mode} dict and the legacy required_fields list)."""
    cfg = cfg or {}
    fields = cfg.get("fields")
    if isinstance(fields, dict) and fields:
        return {f: str(fields.get(f) or _DEFAULT_MODES[f]).lower() for f in _QUALIFYING_FIELDS}
    req = cfg.get("required_fields")
    legacy = ([str(f) for f in req] if isinstance(req, (list, tuple)) and req else ["email", "phone"])
    return {f: ("required" if f in legacy else _DEFAULT_MODES[f]) for f in _QUALIFYING_FIELDS}


def resolve_lead_fields(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Canonical widget lead-form field list [{key,label,type,required}].

    Always leads with an optional Full name, then each non-skipped qualifying
    field. Guarantees at least one contact channel (email/phone) so a lead is
    never uncontactable and the form is never name-only.
    """
    modes = _lead_field_modes(cfg)
    out: List[Dict[str, Any]] = [
        {"key": "name", "label": _FIELD_META["name"]["label"], "type": "text", "required": False}
    ]
    for f in _QUALIFYING_FIELDS:
        if modes.get(f) != "skip":
            m = _FIELD_META[f]
            out.append({"key": f, "label": m["label"], "type": m["type"], "required": modes[f] == "required"})
    if not any(x["key"] in ("email", "phone") for x in out):
        out.append({"key": "email", "label": "Email", "type": "email", "required": True})
    return out


def resolve_required_lead_keys(cfg: Dict[str, Any]) -> List[str]:
    """The field keys the visitor MUST provide — same source as the form."""
    return [f["key"] for f in resolve_lead_fields(cfg) if f.get("required")]

# Missing field → Meta one-tap quick-reply content type.
_QR_CONTENT = {"email": "user_email", "phone": "user_phone_number"}

_HUMAN = {"email": "email address", "phone": "phone number", "name": "name", "company": "company"}


def _human_list(fields: List[str]) -> str:
    return " and ".join(_HUMAN.get(f, f) for f in fields) or "contact details"


class ChannelAdapter:
    """Base adapter. Defaults to plain conversational collection (no rich UI)."""

    # "form": fields collected in one shot via a rendered form (saved out of
    # band). "conversational": fields collected turn-by-turn by the tool.
    collection_mode = "conversational"

    def system_nudge(self) -> str:
        """System-prompt guidance: how to capture a lead on this channel."""
        return (
            "Capturing leads is a priority whenever this skill is on.\n"
            "• Reactive: if the visitor wants to get in touch, reach a person, the "
            "team or sales, asks for a callback, demo or quote, or wants a human to "
            "follow up — ask for their name, email and phone directly in the chat, "
            "then call the capture_lead tool with those values. Don't ask 'would "
            "you like me to capture your details?' — just ask.\n"
            "• Proactive: once the visitor shows real buying interest — asks about "
            "pricing, plans, what's included, or says they want more details about "
            "buying — offer to have the team follow up and start collecting their "
            "details. Make the offer once; if they're not ready, keep helping and "
            "don't nag."
        )

    def lead_prompt_note(self, missing: List[str]) -> str:
        """Tool-result note that steers the model's reply wording this turn."""
        want = _human_list(missing)
        return (
            f"Do NOT save yet — you still need the visitor's {want}. Ask only for "
            f"that now, in one short friendly line. Do not re-ask for anything "
            f"they already gave. When they reply, call capture_lead again with it."
        )

    def render_lead_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Outbound presentation merged into the reply. Default: nothing extra."""
        return {}

    def render_meeting_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Outbound presentation for a book_meeting slot request. Conversational
        channels present slots in the reply text, so the default adds nothing."""
        return {}

    def render_catalog_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Outbound presentation for suggest_from_catalog matches. Conversational
        channels present items in the reply text, so the default adds nothing."""
        return {}


class WidgetAdapter(ChannelAdapter):
    """Embeddable website widget — renders a validated inline HTML form."""

    collection_mode = "form"

    def system_nudge(self) -> str:
        return (
            "Capturing leads is a priority whenever this skill is on.\n"
            "• Reactive: if the visitor wants to get in touch, reach a person, the "
            "team or sales, asks for a callback, demo or quote, or wants a human to "
            "follow up — call the capture_lead tool to show the contact form. Do "
            "this directly; never ask 'would you like me to capture your details?' "
            "and never ask them to type their details in chat.\n"
            "• Proactive: when the visitor shows real buying interest — asks about "
            "pricing, plans, what's included, or says they want more details about "
            "buying — offer to have the team follow up and call capture_lead to show "
            "the form. Make the offer once; if they're not ready, keep helping "
            "without nagging."
        )

    def lead_prompt_note(self, missing: List[str]) -> str:
        return (
            "A contact form is now displayed to the user. Briefly invite them to "
            "fill it in; do NOT ask for these fields again in text."
        )

    def render_lead_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        req = req or {}
        cfg = req.get("config") or {}
        return {
            "lead_form": {
                "title": cfg.get("form_title") or "Let's get you connected",
                "subtitle": (
                    cfg.get("form_subtitle")
                    or "Share your details and our team will reach out shortly."
                ),
                "submit_label": cfg.get("submit_label") or "Submit",
                "fields": resolve_lead_fields(cfg),
            }
        }

    def render_meeting_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Inline slot picker (book_meeting). Slots are grouped by day in the
        widget; booking POSTs to the widget_book_slot endpoint out of band."""
        req = req or {}
        slots = [
            {
                # The widget echoes `id` (the ISO start) back to book-slot.
                "id": s.get("start_iso"),
                "start_iso": s.get("start_iso"),
                "day_label": s.get("day_label") or "",
                "time_label": s.get("time_label") or "",
            }
            for s in (req.get("slots") or [])
            if s.get("start_iso")
        ]
        if not slots:
            return {}
        return {
            "slot_picker": {
                "title": req.get("title") or "Pick a time",
                "duration_min": int(req.get("duration_min") or 30),
                "need_email": bool(req.get("need_email", True)),
                "slots": slots,
            }
        }

    def render_catalog_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Inline card carousel (suggest_from_catalog). The card anatomy is
        fixed (image/title/subtitle/price/chips/link) — the slot mapping was
        already applied server-side by the tool. A narrowing question may
        instead carry choice options → rendered as tappable quick-reply chips."""
        req = req or {}
        out: Dict[str, Any] = {}
        items = [i for i in (req.get("items") or []) if i.get("title")]
        if items:
            out["catalog_cards"] = {
                "total_matches": int(req.get("total_matches") or len(items)),
                "items": items,
                "link_label": req.get("link_label") or "View details",
            }
        # Only real string labels are tappable. Drop any non-string (e.g. a
        # range field's {min,max,min_num,max_num} dict) so raw payloads can
        # NEVER render as a quick-reply chip.
        chips = [q.strip() for q in (req.get("quick_replies") or []) if isinstance(q, str) and q.strip()]
        if chips:
            out["quick_replies"] = chips[:6]
        return out


class MessengerAdapter(ChannelAdapter):
    """Facebook Messenger — native one-tap email/phone quick replies."""

    collection_mode = "conversational"

    def system_nudge(self) -> str:
        return (
            "Capturing leads is a priority whenever this skill is on.\n"
            "• Reactive: if the visitor wants to get in touch, reach a person, the "
            "team or sales, asks for a callback, demo or quote, or wants a human to "
            "follow up — call the capture_lead tool FIRST with NO arguments. It "
            "attaches one-tap email and phone buttons to your reply, so do NOT ask "
            "them to type their name, email or phone in chat, and never ask 'would "
            "you like me to capture your details?'.\n"
            "• Proactive: once the visitor shows real buying interest — asks about "
            "pricing, plans, what's included, or says they want more details about "
            "buying — offer to have the team follow up and call capture_lead (NO "
            "arguments) to attach the one-tap buttons. Offer once; if they're not "
            "ready, keep helping."
        )

    def lead_prompt_note(self, missing: List[str]) -> str:
        want = _human_list(missing)
        has_buttons = any(f in _QR_CONTENT for f in (missing or []))
        attached = (
            " One-tap buttons for those are attached to your reply — do NOT name "
            "the fields yourself."
            if has_buttons else ""
        )
        return (
            f"Do NOT save yet — you still need the visitor's {want}. Ask only for "
            f"that now, in one short friendly line.{attached} Do not re-ask for "
            f"anything they already gave. When they reply, call capture_lead "
            f"again with the new value."
        )

    def render_lead_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        missing = (req or {}).get("missing") or []
        qrs = [{"content_type": _QR_CONTENT[f]} for f in missing if f in _QR_CONTENT]
        return {"quick_replies": qrs} if qrs else {}

    def render_catalog_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Messenger: matches → generic-template carousel (sent by the Meta
        reply task); narrowing options → native text quick replies."""
        req = req or {}
        out: Dict[str, Any] = {}
        items = [i for i in (req.get("items") or []) if i.get("title")]
        if items:
            out["catalog_cards"] = {
                "total_matches": int(req.get("total_matches") or len(items)),
                "items": items,
                "link_label": req.get("link_label") or "View details",
            }
        # Only real string labels are tappable. Drop any non-string (e.g. a
        # range field's {min,max,min_num,max_num} dict) so raw payloads can
        # NEVER render as a quick-reply chip.
        chips = [q.strip() for q in (req.get("quick_replies") or []) if isinstance(q, str) and q.strip()]
        if chips:
            out["quick_replies"] = [
                # Meta text quick replies: title ≤20 chars, payload echoed back.
                {"content_type": "text", "title": c[:20], "payload": c[:1000]}
                for c in chips[:13]
            ]
        return out


class ConversationalAdapter(ChannelAdapter):
    """Instagram and any channel with no rich lead UI — plain chat collection."""
    # Inherits the base (conversational) behaviour as-is.


class WhatsAppAdapter(ChannelAdapter):
    """
    WhatsApp Cloud API — conversational collection, but the visitor's verified
    phone number (their wa_id) and usually their profile name arrive with the
    webhook, so the task pre-seeds them into lead_partial. The model should
    therefore never ask for the phone number — usually only email (if required)
    is missing.
    """

    collection_mode = "conversational"

    def system_nudge(self) -> str:
        return (
            "Capturing leads is a priority whenever this skill is on.\n"
            "This is WhatsApp: you already have the visitor's verified phone "
            "number (and usually their name) — NEVER ask for their phone number.\n"
            "• Reactive: if the visitor wants to get in touch, reach a person, the "
            "team or sales, asks for a callback, demo, quote or site visit, or "
            "wants a human to follow up — call the capture_lead tool with what you "
            "know; ask only for genuinely missing details (e.g. email) in one short "
            "line. Don't ask 'would you like me to capture your details?' — just do it.\n"
            "• Proactive: once the visitor shows real buying interest — asks about "
            "pricing, plans, availability, or wants more details about buying — "
            "offer a follow-up from the team and call capture_lead. Offer once; if "
            "they're not ready, keep helping without nagging."
        )


# Channel id (Conversation.source) → adapter instance. Adapters are stateless,
# so a single shared instance each is fine.
_REGISTRY: Dict[str, ChannelAdapter] = {
    "widget": WidgetAdapter(),
    "messenger": MessengerAdapter(),
    "instagram": ConversationalAdapter(),
    "whatsapp": WhatsAppAdapter(),
}
_DEFAULT = ConversationalAdapter()


def get_adapter(channel: Optional[str]) -> ChannelAdapter:
    """Resolve the adapter for a channel id, falling back to conversational."""
    return _REGISTRY.get(channel or "widget", _DEFAULT)


def register_adapter(channel: str, adapter: ChannelAdapter) -> None:
    """Register (or override) the adapter for a channel. For future platforms."""
    _REGISTRY[channel] = adapter
