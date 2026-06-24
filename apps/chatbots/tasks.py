# apps/chatbots/tasks.py
#
# Lifecycle background tasks for chatbots — currently the retention purge
# that permanently removes bots left in the trash past the retention window.

from __future__ import annotations

import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone


# ----------------------------------------------------------------------
# Routing-log enqueue helper
# ----------------------------------------------------------------------
#
# Shared by every assistant-message save site (Celery widget reply, dashboard
# chat view, WebSocket consumer). Hides three subtleties:
#   1) Defer enqueue until the assistant Message is committed — otherwise the
#      task may run before the row is visible and fail to look it up.
#   2) Swallow broker failures. If RabbitMQ is down, chat must still work; we
#      lose one observability row, not a customer reply.
#   3) Coerce the message_id to str so it's JSON-safe (UUIDs aren't).
def _enqueue_routing_log(message_id, perf):
    def _fire():
        try:
            from apps.chatbots.tasks import log_routing_decision
            log_routing_decision.delay(str(message_id), perf or {})
        except Exception:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "Could not enqueue log_routing_decision for %s — observability skipped.",
                message_id, exc_info=True,
            )

    try:
        transaction.on_commit(_fire)
    except Exception:
        # We may be outside a transaction (rare) — fire immediately.
        _fire()

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# HELPERS
# ----------------------------------------------------------------------

def _delete_document_blobs(chatbot) -> int:
    """
    Delete the stored file for every Document under this bot's knowledge
    sources.

    The DB rows cascade away when the Chatbot is deleted, but the files on
    disk / object storage do NOT — they must be removed explicitly or they
    leak. Never raises: a missing or locked blob must not block the purge.
    Returns the count of blobs removed.
    """
    from apps.knowledgebase.models import Document

    removed = 0
    docs = Document.objects.filter(
        knowledge_source__chatbot=chatbot
    ).only("pk", "file")
    for doc in docs:
        try:
            if doc.file:
                doc.file.delete(save=False)
                removed += 1
        except Exception:
            logger.exception("Failed to delete file blob for doc %s", doc.pk)
    return removed


@transaction.atomic
def hard_delete_chatbot(chatbot) -> dict:
    """
    Permanently delete a chatbot and everything derived from it.

    Order matters: blobs first (no DB cascade covers stored files), then the
    Chatbot row — whose CASCADE foreign keys remove KnowledgeSource →
    WebsiteCrawl → CrawledPage → Embedding, plus Conversation → Message. The
    pgvector embeddings live in the same Postgres rows, so the cascade frees
    the vectors too. Wrapped in a single transaction so a bot is either fully
    gone or untouched.
    """
    bot_id = str(chatbot.id)
    blobs = _delete_document_blobs(chatbot)
    chatbot.delete()
    logger.info("Hard-deleted chatbot %s (%d doc blob(s) removed)", bot_id, blobs)
    return {"chatbot_id": bot_id, "blobs_removed": blobs}


# ----------------------------------------------------------------------
# RETENTION PURGE
# ----------------------------------------------------------------------

@shared_task
def purge_soft_deleted_chatbots(older_than_days: int | None = None) -> dict:
    """
    Permanently remove chatbots that have sat in the trash past the retention
    window. Scheduled daily from Celery beat; idempotent and re-runnable.

    Retention defaults to ``settings.SOFT_DELETE_RETENTION_DAYS`` (30). Pass an
    explicit value for ad-hoc runs or tests.

    Each bot is deleted in its own transaction (via ``hard_delete_chatbot``),
    so one failure never rolls back the rest of the batch.
    """
    from apps.chatbots.models import Chatbot

    days = (
        older_than_days
        if older_than_days is not None
        else getattr(settings, "SOFT_DELETE_RETENTION_DAYS", 30)
    )
    cutoff = timezone.now() - timedelta(days=days)

    # deleted_at can be NULL on legacy rows soft-deleted before the field was
    # populated — skip those; we can't age something with no timestamp.
    stale = Chatbot.objects.filter(
        is_deleted=True,
        deleted_at__isnull=False,
        deleted_at__lt=cutoff,
    )

    purged = 0
    for bot in stale.iterator():
        try:
            hard_delete_chatbot(bot)
            purged += 1
        except Exception:
            logger.exception("Failed to purge soft-deleted chatbot %s", bot.id)

    logger.info(
        "[Retention] Purged %d chatbot(s) deleted before %s (>%dd).",
        purged, cutoff.isoformat(), days,
    )
    return {"purged": purged, "cutoff": cutoff.isoformat(), "retention_days": days}


