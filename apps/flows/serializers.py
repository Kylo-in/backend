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


class AccountLeadSerializer(serializers.ModelSerializer):
    """
    Flattened, account-wide lead for the Leads page. Prefers the denormalized
    columns (indexed → used for filter/search/sort) but falls back to the raw
    `data` bag for display, so leads written by any path (widget inline form,
    conversational capture, legacy rows) always render with their real values.
    Read-only.
    """
    name            = serializers.SerializerMethodField()
    email           = serializers.SerializerMethodField()
    phone           = serializers.SerializerMethodField()
    company         = serializers.SerializerMethodField()
    notes           = serializers.SerializerMethodField()
    source_label    = serializers.SerializerMethodField()
    agent_id        = serializers.CharField(source="chatbot_id", read_only=True)
    agent_name      = serializers.CharField(source="chatbot.name", read_only=True)
    conversation_id = serializers.UUIDField(read_only=True, allow_null=True)
    captured_at     = serializers.DateTimeField(source="created_at", read_only=True)

    class Meta:
        model  = LeadCapture
        fields = [
            "id", "name", "email", "phone", "company", "notes",
            "source", "source_label", "agent_id", "agent_name",
            "conversation_id", "captured_at",
            # Dedup / touchpoints: full channel set + how many times + last seen
            # + the per-capture timeline.
            "sources", "capture_count", "last_seen_at", "touchpoints",
        ]

    @staticmethod
    def _data(obj):
        return obj.data if isinstance(obj.data, dict) else {}

    def get_name(self, obj):
        if obj.name:
            return obj.name
        d = self._data(obj)
        if d.get("name"):
            return d["name"]
        # Fall back to the Meta-enriched conversation name (FB/IG profile), so a
        # lead captured before the name was known still shows the real person.
        conv = getattr(obj, "conversation", None)
        vm = getattr(conv, "visitor_metadata", None) if conv is not None else None
        if isinstance(vm, dict) and vm.get("name"):
            return vm["name"]
        return ""

    def get_email(self, obj):
        d = self._data(obj)
        return obj.email or d.get("email") or d.get("user_email") or ""

    def get_phone(self, obj):
        d = self._data(obj)
        return obj.phone or d.get("phone") or d.get("user_phone_number") or d.get("phone_number") or ""

    def get_company(self, obj):
        return obj.company or self._data(obj).get("company") or ""

    def get_notes(self, obj):
        return self._data(obj).get("notes") or ""

    def get_source_label(self, obj):
        return dict(LeadCapture.SOURCE_CHOICES).get(obj.source, obj.source or "")


class WebhookLogSerializer(serializers.ModelSerializer):
    class Meta:
        model  = WebhookLog
        fields = [
            "id", "webhook", "lead", "status",
            "http_status", "request_body", "response_body",
            "error", "duration_ms", "fired_at",
        ]
        read_only_fields = fields
