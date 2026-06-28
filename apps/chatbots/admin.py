# apps/chatbots/admin.py
from django.contrib import admin
from django.utils.html import format_html
from .models import AIModel, Chatbot, ChannelConnection, Conversation, Message, Avatar
from django import forms
import json

admin.site.register(ChannelConnection)


# ==========================================================
# Avatar Admin
# ==========================================================
@admin.register(Avatar)
class AvatarAdmin(admin.ModelAdmin):
    """Admin configuration for Avatars."""
    
    list_display = [
        "id",
        "avatar_preview",
        "owner",
        "is_global",
        "is_active",
        "is_premium",
        "chatbot_count",
        "created_at",
    ]
    list_filter = ["is_active", "is_premium", "created_at"]
    search_fields = ["description", "owner__email"]
    raw_id_fields = ["owner"]
    list_per_page = 50
    
    readonly_fields = ["id", "created_at", "avatar_display"]
    
    fieldsets = (
        ("Basic Information", {
            "fields": (
                "id",
                "description",
                "owner",
            )
        }),
        ("Avatar Image", {
            "fields": (
                "image_url",
                "avatar_display",
            )
        }),
        ("Settings", {
            "fields": (
                "is_active",
                "is_premium",
            )
        }),
        ("Timestamps", {
            "fields": (
                "created_at",
            )
        }),
    )
    
    def avatar_preview(self, obj):
        """Show small avatar preview in list view."""
        if obj.image_url:
            return format_html(
                '<img src="{}" width="40" height="40" style="border-radius: 50%;" />',
                obj.image_url
            )
        return "-"
    avatar_preview.short_description = "Preview"
    
    def avatar_display(self, obj):
        """Show larger avatar preview in detail view."""
        if obj.image_url:
            return format_html(
                '<img src="{}" width="100" height="100" style="border-radius: 10px; border: 2px solid #ddd;" />',
                obj.image_url
            )
        return "No image"
    avatar_display.short_description = "Avatar Display"
    
    def is_global(self, obj):
        """Indicate if avatar is global (system-wide)."""
        return obj.owner is None
    is_global.boolean = True
    is_global.short_description = "Global"
    
    def chatbot_count(self, obj):
        """Show how many chatbots use this avatar."""
        return obj.chatbots.count()
    chatbot_count.short_description = "Used By"


# ==========================================================
# Chatbot Admin Form
# ==========================================================
class ChatbotAdminForm(forms.ModelForm):
    widget_config = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 15, "cols": 120}),
        required=False,
        help_text="Widget customization settings (JSON)"
    )

    class Meta:
        model = Chatbot
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
        # Pretty-print JSON on load
        if self.instance and isinstance(self.instance.widget_config, dict):
            self.initial["widget_config"] = json.dumps(
                self.instance.widget_config, indent=4, ensure_ascii=False
            )

    def clean_widget_config(self):
        """Parse JSON back into Python dict before saving."""
        raw = self.cleaned_data["widget_config"]
        
        if not raw:
            return {}
        
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise forms.ValidationError("Invalid JSON format.")


# ==========================================================
# Chatbot Admin (UPDATED)
# ==========================================================
@admin.register(Chatbot)
class ChatbotAdmin(admin.ModelAdmin):
    """Admin configuration for Chatbots with avatar support."""
    form = ChatbotAdminForm

    list_display = [
        "id",
        "user",
        "avatar_preview",
        "model",
        "is_active",
        "is_embed_enabled",
        "created_at",
        "last_used_at",
    ]
    list_filter = ["model", "is_active", "created_at"]
    list_select_related = ["model", "avatar", "user"]
    search_fields = ["user__email", "description", "embed_token"]
    raw_id_fields = ["user", "avatar"]
    list_per_page = 50

    readonly_fields = ["id", "created_at", "updated_at", "last_used_at", "avatar_display"]

    fieldsets = (
        ("Basic Information", {
            "fields": (
                "id",
                "user",
                "description",
                "is_active",
            )
        }),
        ("Avatar", {
            "fields": (
                "avatar",
                "avatar_display",
            )
        }),
        ("AI Configuration", {
            "fields": (
                "system_prompt",
                "temperature",
                "model",
            )
        }),
        ("Embed / Widget Settings", {
            "fields": (
                "embed_token",
                "is_embed_enabled",
                "widget_config",
            )
        }),
        ("Usage & Timestamps", {
            "fields": (
                "last_used_at",
                "created_at",
                "updated_at",
            )
        }),
    )
    
    def avatar_preview(self, obj):
        """Show avatar preview in list view."""
        if obj.avatar and obj.avatar.image_url:
            return format_html(
                '<img src="{}" width="32" height="32" style="border-radius: 50%;" title="{}" />',
                obj.avatar.image_url,
            )
        return "-"
    avatar_preview.short_description = "Avatar"
    
    def avatar_display(self, obj):
        """Show larger avatar preview in detail view."""
        if obj.avatar and obj.avatar.image_url:
            return format_html(
                '<div><img src="{}" width="80" height="80" style="border-radius: 10px; border: 2px solid #ddd;" /><br><strong>{}</strong></div>',
                obj.avatar.image_url,
            )
        return "No avatar assigned"
    avatar_display.short_description = "Current Avatar"


