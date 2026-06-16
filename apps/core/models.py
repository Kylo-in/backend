# apps/core/models.py
"""
Rewritten apps.core.models.Job with safe crawl-status syncing.
This file is a drop-in replacement for your existing apps/core/models.py
- Preserves existing fields and behaviour
- Adds a lazy, safe helper `_set_linked_crawl_status` that updates the
  related WebsiteCrawl when this Job represents a crawl job
- Transition helpers (mark_processing, mark_completed, mark_failed, mark_cancelled)
  now call the helper so WebsiteCrawl stays in sync.

No schema changes / migrations required.
"""
from django.db import models, transaction
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError
import uuid
import logging

logger = logging.getLogger(__name__)


class Job(models.Model):
    """
    Unified background job queue for Kylo's async tasks:
    - Website crawling
    - Document processing
    - Embedding generation

    Includes retry, progress tracking, cancellation, and locking safety.
    """

    # -----------------------------------------------------
    # Enum Choices
    # -----------------------------------------------------
    JOB_TYPE_CRAWL = "crawl"
    JOB_TYPE_DOCUMENT = "document"
    JOB_TYPE_EMBEDDING = "embedding"
    JOB_TYPE_BUILD = "build"  # unified scrape + embed pipeline
    JOB_TYPE_TEXT = "text"  # pasted-text ingest / re-index

    JOB_TYPES = [
        (JOB_TYPE_CRAWL, "Website Crawl"),
        (JOB_TYPE_DOCUMENT, "Document Processing"),
        (JOB_TYPE_EMBEDDING, "Embedding Generation"),
        (JOB_TYPE_BUILD, "Build Knowledge Base"),
        (JOB_TYPE_TEXT, "Text Snippet Processing"),
    ]

    STATUS_QUEUED = "queued"
    STATUS_PROCESSING = "processing"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"

    STATUS_CHOICES = [
        (STATUS_QUEUED, "Queued"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    # -----------------------------------------------------
    # Core Fields
    # -----------------------------------------------------
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="jobs",
        db_index=True,
    )
    job_type = models.CharField(max_length=20, choices=JOB_TYPES, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_QUEUED,
        db_index=True,
    )

    # Reference to related knowledge source (nullable for flexibility)
    knowledge_source = models.ForeignKey(
        "knowledgebase.KnowledgeSource",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="jobs",
        db_index=True,
    )

    # -----------------------------------------------------
    # Progress Tracking
    # -----------------------------------------------------
    progress_current = models.PositiveIntegerField(default=0)
    progress_total = models.PositiveIntegerField(default=0)
    progress_message = models.CharField(max_length=500, blank=True)
    progress_percentage = models.PositiveIntegerField(default=0)

    # -----------------------------------------------------
    # Priority & Queue Management
    # -----------------------------------------------------
    priority = models.IntegerField(default=0, db_index=True)

    # -----------------------------------------------------
    # Error Handling
    # -----------------------------------------------------
    error_message = models.TextField(blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    max_retries = models.PositiveIntegerField(default=3)

    # -----------------------------------------------------
    # Worker Tracking
    # -----------------------------------------------------
    worker_id = models.CharField(max_length=100, blank=True)
    celery_task_id = models.CharField(max_length=100, blank=True, db_index=True)

    # -----------------------------------------------------
    # Timestamps
    # -----------------------------------------------------
    queued_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "jobs"
        ordering = ["-priority", "queued_at"]
        indexes = [
            models.Index(fields=["status", "priority", "queued_at"]),
            models.Index(fields=["user", "status"]),
            models.Index(fields=["job_type", "status"]),
            models.Index(fields=["knowledge_source"]),
            models.Index(fields=["knowledge_source", "status"]),
        ]
        constraints = [
            models.CheckConstraint(check=~models.Q(progress_total__lt=0), name="progress_total_nonnegative"),
            models.CheckConstraint(check=~models.Q(progress_current__lt=0), name="progress_current_nonnegative"),
            models.CheckConstraint(check=~models.Q(priority__lt=0), name="priority_nonnegative"),
        ]

    def __str__(self):
        source_title = self.knowledge_source.title if self.knowledge_source else "No Source"
        return f"[{self.get_job_type_display()}] {self.status.upper()} - {source_title}"

    # -----------------------------------------------------
    # Validation
    # -----------------------------------------------------
    def clean(self):
        """Enforce valid job state transitions."""
        if self.status not in dict(self.STATUS_CHOICES):
            raise ValidationError(f"Invalid job status: {self.status}")

        if self.retry_count > self.max_retries:
            raise ValidationError("Retry count exceeds max retries.")

        if self.progress_current > self.progress_total and self.progress_total > 0:
            raise ValidationError("Progress current cannot exceed total.")

    # -----------------------------------------------------
    # Progress Management
    # -----------------------------------------------------
    def update_progress(self, current: int, total: int, message: str = ""):
        """
        Update job progress safely.
        Atomic operation to prevent race conditions from multiple threads.
        """
        try:
            with transaction.atomic():
                self.progress_current = max(0, current)
                self.progress_total = max(0, total)
                self.progress_message = message[:500]
                self.progress_percentage = int((current / total) * 100) if total > 0 else 0
                self.save(
                    update_fields=[
                        "progress_current",
                        "progress_total",
                        "progress_message",
                        "progress_percentage",
                        "updated_at",
                    ]
                )
        except Exception as e:
            logger.exception(f"Failed to update job progress: {e}")

    # -----------------------------------------------------
    # Link sync helper
    # -----------------------------------------------------
    def _set_linked_crawl_status(self, crawl_status: str):
        """
        Update the linked WebsiteCrawl.status when this Job is a crawl job.
        Lazy-imports WebsiteCrawl to avoid circular import problems.
        """
        # Only apply for crawl jobs with a knowledge_source
        if self.job_type != self.JOB_TYPE_CRAWL or not self.knowledge_source_id:
            return

        try:
            from apps.knowledgebase.models import WebsiteCrawl
        except Exception:
            logger.debug("WebsiteCrawl model import failed; skipping crawl status sync for Job %s", getattr(self, "id", None))
            return

        try:
            crawl = getattr(self.knowledge_source, "website_crawl", None)
            if not crawl:
                return

            # Reduce unnecessary writes
            if crawl.status == crawl_status:
                return

            now = timezone.now()
            crawl.status = crawl_status

            if crawl_status == WebsiteCrawl.STATUS_IN_PROGRESS and not crawl.started_at:
                crawl.started_at = now

            if crawl_status in (WebsiteCrawl.STATUS_COMPLETED, WebsiteCrawl.STATUS_FAILED) and not crawl.completed_at:
                crawl.completed_at = now

            crawl.save(update_fields=["status", "started_at", "completed_at"])
            logger.debug("Synced WebsiteCrawl(%s) -> %s for Job %s", crawl.base_url, crawl_status, getattr(self, "id", None))
        except Exception as exc:
            logger.exception("Failed to sync WebsiteCrawl status for Job %s: %s", getattr(self, "id", None), exc)

    # -----------------------------------------------------
    # State Transitions
    # -----------------------------------------------------
    def mark_processing(self, worker_id: str = "", task_id: str = ""):
        """
        Mark job as processing, ensuring valid transition.
        Idempotent: if already processing, just update worker info.
        """
        if self.status not in [self.STATUS_QUEUED, self.STATUS_FAILED, self.STATUS_PROCESSING]:
            raise ValidationError(f"Job cannot transition from {self.status} to processing.")

        self.status = self.STATUS_PROCESSING
        if not self.started_at:
            self.started_at = timezone.now()
        if worker_id:
            self.worker_id = worker_id
        if task_id:
            self.celery_task_id = task_id
        self.save(update_fields=["status", "started_at", "worker_id", "celery_task_id", "updated_at"])

        # Sync website crawl status when applicable
        self._set_linked_crawl_status(WebsiteCrawl.STATUS_IN_PROGRESS if False else "in_progress")

    def mark_completed(self):
        """Safely mark job as completed - NO AUTO-TRIGGER."""
        self.status = self.STATUS_COMPLETED
        self.completed_at = timezone.now()
        self.progress_percentage = 100
        self.save(update_fields=["status", "completed_at", "progress_percentage", "updated_at"])

        logger.info(f"✅ Job {self.id} ({self.job_type}) completed successfully")

        # Sync website crawl status when applicable
        self._set_linked_crawl_status("completed")

    def mark_failed(self, error_message: str):
        """Mark job as failed with retry increment."""
        self.status = self.STATUS_FAILED
        self.error_message = error_message[:1000]
        self.completed_at = timezone.now()
        self.retry_count = min(self.retry_count + 1, self.max_retries)
        self.save(update_fields=["status", "error_message", "completed_at", "retry_count", "updated_at"])

        # Sync website crawl status when applicable
        self._set_linked_crawl_status("failed")

    def mark_cancelled(self, reason: str = ""):
        """Gracefully cancel job."""
        self.status = self.STATUS_CANCELLED
        self.error_message = reason or "Cancelled by user"
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "error_message", "completed_at", "updated_at"])

        # Treat cancel as failure for crawl status; change if you prefer 'pending'
        self._set_linked_crawl_status("failed")

    # -----------------------------------------------------
    # Utility Properties
    # -----------------------------------------------------
    def can_retry(self) -> bool:
        """Return True if job can be retried."""
        return self.retry_count < self.max_retries and self.status == self.STATUS_FAILED

    @property
    def duration(self) -> float:
        """Return job duration in seconds."""
        if self.started_at and self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        elif self.started_at:
            return (timezone.now() - self.started_at).total_seconds()
        return 0

    @property
    def queue_position(self) -> int:
        """Return 1-indexed position in queue."""
        if self.status != self.STATUS_QUEUED:
            return 0
        return (
            Job.objects.filter(
                status=self.STATUS_QUEUED,
                priority__gte=self.priority,
                queued_at__lte=self.queued_at,
            ).exclude(id=self.id)
        ).count() + 1

    @property
    def is_active(self) -> bool:
        """Check if job is currently running or queued."""
        return self.status in [self.STATUS_QUEUED, self.STATUS_PROCESSING]

    # -----------------------------------------------------
    # Safe Transition Wrapper
    # -----------------------------------------------------
    def safe_transition(self, action: str, **kwargs):
        """
        Wrapper for safe state transitions with logging and rollback.
        Example: job.safe_transition("mark_completed")
        """
        try:
            func = getattr(self, action)
            func(**kwargs)
        except Exception as e:
            logger.exception(f"Error during job transition: {action} - {e}")
            self.mark_failed(str(e))

    # -----------------------------------------------------
    # Trigger Next Job in Pipeline
    # -----------------------------------------------------
    def trigger_next(self):
        logger.info(f"[JobChain] Auto-chaining disabled for {self.job_type}")
        return None


    def save(self, *args, **kwargs):
        """
        Override save to auto-trigger the queue processor when a new Job is created
        in QUEUED state.

        - Uses self._state.adding to detect creation.
        - Imports trigger_queue_processing inside the method to avoid circular imports.
        - Catches and logs any errors to avoid breaking Job creation.
        """
        is_new = getattr(self, "_state", None) and getattr(self._state, "adding", False)

        # Persist the Job first
        super().save(*args, **kwargs)

        # Only trigger for newly-created jobs that are queued
        try:
            if is_new and self.status == self.STATUS_QUEUED:
                # Import here to avoid circular import at module load time
                try:
                    from apps.core.tasks import trigger_queue_processing
                except Exception:
                    # If import fails (e.g. during migrations), log and skip triggering
                    logger.exception("Failed to import trigger_queue_processing; skipping auto-trigger for Job %s", getattr(self, "id", None))
                    return

                # Guard: avoid triggering during test/migration environments if desired
                # (you can refine this check if you have env variables or Django settings)
                try:
                    trigger_queue_processing()
                    logger.debug("Auto-triggered queue processor for Job %s", getattr(self, "id", None))
                except Exception:
                    # Don't let trigger failure break job creation
                    logger.exception("Failed to auto-trigger queue processor for Job %s", getattr(self, "id", None))
        except Exception:
            # Last-resort safety: ensure save() never raises because of post-save logic
            logger.exception("Unexpected error in Job.save post-persist hook for Job %s", getattr(self, "id", None))
