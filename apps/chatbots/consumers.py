# apps/chatbots/consumers.py
import json
import uuid
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from asgiref.sync import sync_to_async
from django.utils import timezone
from django.core.exceptions import PermissionDenied
from .models import Chatbot, Conversation, Message
import logging

# Imported at module level (not inside the message handler) so the heavy
# transitive deps — openai, tiktoken, numpy, pgvector — load at startup
# instead of on the visitor's first message. See ChatbotsConfig.ready().
from apps.flows.services.flow_engine import FlowEngine
from apps.chatbots.services.chatbot_service import ChatbotService

logger = logging.getLogger(__name__)


class WidgetChatConsumer(AsyncWebsocketConsumer):
    """WebSocket consumer for real-time widget chat with avatar support."""
    
    async def connect(self):
        """Called when WebSocket connection is established."""
        self.token = self.scope['url_route']['kwargs']['token']
        self.conversation_id = None
        self.session_id = None

        # ✔️ Get chatbot with avatar
        chatbot = await self.get_chatbot()
        if not chatbot:
            await self.close(code=4004)   # 4004 = chatbot not found / disabled
            return

        self.chatbot = chatbot

        # ✔️ Zero-leakage gate: reject connection if owner's subscription is blocking
        subscription_error = await self.check_owner_subscription()
        if subscription_error:
            # Accept briefly so the client can receive the error frame, then close
            await self.accept()
            await self.send(text_data=json.dumps({
                'type': 'subscription_error',
                'code': 'trial_expired',
                'message': subscription_error,
            }))
            await self.close(code=4002)   # 4002 = subscription required
            return

        # ✔️ Get avatar data
        self.avatar_data = await self.get_avatar_data()

        await self.accept()

        # Check for active flow initial message BEFORE sending config
        # so we can override the widget's welcome_message with the flow's opener.
        flow_initial = None
        try:
            flow_initial = await FlowEngine.get_initial_message(self.chatbot)
        except Exception as e:
            logger.warning(f"Could not get flow initial message: {e}")

        # ✔️ Send initial configuration.
        # When a flow is active, pass its first-node text as welcome_message so the
        # widget shows the flow opener instead of the embed-config welcome text.
        config_payload = {
            'type': 'config',
            'chatbot_name': self.chatbot.name,
            'avatar': self.avatar_data,
        }
        if flow_initial:
            config_payload['welcome_message']      = flow_initial['text']
            config_payload['welcome_quick_replies'] = flow_initial.get('quick_replies', [])

        await self.send(text_data=json.dumps(config_payload))
    
    async def disconnect(self, close_code):
        """Called when WebSocket connection is closed."""
        return

    @database_sync_to_async
    def get_conversation_history(self, conversation):
        """Get conversation history for context."""
        messages = list(
            conversation.messages.all()
            .order_by("created_at")
            .values("role", "content")
        )
        return messages

    async def receive(self, text_data):
        """Called when client sends a message through WebSocket."""
        try:
            data = json.loads(text_data)
            message_type = data.get('type')
            
            if message_type == 'message':
                await self.handle_message(data)
            elif message_type == 'resume':
                await self.handle_resume(data)
            elif message_type == 'ping':
                # Warm-up ping the widget sends right after connect — ack it so
                # the client knows the consumer (and its heavy imports) are live.
                await self.send(text_data=json.dumps({'type': 'pong'}))

        except Exception as e:
            await self.send(text_data=json.dumps({
                'type': 'error',
                'message': str(e)
            }))
    
    async def handle_message(self, data):
        """
        Handle incoming chat message from user.
        Priority: Flow Engine → RAG fallback.
        Includes avatar in response for consistent display.
        """
        user_message = data.get('content', '').strip()
        if not user_message:
            return

        # ✔️ Per-message gate: catches mid-session expiry (e.g. trial ran out while chatting)
        subscription_error = await self.check_owner_subscription()
        if subscription_error:
            await self.send(text_data=json.dumps({
                'type': 'subscription_error',
                'code': 'trial_expired',
                'message': subscription_error,
            }))
            await self.close(code=4002)
            return

        # ── Abuse + cost guards ──────────────────────────────────────────────
        # The WebSocket transport must enforce the SAME per-IP / per-token /
        # per-day caps and message-length cap as the REST widget endpoint
        # (widget_send_message). Without this, a socket loop on
        # ws/widget/<token>/ bypasses every Redis guard and drains the owner's
        # OpenAI budget — exactly what the daily ceiling exists to prevent.
        rate = await self._check_widget_rate(len(user_message))
        if not rate.allowed:
            await self.send(text_data=json.dumps({
                'type':        'rate_limited',
                'message':     rate.reason,
                'retry_after': rate.retry_after,
            }))
            return

        # Get or create conversation. `is_new_conversation` drives the
        # per-conversation usage increment further down.
        conversation, is_new_conversation = await self.get_or_create_conversation(data)

        # Save user message
        await self.save_message(conversation, Message.ROLE_USER, user_message)

        citations     = []
        quick_replies = []
        flow_reply    = None
        # Retrieval signal — only populated when RAG runs (flow replies skip it).
        retrieval     = None
        # Perf payload for the async routing-decision logger. None for flow
        # replies (no LLM call).
        perf          = None
        # Optional inline lead form the agent asked the widget to render.
        lead_form     = None
        # Optional inline meeting slot picker (book_meeting on the widget).
        slot_picker   = None
        # Optional inline catalog card carousel (suggest_from_catalog).
        catalog_cards = None

        # ── 1. Try Flow Engine first ───────────────────────────────────────
        try:
            flow_reply = await FlowEngine.process(self.chatbot, conversation, user_message)
        except Exception as e:
            logger.error(f"Flow engine error: {e}")
            flow_reply = None

        # A flow reply is only usable directly when it is NOT an ai_response
        # node (use_rag) and actually has something to show. An ai_response
        # node or an empty text node must fall through to RAG — otherwise the
        # visitor gets a blank bubble (and a blank message persisted). This
        # mirrors the REST path in tasks._build_widget_reply.
        use_flow_text = (
            flow_reply is not None
            and not flow_reply.get("use_rag")
            and (str(flow_reply.get("text") or "").strip()
                 or flow_reply.get("quick_replies"))
        )
        if flow_reply is not None:
            quick_replies = flow_reply.get("quick_replies", [])

        if use_flow_text:
            response_text = flow_reply.get("text", "")
        else:
            # ── 2. Fall back to RAG (streamed token-by-token) ──────────────
            # Tell the widget to turn its typing indicator into a live streaming
            # bubble, then relay tokens as they generate (message_delta frames).
            await self.send(text_data=json.dumps({
                'type':            'message_start',
                'conversation_id': str(conversation.id),
            }))
            try:
                history_messages = await self.get_conversation_history(conversation)

                response_data = await self._stream_rag_reply(
                    conversation, user_message, history_messages,
                )

                response_text = response_data.get("answer", "")
                citations     = response_data.get("sources", [])
                retrieval     = response_data.get("retrieval")
                perf          = response_data.get("perf")
                lead_form     = response_data.get("lead_form")
                slot_picker   = response_data.get("slot_picker")
                catalog_cards = response_data.get("catalog_cards")
                # AI tools can suggest chips too (catalog narrowing options).
                quick_replies = response_data.get("quick_replies") or quick_replies
                if response_data.get("handoff"):
                    await sync_to_async(conversation.flag_for_human)()

                # ai_response flow node with a variable: store the AI answer in
                # the flow session (parity with the REST path in tasks.py).
                if flow_reply and flow_reply.get("use_rag") and flow_reply.get("variable"):
                    def _save_var():
                        from apps.flows.models import FlowSession
                        fs = FlowSession.objects.filter(conversation=conversation).first()
                        if fs:
                            cd = dict(fs.collected_data)
                            cd[flow_reply["variable"]] = response_text
                            fs.collected_data = cd
                            fs.save(update_fields=["collected_data", "updated_at"])
                    try:
                        await sync_to_async(_save_var)()
                    except Exception:
                        pass

            except Exception as e:
                logger.error(f"Error generating response: {e}")
                response_text = "I'm sorry, I encountered an error. Please try again."
                citations     = []

        # Save assistant message — returns the Message instance (includes id)
        assistant_msg = await self.save_message(
            conversation,
            Message.ROLE_ASSISTANT,
            response_text,
            citations,
            retrieval=retrieval,
            catalog_cards=catalog_cards,
        )

        # Async observability log — only when an LLM call actually ran.
        if perf:
            from asgiref.sync import sync_to_async
            from apps.chatbots.tasks import _enqueue_routing_log
            await sync_to_async(_enqueue_routing_log)(assistant_msg.id, perf)

        # Bump usage AFTER the assistant message is persisted. Owner of
        # the chatbot (not the anonymous visitor) carries the cost. Only
        # the FIRST message in a new conversation increments the counter
        # — see gates_service.increment_conversation_count.
        await self.increment_owner_usage(is_new_conversation=is_new_conversation)

        # ✅ Send response with avatar, message_id (+ quick_replies for flow nodes)
        payload = {
            'type':            'message',
            'content':         response_text,
            'citations':       citations,
            'conversation_id': str(conversation.id),
            'message_id':      str(assistant_msg.id),   # needed for client-side rating
            'avatar':          self.avatar_data,
        }
        if quick_replies:
            payload['quick_replies'] = quick_replies
        if lead_form:
            payload['lead_form'] = lead_form
        if slot_picker:
            payload['slot_picker'] = slot_picker
        if catalog_cards:
            payload['catalog_cards'] = catalog_cards

        await self.send(text_data=json.dumps(payload))

    async def _stream_rag_reply(self, conversation, user_message, history_messages):
        """
        Run the RAG pipeline in a worker thread so the blocking OpenAI token
        stream never freezes the event loop, and relay tokens to this socket as
        `message_delta` frames as they arrive. Mirrors the SSE bridge in
        widget_views._preview_stream_response, adapted to an async consumer.
        Returns the same dict shape as ChatbotService.generate_response.
        """
        import asyncio
        import threading
        from asgiref.sync import async_to_sync
        from django.db import connection

        loop = asyncio.get_running_loop()
        q: "asyncio.Queue" = asyncio.Queue()
        SENTINEL = object()

        def on_delta(text_so_far):
            # Called from the worker thread. generate_response hands us the full
            # accumulated text (throttled ~10/s); bridge it back onto the loop.
            loop.call_soon_threadsafe(q.put_nowait, ("partial", text_so_far))

        def _run():
            try:
                data = async_to_sync(ChatbotService.generate_response)(
                    chatbot=self.chatbot,
                    user_message=user_message,
                    conversation_history=history_messages,
                    conversation=conversation,
                    on_delta=on_delta,
                )
                loop.call_soon_threadsafe(q.put_nowait, ("done", data))
            except Exception as exc:
                logger.error("WS RAG stream error: %s", exc)
                loop.call_soon_threadsafe(q.put_nowait, ("done", {
                    "answer": "I'm sorry, I encountered an error. Please try again.",
                    "sources": [], "retrieval": None, "perf": None,
                }))
            finally:
                loop.call_soon_threadsafe(q.put_nowait, SENTINEL)
                try:
                    connection.close()   # release this thread's own DB connection
                except Exception:
                    pass

        threading.Thread(target=_run, daemon=True).start()

        final = {"answer": "", "sources": [], "retrieval": None, "perf": None}
        sent_len = 0
        while True:
            item = await q.get()
            if item is SENTINEL:
                break
            kind, payload = item
            if kind == "partial":
                # payload is cumulative text; send only the NEW suffix so the
                # widget's updateStreamDelta (which appends) stays correct.
                suffix = payload[sent_len:]
                if suffix:
                    sent_len = len(payload)
                    try:
                        await self.send(text_data=json.dumps({
                            'type':    'message_delta',
                            'content': suffix,
                        }))
                    except Exception:
                        pass
            elif kind == "done":
                if payload:
                    final = payload
        return final

    async def handle_resume(self, data):
        """Resume existing conversation — just remember the id so the next
        message reuses it. (Live-chat group plumbing was removed.)"""
        conversation_id = data.get('conversation_id')
        if conversation_id:
            self.conversation_id = conversation_id

    def _client_ip(self):
        """
        Best-effort socket peer IP from the ASGI scope. Mirrors the REST
        endpoint's request.META['REMOTE_ADDR'] — i.e. the real connecting
        peer, not a client-supplied X-Forwarded-For header (which an abuser
        could rotate to dodge the per-IP cap).
        """
        client = self.scope.get('client')
        if client and len(client) >= 1:
            return client[0]
        return None

    async def _check_widget_rate(self, message_length: int):
        """
        Run the same Redis rate/cost guards as the REST widget endpoint.
        check_widget_message_rate hits the cache (blocking I/O), so it's
        dispatched to a thread to keep the event loop free.
        """
        from apps.chatbots.services.widget_rate_limit import check_widget_message_rate
        return await sync_to_async(check_widget_message_rate, thread_sensitive=False)(
            token=self.token,
            ip=self._client_ip(),
            message_length=message_length,
        )

    @database_sync_to_async
    def get_chatbot(self):
        """
        Retrieve chatbot from database with avatar (async-safe).
        Also pre-fetches the owner user for subscription checks.
        """
        try:
            # ✔️ Use select_related to fetch avatar and owner in one query
            return Chatbot.objects.select_related('avatar', 'user').get(
                embed_token=self.token,
                is_embed_enabled=True,
                is_active=True
            )
        except Chatbot.DoesNotExist:
            return None

    @database_sync_to_async
    def check_owner_subscription(self):
        """
        Checks the chatbot owner's subscription synchronously (called via
        database_sync_to_async from the async consumer).

        Returns:
          None        — subscription is fine, allow the message
          str (error) — subscription is blocked, return this message to client

        Two gates:
          - usage_allowed → state (trial expired, halted, cancelled-past-period)
          - message_limit → count (trial 700-msg budget or paid monthly cap)
        """
        from apps.billing.services.gates_service import (
            check_chatbot_usage_allowed_for_owner,
            check_message_limit,
        )
        try:
            check_chatbot_usage_allowed_for_owner(self.chatbot.user)
            check_message_limit(self.chatbot.user)
            return None
        except PermissionDenied as e:
            return str(e)

    @database_sync_to_async
    def increment_owner_usage(self, is_new_conversation: bool = False):
        """
        Bumps the owner's conversation counter. Only increments when a
        new Conversation row was just created — per-message metering
        was retired (caused users to hit the cap ~6× too early).
        Errors are swallowed — metering must never break the chat stream.
        """
        from apps.billing.services.gates_service import increment_conversation_count
        try:
            increment_conversation_count(
                self.chatbot.user, is_new_conversation=is_new_conversation
            )
        except Exception as exc:
            logger.warning(
                "WS: failed to increment usage for owner %s: %s",
                self.chatbot.user_id, exc,
            )
    
    @database_sync_to_async
    def get_avatar_data(self):
        """
        Get avatar data for this chatbot (async-safe).
        
        RETURNS:
        {
            "url": "https://...",
            "name": "Assistant Name"
        }
        OR null if no avatar
        """
        if self.chatbot.avatar:
            return {
                "url": self.chatbot.avatar.image_url,
                "name": self.chatbot.avatar.name
            }
        return None
    
    @database_sync_to_async
    def get_or_create_conversation(self, data):
        """
        Get existing conversation or create new one.

        Returns (conversation, created) so the caller can decide whether
        to bump the conversation counter. Per-message metering was
        retired in favour of per-conversation metering.
        """
        if self.conversation_id:
            try:
                conversation = Conversation.objects.get(
                    id=self.conversation_id,
                    chatbot=self.chatbot,
                )
                # ── Inactivity sessionisation (parity with the REST path) ──
                # A visitor returning after the inactivity window starts a
                # FRESH conversation instead of forever extending the old one.
                from django.conf import settings as _settings
                from datetime import timedelta
                window = timedelta(minutes=getattr(
                    _settings, "CONVERSATION_INACTIVITY_MINUTES", 30))
                last_active = (
                    conversation.last_message_at
                    or conversation.updated_at
                    or conversation.created_at
                )
                if not (last_active and (timezone.now() - last_active) > window):
                    return conversation, False
                # Stale → fall through and create a new conversation.
            except Conversation.DoesNotExist:
                pass

        # Create new conversation
        session_id = data.get('session_id', str(uuid.uuid4()))

        visitor_metadata = {
            'name': data.get('visitor_name', ''),
            'email': data.get('visitor_email', ''),
        }

        conversation = Conversation.create_widget_conversation(
            chatbot=self.chatbot,
            session_id=session_id,
            **visitor_metadata,
        )

        self.conversation_id = conversation.id
        return conversation, True
    
    @database_sync_to_async
    def save_message(self, conversation, role, content, citations=None, retrieval=None,
                     catalog_cards=None):
        """Save message to database (async-safe).

        `retrieval` is the dict returned by ChatbotService.summarize_retrieval —
        persisted on Message.metadata so the router and observability layer
        (see "Routing Observability" §2.2) can read the upstream signal.
        `catalog_cards` is the rendered card-carousel payload (widget) —
        persisted so the dashboard chat log can show what the visitor saw."""
        metadata = {}
        if retrieval:
            metadata["retrieval"] = retrieval
        if catalog_cards:
            metadata["catalog_cards"] = catalog_cards
        message = Message.objects.create(
            conversation=conversation,
            role=role,
            content=content,
            cited_sources=citations or [],
            metadata=metadata,
        )

        conversation.last_message_at = timezone.now()
        conversation.save(update_fields=['last_message_at', 'updated_at'])

        return message