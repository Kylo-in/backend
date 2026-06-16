# apps/chatbots/managers.py
#
# Custom QuerySets + Managers for chatbot-domain models.
# Row-level scoping by role lives in scoping.py, not here.

from __future__ import annotations
from django.db import models


# ── Chatbot ───────────────────────────────────────────────────────────────────

class ChatbotQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def alive(self):
        """Excludes soft-deleted rows. Use everywhere user-facing."""
        return self.filter(is_deleted=False)

    def for_user(self, user):
        return self.filter(user=user)

    def with_knowledge(self):
        # `knowledge_sources` is a reverse FK manager (one bot → many
        # sources), so it cannot be select_related — use prefetch_related.
        return self.select_related("avatar").prefetch_related("knowledge_sources")


ChatbotManager = models.Manager.from_queryset(ChatbotQuerySet)


# ── Conversation ──────────────────────────────────────────────────────────────

class ConversationQuerySet(models.QuerySet):
    def for_chatbot(self, chatbot):
        return self.filter(chatbot=chatbot)

    def for_user(self, user):
        return self.filter(chatbot__user=user)

    def with_messages(self):
        return self.prefetch_related("messages")


ConversationManager = models.Manager.from_queryset(ConversationQuerySet)
