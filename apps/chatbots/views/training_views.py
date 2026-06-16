# apps/chatbots/views/training_views.py
#
# Website discovery, build pipeline, crawled-page management, legacy train/retrain aliases.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import logging

# ── Django ────────────────────────────────────────────────────────────────────
from asgiref.sync import async_to_sync
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

# ── DRF ───────────────────────────────────────────────────────────────────────
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

# ── Local — same app ──────────────────────────────────────────────────────────
from apps.chatbots.models import Chatbot

# ── Local — other apps ────────────────────────────────────────────────────────
from apps.core.models import Job
from apps.core.tasks import trigger_queue_processing
from apps.knowledgebase.models import CrawledPage, Embedding, KnowledgeSource, WebsiteCrawl

logger = logging.getLogger(__name__)


def _bot_website_source(chatbot):
    """
    Helper for the legacy training_views: return THE website-typed
    KnowledgeSource attached to this bot, if any. After the M2O refactor a
    bot can own many sources, but this discovery + build wizard only ever
    cared about the website one.
    """
    return chatbot.knowledge_sources.filter(
        source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
    ).first()


# ── Discovery ─────────────────────────────────────────────────────────────────

class ChatbotDiscoverWebsiteView(APIView):
    """
    POST — Fetch sitemap / shallow-crawl a URL; persist discovered pages.
           Returns the URL list synchronously (no job created).
    GET  — Restore last discovery state so the UI can remount cleanly.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chatbot_id):
        from apps.knowledgebase.services.discovery_service import DiscoveryService
        from apps.billing.services.gates_service import check_can_create_or_edit_chatbot
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        # Discovery rewrites the bot's knowledge source — treat it as an edit.
        try:
            check_can_create_or_edit_chatbot(request.user)
        except DjangoPermissionDenied as exc:
            return Response(
                {"detail": str(exc), "code": "subscription_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)

        url = (request.data.get("url") or request.data.get("base_url") or "").strip()
        if not url:
            raise ValueError("url is required.")
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"

        max_urls = int(request.data.get("max_urls", 200))

        try:
            discovered = async_to_sync(DiscoveryService(url, max_urls=max_urls).discover)()
        except Exception as exc:
            logger.exception("Discovery failed for %s: %s", url, exc)
            return Response(
                {"detail": f"Failed to discover URLs: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not discovered:
            return Response(
                {"detail": "No URLs discovered. The site may block crawlers or be unreachable."},
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic():
            knowledge_source = _bot_website_source(chatbot)
            if not knowledge_source:
                knowledge_source = KnowledgeSource.objects.create(
                    user=request.user,
                    chatbot=chatbot,
                    source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
                    title=f"Website: {url}",
                    is_processing=False,
                    is_indexed=False,
                )
            else:
                knowledge_source.title        = f"Website: {url}"
                knowledge_source.is_processing = False
                knowledge_source.is_indexed   = False
                knowledge_source.error_message = ""
                knowledge_source.save(update_fields=[
                    "title", "is_processing", "is_indexed", "error_message",
                ])

            WebsiteCrawl.objects.filter(knowledge_source=knowledge_source).delete()
            crawl = WebsiteCrawl.objects.create(
                knowledge_source=knowledge_source,
                base_url=url,
                max_pages=max_urls,
                max_depth=3,
                status=WebsiteCrawl.STATUS_COMPLETED,
                pages_found=len(discovered),
            )

            # Discovery only LISTS candidate URLs — nothing is scraped or
            # embedded yet. These rows must NOT use STATUS_SUCCESS: the
            # page-limit gate counts `status=success`, so faking success here
            # makes the mere act of scanning a site consume the user's page
            # quota (e.g. scanning a 12-page site instantly trips a 10-page
            # plan). STATUS_SKIPPED is the correct "discovered, not yet
            # scraped" state — the build pipeline's `_save_pages` later
            # overwrites it to SUCCESS/FAILED based on the real scrape. This
            # mirrors the identical fix already applied in ChatbotBuildView.
            CrawledPage.objects.bulk_create(
                [
                    CrawledPage(
                        crawl=crawl,
                        url=d["url"][:2000],
                        title=("[junk] " + d.get("reason", "")) if d.get("is_junk") else "",
                        content_text="",
                        status=CrawledPage.STATUS_SKIPPED,
                        is_embedded=False,
                    )
                    for d in discovered
                ],
                ignore_conflicts=True,
            )

        return Response(
            {
                "chatbot_id":          str(chatbot.id),
                "knowledge_source_id": str(knowledge_source.id),
                "base_url":            url,
                "discovered":          discovered,
                "total":               len(discovered),
                "junk_count":          sum(1 for d in discovered if d["is_junk"]),
            },
            status=status.HTTP_200_OK,
        )

    def get(self, request, chatbot_id):
        from apps.knowledgebase.services.discovery_service import classify

        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)
        knowledge_source = _bot_website_source(chatbot)
        if not knowledge_source:
            return Response(
                {"discovered": [], "total": 0, "junk_count": 0,
                 "base_url": "", "is_indexed": False},
                status=status.HTTP_200_OK,
            )

        crawl = WebsiteCrawl.objects.filter(knowledge_source=knowledge_source).first()
        if not crawl:
            return Response(
                {"discovered": [], "total": 0, "junk_count": 0,
                 "base_url": "", "is_indexed": knowledge_source.is_indexed},
                status=status.HTTP_200_OK,
            )

        pages = CrawledPage.objects.filter(crawl=crawl).order_by("url")
        discovered = []
        for p in pages:
            is_junk, reason = classify(p.url)
            discovered.append({"url": p.url, "is_junk": is_junk, "reason": reason})

        active_job = Job.objects.filter(
            knowledge_source=knowledge_source,
            status__in=[Job.STATUS_QUEUED, Job.STATUS_PROCESSING],
        ).order_by("-queued_at").first()

        return Response(
            {
                "chatbot_id":           str(chatbot.id),
                "knowledge_source_id":  str(knowledge_source.id),
                "base_url":             crawl.base_url,
                "discovered":           discovered,
                "total":                len(discovered),
                "junk_count":           sum(1 for d in discovered if d["is_junk"]),
                "is_indexed":           knowledge_source.is_indexed,
                "active_job_id":        str(active_job.id) if active_job else None,
                "active_job_status":    active_job.status if active_job else None,
                "active_job_progress":  active_job.progress_percentage if active_job else 0,
            },
            status=status.HTTP_200_OK,
        )


# ── Legacy alias ──────────────────────────────────────────────────────────────

class ChatbotAddWebsiteView(ChatbotDiscoverWebsiteView):
    """Deprecated — old clients hit /add-website/; routes through discover."""


# ── Build pipeline ────────────────────────────────────────────────────────────

class ChatbotBuildView(APIView):
    """
    POST  body = { urls: [str, …] }
    Creates CrawledPage placeholders for selected URLs and queues a single
    JOB_TYPE_BUILD job that owns the entire scrape → embed pipeline.
    """
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, chatbot_id):
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)
        knowledge_source = _bot_website_source(chatbot)
        if not knowledge_source:
            return Response(
                {"detail": "No knowledge source. Run /discover first."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        urls = [u for u in (request.data.get("urls") or []) if isinstance(u, str) and u.strip()]
        if not urls:
            return Response(
                {"detail": "urls must be a non-empty list."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ── Plan gates ──────────────────────────────────────────────────────
        # A user could previously submit an arbitrary URL list to /build and
        # bypass the per-page cap entirely (only the crawl-create endpoint
        # called check_pages_limit, and even that used pages_to_add=1).
        # Enforce against the real URL count here AND the trial/halted lock,
        # since a build mutates the bot's index.
        from apps.billing.services.gates_service import (
            check_pages_limit, check_can_create_or_edit_chatbot,
        )
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        try:
            check_can_create_or_edit_chatbot(request.user)
            # Bot-scoped page gate — matches the Knowledge tab's view of
            # the world. See `gates_service.check_pages_limit` for the
            # reasoning. The chatbot is already resolved by the
            # get_object_or_404 above.
            check_pages_limit(request.user, pages_to_add=len(urls), chatbot=chatbot)
        except DjangoPermissionDenied as exc:
            return Response(
                {"detail": str(exc), "code": "limit_reached"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        active = Job.objects.filter(
            knowledge_source=knowledge_source,
            status__in=[Job.STATUS_QUEUED, Job.STATUS_PROCESSING],
        ).first()
        if active:
            return Response(
                {
                    "detail":   "Build already in progress.",
                    "job_id":   str(active.id),
                    "status":   active.status,
                    "progress": active.progress_percentage,
                },
                status=status.HTTP_409_CONFLICT,
            )

        crawl, _ = WebsiteCrawl.objects.get_or_create(
            knowledge_source=knowledge_source,
            defaults={"base_url": urls[0], "status": WebsiteCrawl.STATUS_PENDING},
        )

        CrawledPage.objects.filter(crawl=crawl).delete()
        # Placeholder rows are created BEFORE any scraping happens — they
        # hold the URL list the build pipeline will later replace with real
        # content. Marking them STATUS_SUCCESS here was a critical bug:
        # the page-limit gate filters on `status=success`, so the *act of
        # selecting URLs* immediately counted against the user's quota.
        # If a build was interrupted (Postgres OOM, worker crash, etc.)
        # the user's quota stayed inflated forever and they couldn't
        # re-select to retry.
        #
        # STATUS_SKIPPED is the correct placeholder state: it means
        # "queued but not yet scraped." The pipeline's `_save_pages`
        # update_or_create overwrites this to SUCCESS or FAILED based on
        # what the scraper actually found.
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

        crawl.status      = WebsiteCrawl.STATUS_PENDING
        crawl.pages_found = len(urls)
        crawl.pages_crawled = crawl.pages_failed = 0
        crawl.started_at = crawl.completed_at = None
        crawl.save(update_fields=[
            "status", "pages_found", "pages_crawled",
            "pages_failed", "started_at", "completed_at",
        ])

        knowledge_source.is_processing = True
        knowledge_source.is_indexed    = False
        knowledge_source.error_message = ""
        knowledge_source.save(update_fields=["is_processing", "is_indexed", "error_message"])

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
                logger.warning("Could not trigger build queue: %s", exc)

        transaction.on_commit(_kick)

        logger.info(
            "Build job %s queued for chatbot %s with %d URLs",
            job.id, chatbot.id, len(urls),
        )
        return Response(
            {
                "message":             "Build queued.",
                "chatbot_id":          str(chatbot.id),
                "knowledge_source_id": str(knowledge_source.id),
                "job_id":              str(job.id),
                "url_count":           len(urls),
            },
            status=status.HTTP_202_ACCEPTED,
        )


# ── Website status ────────────────────────────────────────────────────────────

class ChatbotWebsiteView(APIView):
    """Returns all website crawl info for a chatbot, including embedding status."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chatbot_id):
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)
        knowledge_source = _bot_website_source(chatbot)
        if not knowledge_source:
            return Response([], status=status.HTTP_200_OK)

        crawls_qs = (
            WebsiteCrawl.objects
            .filter(knowledge_source=knowledge_source)
            .select_related("job")
        )
        available_fields = {f.name for f in WebsiteCrawl._meta.get_fields()}
        if "created_at" in available_fields:
            crawls_qs = crawls_qs.order_by("-created_at")
        elif "started_at" in available_fields:
            crawls_qs = crawls_qs.order_by("-started_at")

        crawls = list(crawls_qs)
        if not crawls:
            return Response([], status=status.HTTP_200_OK)

        has_embeddings = Embedding.objects.filter(
            knowledge_source=knowledge_source
        ).exists()
        embedded_pages_count = (
            CrawledPage.objects.filter(
                crawl__knowledge_source=knowledge_source, is_embedded=True
            ).count()
            if has_embeddings else 0
        )

        results = []
        for crawl in crawls:
            job = getattr(crawl, "job", None)
            progress_current = getattr(job, "progress_current", 0)
            progress_total   = getattr(job, "progress_total",   0)
            results.append({
                "knowledge_source_id":  str(knowledge_source.id),
                "base_url":             crawl.base_url,
                "crawl_status":         crawl.status,
                "progress":             round((progress_current / progress_total) * 100, 2) if progress_total else 0,
                "progress_current":     progress_current,
                "progress_total":       progress_total,
                "job_status":           getattr(job, "status", None),
                "started_at":           getattr(crawl, "started_at", None),
                "completed_at":         getattr(crawl, "completed_at", None),
                "has_embeddings":       has_embeddings,
                "embedded_pages_count": embedded_pages_count,
                "is_trained":           has_embeddings,
            })

        return Response(results, status=status.HTTP_200_OK)


