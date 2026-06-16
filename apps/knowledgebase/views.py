# apps/knowledgebase/views.py
from rest_framework import generics, status, permissions
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework.views import APIView
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from apps.knowledgebase.models import (
    KnowledgeSource, CrawledPage, Embedding, WebsiteCrawl, Document,
)
from apps.knowledgebase.serializers import (
    KnowledgeSourceSerializer,
    WebsiteCrawlCreateSerializer,
    CrawledPageSerializer,
    DocumentUploadSerializer,
    TextSourceCreateSerializer,
    TextSourceUpdateSerializer,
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
            "website_crawl"
        )

        source_type = self.request.query_params.get("type")
        is_indexed  = self.request.query_params.get("indexed")
        chatbot_id  = self.request.query_params.get("chatbot")

        if source_type in (
            KnowledgeSource.SOURCE_TYPE_WEBSITE,
            KnowledgeSource.SOURCE_TYPE_DOCUMENT,
            KnowledgeSource.SOURCE_TYPE_TEXT,
        ):
            qs = qs.filter(source_type=source_type)
        if is_indexed in ["true", "false"]:
            qs = qs.filter(is_indexed=(is_indexed == "true"))
        if chatbot_id:
            # Scope to a single bot's sources. Sources without a chatbot
            # (legacy / orphan rows) are excluded when a filter is given.
            qs = qs.filter(chatbot_id=chatbot_id)

        return qs.order_by("-created_at")


class KnowledgeSourceDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, partial-update (e.g. pause/resume), or delete a knowledge source."""

    serializer_class = KnowledgeSourceSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names  = ["get", "patch", "delete"]   # disallow full PUT

    def get_queryset(self):
        return KnowledgeSource.objects.filter(user=self.request.user).select_related(
            "website_crawl"
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        """Safely delete a knowledge source and all associated data."""
        logger.info(f"Deleting KnowledgeSource {instance.id} for {self.request.user.email}")

        deleted_count, _ = Embedding.objects.filter(knowledge_source=instance).delete()
        logger.info(f"Deleted {deleted_count} embeddings for source {instance.id}")

        if hasattr(instance, "website_crawl") and instance.website_crawl:
            instance.website_crawl.pages.all().delete()
            instance.website_crawl.delete()

        # Document branch — delete the file from storage too.
        doc = getattr(instance, "document", None)
        if doc:
            try:
                if doc.file:
                    doc.file.delete(save=False)
            except Exception:
                logger.exception("Failed to delete file blob for doc %s", doc.pk)
            doc.delete()

        instance.delete()
        logger.info(f"KnowledgeSource {instance.id} fully removed.")


# ----------------------------------------------------------
# Document Upload View
# ----------------------------------------------------------
class DocumentUploadView(generics.CreateAPIView):
    """
    POST /api/v1/knowledgebase/knowledge-sources/upload-document/

    multipart/form-data:
        file:  the PDF / DOCX / TXT (required)
        title: optional human-readable title (defaults to file name)

    Creates KnowledgeSource(source_type=document) + Document + Job(document)
    in a single transaction, kicks the Celery queue on commit, and
    returns the new KnowledgeSource payload with its `latest_job`.
    """

    serializer_class   = DocumentUploadSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser]

    def create(self, request, *args, **kwargs):
        # Gate uploads against the plan's document cap BEFORE we accept the
        # file. Otherwise trial users could upload unlimited PDFs and burn
        # through embedding budget without ever hitting a limit.
        from apps.billing.services.gates_service import (
            check_documents_limit,
            get_subscription_status,
        )
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        try:
            check_documents_limit(request.user, documents_to_add=1)
        except DjangoPermissionDenied as exc:
            # Return a structured payload so the frontend can render an
            # inline "delete a document to free room OR upgrade" CTA
            # instead of a generic toast.
            status_payload = get_subscription_status(request.user)
            return Response(
                {
                    "detail": str(exc),
                    "code":   "limit_reached",
                    "limit":  "documents",
                    "current": status_payload.get("usage", {}).get("documents_used", 0),
                    "max":     status_payload.get("limits", {}).get("max_documents", 0),
                    "plan_name": status_payload.get("plan_name"),
                },
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        knowledge_source = serializer.save()
        output = KnowledgeSourceSerializer(knowledge_source, context={"request": request})
        return Response(
            {
                "knowledge_source": output.data,
                "message": "Document uploaded. Embedding job queued.",
            },
            status=status.HTTP_201_CREATED,
        )


# ----------------------------------------------------------
# Pasted-Text Source Views
# ----------------------------------------------------------
class TextSourceCreateView(generics.CreateAPIView):
    """
    POST /api/v1/knowledgebase/knowledge-sources/text/

    JSON: { chatbot, content, title? }
    Creates KnowledgeSource(type=text) + TextSnippet + Job(text), kicks the
    queue, and returns the new KnowledgeSource payload. Gated against the
    same cap as documents.
    """

    serializer_class   = TextSourceCreateSerializer
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request, *args, **kwargs):
        from apps.billing.services.gates_service import (
            check_documents_limit,
            get_subscription_status,
        )
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        try:
            check_documents_limit(request.user, documents_to_add=1)
        except DjangoPermissionDenied as exc:
            status_payload = get_subscription_status(request.user)
            return Response(
                {
                    "detail": str(exc),
                    "code":   "limit_reached",
                    "limit":  "documents",
                    "current": status_payload.get("usage", {}).get("documents_used", 0),
                    "max":     status_payload.get("limits", {}).get("max_documents", 0),
                    "plan_name": status_payload.get("plan_name"),
                },
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        knowledge_source = serializer.save()
        output = KnowledgeSourceSerializer(knowledge_source, context={"request": request})
        return Response(
            {
                "knowledge_source": output.data,
                "message": "Text added. Indexing job queued.",
            },
            status=status.HTTP_201_CREATED,
        )


class TextSourceUpdateView(APIView):
    """
    PATCH /api/v1/knowledgebase/knowledge-sources/<pk>/text/

    JSON: { title?, content? }
    Title-only edits apply immediately. A content change triggers an atomic
    re-index (old embeddings keep serving until the new ones land). Returns
    409 if an index job is already in flight for this source.
    """

    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        from apps.core.models import Job

        knowledge_source = get_object_or_404(
            KnowledgeSource, id=pk, user=request.user,
        )
        if knowledge_source.source_type != KnowledgeSource.SOURCE_TYPE_TEXT:
            return Response(
                {"detail": "This endpoint only edits text sources."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Refuse to stack jobs — mirrors the recrawl 409 behaviour.
        active = Job.objects.filter(
            knowledge_source=knowledge_source,
            status__in=[Job.STATUS_QUEUED, Job.STATUS_PROCESSING],
        ).first()
        if active:
            return Response(
                {
                    "detail":   "This text is still indexing. Try again in a moment.",
                    "job_id":   str(active.id),
                    "status":   active.status,
                    "progress": active.progress_percentage,
                },
                status=status.HTTP_409_CONFLICT,
            )

        serializer = TextSourceUpdateSerializer(
            instance=knowledge_source, data=request.data,
            partial=True, context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        output = KnowledgeSourceSerializer(knowledge_source, context={"request": request})
        return Response(
            {
                "knowledge_source": output.data,
                "reindexed": bool(getattr(serializer, "_reindexed", False)),
                "message": (
                    "Text updated. Re-indexing queued."
                    if getattr(serializer, "_reindexed", False)
                    else "Text source updated."
                ),
            },
            status=status.HTTP_200_OK,
        )


# ----------------------------------------------------------
# Website Crawl Create View
# ----------------------------------------------------------
class WebsiteCrawlCreateView(generics.CreateAPIView):
    """Initiate a website crawl job for a user."""

    serializer_class = WebsiteCrawlCreateSerializer
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        from apps.billing.services.gates_service import check_pages_limit
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        # Validate first so we have a resolved chatbot to gate against.
        # `check_pages_limit(chatbot=…)` is bot-scoped, which matches what
        # the user sees in the Knowledge tab — gating account-wide had
        # been producing confusing "limit reached" errors for users with
        # zero sources visible in the current bot.
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        chatbot = serializer.validated_data.get("chatbot")

        try:
            # +1 here is a coarse pre-check; the crawler enforces the real
            # per-job page cap mid-flight via WebsiteCrawl.max_pages.
            check_pages_limit(request.user, pages_to_add=1, chatbot=chatbot)
        except DjangoPermissionDenied as exc:
            raise DRFPermissionDenied(str(exc))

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
# Re-crawl / refresh a website knowledge source
# ----------------------------------------------------------
class KnowledgeSourceRecrawlView(APIView):
    """
    POST /api/v1/knowledgebase/knowledge-sources/<id>/recrawl/

    Re-queues a Build job for the existing CrawledPage URLs of a website
    knowledge source so its index gets refreshed with the latest content.

    Same pattern as the chatbot's /build endpoint, but scoped to a source.
    Returns 409 if a build is already running.
    """

    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        # Lazy imports to keep this file's import graph small.
        from apps.core.models import Job
        from apps.core.tasks import trigger_queue_processing

        knowledge_source = get_object_or_404(
            KnowledgeSource, id=pk, user=request.user,
        )

        if knowledge_source.source_type != KnowledgeSource.SOURCE_TYPE_WEBSITE:
            return Response(
                {"detail": "Re-crawl is only supported for website sources."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        crawl = WebsiteCrawl.objects.filter(knowledge_source=knowledge_source).first()
        if not crawl:
            return Response(
                {"detail": "No website crawl exists for this source."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # If a build is already in flight, refuse rather than stacking jobs.
        active = Job.objects.filter(
            knowledge_source=knowledge_source,
            status__in=[Job.STATUS_QUEUED, Job.STATUS_PROCESSING],
        ).first()
        if active:
            return Response(
                {
                    "detail":   "A build is already in progress for this source.",
                    "job_id":   str(active.id),
                    "status":   active.status,
                    "progress": active.progress_percentage,
                },
                status=status.HTTP_409_CONFLICT,
            )

        urls = list(
            CrawledPage.objects.filter(crawl=crawl).values_list("url", flat=True)
        )
        if not urls:
            return Response(
                {"detail": "No pages to re-crawl. Add pages via discovery first."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Mirror ChatbotBuildView: reset crawl counters, clear is_indexed,
        # delete old page rows so we don't carry stale content_text.
        # Placeholders MUST be STATUS_SKIPPED, not STATUS_SUCCESS: the
        # page-limit gate counts `status=success`, so success placeholders
        # inflate the user's quota the instant a re-crawl is queued (and keep
        # it inflated forever if the build is interrupted). The scrape
        # pipeline's `_save_pages` overwrites these to SUCCESS/FAILED based on
        # the real result.
        CrawledPage.objects.filter(crawl=crawl).delete()
        CrawledPage.objects.bulk_create(
            [
                CrawledPage(
                    crawl=crawl,
                    url=u[:2000],
                    title="",
                    content_text="",
                    status=CrawledPage.STATUS_SKIPPED,
                    is_embedded=False,
                )
                for u in urls
            ],
            ignore_conflicts=True,
        )

        crawl.status        = WebsiteCrawl.STATUS_PENDING
        crawl.pages_found   = len(urls)
        crawl.pages_crawled = crawl.pages_failed = 0
        crawl.started_at    = crawl.completed_at = None
        crawl.save(update_fields=[
            "status", "pages_found", "pages_crawled",
            "pages_failed", "started_at", "completed_at",
        ])

        knowledge_source.is_processing = True
        knowledge_source.is_indexed    = False
        knowledge_source.error_message = ""
        knowledge_source.save(update_fields=[
            "is_processing", "is_indexed", "error_message",
        ])

        job = Job.objects.create(
            user=request.user,
            job_type=Job.JOB_TYPE_BUILD,
            knowledge_source=knowledge_source,
            status=Job.STATUS_QUEUED,
            progress_total=100,
            queued_at=timezone.now(),
        )
        crawl.job = job
        crawl.save(update_fields=["job"])

        def _kick():
            try:
                trigger_queue_processing()
            except Exception as exc:
                logger.warning("Could not trigger re-crawl queue: %s", exc)

        transaction.on_commit(_kick)

        logger.info(
            "Recrawl job %s queued for KS %s (%s URLs)",
            job.id, knowledge_source.id, len(urls),
        )
        return Response(
            {
                "message":             "Re-crawl queued.",
                "knowledge_source_id": str(knowledge_source.id),
                "job_id":              str(job.id),
                "url_count":           len(urls),
            },
            status=status.HTTP_202_ACCEPTED,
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
