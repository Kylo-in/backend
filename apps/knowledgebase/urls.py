# apps/knowledgebase/urls.py
from django.urls import path
from apps.knowledgebase import views

urlpatterns = [
    # Knowledge sources
    path("knowledge-sources/", views.KnowledgeSourceListView.as_view(), name="knowledge-source-list"),
    path("knowledge-sources/<uuid:pk>/", views.KnowledgeSourceDetailView.as_view(), name="knowledge-source-detail"),

    # Website crawling
    path("knowledge-sources/crawl/", views.WebsiteCrawlCreateView.as_view(), name="knowledge-source-crawl"),

    # Document upload (PDF / DOCX / TXT)
    path(
        "knowledge-sources/upload-document/",
        views.DocumentUploadView.as_view(),
        name="knowledge-source-upload-document",
    ),

    # Pasted text — create + edit/re-index
    path(
        "knowledge-sources/text/",
        views.TextSourceCreateView.as_view(),
        name="knowledge-source-text-create",
    ),
    path(
        "knowledge-sources/<uuid:pk>/text/",
        views.TextSourceUpdateView.as_view(),
        name="knowledge-source-text-update",
    ),

    # Per-source re-crawl / refresh
    path(
        "knowledge-sources/<uuid:pk>/recrawl/",
        views.KnowledgeSourceRecrawlView.as_view(),
        name="knowledge-source-recrawl",
    ),

    # Crawled pages (per knowledge source)
    path(
        "knowledge-sources/<uuid:source_id>/pages/",
        views.CrawledPageListView.as_view(),
        name="knowledge-source-pages",
    ),
]
