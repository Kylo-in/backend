# apps/analytics/views.py
#
# Analytics API — read-only aggregated stats.
# Data is pre-computed by Celery tasks; views only query + serialize.

from __future__ import annotations

import logging
from datetime import timedelta

from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.analytics.models import DailyStats
from apps.analytics.serializers import DailyStatsSerializer
from apps.analytics.scoping import scope_queryset
from apps.chatbots.models import Message
from apps.users.services.team import account_owner

logger = logging.getLogger(__name__)

# ── Pagination constant (§6) ──────────────────────────────────────────────────
DEFAULT_DAYS = 30
MAX_DAYS     = 90


# ── Summary KPIs ─────────────────────────────────────────────────────────────

class AnalyticsSummaryView(APIView):
    """
    GET /api/v1/analytics/summary/?days=30&chatbot_id=<uuid>

    Returns top-level KPIs for the requested period:
      total_conversations, resolved, escalated, resolution_rate, avg_response_time_s
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        days       = min(int(request.query_params.get("days", DEFAULT_DAYS)), MAX_DAYS)
        chatbot_id = request.query_params.get("chatbot_id")
        since      = timezone.now().date() - timedelta(days=days)

        qs = scope_queryset(account_owner(request.user), DailyStats.objects.filter(date__gte=since))
        if chatbot_id:
            qs = qs.filter(chatbot_id=chatbot_id)

        agg = qs.aggregate(
            total=Sum("total_conversations"),
            resolved=Sum("resolved"),
            escalated=Sum("escalated"),
            messages=Sum("total_messages"),
            avg_rt=Avg("avg_response_time_s"),
        )

        total    = agg["total"] or 0
        resolved = agg["resolved"] or 0
        return Response({
            "days":               days,
            "total_conversations": total,
            "resolved":           resolved,
            "escalated":          agg["escalated"] or 0,
            "total_messages":     agg["messages"] or 0,
            "resolution_rate":    round(resolved / total * 100, 1) if total else 0.0,
            "avg_response_time_s": round(agg["avg_rt"], 2) if agg["avg_rt"] else None,
        })


# ── Daily volume series ───────────────────────────────────────────────────────

class AnalyticsVolumeView(APIView):
    """
    GET /api/v1/analytics/volume/?days=30&chatbot_id=<uuid>

    Returns a time series of daily conversation counts for charting.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        days       = min(int(request.query_params.get("days", DEFAULT_DAYS)), MAX_DAYS)
        chatbot_id = request.query_params.get("chatbot_id")
        since      = timezone.now().date() - timedelta(days=days)

        qs = scope_queryset(
            account_owner(request.user),
            DailyStats.objects.filter(date__gte=since).order_by("date"),
        )
        if chatbot_id:
            qs = qs.filter(chatbot_id=chatbot_id)

        return Response(DailyStatsSerializer(qs, many=True).data)


# ── Per-bot breakdown ─────────────────────────────────────────────────────────

class AnalyticsByBotView(APIView):
    """
    GET /api/v1/analytics/by-bot/?days=30

    Returns aggregated stats grouped by chatbot for the bar chart.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        days  = min(int(request.query_params.get("days", DEFAULT_DAYS)), MAX_DAYS)
        since = timezone.now().date() - timedelta(days=days)

        qs = scope_queryset(
            account_owner(request.user),
            DailyStats.objects.filter(date__gte=since)
            .values("chatbot_id", "chatbot__name")
            .annotate(
                total=Sum("total_conversations"),
                resolved=Sum("resolved"),
                escalated=Sum("escalated"),
            )
            .order_by("-total"),
        )

        return Response([
            {
                "chatbot_id":   str(row["chatbot_id"]),
                "chatbot_name": row["chatbot__name"] or "Unknown",
                "total":        row["total"] or 0,
                "resolved":     row["resolved"] or 0,
                "escalated":    row["escalated"] or 0,
            }
            for row in qs
        ])


# ── Top questions ────────────────────────────────────────────────────────────

class AnalyticsTopQuestionsView(APIView):
    """
    GET /api/v1/analytics/top-questions/?days=30&limit=10&chatbot_id=<uuid>

    Returns the most frequently-asked end-user questions in the period.
    Aggregates Message rows where role='user' across the requested user's bots.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        days       = min(int(request.query_params.get("days", DEFAULT_DAYS)), MAX_DAYS)
        limit      = min(int(request.query_params.get("limit", 10)), 50)
        chatbot_id = request.query_params.get("chatbot_id")
        since      = timezone.now() - timedelta(days=days)

        qs = Message.objects.filter(
            role=Message.ROLE_USER,
            created_at__gte=since,
            conversation__chatbot__user=account_owner(request.user),
        )
        if chatbot_id:
            qs = qs.filter(conversation__chatbot_id=chatbot_id)

        rows = (
            qs.values("content")
              .annotate(count=Count("id"))
              .order_by("-count")[:limit]
        )

        results = list(rows)
        max_count = results[0]["count"] if results else 0
        return Response([
            {
                "question": r["content"],
                "count":    r["count"],
                "pct":      round(r["count"] / max_count * 100, 1) if max_count else 0,
            }
            for r in results
        ])
