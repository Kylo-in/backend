# apps/chatbots/serializers.py

# ── stdlib ─────────────────────────────────────────────────────────────────────
from __future__ import annotations

# ── Django ─────────────────────────────────────────────────────────────────────
from django.db import transaction
from django.utils.timesince import timesince

# ── DRF ────────────────────────────────────────────────────────────────────────
from rest_framework import serializers

# ── Local — same app ───────────────────────────────────────────────────────────
from apps.chatbots.models import AIModel, Avatar, Chatbot, ChatbotTemplate, Conversation, Message

# ── Local — other apps ─────────────────────────────────────────────────────────
from apps.knowledgebase.models import KnowledgeSource
from apps.knowledgebase.serializers import KnowledgeSourceSerializer


# ── ChatbotTemplate ────────────────────────────────────────────────────────────

class ChatbotTemplateSerializer(serializers.ModelSerializer):
    """
    Read-only serializer for the template picker.
    Returns everything the frontend needs to render the picker card
    and pre-fill the creation form.
    """
    class Meta:
        model  = ChatbotTemplate
        fields = [
            "id", "slug", "name", "description", "icon", "category",
            "sort_order",
            # Default values — frontend uses these to pre-fill the form
            "default_system_prompt",
            "default_system_instructions",
            "default_initial_greeting",
            "default_personality",
            "default_temperature",
            "default_suggested_prompts",
            "default_enabled_tools",
            "default_tool_config",
            # Guidance surfaces
            "guardrails",
            "setup_checklist",
        ]
        read_only_fields = fields


class ChatbotTemplateMinimalSerializer(serializers.ModelSerializer):
    """
    Minimal read-only serializer embedded inside ChatbotDetailSerializer.
    Just enough for the frontend to know which template was used.
    """
    class Meta:
        model  = ChatbotTemplate
        # `category` lets the dashboard bot card show a type label
        # (e.g. "Real estate", "Clinic") next to the status.
        fields = ["id", "slug", "name", "icon", "category"]
        read_only_fields = fields


# ── Avatar ─────────────────────────────────────────────────────────────────────

class AvatarSerializer(serializers.ModelSerializer):
    class Meta:
        model  = Avatar
        fields = ["id", "image_url", "description",
                  "is_active", "is_premium", "is_custom_upload", "created_at"]
        read_only_fields = ["id", "created_at"]


# ── Chatbot — shared helpers ───────────────────────────────────────────────────

def _get_default_avatar():
    return Avatar.objects.filter(owner__isnull=True, is_active=True).first()

def _validate_avatar_id(value, user):
    if value is None:
        return None
    try:
        avatar = Avatar.objects.get(id=value, is_active=True)
        if avatar.owner is not None and avatar.owner != user:
            raise serializers.ValidationError(
                "You don't have permission to use this avatar."
            )
        return value
    except Avatar.DoesNotExist:
        raise serializers.ValidationError("Avatar not found or inactive.")


# ── ChatbotListSerializer — lightweight, no heavy relations ───────────────────

