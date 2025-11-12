# ==========================================================
# File: apps/core/serializers.py
# ==========================================================
from rest_framework import serializers
from django.utils.timesince import timesince
from apps.core.models import Job


class JobSerializer(serializers.ModelSerializer):
    """Enhanced serializer for job queue items with contextual data."""

    # Readable display fields
    job_type_display = serializers.CharField(source="get_job_type_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    # Derived and contextual fields
    duration = serializers.FloatField(read_only=True)
    queue_position = serializers.IntegerField(read_only=True)
    is_done = serializers.SerializerMethodField()
    is_failed = serializers.SerializerMethodField()
    is_active = serializers.SerializerMethodField()
    next_job_type = serializers.SerializerMethodField()
    knowledge_source_title = serializers.SerializerMethodField()
    knowledge_source_type = serializers.SerializerMethodField()

    # User-friendly time fields
    queued_since = serializers.SerializerMethodField()
    started_since = serializers.SerializerMethodField()
    completed_since = serializers.SerializerMethodField()

    class Meta:
        model = Job
        fields = [
            "id", "job_type", "job_type_display", "status", "status_display",
            "knowledge_source_id", "knowledge_source_title", "knowledge_source_type",
            "progress_current", "progress_total", "progress_message", "progress_percentage",
            "priority", "error_message", "retry_count", "max_retries",
            "queued_at", "started_at", "completed_at",
            "queued_since", "started_since", "completed_since",
            "duration", "queue_position",
            "is_done", "is_failed", "is_active", "next_job_type"
        ]
        read_only_fields = fields

    # -------------------------------------------------------
    # Computed Fields
    # -------------------------------------------------------

    def get_is_done(self, obj):
        return obj.status == Job.STATUS_COMPLETED

    def get_is_failed(self, obj):
        return obj.status == Job.STATUS_FAILED

    def get_is_active(self, obj):
        return obj.status in [Job.STATUS_QUEUED, Job.STATUS_PROCESSING]

    def get_next_job_type(self, obj):
        """Predict the next job in chain based on job_type."""
        next_map = {
            Job.JOB_TYPE_CRAWL: Job.JOB_TYPE_EMBEDDING,
            Job.JOB_TYPE_DOCUMENT: Job.JOB_TYPE_EMBEDDING,
        }
        next_type = next_map.get(obj.job_type)
        return next_type or None

    def get_knowledge_source_title(self, obj):
        """Return title of linked knowledge source (if exists)."""
        return getattr(obj.knowledge_source, "title", None)

    def get_knowledge_source_type(self, obj):
        """Return type of linked knowledge source (website/document)."""
        if not obj.knowledge_source:
            return None
        return obj.knowledge_source.get_source_type_display()

    # -------------------------------------------------------
    # Human-Readable Time Helpers
    # -------------------------------------------------------
    def get_queued_since(self, obj):
        if obj.queued_at:
            return timesince(obj.queued_at) + " ago"
        return None

    def get_started_since(self, obj):
        if obj.started_at:
            return timesince(obj.started_at) + " ago"
        return None

    def get_completed_since(self, obj):
        if obj.completed_at:
            return timesince(obj.completed_at) + " ago"
        return None
