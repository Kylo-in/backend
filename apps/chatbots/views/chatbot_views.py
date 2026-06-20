# apps/chatbots/views/chatbot_views.py
#
# Chatbot CRUD + Identity — list, create, retrieve, update, destroy, identity.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import logging

# ── Django ────────────────────────────────────────────────────────────────────
from django.db import IntegrityError, transaction
from django.db import models as django_models
from django.shortcuts import get_object_or_404
from django.utils import timezone

# ── DRF ───────────────────────────────────────────────────────────────────────
from rest_framework import generics, permissions, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

# Django's PermissionDenied (raised by gates_service) is distinct from DRF's
# — alias it so we can catch the right exception class.
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

# ── Local — same app ──────────────────────────────────────────────────────────
from apps.chatbots.models import AIModel, Avatar, Chatbot
from apps.chatbots.serializers import (
    AvatarSerializer,
    ChatbotListSerializer,
    ChatbotDetailSerializer,
    ChatbotWriteSerializer,
)

# ── Local — other apps ────────────────────────────────────────────────────────
from apps.billing.services.gates_service import (
    check_can_create_or_edit_chatbot,
    check_chatbot_limit,
    check_chatbot_usage_allowed,
    check_message_limit,
    check_model_allowed,
    clamp_quality_bound,
    is_model_allowed,
    resolve_allowed_model,
)

# Team / multi-user account scoping. Members operate within their owner's
# account, so chatbots are scoped to the account owner and create/edit/delete
# are gated by the member's permissions.
from apps.users.services.team import account_owner, can as team_can

logger = logging.getLogger(__name__)


def _require_team_permission(user, action):
    """Raise 403 unless `user` may perform `action` on the account's chatbots."""
    if not team_can(user, action):
        raise PermissionDenied(
            f"You don't have permission to {action} chatbots in this account."
        )


class PaymentRequired(Exception):
    """Internal sentinel — caught by create()/update() and translated to 402."""


# ── Chatbot CRUD ──────────────────────────────────────────────────────────────

