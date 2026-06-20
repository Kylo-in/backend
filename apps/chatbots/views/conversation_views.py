# apps/chatbots/views/conversation_views.py
#
# Conversation + Message list/detail endpoints.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import logging

# ── Django ────────────────────────────────────────────────────────────────────
from django.db.models import Count, F, OuterRef, Prefetch, Q, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone

# ── DRF ───────────────────────────────────────────────────────────────────────
from rest_framework import generics, permissions
from rest_framework.response import Response
from rest_framework.views import APIView

# ── Local — same app ──────────────────────────────────────────────────────────
from apps.billing.feature_gate import RequiresFeatureMixin
from apps.chatbots.models import Chatbot, Conversation, Message
from apps.chatbots.serializers import (
    ConversationSerializer, ConversationListSerializer, MessageSerializer,
)
from apps.users.services.team import account_owner

logger = logging.getLogger(__name__)


class ConversationListView(RequiresFeatureMixin, generics.ListAPIView):
    required_feature = "conversations"
    """List all conversations for a chatbot."""
    serializer_class   = ConversationListSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        chatbot = get_object_or_404(
            Chatbot, id=self.kwargs["chatbot_id"], user=account_owner(self.request.user), is_deleted=False,
        )
        # Exclude dashboard "Test your bot" chats — they're not real visitor
        # conversations and must not appear in the inbox.
        #
        # The list serializer no longer embeds the full message array (the inbox
        # loads each transcript on demand), so we DON'T prefetch messages here —
        # that was the multi-thousand-message payload. Rating tallies and the
        # last-message preview are pulled from annotations: cheap, no per-row N+1.
        last_msg = (
            Message.objects.filter(conversation=OuterRef("pk"))
            .order_by("-created_at")
            .values("content")[:1]
        )
        qs = (
            chatbot.conversations
            .exclude(source=Conversation.SOURCE_DASHBOARD)
            # Avoid per-row chatbot/avatar lookups when the serializer renders
            # the bot avatar.
            .select_related("chatbot__avatar")
            .annotate(
                positive_count=Count(
                    "messages",
                    filter=Q(messages__rating=Message.RATING_UP),
                    distinct=True,
                ),
                negative_count=Count(
                    "messages",
                    filter=Q(messages__rating=Message.RATING_DOWN),
                    distinct=True,
                ),
                last_preview=Subquery(last_msg),
            )
            .order_by("-updated_at")
        )

        # Optional server-side filter: ?rating=positive|negative
        # (also accepts up|down). Keeps only conversations that received at
        # least one rating of that kind. The frontend filters client-side too,
        # but this lets the endpoint scale if the list ever paginates.
        rating = (self.request.query_params.get("rating") or "").strip().lower()
        if rating in ("positive", "up"):
            qs = qs.filter(positive_count__gt=0)
        elif rating in ("negative", "down"):
            qs = qs.filter(negative_count__gt=0)
        return qs


class ConversationDetailView(RequiresFeatureMixin, generics.RetrieveDestroyAPIView):
    required_feature = "conversations"
    """Retrieve or delete a conversation."""
    serializer_class   = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Conversation.objects.filter(
            chatbot__user=account_owner(self.request.user), chatbot__is_deleted=False,
        )

    def perform_destroy(self, instance):
        logger.info(
            "Deleting conversation %s for chatbot %s",
            instance.id, instance.chatbot_id,
        )
        instance.messages.all().delete()
        instance.delete()


class ConversationMessagesView(RequiresFeatureMixin, generics.ListAPIView):
    required_feature = "conversations"
    """List all messages in a conversation."""
    serializer_class   = MessageSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        conversation = get_object_or_404(
            Conversation,
            id=self.kwargs["conversation_id"],
            chatbot__user=account_owner(self.request.user),
            chatbot__is_deleted=False,
        )
        # select_related the OneToOne RoutingDecision so MessageSerializer can
        # surface the model/tier per turn without an N+1 query.
        return (
            conversation.messages
            .select_related("routing_decision")
            .order_by("created_at")
        )


