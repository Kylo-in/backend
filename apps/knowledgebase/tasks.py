# apps/knowledgebase/tasks.py
# Unified single-job pipeline: discover → scrape → embed.

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import timedelta

from asgiref.sync import sync_to_async
from celery import shared_task
from django.db import transaction
from django.utils import timezone

from apps.core.models import Job
from apps.knowledgebase.models import (
    CrawledPage,
    Document,
    Embedding,
    KnowledgeSource,
    TextSnippet,
    WebsiteCrawl,
)
from apps.knowledgebase.services.document_pipeline import DocumentPipeline
from apps.knowledgebase.services.pipeline_service import BuildPipeline
from apps.knowledgebase.services.text_pipeline import TextPipeline

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# HELPERS
# ----------------------------------------------------------------------
def _worker_id() -> str:
    try:
        return socket.gethostname()
    except Exception:
        return "unknown-worker"


def _handle_failure(job_id: str, error: Exception):
    try:
        job = Job.objects.filter(id=job_id).first()
        if not job:
            logger.error("Job %s not found while handling failure", job_id)
            return
        try:
            job.mark_failed(str(error))
        except Exception:
            logger.exception("mark_failed failed for job %s", job_id)
        ks = job.knowledge_source
        if ks:
            try:
                # Route through _settle_failed_source instead of only clearing
                # is_processing/error_message. A build can fail *fast* — e.g. at
                # the KB-character gate, which runs AFTER _save_pages has already
                # written CrawledPage rows as status=success/is_embedded=False,
                # but BEFORE any embeddings exist. Those orphaned "success" rows
                # keep counting against check_pages_limit, so a failed build
                # silently eats page quota and can make the next create fail with
                # a bogus "page limit reached". _settle_failed_source demotes
                # those partial rows to FAILED, marks the crawl FAILED, and
                # clears is_processing + records the error. It's a no-op for
                # document/text jobs (no CrawledPage rows), so it's safe for all
                # three pipelines that funnel through _handle_failure.
                _settle_failed_source(ks, str(error))
            except Exception:
                logger.exception("KS settle failed for %s", ks.id)
    except Exception:
        logger.exception("Critical failure handling job %s", job_id)


# ----------------------------------------------------------------------
# THE ONE TASK — full build pipeline
# ----------------------------------------------------------------------
@shared_task(bind=True, time_limit=3600, soft_time_limit=3300)
def process_build_job(self, job_id: str):
    """
    Single job that owns the whole flow:
      scrape selected URLs → chunk → embed → save embeddings.
    Progress moves 0 → 100 in one bar.
    """
    logger.info("[Build:%s] Task started", job_id)
    try:
        asyncio.run(_run_build_async(job_id, self))
        logger.info("[Build:%s] Task completed", job_id)
    except Exception as exc:
        logger.exception("[Build:%s] Task failed: %s", job_id, exc)
        _handle_failure(job_id, exc)
        raise


