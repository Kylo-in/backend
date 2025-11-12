# ==========================================================
# File: apps/core/urls.py
# ==========================================================
from django.urls import path
from apps.core import views

urlpatterns = [
    # Job management (internal/admin)
    path("jobs/", views.JobListView.as_view(), name="job-list"),
    path("jobs/<uuid:pk>/", views.JobDetailView.as_view(), name="job-detail"),

    # Progress tracking
    path(
        "knowledge-sources/<uuid:source_id>/progress/",
        views.KnowledgeSourceProgressView.as_view(),
        name="knowledge-source-progress",
    ),
    path(
        "chatbots/<uuid:chatbot_id>/progress/",
        views.ChatbotProgressView.as_view(),
        name="chatbot-progress",
    ),
]
