# apps/core/tasks.py
from celery import shared_task
from django.db import transaction
from django.core.cache import cache
from django.utils import timezone
from django.core.exceptions import ValidationError
from apps.core.models import Job
import logging
from typing import Optional, Dict

logger = logging.getLogger(__name__)

# Distributed lock key used to ensure only one queue-processor picks jobs at a time.
QUEUE_LOCK_KEY = "job_queue_processing"
# Lock TTL in seconds (short; we only hold lock for selection+dispatch)
QUEUE_LOCK_TIMEOUT = 60  # 1 minute (adjust if selection+dispatch may take longer)


def _get_request_hostname(request) -> str:
    """Safe worker/hostname extractor."""
    try:
        return getattr(request, "hostname", getattr(request, "id", "unknown"))
    except Exception:
        return "unknown"


@shared_task(
    bind=True,
    max_retries=3,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def process_job_queue(self) -> Dict:
    """
    Queue processor task.

    Responsibilities:
    - Acquire a short-lived distributed lock to ensure single selector across workers.
    - Atomically select & lock the next queued Job (select_for_update(skip_locked=True)).
    - Mark that Job as PROCESSING and persist.
    - Dispatch the real work to the appropriate child task **asynchronously** (no .get()).
    - Release the lock and safely schedule the next processor run (if needed) using trigger_queue_processing().
    """
    lock_value = self.request.id if getattr(self, "request", None) else "local"
    lock_acquired = cache.add(QUEUE_LOCK_KEY, lock_value, QUEUE_LOCK_TIMEOUT)
    if not lock_acquired:
        logger.debug("[%s] Queue processor: lock present, skipping run", getattr(self, "request", "no-request"))
        return {"status": "skipped", "reason": "lock_held"}

    job: Optional[Job] = None
    try:
        # Step 1: pick next job atomically
        with transaction.atomic():
            job = (
                Job.objects.select_for_update(skip_locked=True)
                .filter(status=Job.STATUS_QUEUED)
                .order_by("-priority", "queued_at")
                .first()
            )

            if not job:
                logger.info("process_job_queue: no queued jobs available")
                return {"status": "empty_queue"}

            # Mark job processing here (child tasks should not re-mark without guarding)
            job.status = Job.STATUS_PROCESSING
            job.started_at = timezone.now()
            job.celery_task_id = self.request.id if getattr(self, "request", None) else job.celery_task_id
            job.worker_id = _get_request_hostname(self.request) if getattr(self, "request", None) else job.worker_id
            job.save(update_fields=["status", "started_at", "celery_task_id", "worker_id", "updated_at"])

        logger.info("✅ Processing job %s (type=%s priority=%s)", job.id, job.job_type, job.priority)

        # Step 2: Dispatch child task asynchronously (non-blocking)
        result = _dispatch_job_nonblocking(job)
        logger.info("Dispatched job %s -> %s", job.id, result)
        return {"status": "dispatched", "job_id": str(job.id), "dispatch_result": result}

    except Exception as exc:
        logger.exception("❌ Error in job queue processor: %s", exc)
        if job:
            try:
                job.mark_failed(f"Queue processing error: {str(exc)}")
            except Exception as inner:
                logger.exception("Failed to mark job failed for %s: %s", getattr(job, "id", None), inner)
        # Allow Celery to retry the processor itself
        raise self.retry(exc=exc)

    finally:
        try:
            # Always try to release lock (safe even if not owned)
            cache.delete(QUEUE_LOCK_KEY)
        except Exception:
            logger.exception("Failed to delete queue lock key")

        # Schedule next run only via trigger_queue_processing which checks the lock
        try:
            if Job.objects.filter(status=Job.STATUS_QUEUED).exists():
                logger.debug("Queue has pending jobs — scheduling next processor run")
                trigger_queue_processing()
        except Exception:
            logger.exception("Error while scheduling next queue processor run")


def _dispatch_job_nonblocking(job: Job) -> Dict:
    """
    Dispatch a job to the correct child task **without blocking**.
    Records the dispatched Celery task id on the Job object.

    Returns a small dict with dispatch info.
    """
    job_id = str(job.id)
    try:
        if job.job_type == Job.JOB_TYPE_BUILD:
            from apps.knowledgebase.tasks import process_build_job as child_task
        elif job.job_type == Job.JOB_TYPE_DOCUMENT:
            from apps.knowledgebase.tasks import process_document_job as child_task
        elif job.job_type == Job.JOB_TYPE_TEXT:
            from apps.knowledgebase.tasks import process_text_job as child_task
        else:
            error_msg = f"Unknown job type: {job.job_type}"
            try:
                job.mark_failed(error_msg)
            except Exception:
                logger.exception("Failed to mark job failed for unknown job type %s", job_id)
            raise ValueError(error_msg)

        # Dispatch asynchronously (non-blocking)
        async_result = child_task.apply_async(args=[job_id])

        # Persist child's task id onto job row (best-effort)
        try:
            job.celery_task_id = async_result.id
            job.save(update_fields=["celery_task_id", "updated_at"])
        except Exception:
            logger.exception("Failed to save child task id on Job %s", job_id)

        return {"status": "ok", "task_id": async_result.id, "job_id": job_id}

    except Exception as exc:
        logger.exception("Job dispatch failed for %s: %s", job_id, exc)
        try:
            job.mark_failed(str(exc))
        except Exception:
            logger.exception("Failed to mark job failed after dispatch error for %s", job_id)
        raise


def trigger_queue_processing() -> bool:
    """
    Safely trigger the queue processor task if jobs exist and no lock is held.
    Returns True if a processor was scheduled.
    
    Note: This function silently fails on broker connection errors because the worker
    will pick up jobs via the periodic beat scheduler regardless.
    """
    try:
        if not Job.objects.filter(status=Job.STATUS_QUEUED).exists():
            logger.debug("trigger_queue_processing: no queued jobs, skipping")
            return False

        # If lock exists, another processor is already running
        if cache.get(QUEUE_LOCK_KEY):
            logger.debug("trigger_queue_processing: processor already running (lock present)")
            return False

        logger.info("🚀 Triggering queue processor")
        try:
            process_job_queue.apply_async()
            return True
        except Exception as broker_error:
            # Silently ignore broker connection errors - the Beat scheduler will pick it up
            logger.debug("Could not send task to broker (will be picked up by Beat scheduler): %s", str(broker_error)[:100])
            return False
    except Exception as exc:
        logger.exception("trigger_queue_processing unexpected error: %s", exc)
        return False