async def _run_build_async(job_id: str, task_self=None):
    # 1) Load job + knowledge source
    @sync_to_async
    def _load():
        job = (
            Job.objects.select_related("knowledge_source").filter(id=job_id).first()
        )
        if not job:
            raise ValueError(f"Job not found: {job_id}")
        ks = job.knowledge_source
        if not ks:
            raise ValueError(f"Job {job_id} has no knowledge_source")
        # URL list comes off the WebsiteCrawl rows we pre-created in /build.
        crawl = WebsiteCrawl.objects.filter(knowledge_source=ks).first()
        if not crawl:
            raise ValueError(f"No WebsiteCrawl row for KS {ks.id}")
        urls = list(
            CrawledPage.objects.filter(crawl=crawl).values_list("url", flat=True)
        )
        return job, ks, urls

    job, ks, urls = await _load()

    if not urls:
        raise RuntimeError("No URLs queued for build. Select pages first.")

    # 2) Mark processing
    @sync_to_async
    def _mark_processing():
        with transaction.atomic():
            j = Job.objects.select_for_update().get(id=job.id)
            task_id = (
                str(getattr(task_self, "request", None).id)
                if task_self and getattr(task_self, "request", None)
                else f"task-{job_id}"
            )
            j.mark_processing(worker_id=_worker_id(), task_id=task_id)

            k = KnowledgeSource.objects.select_for_update().get(id=ks.id)
            k.is_processing = True
            k.is_indexed = False
            k.error_message = ""
            k.save(update_fields=["is_processing", "is_indexed", "error_message"])

    await _mark_processing()

    # 3) Progress callback writes onto the Job row
    @sync_to_async
    def _update_progress(pct: int, msg: str):
        try:
            j = Job.objects.get(id=job.id)
            j.update_progress(pct, 100, msg)
        except Exception:
            logger.exception("progress update failed")

    async def progress_cb(pct: int, msg: str):
        await _update_progress(pct, msg)

    # 4) Run the pipeline
    pipeline = BuildPipeline(
        knowledge_source=ks,
        urls=urls,
        job_id=str(job_id),
        progress_cb=progress_cb,
    )
    result = await pipeline.run()

    # 5) Finalize — mark indexed, atomically swap out stale embeddings
    @sync_to_async
    def _finalize():
        with transaction.atomic():
            k = KnowledgeSource.objects.select_for_update().get(id=ks.id)
            k.is_indexed = True
            k.is_processing = False
            k.error_message = ""
            k.save(update_fields=["is_indexed", "is_processing", "error_message"])

            # Drop embeddings from previous build runs for this KS
            stale = Embedding.objects.filter(knowledge_source_id=ks.id).exclude(
                metadata__job_id=str(job_id)
            )
            count = stale.count()
            if count:
                stale.delete()
                logger.info("[Build:%s] Swapped out %d stale embeddings", job_id, count)

            j = Job.objects.select_for_update().get(id=job.id)
            j.mark_completed()

    await _finalize()
    logger.info("[Build:%s] DONE %s", job_id, result)


# ----------------------------------------------------------------------
# DOCUMENT INGEST TASK — parse → chunk → embed → save
# ----------------------------------------------------------------------
@shared_task(bind=True, time_limit=1800, soft_time_limit=1500)
def process_document_job(self, job_id: str):
    """
    Owns the full ingest for one uploaded Document.
    Mirrors process_build_job's progress + error handling.
    """
    logger.info("[DocIngest:%s] Task started", job_id)
    try:
        asyncio.run(_run_document_async(job_id, self))
        logger.info("[DocIngest:%s] Task completed", job_id)
    except Exception as exc:
        logger.exception("[DocIngest:%s] Task failed: %s", job_id, exc)
        _handle_failure(job_id, exc)
        raise


async def _run_document_async(job_id: str, task_self=None):
    # 1) Load job + KS + document
    @sync_to_async
    def _load():
        job = (
            Job.objects.select_related("knowledge_source").filter(id=job_id).first()
        )
        if not job:
            raise ValueError(f"Job not found: {job_id}")
        ks = job.knowledge_source
        if not ks:
            raise ValueError(f"Job {job_id} has no knowledge_source")
        doc = Document.objects.filter(knowledge_source=ks).first()
        if not doc:
            raise ValueError(f"No Document attached to KS {ks.id}")
        return job, ks, doc

    job, ks, doc = await _load()

    # 2) Mark processing
    @sync_to_async
    def _mark_processing():
        with transaction.atomic():
            j = Job.objects.select_for_update().get(id=job.id)
            task_id = (
                str(getattr(task_self, "request", None).id)
                if task_self and getattr(task_self, "request", None)
                else f"task-{job_id}"
            )
            j.mark_processing(worker_id=_worker_id(), task_id=task_id)

            k = KnowledgeSource.objects.select_for_update().get(id=ks.id)
            k.is_processing = True
            k.is_indexed    = False
            k.error_message = ""
            k.save(update_fields=["is_processing", "is_indexed", "error_message"])

    await _mark_processing()

    # 3) Progress callback
    @sync_to_async
    def _update_progress(pct: int, msg: str):
        try:
            j = Job.objects.get(id=job.id)
            j.update_progress(pct, 100, msg)
        except Exception:
            logger.exception("progress update failed")

    async def progress_cb(pct: int, msg: str):
        await _update_progress(pct, msg)

    # 4) Run the pipeline
    pipeline = DocumentPipeline(
        knowledge_source=ks,
        document=doc,
        job_id=str(job_id),
        progress_cb=progress_cb,
    )
    result = await pipeline.run()

    # 5) Finalize — replace any stale embeddings for this doc from prior runs
    @sync_to_async
    def _finalize():
        with transaction.atomic():
            k = KnowledgeSource.objects.select_for_update().get(id=ks.id)
            k.is_indexed    = True
            k.is_processing = False
            k.error_message = ""
            k.save(update_fields=["is_indexed", "is_processing", "error_message"])

            # Drop embeddings from previous ingest runs for this document.
            # Document's PK IS its knowledge_source OneToOneField (primary_key=
            # True), so the model has no `.id` attribute — `doc.id` raised
            # "'Document' object has no attribute 'id'" and failed the whole job
            # *after* the embeddings were already written (job showed "failed"
            # despite is_embedded=True). Use `doc.pk`, which equals the
            # Document PK == knowledge_source_id and is what Embedding.document_id
            # stores.
            stale = Embedding.objects.filter(
                document_id=doc.pk,
            ).exclude(metadata__job_id=str(job_id))
            count = stale.count()
            if count:
                stale.delete()
                logger.info("[DocIngest:%s] Swapped out %d stale embeddings", job_id, count)

            j = Job.objects.select_for_update().get(id=job.id)
            j.mark_completed()

    await _finalize()
    logger.info("[DocIngest:%s] DONE %s", job_id, result)


