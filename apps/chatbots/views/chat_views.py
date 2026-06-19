# apps/chatbots/views/chat_views.py
#
# RAG chat endpoint — send a message, get an AI response.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import logging

# ── Django ────────────────────────────────────────────────────────────────────
from asgiref.sync import async_to_sync
from django.shortcuts import get_object_or_404

# ── DRF ───────────────────────────────────────────────────────────────────────
from rest_framework import permissions, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

# ── Local — same app ──────────────────────────────────────────────────────────
from apps.chatbots.models import Chatbot, Conversation, Message
from apps.chatbots.serializers import ChatMessageSerializer, MessageSerializer
from apps.chatbots.services.chatbot_service import ChatbotService
from apps.chatbots.throttles import (
    PreviewChatHourlyThrottle,
    PreviewChatDailyThrottle,
)

# ── Local — other apps ────────────────────────────────────────────────────────
from apps.billing.services.gates_service import (
    check_chatbot_usage_allowed,
    check_message_limit,
    increment_conversation_count,
)

logger = logging.getLogger(__name__)


class ChatbotChatView(APIView):
    """
    POST — Send a message to a chatbot and receive a RAG-generated response.

    Subscription-gated: expired / halted / cancelled accounts receive 402.

    This is the dashboard "Test your bot" endpoint — owner-only. We DON'T
    meter it (testing your own bot must not eat your conversation budget),
    which means without protection it would be a free LLM faucet. The
    PreviewChat* throttles cap it at 50/hour + 200/day per user.
    """
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes   = [PreviewChatHourlyThrottle, PreviewChatDailyThrottle]

    def post(self, request, chatbot_id):
        # ── Subscription gate ────────────────────────────────────────────────
        # Two-step gate:
        #   1. usage_allowed → STATE check (trial expired / halted / cancelled-past-period)
        #   2. message_limit → COUNT check (trial 700 msg budget or paid monthly cap)
        # Both raise PermissionDenied → we surface as 402 so the frontend can
        # route the user to the upgrade flow uniformly.
        try:
            check_chatbot_usage_allowed(request.user)
            check_message_limit(request.user)
        except PermissionDenied as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_402_PAYMENT_REQUIRED)

        chatbot = get_object_or_404(
            Chatbot.objects.prefetch_related("knowledge_sources"),
            id=chatbot_id,
            user=request.user,
            is_deleted=False,
        )

        serializer = ChatMessageSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)

        user_message    = serializer.validated_data["message"]
        conversation_id = serializer.validated_data.get("conversation_id")

        # ── Preview path (dashboard "Test your bot") ─────────────────────────
        # This endpoint is owner-only (chatbot is fetched with user=request.user),
        # so every call here is the dashboard owner testing their own bot — never
        # a real visitor. Real widget traffic goes through widget_send_message
        # (source="widget"). Therefore ALL traffic here is treated as preview:
        # a reply is generated but nothing is persisted and nothing is metered,
        # so test chats never hit the inbox or count toward analytics/usage.
        # Multi-turn context comes from the client-supplied `history`.
        is_preview = True
        if is_preview:
            raw_history = serializer.validated_data.get("history", []) or []
            conversation_history = [
                {"role": m.get("role"), "content": m.get("content", "")}
                for m in raw_history
                if m.get("role") in (Message.ROLE_USER, Message.ROLE_ASSISTANT)
                and m.get("content")
            ]
            try:
                response_data = async_to_sync(ChatbotService.generate_response)(
                    chatbot=chatbot,
                    user_message=user_message,
                    conversation_history=conversation_history,
                    conversation=None,
                )
                return Response(
                    {
                        "preview": True,
                        "conversation_id": None,
                        "assistant_message": {
                            "role": Message.ROLE_ASSISTANT,
                            "content": response_data["answer"],
                            "cited_sources": response_data.get("sources", []),
                        },
                    },
                    status=status.HTTP_200_OK,
                )
            except Exception as exc:
                logger.error("[Chatbot:%s] Preview error: %s", chatbot.id, exc)
                return Response(
                    {"detail": f"Error generating preview response: {exc}"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        # Track whether we're starting a brand-new thread. Usage is
        # metered per CONVERSATION (Chatbase-style), so the counter is
        # only bumped when this flag is True.
        is_new_conversation = False
        if conversation_id:
            conversation = get_object_or_404(
                Conversation, id=conversation_id, chatbot=chatbot
            )
        else:
            title = (user_message[:100] + "…") if len(user_message) > 100 else user_message
            conversation = Conversation.objects.create(chatbot=chatbot, title=title)
            is_new_conversation = True

        user_msg = Message.objects.create(
            conversation=conversation,
            role=Message.ROLE_USER,
            content=user_message,
        )

        try:
            history_messages = (
                conversation.messages.exclude(id=user_msg.id).order_by("created_at")
            )
            conversation_history = [
                {"role": m.role, "content": m.content} for m in history_messages
            ]

            response_data = async_to_sync(ChatbotService.generate_response)(
                chatbot=chatbot,
                user_message=user_message,
                conversation_history=conversation_history,
                conversation=conversation,
            )

            # Escalate to a human if the transfer_to_human tool fired.
            if response_data.get("handoff"):
                conversation.flag_for_human()

            retrieval = response_data.get("retrieval")
            perf = response_data.get("perf")
            assistant_msg = Message.objects.create(
                conversation=conversation,
                role=Message.ROLE_ASSISTANT,
                content=response_data["answer"],
                cited_sources=response_data["sources"],
                metadata={"retrieval": retrieval} if retrieval else {},
            )

            # Async observability log — never blocking, never fatal.
            if perf:
                from apps.chatbots.tasks import _enqueue_routing_log
                _enqueue_routing_log(assistant_msg.id, perf)

            # ── Usage metering ───────────────────────────────────────────────
            # Bump only AFTER the LLM call succeeded — don't charge users for
            # 500s. Counter writes are a single F()-update, cheap; wrap in
            # try/except so a metering hiccup never fails the chat response.
            # Per-conversation increment, not per-message — see gates_service
            # docstring for rationale.
            try:
                increment_conversation_count(
                    request.user, is_new_conversation=is_new_conversation
                )
            except Exception as meter_exc:
                logger.warning(
                    "Failed to increment usage for %s: %s",
                    request.user.email, meter_exc,
                )

            return Response(
                {
                    "conversation_id":  str(conversation.id),
                    "user_message":     MessageSerializer(user_msg).data,
                    "assistant_message": MessageSerializer(assistant_msg).data,
                },
                status=status.HTTP_200_OK,
            )

        except Exception as exc:
            logger.error("[Chatbot:%s] Error generating response: %s", chatbot.id, exc)
            return Response(
                {"detail": f"Error generating chatbot response: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