class ChatbotListSerializer(serializers.ModelSerializer):
    """Used in list responses — omits nested knowledge_source to stay fast."""
    avatar_url         = serializers.CharField(source="avatar.image_url",   read_only=True, allow_null=True)
    avatar_name        = serializers.SerializerMethodField()
    model              = serializers.SlugRelatedField(slug_field="api_id", read_only=True)
    model_display      = serializers.CharField(source="model.label",        read_only=True)
    last_updated_since = serializers.SerializerMethodField()
    source_count       = serializers.SerializerMethodField()
    total_chats        = serializers.SerializerMethodField()
    active_sessions    = serializers.SerializerMethodField()
    template           = ChatbotTemplateMinimalSerializer(read_only=True)

    class Meta:
        model  = Chatbot
        fields = [
            "id", "name", "display_name", "description",
            "personality", "is_active",
            "model", "model_display",
            "source_count",
            "total_chats", "active_sessions",
            "suggested_prompts",
            "template",
            "created_at", "updated_at", "last_updated_since",
            "avatar_url", "avatar_name", "avatar_preset",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_avatar_name(self, obj) -> str | None:
        return obj.avatar_name

    def get_source_count(self, obj) -> int:
        # Aggregate across every source the bot owns (M2O reverse FK).
        return obj.source_count

    def get_total_chats(self, obj) -> int:
        # Real conversation count — annotated on the list queryset to avoid an
        # N+1. Falls back to 0 when unannotated (e.g. the trash list) rather
        # than the fabricated placeholder the dashboard used to show.
        return int(getattr(obj, "total_chats", 0) or 0)

    def get_active_sessions(self, obj) -> int:
        # Conversations with activity in the last 24h (annotated on the list).
        return int(getattr(obj, "active_sessions", 0) or 0)

    def get_last_updated_since(self, obj) -> str | None:
        return f"{timesince(obj.updated_at)} ago" if obj.updated_at else None


# ── ChatbotDetailSerializer — full nested data for retrieve ───────────────────

class ChatbotDetailSerializer(serializers.ModelSerializer):
    """Used in retrieve responses — includes full nested knowledge_sources + avatar."""
    knowledge_sources  = KnowledgeSourceSerializer(many=True, read_only=True)
    avatar             = AvatarSerializer(read_only=True)
    avatar_url         = serializers.CharField(source="avatar.image_url",  read_only=True, allow_null=True)
    avatar_name        = serializers.SerializerMethodField()
    model              = serializers.SlugRelatedField(slug_field="api_id", read_only=True)
    model_display      = serializers.CharField(source="model.label",       read_only=True)
    last_updated_since = serializers.SerializerMethodField()
    source_count       = serializers.SerializerMethodField()
    template           = ChatbotTemplateMinimalSerializer(read_only=True)

    class Meta:
        model  = Chatbot
        fields = [
            "id", "name", "display_name", "description",
            "personality", "initial_greeting", "system_instructions",
            "temperature", "reply_length", "model", "model_display",
            "minimum_quality_tier", "maximum_quality_tier",
            "suggested_prompts",
            "enabled_tools", "tool_config",
            "template",
            "knowledge_sources", "source_count",
            "is_active", "created_at", "updated_at", "last_updated_since",
            "avatar", "avatar_url", "avatar_name", "avatar_preset",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "knowledge_sources"]

    def get_avatar_name(self, obj) -> str | None:
        return obj.avatar_name

    def get_source_count(self, obj) -> int:
        # Aggregate across every source the bot owns (M2O reverse FK).
        return obj.source_count

    def get_last_updated_since(self, obj) -> str | None:
        return f"{timesince(obj.updated_at)} ago" if obj.updated_at else None

    def to_representation(self, instance):
        # tool_config holds third-party API keys in plaintext. Mask secret-
        # looking values so they're never echoed back to clients (team members
        # included); the owner re-types a key to change it. ChatbotWriteSerializer
        # renders through this serializer, so write responses are masked too.
        data = super().to_representation(instance)
        if isinstance(data.get("tool_config"), dict):
            from apps.core.secret_mask import mask_secrets
            data["tool_config"] = mask_secrets(data["tool_config"])
        return data


# ── ChatbotWriteSerializer — create + update (writable fields only) ───────────

class ChatbotWriteSerializer(serializers.ModelSerializer):
    """
    Used for POST / PUT / PATCH.

    Creation flow with a template:
      POST { "name": "...", "template_slug": "customer_support", ... }
      → template defaults are merged in (user-supplied values win)
      → chatbot.template FK is set

    Creation flow without a template:
      POST { "name": "..." }
      → no pre-filling; chatbot.template stays null

    PATCH/PUT:
      template_slug is ignored on update — template is set at creation only.
    """
    avatar_id    = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    template_slug = serializers.SlugField(
        write_only=True,
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text=(
            "Optional. Pass one of the template slugs (e.g. 'customer_support') "
            "to pre-fill this chatbot's configuration from a template. "
            "Only used at creation time — ignored on update."
        ),
    )
    # Allow the caller to override suggested_prompts directly
    suggested_prompts = serializers.ListField(
        child=serializers.CharField(max_length=200),
        required=False,
        allow_empty=True,
        help_text="Clickable starter questions. Pre-filled from template; override here if needed.",
    )
    # Accept / return the provider model id ("gpt-5.5") rather than the FK pk, so
    # the API contract is unchanged. The queryset restricts writes to active
    # catalogue models (existence + active check). Plan-tier availability is
    # gated separately in the view via check_model_allowed (→ 402).
    model = serializers.SlugRelatedField(
        slug_field="api_id",
        queryset=AIModel.objects.filter(is_active=True),
        required=False,
    )

    class Meta:
        model  = Chatbot
        fields = [
            "name", "display_name", "description",
            "personality", "initial_greeting", "system_instructions",
            "temperature", "reply_length", "model", "is_active",
            "minimum_quality_tier", "maximum_quality_tier",
            "suggested_prompts",
            "enabled_tools", "tool_config",
            "avatar_id", "avatar_preset",
            "template_slug",
        ]

    def validate_name(self, value):
        # Friendly, per-user uniqueness check so a duplicate name returns a
        # clean 400 with a field error instead of the DB UniqueConstraint
        # (uniq_chatbot_user_name_alive) blowing up as a 500 IntegrityError.
        # Comparison is case-insensitive and whitespace-trimmed, scoped to the
        # requesting user's non-deleted bots, and excludes self on update.
        name = (value or "").strip()
        if not name:
            raise serializers.ValidationError("Please give this agent a name.")
        user = self.context["request"].user
        qs = Chatbot.objects.filter(user=user, name__iexact=name, is_deleted=False)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"You already have an agent named “{name}”. Pick a different name."
            )
        return name

    def validate_temperature(self, value):
        if not 0 <= value <= 1:
            raise serializers.ValidationError("Temperature must be between 0 and 1.")
        return value

    def validate(self, attrs):
        """Ensure the per-bot quality window is coherent: a concrete floor may
        not sit above a concrete ceiling. "auto" on either side is unbounded
        and always valid. We compare against the instance's current values on a
        PATCH so a one-sided update is checked against the persisted other side.
        The plan ceiling is enforced separately (clamped in the view)."""
        from apps.billing.services.gates_service import _QUALITY_ORDER

        inst = getattr(self, "instance", None)
        floor = attrs.get(
            "minimum_quality_tier",
            getattr(inst, "minimum_quality_tier", "auto") if inst else "auto",
        )
        ceil = attrs.get(
            "maximum_quality_tier",
            getattr(inst, "maximum_quality_tier", "auto") if inst else "auto",
        )
        if (
            floor in _QUALITY_ORDER
            and ceil in _QUALITY_ORDER
            and _QUALITY_ORDER.index(floor) > _QUALITY_ORDER.index(ceil)
        ):
            raise serializers.ValidationError(
                {"maximum_quality_tier":
                    "Maximum quality tier cannot be lower than the minimum."}
            )
        return attrs

    def validate_enabled_tools(self, value):
        # Keep only keys that map to a currently-registered tool. Silently
        # dropping unknown keys (instead of erroring) means retiring a tool never
        # blocks editing a bot that still has the old key stored — the stale key
        # is just removed on the next save.
        from apps.chatbots.tools import all_tool_keys
        known = set(all_tool_keys())
        return [k for k in (value or []) if k in known]

    def validate_avatar_id(self, value):
        return _validate_avatar_id(value, self.context["request"].user)

    def validate_template_slug(self, value):
        if not value:
            return None
        try:
            return ChatbotTemplate.objects.get(slug=value, is_active=True)
        except ChatbotTemplate.DoesNotExist:
            raise serializers.ValidationError(
                f"Template '{value}' not found or is no longer active."
            )

    @transaction.atomic
    def create(self, validated_data):
        user      = validated_data.pop("user", None) or self.context["request"].user
        avatar_id = validated_data.pop("avatar_id", None)
        template  = validated_data.pop("template_slug", None)  # already resolved to instance by validate_

        # Apply template defaults — user-supplied values in validated_data win
        if template:
            validated_data = template.apply_to_chatbot_data(validated_data)

        avatar  = Avatar.objects.get(id=avatar_id) if avatar_id else _get_default_avatar()
        chatbot = Chatbot.objects.create(
            user=user,
            avatar=avatar,
            template=template,
            **validated_data,
        )
        # NOTE: we used to auto-create an empty website-type KnowledgeSource
        # here so the OneToOne would be populated. That produced a confusing
        # "Processing" row in the Sources UI for every new bot, even when the
        # user hadn't added any knowledge yet. Bots now start with no source;
        # the chat consumer and the knowledge_search tool already handle
        # `knowledge_source is None` gracefully (LLM-only fallback). The user
        # attaches knowledge explicitly via the Sources page.
        return chatbot

    @transaction.atomic
    def update(self, instance, validated_data):
        # template_slug is ignored on update
        validated_data.pop("template_slug", None)

        # Round-trip safe secrets: tool_config is masked on read, so a client
        # that loaded the bot and saves it back sends the mask sentinel for any
        # secret it didn't change — restore the stored value instead of writing
        # "••••" over a real API key.
        if "tool_config" in validated_data:
            from apps.core.secret_mask import unmask_secrets
            validated_data["tool_config"] = unmask_secrets(
                validated_data["tool_config"], instance.tool_config or {}
            )

        avatar_id = validated_data.pop("avatar_id", None)
        if avatar_id is not None:
            instance.avatar = (
                _get_default_avatar() if avatar_id == ""
                else Avatar.objects.get(id=avatar_id)
            )
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance

    def to_representation(self, instance):
        """Return full detail representation after write."""
        return ChatbotDetailSerializer(instance, context=self.context).data


