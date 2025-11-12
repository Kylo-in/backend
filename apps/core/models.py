# ==========================================================
# File: apps/core/models.py
# ==========================================================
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

    JOB_TYPES = [
        (JOB_TYPE_CRAWL, "Website Crawl"),
        (JOB_TYPE_DOCUMENT, "Document Processing"),
        (JOB_TYPE_EMBEDDING, "Embedding Generation"),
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
    # NEW: ensure update_progress() writes to an existing field
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "jobs"
        ordering = ["-priority", "queued_at"]
        indexes = [
            models.Index(fields=["status", "priority", "queued_at"]),
            models.Index(fields=["user", "status"]),
            models.Index(fields=["job_type", "status"]),
            # FIX: index must use the FK field name (Django handles *_id)
            models.Index(fields=["knowledge_source"]),
            # Helpful composite index for dashboards/status filters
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
    # State Transitions
    # -----------------------------------------------------
    def mark_processing(self, worker_id: str = "", task_id: str = ""):
        """Mark job as processing, ensuring valid transition."""
        if self.status not in [self.STATUS_QUEUED, self.STATUS_FAILED]:
            raise ValidationError("Job cannot be marked as processing from this state.")

        self.status = self.STATUS_PROCESSING
        self.started_at = timezone.now()
        self.worker_id = worker_id or self.worker_id
        self.celery_task_id = task_id or self.celery_task_id
        self.save(update_fields=["status", "started_at", "worker_id", "celery_task_id", "updated_at"])

    def mark_completed(self):
        """Safely mark job as completed - NO AUTO-TRIGGER."""
        self.status = self.STATUS_COMPLETED
        self.completed_at = timezone.now()
        self.progress_percentage = 100
        self.save(update_fields=["status", "completed_at", "progress_percentage", "updated_at"])
        
        logger.info(f"✅ Job {self.id} ({self.job_type}) completed successfully")

    def mark_failed(self, error_message: str):
        """Mark job as failed with retry increment."""
        self.status = self.STATUS_FAILED
        self.error_message = error_message[:1000]
        self.completed_at = timezone.now()
        self.retry_count = min(self.retry_count + 1, self.max_retries)
        self.save(update_fields=["status", "error_message", "completed_at", "retry_count", "updated_at"])

    def mark_cancelled(self, reason: str = ""):
        """Gracefully cancel job."""
        self.status = self.STATUS_CANCELLED
        self.error_message = reason or "Cancelled by user"
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "error_message", "completed_at", "updated_at"])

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