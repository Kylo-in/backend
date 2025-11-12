# ==========================================================
# File: apps/chatbots/admin.py (UPDATED ✅)
# ==========================================================
from django.contrib import admin
from .models import Chatbot, Conversation, Message


@admin.register(Chatbot)
class ChatbotAdmin(admin.ModelAdmin):
    """Admin configuration for Chatbots."""

    list_display = [
        "id", "user", "name", "model",
        "knowledge_source_display", "is_active", "created_at"
    ]
    list_filter = ["model", "is_active", "created_at", "plan_type"]
    search_fields = ["user__email", "name", "description"]
    readonly_fields = ["id", "created_at", "updated_at"]
    raw_id_fields = ["user"]
    list_per_page = 50

    fieldsets = (
        ("Basic Information", {
            "fields": ("id", "user", "name", "description", "is_active", "plan_type")
        }),
        ("AI Configuration", {
            "fields": ("system_prompt", "temperature", "model")
        }),
        # ❌ Removed ("Knowledge Source", {"fields": ("knowledge_source",)}),
        ("Timestamps", {
            "fields": ("created_at", "updated_at")
        }),
    )

    def knowledge_source_display(self, obj):
        """Display linked Knowledge Source title."""
        return obj.knowledge_source.title if obj.knowledge_source else "—"
    knowledge_source_display.short_description = "Knowledge Source"


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    """Admin configuration for Conversations."""

    list_display = [
        "id", "chatbot", "title",
        "message_count", "is_active", "created_at", "updated_at"
    ]
    list_filter = ["is_active", "created_at", "updated_at"]
    search_fields = ["chatbot__name", "title"]
    readonly_fields = ["id", "created_at", "updated_at", "message_count"]
    ordering = ["-updated_at"]
    raw_id_fields = ["chatbot"]
    list_per_page = 50


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    """Admin configuration for Messages."""

    list_display = [
        "id", "conversation", "role",
        "content_preview", "created_at"
    ]
    list_filter = ["role", "created_at"]
    search_fields = ["conversation__title", "content"]
    readonly_fields = ["id", "created_at"]
    ordering = ["-created_at"]
    raw_id_fields = ["conversation"]
    list_per_page = 50

    def content_preview(self, obj):
        """Short preview of message content."""
        return obj.content[:100] + "..." if len(obj.content) > 100 else obj.content
    content_preview.short_description = "Content"
