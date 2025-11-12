# ==========================================================
# File: apps/knowledgebase/views.py
# ==========================================================
from rest_framework import generics, status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser
from django.db import transaction
from django.shortcuts import get_object_or_404
from apps.knowledgebase.models import KnowledgeSource, CrawledPage, Embedding
from apps.knowledgebase.serializers import (
    KnowledgeSourceSerializer,
    WebsiteCrawlCreateSerializer,
    DocumentUploadSerializer,
    CrawledPageSerializer,
)
import logging

logger = logging.getLogger(__name__)


# ----------------------------------------------------------
# Knowledge Source Views
# ----------------------------------------------------------
class KnowledgeSourceListView(generics.ListAPIView):
    """List all knowledge sources for the authenticated user, with filtering."""
    
    serializer_class = KnowledgeSourceSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = KnowledgeSource.objects.filter(user=self.request.user).select_related(
            "website_crawl", "document"
        )

        # Optional filters for dashboard
        source_type = self.request.query_params.get("type")
        is_indexed = self.request.query_params.get("indexed")

        if source_type in ["document", "website"]:
            qs = qs.filter(source_type=source_type)
        if is_indexed in ["true", "false"]:
            qs = qs.filter(is_indexed=(is_indexed == "true"))

        return qs.order_by("-created_at")


class KnowledgeSourceDetailView(generics.RetrieveDestroyAPIView):
    """Retrieve or delete a knowledge source with safe cascade."""
    
    serializer_class = KnowledgeSourceSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return KnowledgeSource.objects.filter(user=self.request.user).select_related(
            "website_crawl", "document"
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        """Safely delete a knowledge source and all associated data."""
        logger.info(f"Deleting KnowledgeSource {instance.id} for {self.request.user.email}")

        # Delete embeddings explicitly (safe cascade)
        deleted_count, _ = Embedding.objects.filter(knowledge_source=instance).delete()
        logger.info(f"Deleted {deleted_count} embeddings for source {instance.id}")

        # Delete associated documents or crawls
        if hasattr(instance, "document") and instance.document:
            instance.document.delete()
        if hasattr(instance, "website_crawl") and instance.website_crawl:
            instance.website_crawl.pages.all().delete()
            instance.website_crawl.delete()

        instance.delete()
        logger.info(f"KnowledgeSource {instance.id} fully removed.")


# ----------------------------------------------------------
# Website Crawl Create View
# ----------------------------------------------------------
class WebsiteCrawlCreateView(generics.CreateAPIView):
    """Initiate a website crawl job for a user."""
    
    serializer_class = WebsiteCrawlCreateSerializer
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        knowledge_source = serializer.save()

        output_serializer = KnowledgeSourceSerializer(knowledge_source)
        return Response(
            {
                "knowledge_source": output_serializer.data,
                "message": "Website crawl job queued successfully.",
            },
            status=status.HTTP_201_CREATED,
        )


# ----------------------------------------------------------
# Document Upload View
# ----------------------------------------------------------
class DocumentUploadView(generics.CreateAPIView):
    """Upload a document for embedding and indexing."""
    
    serializer_class = DocumentUploadSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        # Enforce Beta upload limit
        existing_docs = KnowledgeSource.objects.filter(
            user=request.user, source_type=KnowledgeSource.SOURCE_TYPE_DOCUMENT
        ).count()

        if existing_docs >= 10:
            return Response(
                {
                    "detail": "Beta users can upload up to 10 documents. Please delete one before uploading another."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        knowledge_source = serializer.save()

        output_serializer = KnowledgeSourceSerializer(knowledge_source)
        return Response(
            {
                "knowledge_source": output_serializer.data,
                "message": "Document uploaded successfully — processing and embedding started.",
            },
            status=status.HTTP_201_CREATED,
        )


# ----------------------------------------------------------
# Crawled Pages View
# ----------------------------------------------------------
class CrawledPageListView(generics.ListAPIView):
    """List all crawled pages for a specific website knowledge source."""
    
    serializer_class = CrawledPageSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        source_id = self.kwargs.get("source_id")

        # Validate ownership
        knowledge_source = get_object_or_404(
            KnowledgeSource, id=source_id, user=self.request.user
        )

        if knowledge_source.source_type != KnowledgeSource.SOURCE_TYPE_WEBSITE:
            return CrawledPage.objects.none()

        return (
            knowledge_source.website_crawl.pages.all()
            .select_related("crawl")
            .order_by("-crawled_at")
        )
