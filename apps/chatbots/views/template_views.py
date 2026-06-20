# apps/chatbots/views/template_views.py
#
# Template endpoints:
#   GET  /api/v1/chatbot/templates/          — list all active templates (picker)
#   GET  /api/v1/chatbot/templates/<slug>/   — single template detail (pre-fill data)
#   GET  /api/v1/chatbot/<id>/setup-checklist/  — setup checklist for a created chatbot

from __future__ import annotations

import logging

from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.chatbots.models import Chatbot, ChatbotTemplate
from apps.chatbots.serializers import ChatbotTemplateSerializer

logger = logging.getLogger(__name__)


class ToolCatalogView(APIView):
    """
    GET /api/v1/chatbot/tools/catalog/

    Returns metadata for every available tool/capability so the frontend can
    render the "Skills" toggle grid. `requires_config` flags the tools that
    need per-bot settings (the 🔧 icon).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from apps.chatbots.tools import catalog
        return Response({"tools": catalog()}, status=status.HTTP_200_OK)


class ModelCatalogView(APIView):
    """
    GET /api/v1/chatbot/models/catalog/

    Active AI models for the Behaviour-tab picker, ordered for display. Each
    entry: { value, label, sub, badge, min_tier, is_reasoning, provider,
    available_from, requiresPaidPlan }.

    `requiresPaidPlan` is computed per-caller from their effective plan tier
    (gates_service): the picker greys out and disables those rows so a user can
    never click a model their plan can't save. It mirrors the hard gate
    (check_model_allowed → 402) the save path already enforces — this just moves
    the feedback up-front. `provider` + `available_from` feed the hover card.
    """
    permission_classes = [permissions.IsAuthenticated]

    # Human-readable plan each model min_tier first unlocks on — drives the
    # hover card's availability line. Mirrors AIModel.badge / the plan ladder.
    _AVAILABLE_FROM = {
        "trial": "every plan",
        "mini":  "the Launch plan",
        "mixed": "the Growth plan",
        "all":   "the Scale plan",
    }

    def get(self, request):
        from apps.chatbots.models import AIModel
        from apps.billing.services import gates_service

        # `is_model_allowed` routes through the new quality-tier predicate when
        # the user's plan has been migrated, and falls back to the legacy
        # model_tier path otherwise. The catalog stays consistent with what
        # check_model_allowed enforces on save.
        user_quality_tiers = gates_service.effective_quality_tiers(request.user)
        quality_labels = dict(AIModel.QUALITY_TIER_CHOICES)

        # Resolve the allowed-model set ONCE (was an N+1: is_model_allowed()
        # re-queried the subscription for every model in the loop). None = "any
        # model" on an unrestricted plan.
        allowed_models = gates_service.allowed_models_for_user(request.user)

        models = []
        for m in AIModel.objects.filter(is_active=True):
            locked = not (allowed_models is None or m.api_id in allowed_models)
            models.append({
                "value":              m.api_id,
                "label":              m.label,
                "sub":                m.description,
                "badge":              m.badge,
                "min_tier":           m.min_tier,
                # New quality-tier surface — the rewritten picker reads these.
                "quality_tier":       m.quality_tier,
                "quality_tier_label": quality_labels.get(m.quality_tier, ""),
                "is_reasoning":       m.is_reasoning,
                "provider":           m.get_provider_display(),
                "available_from":     self._AVAILABLE_FROM.get(m.min_tier, ""),
                "requiresPaidPlan":   locked,
            })
        return Response(
            {
                "models": models,
                # The user's allowed quality tiers — lets the picker group/filter
                # without re-deriving from min_tier.
                "user_quality_tiers": list(user_quality_tiers),
            },
            status=status.HTTP_200_OK,
        )


class ImproveInstructionsView(APIView):
    """
    POST /api/v1/chatbots/chatbot/<id>/improve-instructions/

    Body: { "instructions": "<current draft, optional>" }
    Returns: { "improved": "<rewritten instructions>" }

    Powers the Behaviour tab's "Improve with AI" button — a one-shot LLM
    rewrite of the bot's system instructions.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chatbot_id):
        chatbot = get_object_or_404(
            Chatbot, id=chatbot_id, user=request.user, is_deleted=False
        )
        draft = (request.data.get("instructions") or "").strip()

        from apps.chatbots.services.chatbot_service import improve_system_instructions
        try:
            improved = improve_system_instructions(chatbot, draft)
        except RuntimeError:
            return Response(
                {"detail": "AI suggestions aren’t available right now."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception:
            logger.exception("improve_system_instructions failed for %s", chatbot_id)
            return Response(
                {"detail": "Could not generate a suggestion. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not improved:
            return Response(
                {"detail": "No suggestion was generated. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"improved": improved}, status=status.HTTP_200_OK)


class TemplateListView(generics.ListAPIView):
    """
    GET /api/v1/chatbot/templates/

    Returns all active templates ordered by sort_order.
    Used to render the template picker on the chatbot creation screen.

    No authentication required — picker may be shown before login on marketing pages.
    If you want to restrict it, swap AllowAny for IsAuthenticated.
    """
    serializer_class   = ChatbotTemplateSerializer
    permission_classes = [permissions.AllowAny]
    queryset           = ChatbotTemplate.objects.filter(is_active=True).order_by("sort_order")


class TemplateDetailView(generics.RetrieveAPIView):
    """
    GET /api/v1/chatbot/templates/<slug>/

    Returns full template data for a single slug.
    Used when the frontend needs to re-fetch defaults (e.g. user switches template
    mid-flow without a page reload).
    """
    serializer_class   = ChatbotTemplateSerializer
    permission_classes = [permissions.AllowAny]
    lookup_field       = "slug"
    queryset           = ChatbotTemplate.objects.filter(is_active=True)


class ChatbotSetupChecklistView(APIView):
    """
    GET /api/v1/chatbot/<chatbot_id>/setup-checklist/

    Returns the setup checklist from the chatbot's template (if any),
    plus a `completed` flag for each step derived from the chatbot's current state.

    Completion heuristics (extensible):
      - "document" / "url" steps → completed when knowledge_source has content
      - "integration" steps     → always false (requires external verification)
      - "config" steps          → completed when the relevant Chatbot field is non-empty

    This endpoint is called after chatbot creation to drive the onboarding checklist UI.
    """
    permission_classes = [permissions.IsAuthenticated]

    # Maps checklist item keys to Chatbot field names for "config" type auto-completion.
    CONFIG_KEY_TO_FIELD = {
        "escalation_contact":     "system_instructions",
        "qualification_questions": "system_instructions",
        "next_step_url":          "system_instructions",
        "demo_link":              "system_instructions",
    }

    def get(self, request, chatbot_id):
        chatbot = get_object_or_404(
            Chatbot.objects.select_related("template").prefetch_related("knowledge_sources"),
            id=chatbot_id,
            user=request.user,
            is_deleted=False,
        )

        if not chatbot.template:
            return Response({
                "has_template": False,
                "checklist":    [],
                "message":      "This chatbot was created without a template.",
            })

        # Derive a simple "has knowledge" flag across every attached source.
        has_knowledge = any(
            (ks.total_content_size or 0) > 0
            for ks in chatbot.knowledge_sources.all()
        )

        checklist = []
        for step in chatbot.template.setup_checklist:
            key       = step.get("key", "")
            step_type = step.get("type", "")

            if step_type in ("document", "url"):
                completed = has_knowledge
            elif step_type == "config":
                field = self.CONFIG_KEY_TO_FIELD.get(key)
                completed = bool(field and getattr(chatbot, field, ""))
            else:
                # "integration" and unknown types require manual verification
                completed = False

            checklist.append({
                **step,
                "completed": completed,
            })

        total     = len(checklist)
        done      = sum(1 for s in checklist if s["completed"])
        pct       = round((done / total) * 100) if total else 0

        return Response({
            "has_template":     True,
            "template_slug":    chatbot.template.slug,
            "template_name":    chatbot.template.name,
            "checklist":        checklist,
            "progress": {
                "total":      total,
                "completed":  done,
                "percentage": pct,
            },
        })
