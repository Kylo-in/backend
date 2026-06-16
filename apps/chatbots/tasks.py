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

def _build_widget_reply(conversation_id, user_msg_id, user_message, is_new_conversation):
    """
    Generate + persist the assistant reply for one widget turn. Returns a
    JSON-serializable dict the status endpoint relays to the widget. Mirrors the
    logic that previously ran inline in widget_send_message.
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

    citations = []
    quick_replies = []
    response_text = None
    flow_reply = None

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
            )
            response_text = response_data["answer"]
            citations = response_data["sources"]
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
    assistant_message = Message.objects.create(
        conversation=conv,
        role=Message.ROLE_ASSISTANT,
        content=response_text,
        cited_sources=citations,
    )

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


@shared_task(name="apps.chatbots.tasks.generate_widget_reply", max_retries=0)
def generate_widget_reply(conversation_id, user_msg_id, user_message, is_new_conversation):
    """Celery entrypoint — thin wrapper around _build_widget_reply."""
    return _build_widget_reply(conversation_id, user_msg_id, user_message, is_new_conversation)
