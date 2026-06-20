# apps/flows/views.py
import logging
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.shortcuts import get_object_or_404

from apps.chatbots.models import Chatbot
from .models import FlowDefinition, WebhookConfig, LeadCapture, WebhookLog
from .serializers import (
    FlowDefinitionSerializer,
    FlowDefinitionWriteSerializer,
    WebhookConfigSerializer,
    LeadCaptureSerializer,
    WebhookLogSerializer,
)

logger = logging.getLogger(__name__)


def _owner(request):
    """Account owner for the requester — the tenant flows are scoped to."""
    from apps.users.services.team import account_owner
    return account_owner(request.user)


def _forbidden_if_cannot(request, action):
    """403 Response if a member lacks `action` (create|edit|delete), else None."""
    from apps.users.services.team import can
    if not can(request.user, action):
        return Response(
            {"detail": f"You don't have permission to {action} flows."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _get_chatbot(request, chatbot_id):
    """Return a chatbot in the requester's ACCOUNT (owner-scoped), or raise 404.

    Owner-scoped (not request.user) so team members manage the account's flows
    on the same bots they can see in the chatbots list."""
    return get_object_or_404(Chatbot, id=chatbot_id, user=_owner(request))


# ----------------------------------------------------------
# Flow Definition CRUD
# ----------------------------------------------------------
class FlowDefinitionView(APIView):
    """
    GET  /api/v1/flows/chatbots/<chatbot_id>/flow/   — get current flow
    POST /api/v1/flows/chatbots/<chatbot_id>/flow/   — create or full-replace flow
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, chatbot_id):
        chatbot = _get_chatbot(request, chatbot_id)
        try:
            flow = FlowDefinition.objects.get(chatbot=chatbot)
        except FlowDefinition.DoesNotExist:
            # Return an empty shell so the frontend can use it right away
            return Response({
                "id": None,
                "chatbot": str(chatbot_id),
                "name": "Default Flow",
                "mode": FlowDefinition.MODE_STATIC,   # default to static, not rag_only
                "is_active": False,
                "nodes": [],
                "edges": [],
                "webhooks": [],
            })
        serializer = FlowDefinitionSerializer(flow)
        return Response(serializer.data)

    def post(self, request, chatbot_id):
        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied
        chatbot = _get_chatbot(request, chatbot_id)
        serializer = FlowDefinitionWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        flow, _ = FlowDefinition.objects.update_or_create(
            chatbot=chatbot,
            defaults=serializer.validated_data,
        )
        return Response(FlowDefinitionSerializer(flow).data, status=status.HTTP_200_OK)


class FlowDefinitionUpdateView(APIView):
    """
    PATCH /api/v1/flows/chatbots/<chatbot_id>/flow/update/
    Partial update of flow (e.g. just toggle is_active or update nodes).
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, chatbot_id):
        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied
        chatbot = _get_chatbot(request, chatbot_id)
        flow = get_object_or_404(FlowDefinition, chatbot=chatbot)
        serializer = FlowDefinitionWriteSerializer(flow, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        serializer.save()
        return Response(FlowDefinitionSerializer(flow).data)


class FlowToggleView(APIView):
    """
    POST /api/v1/flows/chatbots/<chatbot_id>/flow/toggle/
    Toggle flow on/off.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, chatbot_id):
        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied
        chatbot = _get_chatbot(request, chatbot_id)
        flow = get_object_or_404(FlowDefinition, chatbot=chatbot)
        flow.is_active = not flow.is_active
        # Activating a flow that was still in rag_only mode → upgrade to static
        # so the flow engine actually runs instead of falling back to LLM.
        if flow.is_active and flow.mode == FlowDefinition.MODE_RAG:
            flow.mode = FlowDefinition.MODE_STATIC
        flow.save(update_fields=["is_active", "mode", "updated_at"])
        return Response({"is_active": flow.is_active, "mode": flow.mode})


# ----------------------------------------------------------
# Webhook Config CRUD
# ----------------------------------------------------------
class WebhookListCreateView(APIView):
    """
    GET  /api/v1/flows/chatbots/<chatbot_id>/webhooks/
    POST /api/v1/flows/chatbots/<chatbot_id>/webhooks/
    """
    permission_classes = [IsAuthenticated]

    def _get_flow(self, request, chatbot_id):
        chatbot = _get_chatbot(request, chatbot_id)
        return get_object_or_404(FlowDefinition, chatbot=chatbot)

    def get(self, request, chatbot_id):
        flow = self._get_flow(request, chatbot_id)
        webhooks = WebhookConfig.objects.filter(flow=flow)
        return Response(WebhookConfigSerializer(webhooks, many=True).data)

    def post(self, request, chatbot_id):
        denied = _forbidden_if_cannot(request, "create")
        if denied:
            return denied
        flow = self._get_flow(request, chatbot_id)
        serializer = WebhookConfigSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        webhook = serializer.save(flow=flow)
        return Response(WebhookConfigSerializer(webhook).data, status=status.HTTP_201_CREATED)


class WebhookDetailView(APIView):
    """
    GET    /api/v1/flows/webhooks/<webhook_id>/
    PATCH  /api/v1/flows/webhooks/<webhook_id>/
    DELETE /api/v1/flows/webhooks/<webhook_id>/
    """
    permission_classes = [IsAuthenticated]

    def _get_webhook(self, request, webhook_id):
        wh = get_object_or_404(WebhookConfig, id=webhook_id)
        # Verify ownership via flow → chatbot → ACCOUNT OWNER (so members of
        # the same workspace can manage the account's webhooks).
        if wh.flow.chatbot.user_id != _owner(request).id:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied()
        return wh

    def get(self, request, webhook_id):
        wh = self._get_webhook(request, webhook_id)
        return Response(WebhookConfigSerializer(wh).data)

    def patch(self, request, webhook_id):
        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied
        wh = self._get_webhook(request, webhook_id)
        serializer = WebhookConfigSerializer(wh, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, webhook_id):
        denied = _forbidden_if_cannot(request, "delete")
        if denied:
            return denied
        wh = self._get_webhook(request, webhook_id)
        wh.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class WebhookTestView(APIView):
    """
    POST /api/v1/flows/webhooks/<webhook_id>/test/
    Fire the webhook with dummy/provided test data and return the result.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, webhook_id):
        import requests, time
        from apps.flows.services.flow_engine import render_template, render_json_template
        from apps.flows.models import WebhookLog
        from apps.core.ssrf import assert_public_url, SSRFError

        denied = _forbidden_if_cannot(request, "edit")
        if denied:
            return denied

        wh = get_object_or_404(WebhookConfig, id=webhook_id)
        if wh.flow.chatbot.user_id != _owner(request).id:
            return Response({"error": "Not found."}, status=404)

        test_data = request.data.get("test_data", {})

        rendered_url     = render_template(wh.url, test_data)
        rendered_headers = render_json_template(wh.headers, test_data)
        rendered_body    = render_json_template(wh.body, test_data)

        # SSRF guard — the URL (and {{vars}} in it) are user-controlled, and
        # this endpoint returns the response body verbatim, so an internal
        # target would be a read-SSRF/exfiltration vector.
        try:
            assert_public_url(rendered_url)
        except SSRFError as e:
            return Response(
                {"success": False, "error": f"Blocked URL: {e}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        start = time.perf_counter()
        try:
            resp = requests.request(
                method=wh.method,
                url=rendered_url,
                headers=rendered_headers,
                json=rendered_body if wh.method != "GET" else None,
                params=rendered_body if wh.method == "GET" else None,
                timeout=10,
            )
            duration_ms = int((time.perf_counter() - start) * 1000)
            try:
                resp_body = resp.json()
            except Exception:
                resp_body = resp.text[:2000]

            return Response({
                "success": resp.ok,
                "http_status": resp.status_code,
                "response": resp_body,
                "duration_ms": duration_ms,
                "rendered_url": rendered_url,
                "rendered_body": rendered_body,
            })
        except Exception as e:
            return Response({"success": False, "error": str(e)}, status=status.HTTP_502_BAD_GATEWAY)


# ----------------------------------------------------------
# Leads
# ----------------------------------------------------------
class LeadListView(APIView):
    """
    GET /api/v1/flows/chatbots/<chatbot_id>/leads/
    List all captured leads for a chatbot, newest first.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, chatbot_id):
        chatbot = _get_chatbot(request, chatbot_id)
        leads = LeadCapture.objects.filter(chatbot=chatbot).select_related("conversation", "flow")
        serializer = LeadCaptureSerializer(leads, many=True)
        return Response({"count": leads.count(), "results": serializer.data})


class LeadDeleteView(APIView):
    """DELETE /api/v1/flows/leads/<lead_id>/"""
    permission_classes = [IsAuthenticated]

    def delete(self, request, lead_id):
        denied = _forbidden_if_cannot(request, "delete")
        if denied:
            return denied
        lead = get_object_or_404(LeadCapture, id=lead_id, chatbot__user=_owner(request))
        lead.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# ----------------------------------------------------------
# Webhook Logs
# ----------------------------------------------------------
class WebhookLogListView(APIView):
    """GET /api/v1/flows/chatbots/<chatbot_id>/webhook-logs/"""
    permission_classes = [IsAuthenticated]

    def get(self, request, chatbot_id):
        chatbot = _get_chatbot(request, chatbot_id)
        logs = WebhookLog.objects.filter(
            webhook__flow__chatbot=chatbot
        ).select_related("webhook").order_by("-fired_at")[:100]
        return Response(WebhookLogSerializer(logs, many=True).data)
