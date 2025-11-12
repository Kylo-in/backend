# ==========================================================
# File: apps/knowledgebase/urls.py
# ==========================================================
from django.urls import path
from apps.knowledgebase import views

urlpatterns = [
    # Knowledge sources
    path("knowledge-sources/", views.KnowledgeSourceListView.as_view(), name="knowledge-source-list"),
    path("knowledge-sources/<uuid:pk>/", views.KnowledgeSourceDetailView.as_view(), name="knowledge-source-detail"),

    # Website crawling
    path("knowledge-sources/crawl/", views.WebsiteCrawlCreateView.as_view(), name="knowledge-source-crawl"),

    # Document upload
    path("knowledge-sources/upload/", views.DocumentUploadView.as_view(), name="knowledge-source-upload"),

    # Crawled pages (per knowledge source)
    path(
        "knowledge-sources/<uuid:source_id>/pages/",
        views.CrawledPageListView.as_view(),
        name="knowledge-source-pages",
    ),
]