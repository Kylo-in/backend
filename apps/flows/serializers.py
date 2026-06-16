# apps/flows/serializers.py
from rest_framework import serializers
from .models import FlowDefinition, WebhookConfig, FlowSession, LeadCapture, WebhookLog


class WebhookConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model  = WebhookConfig
        fields = [
            "id", "node_id", "trigger", "name",
            "url", "method", "headers", "body",
            "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class FlowDefinitionSerializer(serializers.ModelSerializer):
    webhooks = WebhookConfigSerializer(many=True, read_only=True)

    class Meta:
        model  = FlowDefinition
        fields = [
            "id", "chatbot", "name", "mode", "is_active",
            "nodes", "edges", "webhooks",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "chatbot", "created_at", "updated_at"]


class FlowDefinitionWriteSerializer(serializers.ModelSerializer):
    """Used for create/update — accepts nodes/edges/mode."""
    class Meta:
        model  = FlowDefinition
        fields = ["name", "mode", "is_active", "nodes", "edges"]


class LeadCaptureSerializer(serializers.ModelSerializer):
    conversation_id = serializers.UUIDField(source="conversation.id", read_only=True)

    class Meta:
        model  = LeadCapture
        fields = [
            "id", "chatbot", "conversation_id", "flow",
            "data", "webhook_fired", "webhook_response",
            "webhook_error", "created_at",
        ]
        read_only_fields = ["id", "chatbot", "created_at"]


class WebhookLogSerializer(serializers.ModelSerializer):
    class Meta:
        model  = WebhookLog
        fields = [
            "id", "webhook", "lead", "status",
            "http_status", "request_body", "response_body",
            "error", "duration_ms", "fired_at",
        ]
        read_only_fields = fields
