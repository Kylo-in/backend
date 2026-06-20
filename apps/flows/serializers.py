# apps/flows/serializers.py
from rest_framework import serializers
from .models import FlowDefinition, WebhookConfig, FlowSession, LeadCapture, WebhookLog
from apps.core.secret_mask import mask_secrets, unmask_secrets


class WebhookConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model  = WebhookConfig
        fields = [
            "id", "node_id", "trigger", "name",
            "url", "method", "headers", "body",
            "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def to_representation(self, instance):
        # Don't echo secret-looking header values (Authorization, X-Api-Key …)
        # back to clients — team members included. The owner re-types a header
        # to change it; otherwise the masked sentinel round-trips harmlessly.
        data = super().to_representation(instance)
        if isinstance(data.get("headers"), dict):
            data["headers"] = mask_secrets(data["headers"])
        return data

    def update(self, instance, validated_data):
        # Round-trip safe: a header sent back as the mask sentinel keeps its
        # stored value instead of being overwritten with "••••".
        if "headers" in validated_data:
            validated_data["headers"] = unmask_secrets(
                validated_data["headers"], instance.headers
            )
        return super().update(instance, validated_data)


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
