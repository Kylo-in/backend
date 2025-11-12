# ==========================================================
# File: apps/core/tasks.py (FINAL RECOMMENDED VERSION)
# ==========================================================
from celery import shared_task
from django.db import transaction
from django.core.cache import cache
from django.utils import timezone
from apps.core.models import Job
import logging

logger = logging.getLogger(__name__)

QUEUE_LOCK_KEY = "job_queue_lock"
QUEUE_LOCK_TIMEOUT = 60  # 1 minute lock window


@shared_task(bind=True, max_retries=3, autoretry_for=(Exception,), retry_backoff=True)
def process_job_queue(self):
    """
    Robust queue processor:
    - Processes one job at a time (per lock)
    - Self-triggers next job when done
    - Handles job failure & retries safely
    """
    lock_id = f"{QUEUE_LOCK_KEY}:{self.request.hostname}"

    # Try acquiring short-lived lock
    lock_acquired = cache.add(lock_id, self.request.id, QUEUE_LOCK_TIMEOUT)
    if not lock_acquired:
        logger.info(f"[{self.request.id}] Queue already processing, skipping...")
        return

    try:
        # Step 1: Fetch one queued job safely
        with transaction.atomic():
            job = (
                Job.objects.select_for_update(skip_locked=True)
                .filter(status=Job.STATUS_QUEUED)
                .order_by("-priority", "queued_at")
                .first()
            )
            if not job:
                logger.info("No queued jobs available.")
                return

            job.mark_processing(worker_id=self.request.hostname, task_id=self.request.id)
            logger.info(f"Processing job {job.id} ({job.job_type})")

        # Step 2: Route to the appropriate task
        if job.job_type == Job.JOB_TYPE_CRAWL:
            from apps.knowledgebase.tasks import process_crawl_job
            process_crawl_job.delay(str(job.id))

        elif job.job_type == Job.JOB_TYPE_DOCUMENT:
            from apps.knowledgebase.tasks import process_document_job
            process_document_job.delay(str(job.id))

        elif job.job_type == Job.JOB_TYPE_EMBEDDING:
            from apps.knowledgebase.tasks import process_embedding_job
            process_embedding_job.delay(str(job.id))

        else:
            job.mark_failed(f"Unknown job type: {job.job_type}")
            return

    except Exception as e:
        logger.exception(f"Job queue error: {e}")
        raise self.retry(exc=e, countdown=10)

    finally:
        cache.delete(lock_id)

    # Step 3: Trigger next job automatically
    next_exists = Job.objects.filter(status=Job.STATUS_QUEUED).exists()
    if next_exists:
        logger.info("Triggering next queue cycle in 2s...")
        process_job_queue.apply_async(countdown=2)


def trigger_queue_processing():
    """
    External trigger: start queue processing if not locked.
    Processes one job at a time in order of priority.
    """
    if cache.get(QUEUE_LOCK_KEY):
        logger.info("Queue already active — skipping duplicate trigger.")
        return

    queued_count = Job.objects.filter(status=Job.STATUS_QUEUED).count()
    if queued_count == 0:
        logger.info("No queued jobs found — nothing to process.")
        return

    cache.set(QUEUE_LOCK_KEY, True, timeout=60)
    logger.info(f"Triggering queue processor for {queued_count} jobs...")
    process_job_queue.delay()
    cache.delete(QUEUE_LOCK_KEY)