# ==========================================================
# Conversation Admin (unchanged)
# ==========================================================
@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    """Admin configuration for Conversations."""

    list_display = [
        "id",
        "chatbot",
        "user",
        "title",
        "source",
        "session_id",
        "is_active",
        "created_at",
        "updated_at",
    ]
    list_filter = ["is_active", "source", "created_at", "updated_at"]
    search_fields = ["chatbot__name", "title", "session_id", "user__email"]
    ordering = ["-updated_at"]
    raw_id_fields = ["chatbot", "user"]
    list_per_page = 50

    readonly_fields = ["id", "created_at", "updated_at", "last_message_at"]

    fieldsets = (
        ("Basic Information", {
            "fields": (
                "id",
                "chatbot",
                "user",
                "title",
                "is_active",
            )
        }),
        ("Source & Session", {
            "fields": (
                "source",
                "session_id",
                "visitor_metadata",
            )
        }),
        ("Timestamps", {
            "fields": (
                "created_at",
                "updated_at",
                "last_message_at",
            )
        }),
    )


# ==========================================================
# Message Admin (unchanged)
# ==========================================================
@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    """Admin configuration for Messages."""

    list_display = [
        "id",
        "conversation",
        "role",
        "content_preview",
        "created_at",
    ]
    list_filter = ["role", "created_at"]
    search_fields = ["conversation__title", "content"]
    ordering = ["-created_at"]
    raw_id_fields = ["conversation"]
    list_per_page = 50

    readonly_fields = ["id", "created_at"]

    fieldsets = (
        ("Message", {
            "fields": (
                "id",
                "conversation",
                "role",
                "content",
            )
        }),
        ("RAG / Metadata", {
            "fields": (
                "cited_sources",
                "token_count",
                "response_time_ms",
                "metadata",
            )
        }),
        ("Timestamps", {
            "fields": (
                "created_at",
            )
        }),
    )

    def content_preview(self, obj):
        return obj.content[:100] + "..." if len(obj.content) > 100 else obj.content
    content_preview.short_description = "Content"


# ==========================================================
# AI Model registry Admin
# ==========================================================
@admin.register(AIModel)
class AIModelAdmin(admin.ModelAdmin):
    """Catalogue of selectable LLMs. Edit `quality_tier` to change which plans
    may use a model; uncheck `is_active` to retire one from the picker — no
    deploy needed (billing.gates_service and the model-catalog endpoint read
    this). Prices drive the routing cost/margin logging: confirm a price against
    a real provider quote, then tick `cost_verified` (and note `cost_source`) so
    the cost dashboard stops flagging that model's margin as estimated."""

    list_display = [
        "label", "api_id", "provider", "quality_tier", "routing_priority",
        "min_tier", "is_reasoning",
        "input_cost_per_mtok", "output_cost_per_mtok", "cost_verified",
        "cost_source", "is_active", "sort_order",
    ]
    list_editable = [
        "quality_tier", "routing_priority", "min_tier", "is_reasoning",
        "input_cost_per_mtok", "output_cost_per_mtok", "cost_verified",
        "cost_source", "is_active", "sort_order",
    ]
    list_filter = ["quality_tier", "min_tier", "provider", "is_active",
                   "is_reasoning", "cost_verified"]
    search_fields = ["api_id", "label", "description"]
    ordering = ["sort_order", "label"]
    list_per_page = 50
    readonly_fields = ["created_at", "updated_at"]