# ── Backward-compat alias ──────────────────────────────────────────────────────
# Old code that imports `ChatbotSerializer` continues to work.
ChatbotSerializer = ChatbotDetailSerializer


# ==========================================================
# Message Serializer
# ==========================================================
class MessageSerializer(serializers.ModelSerializer):
    """Serializer for chat messages.

    The model/tier that produced each reply is deliberately NOT exposed here —
    model selection is a backend-only concern (still persisted on the message
    metadata + RoutingDecision for internal analytics), so it never surfaces in
    the dashboard chat log.
    """
    role_display = serializers.CharField(source="get_role_display", read_only=True)
    # Catalog cards shown to the visitor with this reply (suggest_from_catalog)
    # — exposed so the dashboard transcript mirrors what the visitor saw.
    # Only this key is surfaced, never the whole internal metadata blob.
    catalog_cards = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            "id", "role", "role_display", "content",
            "cited_sources", "created_at",
            "rating", "rating_comment", "catalog_cards",
        ]
        read_only_fields = fields

    def get_catalog_cards(self, obj):
        meta = obj.metadata or {}
        return meta.get("catalog_cards") or None

    def validate_cited_sources(self, value):
        if value and not isinstance(value, (list, dict, str)):
            raise serializers.ValidationError("Cited sources must be a valid JSON object or string.")
        return value


