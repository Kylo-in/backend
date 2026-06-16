# apps/analytics/admin.py
from django.contrib import admin

from apps.analytics.models import ConversationEvent, DailyStats


@admin.register(ConversationEvent)
class ConversationEventAdmin(admin.ModelAdmin):
    list_display  = ("date", "user", "chatbot", "status", "message_count", "response_time_s")
    list_filter   = ("status", "date")
    search_fields = ("user__email", "chatbot__name")
    date_hierarchy = "date"
    raw_id_fields = ("user", "chatbot")
    readonly_fields = ("created_at", "updated_at")


@admin.register(DailyStats)
class DailyStatsAdmin(admin.ModelAdmin):
    list_display  = (
        "date", "user", "chatbot",
        "total_conversations", "resolved", "escalated",
        "total_messages", "avg_response_time_s",
    )
    list_filter   = ("date",)
    search_fields = ("user__email", "chatbot__name")
    date_hierarchy = "date"
    raw_id_fields = ("user", "chatbot")
    readonly_fields = ("created_at", "updated_at")
