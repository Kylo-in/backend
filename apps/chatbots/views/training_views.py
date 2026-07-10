# apps/chatbots/views/training_views.py
#
# Website discovery, build pipeline, crawled-page management, legacy train/retrain aliases.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import ipaddress
import logging
import socket
from urllib.parse import urlparse

from apps.users.services.team import account_owner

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


class UnsafeURLError(ValueError):
    """The supplied URL resolves to a non-public address (SSRF guard)."""


def assert_public_url(url: str) -> None:
    """Block SSRF: reject URLs whose host resolves to a private/loopback/
    link-local/reserved address (e.g. 127.0.0.1, 169.254.169.254, 10.x).

    The website-discovery feature fetches arbitrary user-supplied URLs server
    side, so without this a user could probe internal services or the cloud
    metadata endpoint. We resolve every A/AAAA record and reject if ANY is
    non-public.
    """
    host = (urlparse(url).hostname or "").strip()
    if not host:
        raise UnsafeURLError("Invalid URL.")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise UnsafeURLError("Could not resolve that URL's host.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise UnsafeURLError(
                "That URL points to a private or internal address and can't be scanned."
            )


def _bot_website_sources(chatbot):
    """All website-typed KnowledgeSources attached to this bot (newest first).

    A bot can own MANY website sources after the M2O refactor — one per
    distinct site the user adds. The wizard endpoints below operate on a
    single one resolved via `_resolve_website_source`.
    """
    # Library scoping: the bot's sources are its attachments.
    return KnowledgeSource.objects.filter(
        attachments__chatbot=chatbot,
        source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
    ).order_by("-created_at")


def _bot_website_source(chatbot):
    """
    Backward-compat single-source accessor: THE (most-recent) website source
    for this bot, if any. Retained so legacy call sites keep working; new
    code should use `_resolve_website_source` to target a specific site.
    """
    return _bot_website_sources(chatbot).first()


def _request_ks_id(request):
    """Pull an optional knowledge_source_id from body or query string."""
    val = None
    data = getattr(request, "data", None)
    if isinstance(data, dict):
        val = data.get("knowledge_source_id")
    if not val:
        val = request.query_params.get("knowledge_source_id")
    return (val or "").strip() or None