# ======================================================================
# WIDGET AI REPLY — runs the OpenAI round-trip OFF the web request.
#
# The public widget endpoint persists the visitor's message, then enqueues
# this task and returns immediately (202 + task_id). A web worker is therefore
# never blocked on the OpenAI call; concurrency scales with Celery workers.
# The widget polls /reply-status/?task_id=… until the result is ready.
#
# `_build_widget_reply` holds the actual generation logic so it can also be
# called inline as a fallback if the broker is unavailable.
# ======================================================================

def _build_widget_reply(conversation_id, user_msg_id, user_message, is_new_conversation, task_id=None):
    """
    Generate + persist the assistant reply for one widget turn. Returns a
    JSON-serializable dict the status endpoint relays to the widget. Mirrors the
    logic that previously ran inline in widget_send_message.

    When `task_id` is set (the Celery path), the growing answer is published to
    Redis under `widget_stream:<task_id>` as it generates, so the reply-status
    poll can stream a live typing effect to the widget. Best-effort: a relay
    failure never affects the final persisted reply.
    """
    from asgiref.sync import async_to_sync
    from apps.chatbots.models import Conversation, Message
    from apps.chatbots.services.chatbot_service import ChatbotService
    from apps.billing.services.gates_service import increment_conversation_count

    conv = (
        Conversation.objects
        .select_related("chatbot", "chatbot__avatar", "chatbot__user")
        .get(id=conversation_id)
    )
    chatbot = conv.chatbot

    # ── Live token relay ────────────────────────────────────────────
    # On the Celery path we publish the growing answer to Redis so the
    # reply-status poll can stream it to the widget. Throttling already
    # happens upstream in generate_response; here we just write. Wrapped so
    # a cache outage can never break generation.
    on_delta = None
    if task_id:
        from django.core.cache import cache as _cache

        def on_delta(text_so_far):
            try:
                _cache.set(f"widget_stream:{task_id}", text_so_far, timeout=180)
            except Exception:
                pass

    citations = []
    quick_replies = []
    response_text = None
    flow_reply = None
    # Retrieval signal from the RAG pipeline — persisted on Message.metadata so
    # the router and observability layer can read it. Empty for flow-engine
    # replies (no RAG ran). See "Routing Observability" §2.2.
    retrieval = None
    # Perf payload — tokens / cost / latency / selected_model. Threaded through
    # to log_routing_decision so the task doesn't recompute anything. Empty for
    # flow-engine replies (no LLM call).
    perf = None

    # ── 1. Flow engine ──────────────────────────────────────────────
    try:
        from apps.flows.services.flow_engine import FlowEngine
        flow_reply = async_to_sync(FlowEngine.process)(chatbot, conv, user_message)
        if flow_reply is not None:
            quick_replies = flow_reply.get("quick_replies", [])
            if flow_reply.get("use_rag"):
                response_text = None   # ai_response node → fall through to RAG
            else:
                response_text = flow_reply.get("text", "")
    except Exception:
        logger.exception("Flow engine error for chatbot %s", chatbot.id)
        flow_reply = None

    # ── 2. RAG (when flow returns nothing OR an ai_response node) ────
    if response_text is None:
        try:
            history_messages = conv.messages.exclude(id=user_msg_id).order_by("created_at")
            conversation_history = [
                {"role": m.role, "content": m.content} for m in history_messages
            ]
            response_data = async_to_sync(ChatbotService.generate_response)(
                chatbot=chatbot,
                user_message=user_message,
                conversation_history=conversation_history,
                conversation=conv,
                on_delta=on_delta,
            )
            response_text = response_data["answer"]
            citations = response_data["sources"]
            retrieval = response_data.get("retrieval")
            perf = response_data.get("perf")
            if response_data.get("handoff"):
                conv.flag_for_human()

            if flow_reply and flow_reply.get("use_rag") and flow_reply.get("variable"):
                try:
                    from apps.flows.models import FlowSession
                    fs = FlowSession.objects.filter(conversation=conv).first()
                    if fs:
                        cd = dict(fs.collected_data)
                        cd[flow_reply["variable"]] = response_text
                        fs.collected_data = cd
                        fs.save(update_fields=["collected_data", "updated_at"])
                except Exception:
                    pass
        except Exception:
            logger.exception("Widget RAG error for chatbot %s", chatbot.id)
            response_text = "I'm sorry, I encountered an error. Please try again."
            citations = []

    # ── Persist assistant message + meter + timestamps ──────────────
    # Stamp the model/tier that produced this turn onto the message itself so
    # the chat-log view can show it reliably, even if the async RoutingDecision
    # write is delayed or dropped. Flow-only replies have no perf → no model.
    msg_metadata = {}
    if retrieval:
        msg_metadata["retrieval"] = retrieval
    if perf and perf.get("selected_model"):
        msg_metadata["model"] = perf["selected_model"]
    assistant_message = Message.objects.create(
        conversation=conv,
        role=Message.ROLE_ASSISTANT,
        content=response_text,
        cited_sources=citations,
        metadata=msg_metadata,
    )

    # ── Log routing decision (async, after commit) ───────────────────────
    # Only when an LLM call actually ran (perf populated). Flow-only replies
    # are not a routing decision and would carry empty fields anyway.
    if perf:
        _enqueue_routing_log(assistant_message.id, perf)

    try:
        increment_conversation_count(chatbot.user, is_new_conversation=is_new_conversation)
    except Exception as meter_exc:
        logger.warning("Failed to increment usage for owner %s: %s", chatbot.user_id, meter_exc)

    conv.last_message_at = timezone.now()
    conv.save(update_fields=["last_message_at", "updated_at"])
    chatbot.last_used_at = timezone.now()
    chatbot.save(update_fields=["last_used_at"])

    avatar_data = {"url": chatbot.avatar.image_url} if chatbot.avatar else None

    return {
        "success": True,
        "response": response_text,
        "citations": citations,
        "conversation_id": str(conv.id),
        "message_id": str(assistant_message.id),
        "avatar": avatar_data,
        "quick_replies": quick_replies,
    }


