# apps/core/urls.py
from django.urls import path
from apps.core import views

urlpatterns = [
    # Ops healthcheck — DB + Redis broker + live Celery workers
    path("health/", views.HealthCheckView.as_view(), name="health-check"),

    # Job management
    path("jobs/", views.JobListView.as_view(), name="job-list"),
    path("jobs/<uuid:pk>/", views.JobDetailView.as_view(), name="job-detail"),
    
    # ✅ CRITICAL: Job status polling endpoint (was missing!)
    path("jobs/<uuid:job_id>/status/", views.JobStatusView.as_view(), name="job-status"),
    
    # Knowledge source progress
    path(
        "knowledge-sources/<uuid:source_id>/progress/",
        views.KnowledgeSourceProgressView.as_view(),
        name="knowledge-source-progress",
    ),
    
    # Chatbot progress aggregation
    path(
        "chatbots/<uuid:chatbot_id>/progress/",
        views.ChatbotProgressView.as_view(),
        name="chatbot-progress",
    ),
]