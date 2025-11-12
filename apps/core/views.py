# ==========================================================
# File: apps/core/views.py
# ==========================================================
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from django.db import transaction
from django.shortcuts import get_object_or_404
from apps.core.models import Job
from apps.knowledgebase.models import KnowledgeSource
from apps.core.serializers import JobSerializer
import logging

logger = logging.getLogger(__name__)


# ----------------------------------------------------------
# Job List View
# ----------------------------------------------------------
class JobListView(generics.ListAPIView):
    """
    List all jobs for the authenticated user.
    Provides optional filtering by job type and status.
    Used mainly for internal admin or debugging.
    """
    serializer_class = JobSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        qs = (
            Job.objects.filter(user=user)
            .select_related("knowledge_source")
            .order_by("-queued_at")
        )

        # Optional filters for dashboard/internal use
        job_type = self.request.query_params.get("type")
        status_param = self.request.query_params.get("status")

        if job_type in [Job.JOB_TYPE_CRAWL, Job.JOB_TYPE_DOCUMENT, Job.JOB_TYPE_EMBEDDING]:
            qs = qs.filter(job_type=job_type)
        if status_param in [
            Job.STATUS_QUEUED, Job.STATUS_PROCESSING,
            Job.STATUS_COMPLETED, Job.STATUS_FAILED, Job.STATUS_CANCELLED
        ]:
            qs = qs.filter(status=status_param)

        return qs


# ----------------------------------------------------------
# Job Detail View (Cancel/Inspect)
# ----------------------------------------------------------
class JobDetailView(generics.RetrieveDestroyAPIView):
    """
    Retrieve or cancel a user's job.
    Cancellation is allowed only for queued or processing jobs.
    """
    serializer_class = JobSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Job.objects.filter(user=self.request.user).select_related("knowledge_source")

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        """Cancel a queued or processing job safely."""
        job = self.get_object()

        if job.status not in [Job.STATUS_QUEUED, Job.STATUS_PROCESSING]:
            return Response(
                {"detail": f"Job cannot be cancelled (status={job.status})."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            job.mark_cancelled("Cancelled by user request")
            logger.info(f"Job {job.id} cancelled by {request.user.email}")
            return Response(
                {"detail": "Job cancelled successfully."},
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            logger.error(f"Error cancelling job {job.id}: {e}")
            return Response(
                {"detail": f"Failed to cancel job: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ----------------------------------------------------------
# KnowledgeSource Progress View
# ----------------------------------------------------------
class KnowledgeSourceProgressView(generics.RetrieveAPIView):
    """
    Return progress for a specific KnowledgeSource.
    Aggregates progress from related jobs (crawl, document, embedding).
    Exposed to frontend for progress bars, hiding job-level detail.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, source_id, *args, **kwargs):
        # Validate ownership
        knowledge_source = get_object_or_404(
            KnowledgeSource, id=source_id, user=request.user
        )

        # Get latest job states for this source
        jobs = Job.objects.filter(knowledge_source=knowledge_source).order_by("queued_at")
        latest_job = jobs.last()

        progress_data = {
            "id": str(knowledge_source.id),
            "title": knowledge_source.title,
            "source_type": knowledge_source.source_type,
            "is_processing": knowledge_source.is_processing,
            "is_indexed": knowledge_source.is_indexed,
            "progress_percentage": getattr(knowledge_source, "progress_percentage", 0),
            "status": latest_job.status if latest_job else "unknown",
            "error_message": knowledge_source.error_message or "",
        }

        return Response(progress_data, status=status.HTTP_200_OK)


# ----------------------------------------------------------
# Chatbot-Wide Progress View
# ----------------------------------------------------------
class ChatbotProgressView(generics.RetrieveAPIView):
    """
    Aggregate knowledge source progress for a chatbot.
    This allows frontends to show unified progress (e.g. "84% Knowledge Ready").
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chatbot_id, *args, **kwargs):
        from apps.chatbots.models import Chatbot  # Local import to prevent circular deps
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user)

        sources = chatbot.knowledge_sources.all()
        if not sources.exists():
            return Response(
                {"average_progress": 0, "sources": []},
                status=status.HTTP_200_OK,
            )

        # Aggregate progress
        total_progress = sum(getattr(src, "progress_percentage", 0) for src in sources)
        average_progress = int(total_progress / sources.count())

        data = {
            "chatbot_id": str(chatbot.id),
            "chatbot_name": chatbot.name,
            "average_progress": average_progress,
            "sources": [
                {
                    "id": str(src.id),
                    "title": src.title,
                    "progress_percentage": getattr(src, "progress_percentage", 0),
                    "is_processing": src.is_processing,
                    "is_indexed": src.is_indexed,
                    "source_type": src.source_type,
                }
                for src in sources
            ],
        }

        return Response(data, status=status.HTTP_200_OK)
