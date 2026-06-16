# apps/analytics/urls.py

from django.urls import path
from apps.analytics.views import (
    AnalyticsSummaryView,
    AnalyticsVolumeView,
    AnalyticsByBotView,
    AnalyticsTopQuestionsView,
)

urlpatterns = [
    path("summary/",        AnalyticsSummaryView.as_view(),      name="analytics-summary"),
    path("volume/",         AnalyticsVolumeView.as_view(),       name="analytics-volume"),
    path("by-bot/",         AnalyticsByBotView.as_view(),        name="analytics-by-bot"),
    path("top-questions/",  AnalyticsTopQuestionsView.as_view(), name="analytics-top-questions"),
]