class ChatbotListCreateView(generics.ListCreateAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        if self.request.method == "POST":
            return ChatbotWriteSerializer
        return ChatbotListSerializer

    def get_queryset(self):
        from django.db.models import Count, Q
        from django.utils import timezone
        from datetime import timedelta

        since = timezone.now() - timedelta(hours=24)
        return (
            Chatbot.objects.filter(user=account_owner(self.request.user), is_deleted=False)
            .select_related("avatar", "model")
            .prefetch_related("knowledge_sources")
            # Real fleet stats for the dashboard (replaces fabricated placeholders).
            .annotate(
                total_chats=Count("conversations", distinct=True),
                active_sessions=Count(
                    "conversations",
                    filter=Q(conversations__last_message_at__gte=since),
                    distinct=True,
                ),
            )
        )

    def perform_create(self, serializer):
        # Team members need the 'create' permission; the bot is created under —
        # and the plan limit checked against — the account owner.
        _require_team_permission(self.request.user, "create")
        owner = account_owner(self.request.user)
        # gates_service raises Django's PermissionDenied. We translate that to
        # a 402 Payment Required so the frontend's shared limit-handler can
        # route the user into the upgrade flow uniformly (same shape as the
        # chat/widget endpoints).
        #
        # The check + save run in one transaction with `lock=True` so the
        # Subscription row is locked for the duration: two concurrent POSTs at
        # max_chatbots-1 serialise here, the second sees the first's committed
        # row in the count, and only one wins (closes H2 TOCTOU).
        try:
            with transaction.atomic():
                check_chatbot_limit(owner, lock=True)
                # Customers buy quality TIERS, not model names. The global
                # default model (gpt-5-nano) lives in the nano tier, which only
                # Free permits — so a brand-new bot on a paid plan would carry a
                # model its plan can't run. Don't hard-reject: CLAMP to the
                # plan's cheapest in-plan model (e.g. Launch → GPT-4o Mini).
                # This also clamps an explicit over-tier pick DOWN (never up),
                # so there's no cost leak. The only 402 from create is now the
                # genuine chatbot-count limit, so its "limit_reached" code is
                # finally accurate.
                # Per-bot tier bounds (architecture §6): never persist a
                # ceiling/floor above the plan max — clamp DOWN, same spirit as
                # the model clamp below. Routing enforces the plan cap too, but
                # storing a clean in-plan value keeps the saved bot honest.
                for _f in ("minimum_quality_tier", "maximum_quality_tier"):
                    if _f in serializer.validated_data:
                        serializer.validated_data[_f] = clamp_quality_bound(
                            owner, serializer.validated_data[_f]
                        )

                _m = serializer.validated_data.get("model")
                requested = _m.api_id if _m else None
                if requested is None or not is_model_allowed(owner, requested):
                    resolved_id = resolve_allowed_model(owner, requested)
                    model_obj = AIModel.objects.filter(
                        api_id=resolved_id, is_active=True
                    ).first()
                    serializer.save(user=owner, model=model_obj)
                else:
                    serializer.save(user=owner)
        except DjangoPermissionDenied as e:
            self._limit_error = str(e)
            raise PaymentRequired(str(e))

    def create(self, request, *args, **kwargs):
        # Override so PaymentRequired surfaces as 402 instead of DRF's default 403.
        try:
            return super().create(request, *args, **kwargs)
        except PaymentRequired as exc:
            return Response(
                {"detail": str(exc), "code": "limit_reached"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )


class ChatbotDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        if self.request.method in ("PUT", "PATCH"):
            return ChatbotWriteSerializer
        return ChatbotDetailSerializer

    def get_queryset(self):
        return (
            Chatbot.objects.filter(user=account_owner(self.request.user), is_deleted=False)
            .select_related("avatar", "model")
            .prefetch_related("knowledge_sources")
        )

    def perform_update(self, serializer):
        """
        Gate edits behind the member 'edit' permission AND the same lock state
        as creation. Trial-expired and halted accounts can still READ their
        bots (so they can audit data before paying) but cannot mutate them.
        Existing usage is gated separately at the chat endpoints.
        """
        _require_team_permission(self.request.user, "edit")
        owner = account_owner(self.request.user)
        try:
            check_can_create_or_edit_chatbot(owner)
            # Only present on a PATCH that actually changes the model; absent
            # keys are left untouched so we don't gate unrelated edits.
            if "model" in serializer.validated_data:
                check_model_allowed(owner, serializer.validated_data["model"].api_id)
            # Clamp any per-bot tier bound DOWN to the plan max (never up), so a
            # saved bound can't advertise a tier the plan can't run.
            for _f in ("minimum_quality_tier", "maximum_quality_tier"):
                if _f in serializer.validated_data:
                    serializer.validated_data[_f] = clamp_quality_bound(
                        owner, serializer.validated_data[_f]
                    )
        except DjangoPermissionDenied as e:
            raise PaymentRequired(str(e))
        serializer.save()

    def update(self, request, *args, **kwargs):
        try:
            return super().update(request, *args, **kwargs)
        except PaymentRequired as exc:
            return Response(
                {"detail": str(exc), "code": "subscription_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

    def perform_destroy(self, instance):
        """Soft-delete: hide from owner, disable embed/chat, keep data."""
        _require_team_permission(self.request.user, "delete")
        logger.info(
            "Soft-deleting chatbot %s (%s) for user %s",
            instance.id, instance.name, self.request.user.email,
        )
        instance.is_deleted       = True
        instance.deleted_at       = timezone.now()
        instance.is_active        = False
        instance.is_embed_enabled = False
        instance.save(update_fields=[
            "is_deleted", "deleted_at", "is_active",
            "is_embed_enabled", "updated_at",
        ])
        logger.info("Chatbot %s soft-deleted.", instance.id)


# ── Trash / Restore ───────────────────────────────────────────────────────────

class ChatbotTrashListView(generics.ListAPIView):
    """
    GET — the user's soft-deleted bots ("trash"), newest deletion first.

    These rows are hidden from the main dashboard (ChatbotListCreateView
    filters is_deleted=False) and don't count against any plan limit, but
    remain restorable until the retention purge removes them permanently.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class   = ChatbotListSerializer

    def get_queryset(self):
        return (
            Chatbot.objects.filter(user=account_owner(self.request.user), is_deleted=True)
            .select_related("avatar", "model")
            .prefetch_related("knowledge_sources")
            .order_by("-deleted_at")
        )


class ChatbotRestoreView(APIView):
    """
    POST /chatbot/<pk>/restore/ — bring a soft-deleted bot back to life.

    Restore is gated exactly like creation: a restored bot re-occupies an
    active slot, so it must fit the plan's max_chatbots. If the user
    soft-deleted this bot to free a slot and has since created another,
    restore is blocked (402) until they free a slot or upgrade — this is the
    "restore must fit current limits" rule and mirrors GitHub/Figma trash.

    A second gate guards the name: the partial unique constraint
    (uniq_chatbot_user_name_alive) only covers alive rows, so another bot may
    have taken this name while it sat in the trash. We surface that as a 409
    rather than letting the DB raise.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        # Restore re-occupies an active slot — gate it like creation, and scope
        # to the account (not the raw user) so team isolation holds.
        _require_team_permission(request.user, "create")
        owner = account_owner(request.user)
        bot = get_object_or_404(
            Chatbot, id=pk, user=owner, is_deleted=True
        )

        # 2) Name-collision gate (pre-check for a friendly message). Run before
        #    we open the slot-gate transaction so a clash short-circuits without
        #    holding the Subscription lock.
        clash = (
            Chatbot.objects
            .filter(user=owner, is_deleted=False, name=bot.name)
            .exclude(pk=bot.pk)
            .exists()
        )
        if clash:
            return Response(
                {
                    "detail": (
                        f"You already have an active chatbot named "
                        f"“{bot.name}”. Rename it first, then restore."
                    ),
                    "code": "name_conflict",
                },
                status=status.HTTP_409_CONFLICT,
            )

        # 1) Slot gate + restore in one locked transaction. check_chatbot_limit
        #    counts only is_deleted=False rows, so this still-deleted bot is
        #    excluded from the count until we flip is_deleted below — and
        #    lock=True serialises a concurrent create/restore that would
        #    otherwise let both slip past max_chatbots (H3 slot TOCTOU).
        bot.is_deleted       = False
        bot.deleted_at       = None
        bot.is_active        = True
        bot.is_embed_enabled = True
        try:
            with transaction.atomic():
                check_chatbot_limit(owner, lock=True)
                bot.save(update_fields=[
                    "is_deleted", "deleted_at", "is_active",
                    "is_embed_enabled", "updated_at",
                ])
        except DjangoPermissionDenied as exc:
            return Response(
                {"detail": str(exc), "code": "limit_reached"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )
        except IntegrityError:
            # Race: a concurrent create grabbed the name between check and save.
            return Response(
                {
                    "detail": "That name was just taken. Rename and try again.",
                    "code": "name_conflict",
                },
                status=status.HTTP_409_CONFLICT,
            )

        logger.info("Chatbot %s restored for user %s", bot.id, request.user.email)
        return Response(
            ChatbotDetailSerializer(bot, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


# ── Identity ──────────────────────────────────────────────────────────────────

class ChatbotIdentityView(APIView):
    """
    GET  — Returns current identity data + available avatars.
    POST — Saves identity step (display_name, initial_greeting, personality,
           system_instructions, avatar).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chatbot_id):
        owner = account_owner(request.user)
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=owner, is_deleted=False)

        avatars = Avatar.objects.filter(
            is_active=True,
        ).filter(
            django_models.Q(owner__isnull=True) | django_models.Q(owner=owner)
        ).order_by("created_at")

        return Response({
            "chatbot_id":          str(chatbot.id),
            "name":                chatbot.name,
            "description":         chatbot.description,
            "display_name":        chatbot.display_name,
            "initial_greeting":    chatbot.initial_greeting,
            "personality":         chatbot.personality,
            "system_instructions": chatbot.system_instructions,
            "bot_mode":            chatbot.bot_mode,
            "avatar_preset":       chatbot.avatar_preset,
            "avatar": {
                "id":        str(chatbot.avatar.id) if chatbot.avatar else None,
                "image_url": chatbot.avatar.image_url if chatbot.avatar else None,
            },
            "available_avatars": AvatarSerializer(avatars, many=True).data,
        })

    def post(self, request, chatbot_id):
        # Editing identity is a mutation — gate on the member 'edit' permission
        # and scope to the account owner (team isolation).
        _require_team_permission(request.user, "edit")
        owner = account_owner(request.user)
        # Trial-expired / halted users can READ identity but cannot mutate it.
        try:
            check_can_create_or_edit_chatbot(owner)
        except DjangoPermissionDenied as exc:
            return Response(
                {"detail": str(exc), "code": "subscription_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=owner, is_deleted=False)

        # All identity fields are PATCH-style: only validate the ones present.
        data = request.data
        update_fields = ["updated_at"]

        def _present(key):
            return key in data and data.get(key) is not None

        if _present("name"):
            name = (data.get("name") or "").strip()
            if not name:
                raise ValidationError({"name": "Name cannot be empty."})
            if len(name) > 200:
                raise ValidationError({"name": "Name must be 200 characters or fewer."})
            chatbot.name = name
            update_fields.append("name")

        if _present("description"):
            chatbot.description = data.get("description") or ""
            update_fields.append("description")

        if _present("display_name"):
            display_name = (data.get("display_name") or "").strip()
            if len(display_name) > 20:
                raise ValidationError({"display_name": "Display name must be 20 characters or fewer."})
            chatbot.display_name = display_name
            update_fields.append("display_name")

        if _present("initial_greeting"):
            greeting = data.get("initial_greeting") or ""
            if len(greeting) > 300:
                raise ValidationError({"initial_greeting": "Greeting must be 300 characters or fewer."})
            chatbot.initial_greeting = greeting
            update_fields.append("initial_greeting")

        if _present("personality"):
            personality = data.get("personality")
            valid_personalities = [p[0] for p in Chatbot.PERSONALITY_CHOICES]
            if personality not in valid_personalities:
                raise ValidationError({"personality": f"Choose from: {valid_personalities}"})
            chatbot.personality = personality
            update_fields.append("personality")

        if _present("system_instructions"):
            chatbot.system_instructions = data.get("system_instructions") or ""
            update_fields.append("system_instructions")

        if _present("avatar_preset"):
            preset = (data.get("avatar_preset") or "").strip()
            if len(preset) > 32:
                raise ValidationError({"avatar_preset": "Preset id must be 32 characters or fewer."})
            chatbot.avatar_preset = preset
            update_fields.append("avatar_preset")

        if _present("avatar_id"):
            avatar_id = data.get("avatar_id")
            if avatar_id in ("", None):
                # Explicit clear — fall back to preset / default
                chatbot.avatar = None
            else:
                try:
                    avatar = Avatar.objects.get(id=avatar_id, is_active=True)
                except Avatar.DoesNotExist:
                    raise ValidationError({"avatar_id": "Avatar not found."})
                if avatar.owner is not None and avatar.owner != request.user:
                    raise PermissionDenied("You don't have permission to use this avatar.")
                chatbot.avatar = avatar
            update_fields.append("avatar")

        # Mode flip side-effects: when switching INTO ai_with_live_chat, auto-
        # enable the transfer_to_human tool so the wizard works as advertised.
        if _present("bot_mode"):
            bot_mode = data.get("bot_mode")
            valid_modes = [m[0] for m in Chatbot.MODE_CHOICES]
            if bot_mode not in valid_modes:
                raise ValidationError({"bot_mode": f"Choose from: {valid_modes}"})
            if bot_mode != chatbot.bot_mode:
                chatbot.bot_mode = bot_mode
                update_fields.append("bot_mode")
                if bot_mode == Chatbot.MODE_AI_WITH_LIVE_CHAT:
                    tools = list(chatbot.enabled_tools or [])
                    if "transfer_to_human" not in tools:
                        tools.append("transfer_to_human")
                        chatbot.enabled_tools = tools
                        update_fields.append("enabled_tools")

        chatbot.save(update_fields=update_fields)

        return Response({
            "message":             "Identity saved successfully.",
            "chatbot_id":          str(chatbot.id),
            "name":                chatbot.name,
            "description":         chatbot.description,
            "display_name":        chatbot.display_name,
            "initial_greeting":    chatbot.initial_greeting,
            "personality":         chatbot.personality,
            "system_instructions": chatbot.system_instructions,
            "bot_mode":            chatbot.bot_mode,
            "avatar_preset":       chatbot.avatar_preset,
            "avatar": {
                "id":        str(chatbot.avatar.id) if chatbot.avatar else None,
                "image_url": chatbot.avatar.image_url if chatbot.avatar else None,
            },
        }, status=status.HTTP_200_OK)


# ── Preview / test-chat token ─────────────────────────────────────────────────

class ChatbotPreviewTokenView(APIView):
    """
    GET /chatbot/<pk>/preview-token/

    Mints a short-lived, signed token that authorises an EPHEMERAL preview chat
    (see services/preview_token.py). Owner-only — this is the trust anchor that
    lets the public widget endpoint safely run an unmetered, unstored test chat
    without exposing that capability to anonymous visitors.

    Works for any of the owner's live bots, including ones that aren't embed-
    enabled yet, so they can be tested before deployment.

    Subscription-gated: a trial-expired / halted / cancelled owner cannot mint
    a token. Without this gate, a blocked owner could mint a token once and
    then curl-loop the widget endpoint indefinitely (the widget's subscription
    check used to live INSIDE the non-preview branch, so the preview path
    bypassed it). The gate now lives at both surfaces — defense in depth.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        from apps.chatbots.services.preview_token import (
            make_preview_token, PREVIEW_TOKEN_TTL_SECONDS,
        )

        # Refuse to mint for blocked owners or owners at their conversation
        # cap. Even though preview itself doesn't increment the counter, we
        # mirror the gate the dashboard ChatbotChatView applies — both LLM
        # call paths cost money, both need the same gating.
        owner = account_owner(request.user)
        try:
            check_chatbot_usage_allowed(owner)
            check_message_limit(owner)
        except DjangoPermissionDenied as exc:
            return Response(
                {"detail": str(exc), "code": "subscription_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        chatbot = get_object_or_404(Chatbot, id=pk, user=owner, is_deleted=False)
        return Response({
            "preview_token": make_preview_token(chatbot),
            "expires_in":    PREVIEW_TOKEN_TTL_SECONDS,
        })
