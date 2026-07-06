# apps/chatbots/tools/base.py
"""
Tool / capability framework for chatbots.

A *tool* is a single capability the LLM can invoke at runtime via OpenAI
function-calling (e.g. search the knowledge base, capture a lead, look up an
order). Tools are the runtime mechanism behind the "Skills" toggles in the UI:
a chatbot's `enabled_tools` list decides which tool schemas get sent to the
model on each turn.

Add a new capability == add a new Tool subclass + register it. No model or
schema migrations required for behaviour changes.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class ToolContext:
    """
    Everything a tool might need at execution time, plus a place to record
    side-effects the service layer reads back after the loop finishes.

    The model never sees this object — it only sees the JSON each tool returns.
    """
    chatbot: Any
    user_message: str = ""
    conversation: Any = None                       # chatbots.Conversation | None
    conversation_history: List[Dict] = field(default_factory=list)
    tool_config: Dict[str, Any] = field(default_factory=dict)
    # Channel the agent is answering on ("widget" | "messenger" | "instagram" |
    # "dashboard" | …). Only the website widget can render the inline lead form;
    # other channels collect details conversationally.
    channel: str = "widget"

    # ── side-effects collected during the run (read by the service) ──────────
    sources: List[Dict] = field(default_factory=list)   # RAG citations
    lead: Any = None                                     # LeadCapture instance
    handoff: bool = False                                # generic handoff flag
    # Abstract, channel-agnostic lead-capture request recorded by capture_lead.
    # A ChannelAdapter (apps.chatbots.channels) renders it into the concrete UX
    # (widget form, Messenger quick replies, …) after the tool loop.
    lead_request: Any = None
    # Abstract meeting-slot request recorded by book_meeting. Rendered by the
    # ChannelAdapter after the loop (widget → inline slot picker); conversational
    # channels never set it — they offer slots in the reply text instead.
    meeting_request: Any = None
    # Abstract catalog-cards request recorded by suggest_from_catalog when it
    # has items to show. Rendered by the ChannelAdapter after the loop
    # (widget → inline card carousel); conversational channels present the
    # items in the reply text instead.
    catalog_request: Any = None
    events: List[Dict] = field(default_factory=list)     # misc audit events
    # Retrieval summaries collected from every knowledge-base call in this turn
    # (preload + any explicit tool searches). The service takes the strongest
    # signal across these to populate Message.metadata.retrieval — see
    # "Routing Observability" §2.2.
    retrieval_signals: List[Dict] = field(default_factory=list)


class Tool:
    """
    Base class for all chatbot tools.

    Subclasses MUST set `key`, `name`, `description`, `parameters` and implement
    `execute`. `parameters` is a JSON Schema object describing the tool's
    arguments exactly as OpenAI function-calling expects.
    """

    key: str = ""                 # stable machine id, stored in enabled_tools
    name: str = ""                # function name exposed to the LLM
    description: str = ""         # tells the model WHEN to call this
    parameters: Dict[str, Any] = {"type": "object", "properties": {}}

    # If True, the tool needs per-bot settings in tool_config[key] to work
    # (shown with the 🔧 "configure" icon in the UI).
    requires_config: bool = False

    # ChannelConnection.platform this tool depends on (e.g. "google_calendar"),
    # or None. Surfaced in the catalog so the Skills UI can render a
    # "Connect …" hint next to the toggle.
    requires_connection: Optional[str] = None

    # Human-facing catalog overrides for the Skills tab. When unset, the
    # catalog falls back to the LLM-facing `name` / `description`.
    ui_name: str = ""
    ui_description: str = ""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    # -- LLM-facing schema ----------------------------------------------------
    def openai_schema(self) -> Dict[str, Any]:
        """Return the tool definition in OpenAI tools=[] format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def is_configured(self) -> bool:
        """Whether this tool has what it needs to run. Override if needed."""
        return True if not self.requires_config else bool(self.config)

    # -- execution ------------------------------------------------------------
    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        """
        Run the tool. `args` is the JSON the model produced (already parsed and
        validated against `parameters` by the caller). Return a JSON-serialisable
        dict — this is fed back to the model as the tool result.

        Record any side-effects (citations, lead, handoff) on `ctx`.
        """
        raise NotImplementedError