class ConversationCountView(APIView):
    # NOT feature-gated: this only returns integer counts (no conversation
    # content) and is polled for the sidebar badge. Gating it would spam the
    # global upgrade modal on every poll. The data-exposing views are gated.
    """
    GET /api/v1/chatbots/conversations/count/

    Lightweight counter used by the sidebar badge. Returns:
      total  — all conversations owned by the user
      open   — conversations with is_active=True
      unread — conversations whose latest message is newer than the
               owner's last_viewed_at (or that have never been viewed).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        latest_msg = (
            Message.objects
            .filter(conversation=OuterRef("pk"))
            .order_by("-created_at")
            .values("created_at")[:1]
        )
        qs = (
            Conversation.objects
            .filter(chatbot__user=account_owner(request.user), chatbot__is_deleted=False)
            .exclude(source=Conversation.SOURCE_DASHBOARD)
            .annotate(_last_msg_at=Subquery(latest_msg))
        )
        unread = qs.filter(
            Q(_last_msg_at__isnull=False) & (
                Q(last_viewed_at__isnull=True)
                | Q(_last_msg_at__gt=F("last_viewed_at"))
            )
        ).count()

        return Response({
            "total":  qs.count(),
            "open":   qs.filter(is_active=True).count(),
            "unread": unread,
        })


class ConversationAgentReplyView(RequiresFeatureMixin, APIView):
    required_feature = "conversations"
    """
    POST /api/v1/chatbots/conversations/<uuid:pk>/reply/

    Owner (acting as a live agent) posts a message into a conversation that
    belongs to one of their bots. The message is persisted with role='agent'
    and broadcast to the visitor's WebSocket group so the widget renders it
    live without a refresh.

    Only valid for bots whose bot_mode is ai_with_live_chat. Returns 403
    otherwise so we don't accidentally enable agent replies on AI-only bots.

    Request body: { "content": "<text>" }
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        content = (request.data.get("content") or "").strip()
        if not content:
            return Response(
                {"detail": "content is required."},
                status=400,
            )

        conv = get_object_or_404(
            Conversation,
            id=pk,
            chatbot__user=account_owner(request.user),
            chatbot__is_deleted=False,
        )

        if conv.chatbot.bot_mode != Chatbot.MODE_AI_WITH_LIVE_CHAT:
            return Response(
                {"detail": "Agent replies are only allowed on AI + live-chat bots."},
                status=403,
            )

        msg = Message.objects.create(
            conversation=conv,
            role=Message.ROLE_AGENT,
            content=content,
        )

        # Agent replying implies a takeover: pause the AI so it doesn't also
        # answer the visitor's next message. Idempotent.
        conv.take_over()

        # Broadcast to the visitor's widget WS group. The widget consumer
        # joins `conversation_<id>` on connect and listens for chat.message
        # events. Falls back silently if channels isn't configured.
        try:
            from channels.layers import get_channel_layer
            from asgiref.sync import async_to_sync

            layer = get_channel_layer()
            if layer:
                async_to_sync(layer.group_send)(
                    f"conversation_{conv.id}",
                    {
                        "type": "chat.message",
                        "payload": {
                            "type":       "agent_message",
                            "id":         str(msg.id),
                            "content":    msg.content,
                            "role":       msg.role,
                            "created_at": msg.created_at.isoformat(),
                        },
                    },
                )
        except Exception as exc:
            # Channels is best-effort here; persistence already succeeded.
            logger.warning("Could not broadcast agent reply: %s", exc)

        return Response({
            "id":           str(msg.id),
            "content":      msg.content,
            "role":         msg.role,
            "created_at":   msg.created_at.isoformat(),
            "human_active": conv.human_active,
        }, status=201)


class ConversationTakeOverView(RequiresFeatureMixin, APIView):
    required_feature = "conversations"
    """
    POST /api/v1/chatbots/conversations/<uuid:pk>/take-over/

    Owner takes over the conversation as a live agent. Pauses the AI
    (human_active=True) so it stops auto-replying. Only valid on
    ai_with_live_chat bots.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        conv = get_object_or_404(
            Conversation, id=pk, chatbot__user=account_owner(request.user), chatbot__is_deleted=False,
        )
        if conv.chatbot.bot_mode != Chatbot.MODE_AI_WITH_LIVE_CHAT:
            return Response(
                {"detail": "Takeover is only allowed on AI + live-chat bots."},
                status=403,
            )
        conv.take_over()
        return Response({
            "id":           str(conv.id),
            "human_active": conv.human_active,
            "needs_human":  conv.needs_human,
        })


class ConversationHandBackView(RequiresFeatureMixin, APIView):
    required_feature = "conversations"
    """
    POST /api/v1/chatbots/conversations/<uuid:pk>/hand-back/

    Owner hands the conversation back to the AI (human_active=False); the
    bot resumes answering the visitor's subsequent messages.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        conv = get_object_or_404(
            Conversation, id=pk, chatbot__user=account_owner(request.user), chatbot__is_deleted=False,
        )
        conv.hand_back()
        return Response({
            "id":           str(conv.id),
            "human_active": conv.human_active,
            "needs_human":  conv.needs_human,
        })


class ConversationMarkViewedView(RequiresFeatureMixin, APIView):
    required_feature = "conversations"
    """
    POST /api/v1/chatbots/conversations/<uuid:pk>/mark-viewed/

    Stamps the conversation's last_viewed_at so it no longer counts
    toward the sidebar unread badge.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        conv = get_object_or_404(
            Conversation, id=pk, chatbot__user=account_owner(request.user), chatbot__is_deleted=False,
        )
        conv.last_viewed_at = timezone.now()
        conv.save(update_fields=["last_viewed_at", "updated_at"])
        return Response({"id": str(conv.id), "last_viewed_at": conv.last_viewed_at})