# ── Crawled pages ─────────────────────────────────────────────────────────────

class ChatbotCrawledPagesView(APIView):
    """List all crawled pages for a chatbot's knowledge source."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chatbot_id):
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)
        knowledge_source = _bot_website_source(chatbot)
        if not knowledge_source:
            return Response(
                {"detail": "No knowledge source found for this chatbot."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            crawl = WebsiteCrawl.objects.get(knowledge_source=knowledge_source)
        except WebsiteCrawl.DoesNotExist:
            return Response(
                {"detail": "No website crawl found for this chatbot."},
                status=status.HTTP_404_NOT_FOUND,
            )

        pages = CrawledPage.objects.filter(crawl=crawl).order_by("-crawled_at")
        return Response({
            "crawl_status":  crawl.status,
            "pages_found":   crawl.pages_found,
            "pages_crawled": crawl.pages_crawled,
            "pages_failed":  crawl.pages_failed,
            "pages": [
                {
                    "id":          str(p.id),
                    "url":         p.url,
                    "title":       p.title,
                    "status":      p.status,
                    "word_count":  p.word_count,
                    "depth":       p.depth,
                    "is_embedded": p.is_embedded,
                    "crawled_at":  p.crawled_at.isoformat(),
                }
                for p in pages
            ],
        }, status=status.HTTP_200_OK)


class CrawledPageDeleteView(APIView):
    """Delete a crawled page and its embeddings."""
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, page_id):
        page = get_object_or_404(CrawledPage, id=page_id)
        knowledge_source = page.crawl.knowledge_source

        if not Chatbot.objects.filter(
            user=request.user, knowledge_sources=knowledge_source, is_deleted=False,
        ).exists():
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You don't have permission to delete this page.")

        page.embeddings.all().delete()
        page_url = page.url
        page.delete()

        crawl = page.crawl
        crawl.pages_crawled = max(0, crawl.pages_crawled - 1)
        crawl.pages_found   = max(0, crawl.pages_found - 1)
        crawl.save(update_fields=["pages_crawled", "pages_found"])

        logger.info("Deleted crawled page: %s", page_url)
        return Response(
            {"message": "Page deleted successfully.", "url": page_url},
            status=status.HTTP_200_OK,
        )


# ── Legacy train / retrain ────────────────────────────────────────────────────

class ChatbotTrainModelView(APIView):
    """
    Deprecated — kept for backward-compat.
    Requires /discover to have been called first; delegates to ChatbotBuildView.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chatbot_id):
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)
        knowledge_source = _bot_website_source(chatbot)
        if not knowledge_source:
            return Response(
                {"detail": "No knowledge source. Call /discover first."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        crawl = WebsiteCrawl.objects.filter(knowledge_source=knowledge_source).first()
        pages = list(
            CrawledPage.objects.filter(crawl=crawl).values_list("url", flat=True)
        ) if crawl else []

        if not pages:
            return Response(
                {"detail": "No URLs selected. Use POST /build/ with a urls list."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        request._full_data = {"urls": pages}
        return ChatbotBuildView().post(request, chatbot_id=chatbot_id)


class ChatbotRetrainView(APIView):
    """Deprecated alias — same as ChatbotTrainModelView."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chatbot_id):
        return ChatbotTrainModelView().post(request, chatbot_id=chatbot_id)