def _resolve_website_source(chatbot, request):
    """
    Resolve which website source a wizard action targets:
      1. explicit `knowledge_source_id` (body or query) → that source, scoped
         to this bot so users can't reach another bot's source;
      2. otherwise the bot's most-recent website source (back-compat).
    Returns None when nothing matches.
    """
    ks_id = _request_ks_id(request)
    qs = _bot_website_sources(chatbot)
    if ks_id:
        return qs.filter(id=ks_id).first()
    return qs.first()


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
        from apps.billing.services.gates_service import (
            check_can_create_or_edit_chatbot, page_limit_info,
        )
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        # Discovery rewrites the bot's knowledge source — treat it as an edit.
        try:
            check_can_create_or_edit_chatbot(request.user)
        except DjangoPermissionDenied as exc:
            return Response(
                {"detail": str(exc), "code": "subscription_required"},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=account_owner(request.user), is_deleted=False)

        url = (request.data.get("url") or request.data.get("base_url") or "").strip()
        if not url:
            raise ValueError("url is required.")
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"

        # SSRF guard: refuse URLs that resolve to internal/private addresses.
        try:
            assert_public_url(url)
        except UnsafeURLError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Discover generously — well above any plan's page cap — so the user
        # can SEE everything the crawler found and choose which pages to keep.
        # Only the pages they SELECT are scraped/embedded at build time (where
        # the plan cap is enforced), so listing extra candidate URLs is cheap.
        DISCOVERY_HARD_CAP = 10000
        try:
            requested = int(request.data.get("max_urls") or DISCOVERY_HARD_CAP)
        except (TypeError, ValueError):
            requested = DISCOVERY_HARD_CAP
        max_urls = max(1, min(requested, DISCOVERY_HARD_CAP))

        # Plan page-quota snapshot (bot-scoped) so the response can tell the UI
        # "found N, plan allows M" without a second round-trip.
        cap_info = page_limit_info(account_owner(request.user), chatbot=chatbot)

        try:
            discovered = async_to_sync(DiscoveryService(url, max_urls=max_urls).discover)()
        except Exception as exc:
            logger.exception("Discovery failed for %s: %s", url, exc)
            # Don't echo the raw exception to the client (info leak); log it.
            return Response(
                {"detail": "Failed to discover URLs. The site may be unreachable or blocking crawlers."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not discovered:
            return Response(
                {"detail": "No URLs discovered. The site may block crawlers or be unreachable."},
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic():
            # ADDITIVE multi-site resolution. Previously this reused the bot's
            # single website source and overwrote it — so scanning a SECOND
            # site silently destroyed the first one's crawl + pages. Now:
            #   1. explicit knowledge_source_id → re-scan THAT site (replace
            #      its crawl);
            #   2. else a source already pointing at the SAME base_url →
            #      re-scan it (idempotent re-discovery of the same site);
            #   3. else CREATE a new source so the existing site(s) are kept.
            ks_id = _request_ks_id(request)
            knowledge_source = None
            if ks_id:
                knowledge_source = _bot_website_sources(chatbot).filter(id=ks_id).first()
                if not knowledge_source:
                    return Response(
                        {"detail": "knowledge_source_id not found for this chatbot."},
                        status=status.HTTP_404_NOT_FOUND,
                    )
            if knowledge_source is None:
                knowledge_source = (
                    _bot_website_sources(chatbot)
                    .filter(website_crawl__base_url=url)
                    .first()
                )

            if knowledge_source is None:
                # Account-wide dedupe ("train once, use everywhere"): this URL
                # may already be trained on ANOTHER bot. Attach that source
                # instantly instead of creating a duplicate — and return WITHOUT
                # re-crawling, since the crawl-replacement below would wipe the
                # shared source's pages (and its other bots' content).
                from apps.knowledgebase.identity import website_key
                from apps.knowledgebase.services.library_service import (
                    find_existing_source, attach_source,
                )
                owner = account_owner(request.user)
                ckey = website_key(url)
                shared = find_existing_source(owner, ckey)
                if shared is not None:
                    attach_source(shared, chatbot, by_user=request.user)
                    scrawl = WebsiteCrawl.objects.filter(knowledge_source=shared).first()
                    existing_pages = (
                        list(
                            CrawledPage.objects.filter(crawl=scrawl)
                            .values_list("url", "title")
                        )
                        if scrawl else []
                    )
                    disc = [
                        {"url": u, "is_junk": bool(t and t.startswith("[junk]")), "reason": ""}
                        for (u, t) in existing_pages
                    ] or discovered
                    return Response(
                        {
                            "chatbot_id": str(chatbot.id),
                            "knowledge_source_id": str(shared.id),
                            "base_url": url,
                            "discovered": disc,
                            "total": len(disc),
                            "junk_count": sum(1 for d in disc if d["is_junk"]),
                            "page_limit": cap_info,
                            "reused": True,
                        },
                        status=status.HTTP_200_OK,
                    )
                knowledge_source = KnowledgeSource.objects.create(
                    user=owner,
                    chatbot=chatbot,
                    source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
                    title=f"Website: {url}",
                    is_processing=False,
                    is_indexed=False,
                    content_key=ckey,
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
                "page_limit":          cap_info,
            },
            status=status.HTTP_200_OK,
        )

    def get(self, request, chatbot_id):
        from apps.knowledgebase.services.discovery_service import classify
        from apps.billing.services.gates_service import page_limit_info

        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)

        # Multi-site summary: every website source on the bot, so the UI can
        # list all sites and let the user pick which one to view/edit. The
        # detailed `discovered` payload below is for the resolved (selected
        # or most-recent) source — back-compat with single-site clients.
        all_sources = list(_bot_website_sources(chatbot))
        sources_summary = []
        for src in all_sources:
            c = WebsiteCrawl.objects.filter(knowledge_source=src).first()
            sources_summary.append({
                "knowledge_source_id": str(src.id),
                "base_url":            c.base_url if c else "",
                "is_indexed":          src.is_indexed,
                "is_processing":       src.is_processing,
                "pages_found":         c.pages_found if c else 0,
            })

        knowledge_source = _resolve_website_source(chatbot, request)
        if not knowledge_source:
            return Response(
                {"discovered": [], "total": 0, "junk_count": 0,
                 "base_url": "", "is_indexed": False, "sources": sources_summary},
                status=status.HTTP_200_OK,
            )

        crawl = WebsiteCrawl.objects.filter(knowledge_source=knowledge_source).first()
        if not crawl:
            return Response(
                {"discovered": [], "total": 0, "junk_count": 0,
                 "base_url": "", "is_indexed": knowledge_source.is_indexed,
                 "knowledge_source_id": str(knowledge_source.id),
                 "sources": sources_summary},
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
                "page_limit":           page_limit_info(account_owner(request.user), chatbot=chatbot),
                "sources":              sources_summary,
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
        # Target the site the client asked for (knowledge_source_id), falling
        # back to the bot's most-recent website source for old single-site
        # clients. With multiple sites this is what keeps a build scoped to
        # ONE site instead of clobbering whichever happened to be .first().
        knowledge_source = _resolve_website_source(chatbot, request)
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
            # get_object_or_404 above. It sums success pages across ALL of
            # the bot's website sources; exclude_source drops THIS source's
            # current pages since the build below deletes and re-creates them
            # (otherwise a re-crawl double-counts itself against the cap).
            check_pages_limit(
                request.user, pages_to_add=len(urls), chatbot=chatbot,
                exclude_source=knowledge_source.id,
            )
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
        # One row per website source on the bot (a bot can have many sites).
        # Optionally scope to a single site via ?knowledge_source_id=.
        sources = _bot_website_sources(chatbot)
        ks_id = _request_ks_id(request)
        if ks_id:
            sources = sources.filter(id=ks_id)
        sources = list(sources)
        if not sources:
            return Response([], status=status.HTTP_200_OK)

        results = []
        for knowledge_source in sources:
            crawl = (
                WebsiteCrawl.objects
                .filter(knowledge_source=knowledge_source)
                .select_related("job")
                .first()
            )
            if not crawl:
                continue

            has_embeddings = Embedding.objects.filter(
                knowledge_source=knowledge_source
            ).exists()
            embedded_pages_count = (
                CrawledPage.objects.filter(
                    crawl__knowledge_source=knowledge_source, is_embedded=True
                ).count()
                if has_embeddings else 0
            )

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
        # By default aggregate pages across ALL of the bot's website sources
        # so the user sees every site's pages in one list; scope to a single
        # site with ?knowledge_source_id=. Each page carries its source id +
        # base_url so the frontend can group/label by site.
        sources = _bot_website_sources(chatbot)
        ks_id = _request_ks_id(request)
        if ks_id:
            sources = sources.filter(id=ks_id)
        sources = list(sources)
        if not sources:
            return Response(
                {"detail": "No knowledge source found for this chatbot."},
                status=status.HTTP_404_NOT_FOUND,
            )

        crawls = list(
            WebsiteCrawl.objects.filter(knowledge_source__in=sources)
        )
        if not crawls:
            return Response(
                {"detail": "No website crawl found for this chatbot."},
                status=status.HTTP_404_NOT_FOUND,
            )

        pages_found = sum(c.pages_found for c in crawls)
        pages_crawled = sum(c.pages_crawled for c in crawls)
        pages_failed = sum(c.pages_failed for c in crawls)
        # Top-level crawl_status reflects the most-recent site (back-compat
        # single-status field); per-site status is available via the website
        # endpoint and each page's source id.
        crawl_status = crawls[0].status

        pages = (
            CrawledPage.objects
            .filter(crawl__in=crawls)
            .select_related("crawl")
            .order_by("-crawled_at")
        )
        return Response({
            "crawl_status":  crawl_status,
            "pages_found":   pages_found,
            "pages_crawled": pages_crawled,
            "pages_failed":  pages_failed,
            "pages": [
                {
                    "id":                  str(p.id),
                    "knowledge_source_id": str(p.crawl.knowledge_source_id),
                    "base_url":            p.crawl.base_url,
                    "url":                 p.url,
                    "title":               p.title,
                    "status":              p.status,
                    "word_count":          p.word_count,
                    "depth":               p.depth,
                    "is_embedded":         p.is_embedded,
                    "crawled_at":          p.crawled_at.isoformat(),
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