# ----------------------------------------------------------------------
# TEXT INGEST TASK — chunk → embed → save (handles create + re-index)
# ----------------------------------------------------------------------
@shared_task(bind=True, time_limit=1800, soft_time_limit=1500)
def process_text_job(self, job_id: str):
    """Owns the full ingest for one pasted TextSnippet (create or re-index)."""
    logger.info("[TextIngest:%s] Task started", job_id)
    try:
        asyncio.run(_run_text_async(job_id, self))
        logger.info("[TextIngest:%s] Task completed", job_id)
    except Exception as exc:
        logger.exception("[TextIngest:%s] Task failed: %s", job_id, exc)
        _handle_failure(job_id, exc)
        raise


async def _run_text_async(job_id: str, task_self=None):
    @sync_to_async
    def _load():
        job = Job.objects.select_related("knowledge_source").filter(id=job_id).first()
        if not job:
            raise ValueError(f"Job not found: {job_id}")
        ks = job.knowledge_source
        if not ks:
            raise ValueError(f"Job {job_id} has no knowledge_source")
        snippet = TextSnippet.objects.filter(knowledge_source=ks).first()
        if not snippet:
            raise ValueError(f"No TextSnippet attached to KS {ks.id}")
        return job, ks, snippet

    job, ks, snippet = await _load()

    @sync_to_async
    def _mark_processing():
        with transaction.atomic():
            j = Job.objects.select_for_update().get(id=job.id)
            task_id = (
                str(getattr(task_self, "request", None).id)
                if task_self and getattr(task_self, "request", None)
                else f"task-{job_id}"
            )
            j.mark_processing(worker_id=_worker_id(), task_id=task_id)

            k = KnowledgeSource.objects.select_for_update().get(id=ks.id)
            k.is_processing = True
            k.is_indexed    = False
            k.error_message = ""
            k.save(update_fields=["is_processing", "is_indexed", "error_message"])

    await _mark_processing()

    @sync_to_async
    def _update_progress(pct: int, msg: str):
        try:
            Job.objects.get(id=job.id).update_progress(pct, 100, msg)
        except Exception:
            logger.exception("progress update failed")

    async def progress_cb(pct: int, msg: str):
        await _update_progress(pct, msg)

    pipeline = TextPipeline(
        knowledge_source=ks,
        snippet=snippet,
        job_id=str(job_id),
        progress_cb=progress_cb,
    )
    result = await pipeline.run()

    @sync_to_async
    def _finalize():
        with transaction.atomic():
            k = KnowledgeSource.objects.select_for_update().get(id=ks.id)
            k.is_indexed    = True
            k.is_processing = False
            k.error_message = ""
            k.save(update_fields=["is_indexed", "is_processing", "error_message"])
            Job.objects.select_for_update().get(id=job.id).mark_completed()

    await _finalize()
    logger.info("[TextIngest:%s] DONE %s", job_id, result)


# ----------------------------------------------------------------------
# WATCHDOG — reaps frozen jobs + orphan "stuck processing" knowledge
# sources, and demotes their CrawledPage rows from `success` so they
# stop counting against the plan's page quota.
#
# Two passes per run:
#   1. Job rows in PROCESSING with no `updated_at` movement for the
#      cutoff window (covers the common case: build worker crashed,
#      Postgres OOM-killed mid-task, network blip during embed).
#   2. KnowledgeSource rows still `is_processing=True` with no active
#      job pointing at them — the "orphan" state that happens when a
#      KS was marked processing but the linked Job was never created or
#      already finished. Without this sweep, a user can be stuck on a
#      perpetual "Crawling…" badge with no underlying job to reap.
#
# Default cutoff dropped from 15 → 6 minutes. With our progress callback
# writing every page, a 6-minute silence reliably means the worker is
# gone — waiting 15 just made trial users sit on a dead build.
# ----------------------------------------------------------------------
@shared_task
def reap_stuck_jobs(stuck_after_minutes: int = 6):
    """
    Reap stalled Jobs + orphan KnowledgeSource rows and clean up the
    partial CrawledPage data they left behind. Scheduled by Celery Beat.
    """
    cutoff = timezone.now() - timedelta(minutes=stuck_after_minutes)
    reaped_jobs = 0
    reaped_ks   = 0

    # Pass 1 — stale Jobs ----------------------------------------------
    for job in Job.objects.filter(status=Job.STATUS_PROCESSING, updated_at__lt=cutoff):
        try:
            logger.warning(
                "[Watchdog] Reaping stuck job %s (type=%s progress=%s%% last=%s)",
                job.id, job.job_type, job.progress_percentage, job.updated_at,
            )
            err = (
                "Build didn't make progress for over "
                f"{stuck_after_minutes} minutes — most likely a server "
                "restart or temporary database hiccup. Click Re-crawl "
                "to try again."
            )
            job.mark_failed(err)
            ks = job.knowledge_source
            if ks:
                _settle_failed_source(ks, err)
            reaped_jobs += 1
        except Exception:
            logger.exception("Failed to reap job %s", job.id)

    # Pass 2 — orphan KnowledgeSource rows -----------------------------
    # "Orphan" = is_processing=True for longer than the cutoff, but no
    # Job in PROCESSING/QUEUED references this KS. Without this sweep
    # the UI shows a phantom "Crawling…" badge forever and the
    # source's CrawledPage rows continue counting against quota.
    orphans = (
        KnowledgeSource.objects
        .filter(is_processing=True, updated_at__lt=cutoff)
        .exclude(jobs__status__in=[Job.STATUS_PROCESSING, Job.STATUS_QUEUED])
    )
    for ks in orphans:
        try:
            logger.warning(
                "[Watchdog] Reaping orphan KS %s (last_updated=%s)",
                ks.id, ks.updated_at,
            )
            err = (
                "Build was interrupted by a server restart. "
                "Click Re-crawl to try again."
            )
            _settle_failed_source(ks, err)
            reaped_ks += 1
        except Exception:
            logger.exception("Failed to reap orphan KS %s", ks.id)

    if reaped_jobs or reaped_ks:
        logger.info("[Watchdog] Reaped %d job(s), %d orphan KS",
                    reaped_jobs, reaped_ks)
    return {"reaped_jobs": reaped_jobs, "reaped_ks": reaped_ks}


def _settle_failed_source(ks, err_message: str):
    """
    Settle a KS whose build failed: keep the URL shell, throw away the failed
    attempt's leftovers.

    A failed build (e.g. it tripped the KB-character gate, or a worker crashed
    mid-embed) leaves scraped CrawledPage rows — and sometimes partial
    Embedding rows — that the user never asked to keep. We DELETE those so a
    failure leaves only the source + its WebsiteCrawl base_url behind; the user
    can hit Re-crawl to start the whole scan→build process over cleanly.

    What survives, deliberately:
      • the KnowledgeSource and its WebsiteCrawl (so the URL stays listed);
      • any pages that DID make it all the way through embedding
        (is_embedded=True) plus their Embedding rows — these belong to a
        PREVIOUSLY successful index and must not be wiped just because a later
        re-crawl failed.

    So: a brand-new source that never indexed is reduced to a clean URL shell,
    while an already-working source keeps its live index intact.
    """
    ks.is_processing = False
    ks.error_message = err_message[:1000]
    ks.save(update_fields=["is_processing", "error_message"])

    try:
        crawl = WebsiteCrawl.objects.filter(knowledge_source=ks).first()
        if not crawl:
            return

        # The failed attempt's pages = everything not embedded (scraped-but-
        # unindexed, plus skipped discovery placeholders). Delete them and any
        # embeddings that happened to be tied to them.
        partial = CrawledPage.objects.filter(crawl=crawl, is_embedded=False)
        Embedding.objects.filter(page__in=partial).delete()
        deleted, _ = partial.delete()
        if deleted:
            logger.info(
                "[Watchdog] Deleted %d partial page(s) for KS %s (kept the URL)",
                deleted, ks.id,
            )

        # Recompute counters from what actually survives (the embedded pages,
        # if any). A source with surviving embedded pages stays "completed";
        # one reduced to a bare URL shell is "failed".
        survivors = CrawledPage.objects.filter(crawl=crawl)
        crawl.pages_found   = survivors.count()
        crawl.pages_crawled = survivors.filter(status=CrawledPage.STATUS_SUCCESS).count()
        crawl.pages_failed  = 0
        crawl.status = (
            WebsiteCrawl.STATUS_COMPLETED if crawl.pages_crawled
            else WebsiteCrawl.STATUS_FAILED
        )
        crawl.save(update_fields=[
            "pages_found", "pages_crawled", "pages_failed", "status",
        ])
    except Exception:
        logger.exception("Failed to settle CrawledPage rows for KS %s", ks.id)


# ----------------------------------------------------------------------
# ABANDONED-CRAWL TTL CLEANUP
# ----------------------------------------------------------------------

@shared_task
def purge_abandoned_crawls(older_than_hours: int | None = None) -> dict:
    """
    Reap orphaned knowledge sources — rows with no owning chatbot
    (``chatbot IS NULL``) that have sat idle past the TTL.

    These are the "discovered a URL, crawled a preview, then walked away
    without saving" crawls plus legacy failed-create rows: invisible in the
    bot-scoped Knowledge tab, but still holding WebsiteCrawl / CrawledPage /
    Embedding rows (and, before the gate fix, page quota). Deleting the
    KnowledgeSource cascades all of that away; document blobs are removed
    first since stored files have no DB cascade.

    Deliberately NARROW:
      • Only ``chatbot IS NULL``. A soft-deleted *bot's* sources stay
        restorable until ``purge_soft_deleted_chatbots`` removes them with the
        bot — we never touch them here.
      • Skips rows mid-build (``is_processing=True``) — the watchdog reaper
        owns those.

    Scheduled hourly from Celery beat; idempotent and re-runnable.
    """
    from django.conf import settings

    hours = (
        older_than_hours
        if older_than_hours is not None
        else getattr(settings, "ABANDONED_CRAWL_TTL_HOURS", 48)
    )
    cutoff = timezone.now() - timedelta(hours=hours)

    orphans = KnowledgeSource.objects.filter(
        chatbot__isnull=True,
        is_processing=False,
        created_at__lt=cutoff,
    )

    removed = 0
    blobs = 0
    for ks in orphans.iterator():
        try:
            with transaction.atomic():
                doc = getattr(ks, "document", None)
                if doc and doc.file:
                    try:
                        doc.file.delete(save=False)
                        blobs += 1
                    except Exception:
                        logger.exception("Failed to delete blob for doc %s", doc.pk)
                ks.delete()  # cascades WebsiteCrawl → CrawledPage → Embedding
                removed += 1
        except Exception:
            logger.exception("Failed to purge abandoned KS %s", ks.id)

    logger.info(
        "[Cleanup] Purged %d abandoned orphan source(s) created before %s "
        "(>%dh); removed %d blob(s).",
        removed, cutoff.isoformat(), hours, blobs,
    )
    return {"removed": removed, "blobs_removed": blobs, "cutoff": cutoff.isoformat()}
