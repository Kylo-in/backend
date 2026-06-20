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


def _owner(request):
    """Account owner for the requester — the tenant KB sources are scoped to."""
    from apps.users.services.team import account_owner
    return account_owner(request.user)


def _forbidden_if_cannot(request, action):
    """
    Return a 403 Response if a team member lacks `action` (create|edit|delete)
    permission on the account, else None. Owners always pass. Reads aren't
    gated — every member of the workspace may view the shared KB.
    """
    from apps.users.services.team import can
    if not can(request.user, action):
        return Response(
            {"detail": f"You don't have permission to {action} knowledge sources."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


# ----------------------------------------------------------
# Knowledge Source Views
# ----------------------------------------------------------
class KnowledgeSourceListView(generics.ListAPIView):
    """List all knowledge sources for the authenticated user, with filtering."""

    serializer_class = KnowledgeSourceSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = KnowledgeSource.objects.filter(user=_owner(self.request)).select_related(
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
        return KnowledgeSource.objects.filter(user=_owner(self.request)).select_related(
            "website_crawl"
        )

    def perform_update(self, serializer):
        """Pause/resume/rename — gated on the member's edit permission."""
        from apps.users.services.team import can
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
        if not can(self.request.user, "edit"):
            raise DRFPermissionDenied("You don't have permission to edit knowledge sources.")
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        """Safely delete a knowledge source and all associated data."""
        from apps.users.services.team import can
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
        if not can(self.request.user, "delete"):
            raise DRFPermissionDenied("You don't have permission to delete knowledge sources.")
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
            check_kb_characters_limit,
            get_subscription_status,
        )
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        # Member write-permission + tenant resolution. Gates run against the
        # ACCOUNT OWNER's plan (not the member's), and the source is created
        # under the owner.
        denied = _forbidden_if_cannot(request, "create")
        if denied:
            return denied
        owner = _owner(request)
        try:
            check_documents_limit(owner, documents_to_add=1)
            # Character cap is the real KB constraint. chars_to_add=1 rejects
            # when there's no headroom for even one character (used >= cap) —
            # so we fail fast with a clear 402 here instead of accepting the
            # file, queueing a job, and letting the pipeline reject it as a
            # confusing failed ingest. Matches the frontend's used>=max gate.
            check_kb_characters_limit(owner, chars_to_add=1)
        except DjangoPermissionDenied as exc:
            # Return a structured payload so the frontend can render an
            # inline "delete a source to free room OR upgrade" CTA
            # instead of a generic toast.
            return Response(
                self._limit_payload(owner, str(exc)),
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

    @staticmethod
    def _limit_payload(user, detail):
        """Shared 402 body for document/character caps — whichever tripped."""
        from apps.billing.services.gates_service import get_subscription_status
        s = get_subscription_status(user)
        usage, limits = s.get("usage", {}), s.get("limits", {})
        # "characters" vs "documents" — pick the cap actually at its limit so
        # the UI highlights the right gauge.
        chars_full = (
            limits.get("max_kb_characters", -1) not in (-1, None)
            and usage.get("characters_used", 0) >= limits.get("max_kb_characters", 0)
        )
        limit_key = "characters" if chars_full else "documents"
        return {
            "detail":    detail,
            "code":      "limit_reached",
            "limit":     limit_key,
            "current":   usage.get(f"{limit_key}_used", 0),
            "max":       limits.get(
                "max_kb_characters" if chars_full else "max_documents", 0
            ),
            "plan_name": s.get("plan_name"),
        }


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
            check_kb_characters_limit,
        )
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        denied = _forbidden_if_cannot(request, "create")
        if denied:
            return denied
        owner = _owner(request)
        try:
            check_documents_limit(owner, documents_to_add=1)
            # Fail fast when the KB has no headroom left (see DocumentUploadView).
            check_kb_characters_limit(owner, chars_to_add=1)
        except DjangoPermissionDenied as exc:
            return Response(
                DocumentUploadView._limit_payload(owner, str(exc)),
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

        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied
        knowledge_source = get_object_or_404(
            KnowledgeSource, id=pk, user=_owner(request),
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
        from apps.billing.services.gates_service import (
            check_pages_limit, check_kb_characters_limit,
        )
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        denied = _forbidden_if_cannot(request, "create")
        if denied:
            return denied
        owner = _owner(request)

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
            check_pages_limit(owner, pages_to_add=1, chatbot=chatbot)
            # Fail fast if the KB has no headroom left — otherwise the crawl
            # would run, scrape, and the pipeline's keep-what-fits trim would
            # index zero pages and raise. chars_to_add=1 trips at used >= cap.
            check_kb_characters_limit(owner, chars_to_add=1)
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

        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied
        owner = _owner(request)
        knowledge_source = get_object_or_404(
            KnowledgeSource, id=pk, user=owner,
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
            # No stored pages — this is the clean URL shell left behind after a
            # failed build was settled (pages/embeddings deleted, base_url
            # kept). Re-run discovery on the base_url so the Re-crawl icon
            # transparently restarts the full scan→build process instead of
            # erroring with "nothing to re-crawl".
            from apps.knowledgebase.services.discovery_service import DiscoveryService
            from asgiref.sync import async_to_sync

            if not crawl.base_url:
                return Response(
                    {"detail": "This source has no URL to re-scan."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                discovered = async_to_sync(
                    DiscoveryService(crawl.base_url, max_urls=200).discover
                )()
            except Exception as exc:
                logger.exception("Re-scan failed for %s: %s", crawl.base_url, exc)
                return Response(
                    {"detail": f"Couldn't re-scan {crawl.base_url}: {exc}"},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            # Prefer the non-junk pages (same default as first-time discovery);
            # fall back to everything if the heuristic flagged them all.
            urls = (
                [d["url"] for d in discovered if not d.get("is_junk")]
                or [d["url"] for d in discovered]
            )
            if not urls:
                return Response(
                    {"detail": f"Re-scan of {crawl.base_url} found no pages to crawl."},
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
            user=owner,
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
            KnowledgeSource, id=source_id, user=_owner(self.request)
        )

        if knowledge_source.source_type != KnowledgeSource.SOURCE_TYPE_WEBSITE:
            return CrawledPage.objects.none()

        return (
            knowledge_source.website_crawl.pages.all()
            .select_related("crawl")
            .order_by("-crawled_at")
        )
