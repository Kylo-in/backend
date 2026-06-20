# apps/core/views.py
import logging
import time

from django.db import OperationalError, connection, transaction
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import Job
from apps.core.serializers import JobSerializer
from apps.knowledgebase.models import KnowledgeSource

logger = logging.getLogger(__name__)


def _retry_on_db_blip(fn, *, attempts: int = 4, base_delay: float = 0.4):
    """
    Run `fn()` with retry on transient `OperationalError` (Postgres in recovery,
    server-closed-connection, etc.). Closes the stale Django DB connection
    between attempts so the next try gets a fresh one.
    """
    delay = base_delay
    last_err = None
    for i in range(attempts):
        try:
            return fn()
        except OperationalError as exc:
            last_err = exc
            logger.warning(
                "DB blip on attempt %d/%d: %s — retrying in %.1fs",
                i + 1, attempts, str(exc).split("\n", 1)[0], delay,
            )
            try:
                connection.close()
            except Exception:
                pass
            time.sleep(delay)
            delay *= 2
    # Out of retries — re-raise the last error so the caller still gets a 5xx
    raise last_err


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

        if job_type in [
            Job.JOB_TYPE_CRAWL, Job.JOB_TYPE_EMBEDDING, Job.JOB_TYPE_BUILD,
        ]:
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

        # Chatbot ↔ KnowledgeSource is now a reverse FK (one bot → many
        # sources). The previous `knowledge_sources` plural access has been
        # restored as the correct accessor after the M2O migration.
        sources = list(chatbot.knowledge_sources.all())
        if not sources:
            return Response(
                {"average_progress": 0, "sources": []},
                status=status.HTTP_200_OK,
            )

        # Aggregate progress
        total_progress = sum(getattr(src, "progress_percentage", 0) for src in sources)
        average_progress = int(total_progress / len(sources))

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
    

def _classify_job_error(job):
    """Map a failed Job to a machine-readable code, or None.

    Recognises the over-the-KB-character-limit build stop so the frontend can
    return the user to page selection instead of a terminal 'failed' state.
    The signal phrase is imported from the pipeline (single source of truth)
    so the two can't drift; a test asserts the message actually carries it.
    """
    if job.status != Job.STATUS_FAILED:
        return None
    from apps.knowledgebase.services.pipeline_service import KB_LIMIT_STOP_SIGNAL
    if KB_LIMIT_STOP_SIGNAL in (job.error_message or ""):
        return "kb_character_limit"
    return None


class JobStatusView(APIView):
    """
    Lightweight polling endpoint for job progress. Hammered by the frontend
    every couple of seconds during a build, so it has to ride out a transient
    Postgres blip (e.g. server-in-recovery after auto-restart) without
    surfacing a 500 to the user.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, job_id):
        def _load_and_serialize():
            job = get_object_or_404(Job, id=job_id, user=request.user)
            return {
                "job_id": str(job.id),
                "status": job.status,
                "progress_percentage": job.progress_percentage,
                "progress_current": job.progress_current,
                "progress_total": job.progress_total,
                "progress_message": job.progress_message,
                "error_message": job.error_message,
                # Machine-readable classification of a failure so the frontend
                # can branch (e.g. an over-the-character-limit build should drop
                # the user back to page selection to deselect, not a dead-end
                # "failed" screen). Derived from the message rather than a new
                # column — see _classify_job_error.
                "error_code": _classify_job_error(job),
                "started_at": job.started_at,
                "completed_at": job.completed_at,
            }

        try:
            payload = _retry_on_db_blip(_load_and_serialize)
            return Response(payload, status=status.HTTP_200_OK)
        except OperationalError as exc:
            # Database really is down — degrade gracefully so the poller
            # keeps trying instead of flipping the UI to "failed".
            logger.error("JobStatus: DB unavailable after retries: %s", exc)
            return Response(
                {
                    "job_id": str(job_id),
                    "status": "processing",
                    "progress_percentage": None,
                    "progress_message": "Database temporarily unavailable — retrying...",
                    "transient": True,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )


# ----------------------------------------------------------
# Health Check — proves the web process, DB, broker, and
# Celery workers are all alive. Intended for load balancers,
# uptime monitors, and `systemctl`/deploy smoke tests.
#
#   GET /api/v1/core/health/          → liveness + dependencies
#   GET /api/v1/core/health/?probe=lite → web process only (no deps)
#
# Returns 200 when everything is healthy, 503 when any dependency
# (database, Redis broker, or Celery workers) is down, so monitors
# can alert before customers notice stalled crawl/train jobs.
# ----------------------------------------------------------
class HealthCheckView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        # Lite probe: just confirm the web process is serving requests.
        if request.query_params.get("probe") == "lite":
            return Response({"status": "ok", "probe": "lite"}, status=status.HTTP_200_OK)

        checks = {}
        healthy = True

        # 1) Database
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            checks["database"] = {"ok": True}
        except Exception as exc:  # noqa: BLE001
            healthy = False
            checks["database"] = {"ok": False, "error": str(exc).split("\n", 1)[0]}

        # Import the configured Celery app lazily (avoids side effects at
        # module import time / during Django startup).
        from celery import current_app as celery_app

        # 2) Broker connectivity (Redis)
        try:
            conn = celery_app.connection()
            conn.ensure_connection(max_retries=1, timeout=2)
            conn.release()
            checks["broker"] = {"ok": True}
        except Exception as exc:  # noqa: BLE001
            healthy = False
            checks["broker"] = {"ok": False, "error": str(exc).split("\n", 1)[0]}

        # 3) Live Celery workers — ping and collect responders.
        try:
            replies = celery_app.control.ping(timeout=2.0) or []
            workers = sorted({name for reply in replies for name in reply.keys()})
            workers_ok = len(workers) > 0
            if not workers_ok:
                healthy = False
            # Only expose the COUNT on this unauthenticated endpoint. Worker
            # hostnames are internal infra detail (host/queue naming) and have
            # no business leaking to anonymous callers.
            checks["workers"] = {
                "ok": workers_ok,
                "count": len(workers),
            }
        except Exception as exc:  # noqa: BLE001
            healthy = False
            checks["workers"] = {"ok": False, "error": str(exc).split("\n", 1)[0]}

        payload = {"status": "ok" if healthy else "degraded", "checks": checks}
        return Response(
            payload,
            status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )
