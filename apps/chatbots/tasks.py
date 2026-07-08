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


# ----------------------------------------------------------------------
# Meta (Messenger + Instagram) inbound processing
# ----------------------------------------------------------------------
@shared_task(bind=True, max_retries=2, default_retry_delay=5)
def process_meta_event(self, payload):
    """
    Process a Meta webhook payload: for each inbound text message, run the
    linked agent and reply via the Send API. Enqueued by the webhook so the HTTP
    handler can ack within Meta's 5-second window.
    """
    log = logging.getLogger(__name__)
    from asgiref.sync import async_to_sync
    from django.core.cache import cache
    from django.core.exceptions import PermissionDenied
    from django.db import close_old_connections

    from apps.chatbots.models import ChannelConnection, Conversation, Message
    from apps.chatbots.services.chatbot_service import ChatbotService
    from apps.chatbots.services.meta_client import (
        iter_message_events, send_text, get_user_profile,
        send_whatsapp_text, whatsapp_mark_read,
    )
    from apps.billing.services.gates_service import (
        check_message_limit, increment_conversation_count,
    )

    for ev in iter_message_events(payload or {}):
        # Ignore echoes (our own sent messages) and non-text events.
        if ev["is_echo"] or not ev["text"] or not ev["sender_id"] or not ev["recipient_id"]:
            continue

        # Dedupe Meta re-deliveries by message id (Redis-backed, 1h window).
        mid = ev["mid"]
        if mid and not cache.add(f"meta_mid:{mid}", 1, 3600):
            continue

        # Route to the connected bot. Belt-and-suspenders: exclude soft-deleted
        # or deactivated bots so a deleted agent never replies on Meta even if a
        # stale connection lingers (delete also flips connections to DISABLED).
        conn = (
            ChannelConnection.objects
            .filter(platform=ev["platform"], external_id=ev["recipient_id"],
                    status=ChannelConnection.STATUS_CONNECTED,
                    chatbot__is_deleted=False, chatbot__is_active=True)
            .select_related("chatbot", "chatbot__user")
            .first()
        )
        if not conn:
            log.info("Meta event for unconnected %s id=%s — skipped", ev["platform"], ev["recipient_id"])
            continue

        chatbot = conn.chatbot
        owner = chatbot.user

        # Owner subscription / conversation quota (the owner pays, like the widget).
        try:
            check_message_limit(owner)
        except PermissionDenied:
            log.info("Meta: owner over quota — not replying (chatbot %s)", chatbot.id)
            continue

        # One conversation per (channel, sender).
        session = f"{ev['platform']}:{ev['sender_id']}"
        source = {
            "instagram": Conversation.SOURCE_INSTAGRAM,
            "whatsapp": Conversation.SOURCE_WHATSAPP,
        }.get(ev["platform"], Conversation.SOURCE_MESSENGER)
        conv, created = Conversation.objects.get_or_create(
            chatbot=chatbot, session_id=session,
            defaults={"source": source, "title": f"{ev['platform']} · {ev['sender_id'][:8]}"},
        )

        Message.objects.create(conversation=conv, role=Message.ROLE_USER, content=ev["text"])

        # Enrich the visitor on first contact. FB/IG: fetch name + photo from the
        # profile API. WhatsApp: the webhook itself carries the profile name AND
        # the sender's verified phone number (their wa_id) — seed both, so on
        # WhatsApp the bot never has to ask for a phone number at all. Best-effort:
        # a profile miss never blocks the reply, and we seed (not overwrite).
        vmeta = conv.visitor_metadata or {}
        if ev["platform"] == "whatsapp":
            partial = dict(vmeta.get("lead_partial") or {})
            wa_phone = f"+{ev['sender_id']}" if not ev["sender_id"].startswith("+") else ev["sender_id"]
            needs_save = False
            if not partial.get("phone"):
                partial["phone"] = wa_phone
                needs_save = True
            profile_name = (ev.get("profile_name") or "").strip()
            if profile_name and not vmeta.get("name"):
                vmeta = dict(vmeta)
                vmeta["name"] = profile_name
                partial.setdefault("name", profile_name)
                conv.title = profile_name
                needs_save = True
            if needs_save:
                vmeta = dict(vmeta)
                vmeta["phone"] = wa_phone
                vmeta["lead_partial"] = partial
                conv.visitor_metadata = vmeta
                try:
                    conv.save(update_fields=["visitor_metadata", "title", "updated_at"])
                except Exception:
                    log.warning("WhatsApp: could not save profile enrichment", exc_info=True)
            # Blue-tick the inbound message (best-effort UX nicety).
            if ev["mid"]:
                whatsapp_mark_read(conn.access_token, ev["recipient_id"], ev["mid"])
        elif not vmeta.get("name"):
            try:
                profile = get_user_profile(conn.access_token, ev["sender_id"], ev["platform"])
            except Exception:
                profile = {}
            if profile.get("name"):
                vmeta = dict(vmeta)
                vmeta["name"] = profile["name"]
                if profile.get("profile_pic"):
                    vmeta["profile_pic"] = profile["profile_pic"]
                if profile.get("username"):
                    vmeta["username"] = profile["username"]
                partial = dict(vmeta.get("lead_partial") or {})
                partial.setdefault("name", profile["name"])
                vmeta["lead_partial"] = partial
                conv.visitor_metadata = vmeta
                conv.title = profile["name"]
                try:
                    conv.save(update_fields=["visitor_metadata", "title", "updated_at"])
                except Exception:
                    log.warning("Meta: could not save profile enrichment", exc_info=True)

        history = list(conv.messages.order_by("created_at").values("role", "content"))[-10:]
        quick_replies = None
        catalog_cards = None
        try:
            data = async_to_sync(ChatbotService.generate_response)(
                chatbot=chatbot, user_message=ev["text"],
                conversation_history=history, conversation=conv,
            )
            answer = (data or {}).get("answer") or "Sorry, I couldn't process that — please try again."
            # Messenger one-tap email/phone buttons (capture_lead) or text
            # quick replies (suggest_from_catalog narrowing options).
            quick_replies = (data or {}).get("quick_replies")
            # Catalog matches → generic-template carousel after the text reply.
            catalog_cards = (data or {}).get("catalog_cards")
        except Exception as e:
            log.exception("Meta: generation failed: %s", e)
            answer = "Sorry, something went wrong. Please try again."

        # async_to_sync above can leave this thread's DB connection closed
        # (Django's async bridge; the local pgvector/Postgres issue can also
        # drop it). Refresh before any further ORM so the save doesn't hit
        # "connection already closed".
        close_old_connections()

        # Persist the assistant turn — best-effort. Delivery must not depend on
        # the write succeeding, so a transient DB hiccup never swallows the reply.
        try:
            Message.objects.create(conversation=conv, role=Message.ROLE_ASSISTANT, content=answer)
            increment_conversation_count(owner, is_new_conversation=created)
        except Exception:
            log.exception("Meta: failed to persist assistant reply (delivering anyway)")

        # Always deliver the reply via the Send API (with quick replies if set).
        if ev["platform"] == "whatsapp":
            send_whatsapp_text(conn.access_token, ev["recipient_id"], ev["sender_id"], answer)
        else:
            send_text(conn.access_token, ev["sender_id"], answer, quick_replies=quick_replies)
            # Catalog matches ride along as a generic-template carousel
            # (Messenger renders it natively; best-effort, never blocks).
            if catalog_cards and catalog_cards.get("items"):
                from apps.chatbots.services.meta_client import (
                    catalog_elements, send_generic_template,
                )
                els = catalog_elements(
                    catalog_cards["items"],
                    catalog_cards.get("link_label") or "View details",
                )
                if els:
                    send_generic_template(conn.access_token, ev["sender_id"], els)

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
    # Library refactor: sources are ACCOUNT-owned and survive bot deletion
    # (KnowledgeSource.chatbot is now SET_NULL; bots merely attach sources).
    # Deleting a bot therefore must NOT purge document files — they remain
    # served by the Library and possibly by other attached bots. File blobs
    # are deleted in exactly one place now: KnowledgeSourceDetailView.
    # perform_destroy (library-level source deletion).
    return 0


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
    # Inline lead form the agent asked the widget to render (capture_lead on the
    # widget channel). Forwarded so the poll/REST fallback shows it too — not
    # only the WebSocket path.
    lead_form = None
    # Inline meeting slot picker (book_meeting on the widget) — same forwarding.
    slot_picker = None
    # Inline catalog card carousel (suggest_from_catalog) — same forwarding.
    catalog_cards = None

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
                # Empty flow node with nothing to show → the visitor would get
                # a blank bubble. Fall through to RAG instead.
                if not str(response_text or "").strip() and not quick_replies:
                    response_text = None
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
            lead_form = response_data.get("lead_form")
            slot_picker = response_data.get("slot_picker")
            catalog_cards = response_data.get("catalog_cards")
            # AI tools can suggest chips too (e.g. catalog narrowing options).
            quick_replies = response_data.get("quick_replies") or quick_replies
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
    if catalog_cards:
        msg_metadata["catalog_cards"] = catalog_cards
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
        "lead_form": lead_form,
        "slot_picker": slot_picker,
        "catalog_cards": catalog_cards,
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
