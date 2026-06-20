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
        # Leave the conversation broadcast group if we joined one. The group
        # is added lazily on first user message (see get_or_create_conversation),
        # so it may legitimately not exist yet.
        if getattr(self, "conversation_group", None) and self.channel_layer:
            try:
                await self.channel_layer.group_discard(
                    self.conversation_group, self.channel_name,
                )
            except Exception:
                pass

    # ── Broadcast handler ────────────────────────────────────────────────────
    # Called by the channels layer when something elsewhere (e.g. an owner
    # posting an agent reply via the REST endpoint) fans out to the
    # `conversation_<id>` group. Forwards the payload straight to the widget.
    async def chat_message(self, event):
        payload = event.get("payload") or {}
        if not payload:
            return
        # Attach the bot avatar so the widget can render the bubble identically
        # to AI replies, with a small "Agent" badge instead.
        if "avatar" not in payload and getattr(self, "avatar_data", None):
            payload["avatar"] = self.avatar_data
        try:
            await self.send(text_data=json.dumps(payload))
        except Exception as exc:
            logger.warning("chat.message send failed: %s", exc)
    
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

        # Join this conversation's broadcast group so future agent replies
        # (POSTed via the REST endpoint) reach this socket. Joining is
        # idempotent at the channels layer level — calling it on every
        # message is harmless but only does work the first time.
        if self.channel_layer:
            group_name = f"conversation_{conversation.id}"
            if getattr(self, "conversation_group", None) != group_name:
                self.conversation_group = group_name
                try:
                    await self.channel_layer.group_add(group_name, self.channel_name)
                except Exception as exc:
                    logger.warning("conversation group_add failed: %s", exc)

        # Save user message
        await self.save_message(conversation, Message.ROLE_USER, user_message)

        # ── Human takeover gate ─────────────────────────────────────────────
        # If a human agent has taken over, don't run the AI — the visitor's
        # message is saved and the agent replies via the inbox (delivered by
        # the widget's history polling). Mirrors widget_send_message.
        if getattr(conversation, "human_active", False):
            await self.send(text_data=json.dumps({
                'type':            'human_active',
                'conversation_id': str(conversation.id),
            }))
            return

        citations     = []
        quick_replies = []
        flow_reply    = None
        # Retrieval signal — only populated when RAG runs (flow replies skip it).
        retrieval     = None
        # Perf payload for the async routing-decision logger. None for flow
        # replies (no LLM call).
        perf          = None

        # ── 1. Try Flow Engine first ───────────────────────────────────────
        try:
            flow_reply = await FlowEngine.process(self.chatbot, conversation, user_message)
        except Exception as e:
            logger.error(f"Flow engine error: {e}")
            flow_reply = None

        if flow_reply is not None:
            response_text = flow_reply.get("text", "")
            quick_replies = flow_reply.get("quick_replies", [])
        else:
            # ── 2. Fall back to RAG ────────────────────────────────────────
            try:
                history_messages = await self.get_conversation_history(conversation)

                response_data = await ChatbotService.generate_response(
                    chatbot=self.chatbot,
                    user_message=user_message,
                    conversation_history=history_messages,
                    conversation=conversation,
                )

                response_text = response_data["answer"]
                citations     = response_data["sources"]
                retrieval     = response_data.get("retrieval")
                perf          = response_data.get("perf")
                if response_data.get("handoff"):
                    from asgiref.sync import sync_to_async
                    await sync_to_async(conversation.flag_for_human)()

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

        await self.send(text_data=json.dumps(payload))
    
    async def handle_resume(self, data):
        """Resume existing conversation."""
        conversation_id = data.get('conversation_id')
        if conversation_id:
            self.conversation_id = conversation_id
            # Same group-join trick as handle_message — the visitor reloaded
            # the page mid-conversation and we need them on the bus
            # immediately, not just after they send the next message.
            if self.channel_layer:
                group_name = f"conversation_{conversation_id}"
                self.conversation_group = group_name
                try:
                    await self.channel_layer.group_add(group_name, self.channel_name)
                except Exception as exc:
                    logger.warning("resume group_add failed: %s", exc)
    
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
                return conversation, False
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
    def save_message(self, conversation, role, content, citations=None, retrieval=None):
        """Save message to database (async-safe).

        `retrieval` is the dict returned by ChatbotService.summarize_retrieval —
        persisted on Message.metadata so the router and observability layer
        (see "Routing Observability" §2.2) can read the upstream signal."""
        message = Message.objects.create(
            conversation=conversation,
            role=role,
            content=content,
            cited_sources=citations or [],
            metadata={"retrieval": retrieval} if retrieval else {},
        )

        conversation.last_message_at = timezone.now()
        conversation.save(update_fields=['last_message_at', 'updated_at'])

        return message