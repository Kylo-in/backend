# apps/analytics/serializers.py

from __future__ import annotations

from rest_framework import serializers

from apps.analytics.models import ConversationEvent, DailyStats


# ── ConversationEvent ─────────────────────────────────────────────────────────

class ConversationEventListSerializer(serializers.ModelSerializer):
    class Meta:
        model  = ConversationEvent
        fields = ["id", "date", "status", "message_count", "created_at"]
        read_only_fields = fields


class ConversationEventDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model  = ConversationEvent
        fields = [
            "id", "user", "chatbot", "date",
            "status", "message_count", "response_time_s",
            "created_at", "updated_at",
        ]
        read_only_fields = fields


# ── DailyStats ────────────────────────────────────────────────────────────────

class DailyStatsSerializer(serializers.ModelSerializer):
    resolution_rate = serializers.SerializerMethodField()

    class Meta:
        model  = DailyStats
        fields = [
            "id", "date", "chatbot",
            "total_conversations", "resolved", "escalated", "total_messages",
            "avg_response_time_s", "resolution_rate",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_resolution_rate(self, obj) -> float:
        if not obj.total_conversations:
            return 0.0
        return round(obj.resolved / obj.total_conversations * 100, 1)
