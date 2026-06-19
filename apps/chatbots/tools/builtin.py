# apps/chatbots/tools/builtin.py
"""
Built-in tools shipped with Kylo. Each maps to a "Skill" toggle in the UI.

Capability sets (templates just preset which of these are enabled):
  FAQ              -> [knowledge_search]
  Lead generation  -> [knowledge_search, capture_lead]
  Ecommerce        -> [knowledge_search, lookup_order, recommend_products]
  + transfer_to_human is useful on almost any bot.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict

import httpx
from asgiref.sync import sync_to_async

from .base import Tool, ToolContext

logger = logging.getLogger(__name__)


class KnowledgeSearchTool(Tool):
    """RAG over the chatbot's own knowledge source. The bridge to Knowledge."""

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

        # Bot ↔ KnowledgeSource is now FK (one bot → many sources). Search
        # spans every attached source.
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
        "Save the visitor's contact details as a lead. Call this once you have "
        "collected at least an email or phone number from a user who is "
        "interested, wants a follow-up, a demo, a quote, or to be contacted."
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

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        from apps.flows.models import LeadCapture

        data = {k: v for k, v in args.items() if v}
        if not (data.get("email") or data.get("phone")):
            return {"saved": False, "reason": "need_email_or_phone"}

        @sync_to_async
        def _save():
            return LeadCapture.objects.create(
                chatbot=ctx.chatbot,
                conversation=ctx.conversation,
                data=data,
            )

        try:
            lead = await _save()
            ctx.lead = lead
        except Exception as e:
            logger.exception("capture_lead failed: %s", e)
            return {"saved": False, "reason": "error"}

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


class TransferToHumanTool(Tool):
    """Signal that the conversation should be handed to a human agent."""

    key = "transfer_to_human"
    name = "transfer_to_human"
    description = (
        "Hand the conversation to a human agent. Call this when the user "
        "explicitly asks for a person, is frustrated, or asks something you "
        "cannot resolve with the available tools and knowledge."
    )
    parameters = {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "Brief reason for the handoff (shown to the agent).",
            }
        },
        "required": [],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        ctx.handoff = True
        ctx.events.append({"type": "handoff", "reason": args.get("reason", "")})
        return {
            "transferred": True,
            "message": "A team member will join this conversation shortly.",
        }


class LookupOrderTool(Tool):
    """
    Fetch live order status from an external endpoint configured per-bot.

    tool_config["lookup_order"] = {"endpoint": "https://.../orders/{order_id}",
                                   "api_key": "..."}  # optional bearer
    NOTE: never let the model touch the DB directly — this calls a controlled,
    parameterised endpoint the bot owner configures.
    """

    key = "lookup_order"
    name = "lookup_order"
    description = (
        "Look up the live status of a customer's order by order ID or email. "
        "Use for questions about order status, shipping, tracking, or delivery."
    )
    requires_config = True
    parameters = {
        "type": "object",
        "properties": {
            "order_id": {"type": "string", "description": "The order number/ID."},
            "email": {"type": "string", "description": "Email the order was placed with."},
        },
        "required": [],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        endpoint = (self.config or {}).get("endpoint")
        if not endpoint:
            return {"error": "order_lookup_not_configured"}

        order_id = (args.get("order_id") or "").strip()
        email = (args.get("email") or "").strip()
        if not (order_id or email):
            return {"error": "need_order_id_or_email"}

        url = endpoint.replace("{order_id}", order_id)
        headers = {}
        if self.config.get("api_key"):
            headers["Authorization"] = f"Bearer {self.config['api_key']}"
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.get(
                    url,
                    params={"email": email} if email else None,
                    headers=headers,
                )
                resp.raise_for_status()
                return {"order": resp.json()}
        except Exception as e:
            logger.warning("lookup_order failed: %s", e)
            return {"error": "lookup_failed"}


class RecommendProductsTool(Tool):
    """
    Suggest products from the bot owner's catalog.

    tool_config["recommend_products"] = {"endpoint": "https://.../search", "api_key": "..."}
    The endpoint should accept a query and return a list of products.
    """

    key = "recommend_products"
    name = "recommend_products"
    description = (
        "Search the product catalog and recommend products that match the "
        "customer's needs. Use when the user is shopping or asks what to buy."
    )
    requires_config = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What the customer is looking for (category, need, budget).",
            },
            "limit": {"type": "integer", "description": "Max products to return.", "default": 3},
        },
        "required": ["query"],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
        endpoint = (self.config or {}).get("endpoint")
        if not endpoint:
            return {"error": "catalog_not_configured"}
        headers = {}
        if self.config.get("api_key"):
            headers["Authorization"] = f"Bearer {self.config['api_key']}"
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.get(
                    endpoint,
                    params={"q": args.get("query", ""), "limit": args.get("limit", 3)},
                    headers=headers,
                )
                resp.raise_for_status()
                return {"products": resp.json()}
        except Exception as e:
            logger.warning("recommend_products failed: %s", e)
            return {"error": "catalog_lookup_failed"}
