# apps/flows/admin.py
from django.contrib import admin

from .models import (
    FlowDefinition, WebhookConfig, FlowSession, LeadCapture, WebhookLog,
)


@admin.register(LeadCapture)
class LeadCaptureAdmin(admin.ModelAdmin):
    """Captured leads (one contact, deduped by email/phone)."""

    list_display = [
        "email", "phone", "name", "source",
        "capture_count", "chatbot", "created_at", "last_seen_at",
    ]
    list_filter = ["source", "created_at", "webhook_fired"]
    search_fields = ["email", "phone", "name", "company"]
    raw_id_fields = ["chatbot", "conversation", "flow"]
    readonly_fields = ["created_at", "last_seen_at"]
    list_per_page = 50
    ordering = ["-created_at"]


@admin.register(FlowDefinition)
class FlowDefinitionAdmin(admin.ModelAdmin):
    list_display = ["name", "chatbot", "mode", "is_active", "updated_at"]
    list_filter = ["is_active", "mode"]
    search_fields = ["name", "chatbot__name"]
    raw_id_fields = ["chatbot"]


@admin.register(WebhookConfig)
class WebhookConfigAdmin(admin.ModelAdmin):
    list_display = ["name", "flow", "trigger", "method", "is_active"]
    list_filter = ["is_active", "method"]
    search_fields = ["name", "url"]
    raw_id_fields = ["flow"]


@admin.register(FlowSession)
class FlowSessionAdmin(admin.ModelAdmin):
    list_display = ["conversation", "current_node_id", "updated_at"]
    raw_id_fields = ["conversation"]
    search_fields = ["current_node_id"]


@admin.register(WebhookLog)
class WebhookLogAdmin(admin.ModelAdmin):
    list_display = ["webhook", "lead", "status", "http_status", "duration_ms", "fired_at"]
    list_filter = ["status", "fired_at"]
    raw_id_fields = ["webhook", "lead"]
    readonly_fields = ["fired_at"]