# ==========================================================
# Conversation Serializer
# ==========================================================
class ConversationSerializer(serializers.ModelSerializer):
    """Serializer for conversation details."""
    messages = MessageSerializer(many=True, read_only=True)
    message_count = serializers.IntegerField(read_only=True)
    last_message_preview = serializers.SerializerMethodField()
    # Visitor-rating tallies for this conversation. Populated by the list
    # view's annotation; fall back to a live count for the detail view.
    positive_count = serializers.SerializerMethodField()
    negative_count = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id", "chatbot", "title", "source", "message_count",
            "last_message_preview",
            "positive_count", "negative_count",
            "is_active", "needs_human", "human_active", "handoff_reason", "handoff_at",
            "visitor_metadata",
            "created_at", "updated_at", "messages",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_last_message_preview(self, obj):
        last_msg = obj.messages.order_by("-created_at").first()
        return (last_msg.content[:80] + "...") if last_msg else None

    def get_positive_count(self, obj):
        # Prefer the queryset annotation (cheap, set by ConversationListView);
        # fall back to a live count for single-object (detail) requests.
        val = getattr(obj, "positive_count", None)
        if val is not None:
            return val
        return obj.messages.filter(rating=Message.RATING_UP).count()

    def get_negative_count(self, obj):
        val = getattr(obj, "negative_count", None)
        if val is not None:
            return val
        return obj.messages.filter(rating=Message.RATING_DOWN).count()


class ConversationListSerializer(ConversationSerializer):
    """Inbox LIST variant — omits the heavy nested `messages` array.

    The old list response embedded every message of every conversation, so a
    busy inbox was a multi-thousand-message payload. The inbox loads each
    transcript on demand (GET /conversations/<id>/messages/), so the list only
    needs scalars + a preview. Rating tallies and the preview come from the
    queryset annotations set by ConversationListView (no per-row N+1).
    """
    positive_count       = serializers.IntegerField(read_only=True)
    negative_count       = serializers.IntegerField(read_only=True)
    last_message_preview = serializers.SerializerMethodField()
    # Timestamp of the latest message (model field, stamped on every message).
    # The inbox shows and sorts by this — updated_at is unreliable (touched
    # by admin-side saves like mark-viewed/takeover/resolve).
    last_message_at      = serializers.DateTimeField(read_only=True)
    # True when the latest message is newer than the owner's last view — the
    # SAME definition the sidebar badge uses (ConversationCountView), so the
    # badge count and the highlighted rows always agree.
    unread               = serializers.SerializerMethodField()

    class Meta(ConversationSerializer.Meta):
        fields = [f for f in ConversationSerializer.Meta.fields if f != "messages"] + ["last_message_at", "unread"]

    def get_unread(self, obj):
        last = obj.last_message_at
        if last is None:
            return False
        return obj.last_viewed_at is None or last > obj.last_viewed_at

    def get_last_message_preview(self, obj):
        content = getattr(obj, "last_preview", None)
        if content is None:
            return None
        return (content[:80] + "...") if content else None


# ==========================================================
# Chat Message Serializer
# ==========================================================
class ChatMessageSerializer(serializers.Serializer):
    """Serializer for sending a user message to the chatbot."""
    message = serializers.CharField(required=True, max_length=5000)
    conversation_id = serializers.UUIDField(required=False, allow_null=True)
    # Dashboard "Test your bot" panel sets preview=True. Preview turns are
    # generated normally but NOT persisted and NOT metered, so they never
    # appear in the conversations inbox or count toward analytics/usage.
    preview = serializers.BooleanField(required=False, default=False)
    # Optional client-supplied history for stateless preview multi-turn
    # context (preview turns aren't saved server-side). Ignored for
    # non-preview requests, which rebuild history from the DB.
    history = serializers.ListField(
        child=serializers.DictField(), required=False, default=list,
        max_length=100,  # bound client-supplied transcript (memory/cost guard)
    )

    def validate_message(self, value):
        if not value.strip():
            raise serializers.ValidationError("Message cannot be empty.")
        return value.strip()

    def validate(self, data):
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