# ==========================================================
# File: apps/chatbots/serializers.py (UPDATED ✅)
# ==========================================================
from rest_framework import serializers
from django.db import transaction
from apps.chatbots.models import Chatbot, Conversation, Message
from apps.knowledgebase.models import KnowledgeSource
from apps.knowledgebase.serializers import KnowledgeSourceSerializer
from django.utils.timesince import timesince


class ChatbotSerializer(serializers.ModelSerializer):
    """Serializer for Chatbots (1 chatbot → 1 knowledge source)."""

    knowledge_source = KnowledgeSourceSerializer(read_only=True)
    model_display = serializers.CharField(source="get_model_display", read_only=True)
    last_updated_since = serializers.SerializerMethodField()
    source_count = serializers.SerializerMethodField()

    class Meta:
        model = Chatbot
        fields = [
            "id", "name", "description", "system_prompt", "temperature",
            "model", "model_display", "knowledge_source", "source_count",
            "is_active", "plan_type", "created_at", "updated_at", "last_updated_since",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "knowledge_source"]

    # ---------------------------------------------
    # Validation
    # ---------------------------------------------
    def validate_temperature(self, value):
        """Ensure temperature is between 0 and 1."""
        if not 0 <= value <= 1:
            raise serializers.ValidationError("Temperature must be between 0 and 1.")
        return value

    # ---------------------------------------------
    # Creation
    # ---------------------------------------------
    @transaction.atomic
    def create(self, validated_data):
        """
        Create chatbot and automatically attach a dedicated KnowledgeSource.
        Compatible with the new model structure where KnowledgeSource owns the chatbot FK.
        """
        user = self.context["request"].user

        # ✅ Optional plan-based restriction
        existing_count = Chatbot.objects.filter(user=user).count()
        if existing_count >= 20:
            raise serializers.ValidationError("Free plan allows up to 20 chatbots only.")

        # ✅ Create chatbot
        chatbot = Chatbot.objects.create(user=user, **validated_data)

        # ✅ Create its linked KnowledgeSource (reverse relationship)
        KnowledgeSource.objects.create(
            user=user,
            chatbot=chatbot,
            source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,  # Default type
            title=f"{chatbot.name} Knowledge Base",
            is_indexed=False,
        )

        return chatbot

    # ---------------------------------------------
    # Update
    # ---------------------------------------------
    @transaction.atomic
    def update(self, instance, validated_data):
        """Update chatbot fields."""
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance

    # ---------------------------------------------
    # Computed Fields
    # ---------------------------------------------
    def get_source_count(self, obj):
        """Return total content items inside the linked knowledge base."""
        if hasattr(obj, "knowledge_source") and obj.knowledge_source:
            return obj.knowledge_source.total_content_size
        return 0

    def get_last_updated_since(self, obj):
        """Human-readable 'time since last update'."""
        return f"{timesince(obj.updated_at)} ago" if obj.updated_at else None

# ----------------------------------------------------------
# Message Serializer
# ----------------------------------------------------------
class MessageSerializer(serializers.ModelSerializer):
    """Serializer for chat messages."""
    role_display = serializers.CharField(source="get_role_display", read_only=True)

    class Meta:
        model = Message
        fields = [
            "id", "role", "role_display", "content",
            "cited_sources", "created_at",
        ]
        read_only_fields = fields

    def validate_cited_sources(self, value):
        """Ensure cited_sources is valid JSON-like structure."""
        if value and not isinstance(value, (list, dict, str)):
            raise serializers.ValidationError("Cited sources must be a valid JSON object or string.")
        return value


# ----------------------------------------------------------
# Conversation Serializer
# ----------------------------------------------------------
class ConversationSerializer(serializers.ModelSerializer):
    """Serializer for conversation details."""
    messages = MessageSerializer(many=True, read_only=True)
    message_count = serializers.IntegerField(read_only=True)
    last_message_preview = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id", "chatbot", "title", "message_count",
            "last_message_preview",
            "created_at", "updated_at", "messages",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_last_message_preview(self, obj):
        """Return first 80 chars of the last message for list views."""
        last_msg = obj.messages.order_by("-created_at").first()
        return (last_msg.content[:80] + "...") if last_msg else None


# ----------------------------------------------------------
# Chat Message Serializer
# ----------------------------------------------------------
class ChatMessageSerializer(serializers.Serializer):
    """Serializer for sending a user message to the chatbot."""
    message = serializers.CharField(required=True, max_length=5000)
    conversation_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_message(self, value):
        if not value.strip():
            raise serializers.ValidationError("Message cannot be empty.")
        return value.strip()

    def validate(self, data):
        """Ensure conversation belongs to the chatbot owner (for security)."""
        request = self.context["request"]
        conversation_id = data.get("conversation_id")
        if conversation_id:
            try:
                conversation = Conversation.objects.get(id=conversation_id)
            except Conversation.DoesNotExist:
                raise serializers.ValidationError("Invalid conversation ID.")
            if conversation.chatbot.user != request.user:
                raise serializers.ValidationError("You do not have access to this conversation.")
        return data