@shared_task(name="apps.chatbots.tasks.generate_widget_reply", bind=True, max_retries=0)
def generate_widget_reply(self, conversation_id, user_msg_id, user_message, is_new_conversation):
    """Celery entrypoint — thin wrapper around _build_widget_reply.

    Passes the task id so the builder can publish partial text to Redis under
    `widget_stream:<task_id>`, which the reply-status poll relays to the widget
    for a live typing effect.
    """
    return _build_widget_reply(
        conversation_id, user_msg_id, user_message, is_new_conversation,
        task_id=self.request.id,
    )


# ======================================================================
# RoutingDecision logger — async, never blocking
# ======================================================================
#
# Fired from every assistant-message save site via transaction.on_commit so
# the row is only written if the Message itself committed. The task reads
# Message.metadata.retrieval (already populated upstream) plus a small perf
# payload threaded through from ChatbotService.generate_response, then writes
# one RoutingDecision row.
#
# IMPORTANT: this task must never raise into a request. Observability is not
# allowed to break chat — we log + swallow everything.
@shared_task(name="apps.chatbots.tasks.log_routing_decision", max_retries=0, ignore_result=True)
def log_routing_decision(message_id, perf):
    """Write one RoutingDecision for the given assistant Message.

    `perf` is a small dict from ChatbotService.generate_response:
        {selected_model, input_tokens, output_tokens, cost_usd, latency_ms}
    The retrieval signal is read off Message.metadata.retrieval directly so
    the request path doesn't need to forward two payloads.
    """
    try:
        from apps.chatbots.models import Message, AIModel, RoutingDecision

        msg = (
            Message.objects
            .select_related("conversation", "conversation__chatbot")
            .filter(id=message_id)
            .first()
        )
        if msg is None:
            logger.warning("log_routing_decision: message %s not found", message_id)
            return
        if hasattr(msg, "routing_decision") and msg.routing_decision_id is not None:
            # Idempotent — never write a second decision for the same message
            # (e.g. if save_message ran twice or a retry fired).
            return

        retrieval = (msg.metadata or {}).get("retrieval") or {}
        perf = perf or {}

        selected_model = (perf.get("selected_model") or "")[:64]

        # Resolve tier from AIModel.quality_tier — single source of truth on
        # the new ladder (architecture doc §2 / §4.1). Falls back to min_tier
        # only if quality_tier somehow isn't populated (e.g. a model row added
        # outside the seed); never errors open.
        selected_tier = ""
        # Default to "estimated" — if we can't resolve the model row (model
        # retired/renamed), we can't claim its price is confirmed.
        cost_estimated = True
        if selected_model:
            ai = AIModel.objects.filter(api_id=selected_model).only(
                "quality_tier", "min_tier", "cost_verified",
            ).first()
            if ai is not None:
                selected_tier = (ai.quality_tier or ai.min_tier or "")
                cost_estimated = not ai.cost_verified

        conv = msg.conversation
        RoutingDecision.objects.create(
            chatbot=conv.chatbot,
            conversation=conv,
            message=msg,
            similarity_score=retrieval.get("top_similarity"),
            chunk_ids=retrieval.get("chunk_ids") or [],
            retrieval_source=retrieval.get("retrieval_source") or "none",
            selected_tier=selected_tier,
            selected_model=selected_model,
            latency_ms=int(perf.get("latency_ms") or 0),
            input_tokens=int(perf.get("input_tokens") or 0),
            output_tokens=int(perf.get("output_tokens") or 0),
            cost_usd=perf.get("cost_usd") or 0,
            cost_estimated=cost_estimated,
        )
    except Exception:
        logger.exception("log_routing_decision failed for message %s", message_id)
