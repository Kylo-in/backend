# ==========================================================
# File: apps/chatbots/models.py (UPDATED ✅)
# ==========================================================
from django.db import models, transaction
from django.conf import settings
from apps.knowledgebase.models import KnowledgeSource
import uuid


class Chatbot(models.Model):
    """
    AI chatbot that answers questions using RAG from its own KnowledgeSource.
    Each chatbot belongs to one user and owns exactly one knowledge source.
    """

    MODEL_GPT4 = "gpt-4"
    MODEL_GPT35_TURBO = "gpt-3.5-turbo"
    MODEL_GPT4_TURBO = "gpt-4-turbo-preview"

    MODEL_CHOICES = [
        (MODEL_GPT4, "GPT-4"),
        (MODEL_GPT35_TURBO, "GPT-3.5 Turbo"),
        (MODEL_GPT4_TURBO, "GPT-4 Turbo"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="chatbots",
        db_index=True,
    )

    # Core configuration
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)

    # System behavior configuration
    system_prompt = models.TextField(
        default=(
            "You are a helpful AI assistant. Answer questions based on the provided context. "
            "If you don't know the answer, say so clearly. Always cite your sources."
        )
    )
    temperature = models.FloatField(default=0.7)
    model = models.CharField(max_length=50, choices=MODEL_CHOICES, default=MODEL_GPT35_TURBO)

    # Status & audit
    is_active = models.BooleanField(default=True)
    plan_type = models.CharField(
        max_length=50,
        default="free",
        help_text="Plan tier (free, pro, enterprise). Controls chatbot limits and features.",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "chatbots"
        ordering = ["-created_at"]
        unique_together = [("user", "name")]  # Prevent duplicate chatbot names per user
        indexes = [
            models.Index(fields=["user", "is_active"]),
            models.Index(fields=["plan_type"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.user.email})"

    def deactivate(self):
        """Safely deactivate chatbot (soft disable)."""
        self.is_active = False
        self.save(update_fields=["is_active", "updated_at"])

    @property
    def source_count(self):
        """Return total documents or pages inside its knowledge source."""
        if not self.knowledge_source:
            return 0
        return self.knowledge_source.total_content_size

    @classmethod
    @transaction.atomic
    def create_with_knowledge_source(cls, user, **validated_data):
        """
        Creates a Chatbot and automatically attaches a dedicated KnowledgeSource.
        This ensures that both are created atomically (either both succeed or both roll back).
        """
        # 1️⃣ Create the chatbot
        chatbot = cls.objects.create(user=user, **validated_data)

        # 2️⃣ Create a linked knowledge source (child)
        KnowledgeSource.objects.create(
            user=user,
            chatbot=chatbot,  # ✅ Proper reverse link
            source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
            title=f"{chatbot.name} Knowledge Base",
            is_indexed=False,
        )

        # 3️⃣ Return the chatbot instance (with the knowledge source accessible via chatbot.knowledge_source)
        return chatbot


# ==========================================================
# Conversation Model
# ==========================================================
class Conversation(models.Model):
    """
    Chat conversation session with a chatbot.
    Used to group multiple user/assistant exchanges.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    chatbot = models.ForeignKey(
        Chatbot,
        on_delete=models.CASCADE,
        related_name="conversations",
        db_index=True,
    )
    title = models.CharField(max_length=500, blank=True)
    is_active = models.BooleanField(default=True)
    last_message_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "conversations"
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["chatbot", "-updated_at"]),
            models.Index(fields=["is_active"]),
        ]

    def __str__(self):
        return f"{self.title or 'Untitled'} - {self.chatbot.name}"

    @property
    def message_count(self):
        return self.messages.count()

    def mark_inactive(self):
        """Mark conversation as inactive."""
        self.is_active = False
        self.save(update_fields=["is_active", "updated_at"])


# ==========================================================
# Message Model
# ==========================================================
class Message(models.Model):
    """
    Individual message within a conversation.
    Supports citations and analytics metadata.
    """

    ROLE_USER = "user"
    ROLE_ASSISTANT = "assistant"
    ROLE_SYSTEM = "system"

    ROLE_CHOICES = [
        (ROLE_USER, "User"),
        (ROLE_ASSISTANT, "Assistant"),
        (ROLE_SYSTEM, "System"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
        db_index=True,
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    content = models.TextField()

    # Citations and references (RAG output)
    cited_sources = models.JSONField(default=list, blank=True)
    # Example:
    # [
    #   {"type": "website", "title": "...", "url": "..."},
    #   {"type": "document", "filename": "...", "page": 3}
    # ]

    # Optional analytics and debug info
    token_count = models.PositiveIntegerField(default=0)
    response_time_ms = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    # Example: {"embedding_ids": [...], "model": "gpt-4", "similarity_score": 0.87}

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "messages"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["conversation", "created_at"]),
            models.Index(fields=["role"]),
        ]

    def __str__(self):
        preview = self.content[:60] + "..." if len(self.content) > 60 else self.content
        return f"{self.get_role_display()}: {preview}"

    def add_citation(self, citation):
        """Append a new citation to the cited_sources list."""
        data = self.cited_sources or []
        data.append(citation)
        self.cited_sources = data
        self.save(update_fields=["cited_sources"])
