# apps/chatbots/views/conversation_views.py
#
# Conversation + Message list/detail endpoints.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import logging

# ── Django ────────────────────────────────────────────────────────────────────
from django.db.models import Count, F, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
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
            # Sort by real conversation activity (the model's last_message_at,
            # stamped on every inbound/outbound message), not updated_at —
            # admin-side saves (mark-viewed, takeover, resolve, …) touch
            # updated_at without any new message.
            .order_by(Coalesce("last_message_at", "created_at").desc())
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
        # Deliberately NOT persisting updated_at: marking as viewed is owner
        # metadata, not conversation activity. Bumping it made every viewed
        # conversation show "just now" in the inbox (auto_now + list labels).
        conv.save(update_fields=["last_viewed_at"])
        return Response({"id": str(conv.id), "last_viewed_at": conv.last_viewed_at})
