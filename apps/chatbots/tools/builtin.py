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
            "notes": {
                "type": "string",
                "description": "Short summary of what the lead is interested in.",
            },
        },
        "required": [],
    }

    # Fields that must be collected before a lead is saved on conversational
    # channels. The widget enforces required fields in its own inline form.
    DEFAULT_REQUIRED = ("email", "phone")

    def _required_fields(self):
        cfg = self.config or {}
        req = cfg.get("required_fields")
        if isinstance(req, (list, tuple)) and req:
            return [str(f) for f in req]
        return list(self.DEFAULT_REQUIRED)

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
            ctx.lead_request = {"required": required, "missing": list(required), "have": {}, "config": cfg}
            return {"form_shown": True, "note": adapter.lead_prompt_note(list(required))}

        # ── Conversational channels: accumulate the fields the visitor gives
        # across turns; only save once everything required is present, letting the
        # adapter word the prompt for whatever is still missing.
        partial = dict(meta.get("lead_partial") or {})
        partial.update(new_data)
        missing = [f for f in required if not partial.get(f)]

        if adapter.collection_mode == "conversational" and missing:
            await _persist_meta(conv, {"lead_partial": partial})
            ctx.lead_request = {"required": required, "missing": missing, "have": partial, "config": cfg}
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
                async with httpx.AsyncClient(timeout=8) as client:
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
