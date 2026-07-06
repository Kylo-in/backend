# apps/crm/views.py
#
# Integrations page API. Connections belong to the ACCOUNT OWNER, so team
# members see and manage the same connection (scoped via account_owner).
# Credentials are write-only: they go in on connect and never come back out.

import logging
from datetime import timedelta

from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.services.team import account_owner

from .models import CrmConnection, LeadSyncRecord
from .services import leadsquared

logger = logging.getLogger(__name__)

VALID_HOSTS = {h for h, _label in CrmConnection.LEADSQUARED_HOSTS}


def _leadsquared_payload(owner):
    conn = CrmConnection.objects.filter(
        user=owner, provider=CrmConnection.PROVIDER_LEADSQUARED, is_active=True,
    ).first()
    if conn is None:
        return {
            "connected": False,
            "region_hosts": [
                {"host": h, "label": label} for h, label in CrmConnection.LEADSQUARED_HOSTS
            ],
        }

    week_ago = timezone.now() - timedelta(days=7)
    records = LeadSyncRecord.objects.filter(connection=conn)
    synced = records.filter(status=LeadSyncRecord.STATUS_SYNCED)
    return {
        "connected": True,
        "connected_by_email": conn.connected_by_email,
        "region_host": conn.region_host,
        "last_push_at": conn.last_push_at,
        "stats": {
            "total_synced": synced.count(),
            "this_week": synced.filter(updated_at__gte=week_ago).count(),
            "failed": records.filter(status=LeadSyncRecord.STATUS_FAILED).count(),
        },
    }


class IntegrationsStatusView(APIView):
    """GET /api/v1/crm/integrations/ — connection state + sync stats."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        owner = account_owner(request.user)
        return Response({"leadsquared": _leadsquared_payload(owner)})


class LeadSquaredConnectView(APIView):
    """POST /api/v1/crm/leadsquared/connect/ — verify keys, then store."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        access_key = (request.data.get("access_key") or "").strip()
        secret_key = (request.data.get("secret_key") or "").strip()
        region_host = (request.data.get("region_host") or "").strip()

        if not access_key or not secret_key:
            return Response(
                {"detail": "Access Key and Secret Key are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if region_host not in VALID_HOSTS:
            return Response(
                {"detail": "Unknown LeadSquared region."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Fail loudly at connect time, not silently at push time.
        try:
            ok = leadsquared.verify_credentials(region_host, access_key, secret_key)
        except leadsquared.LeadSquaredError as e:
            return Response({"detail": str(e)}, status=status.HTTP_502_BAD_GATEWAY)
        if not ok:
            return Response(
                {"detail": "LeadSquared rejected these keys. Check them and the region."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        owner = account_owner(request.user)
        CrmConnection.objects.update_or_create(
            user=owner, provider=CrmConnection.PROVIDER_LEADSQUARED,
            defaults={
                "access_key": access_key,
                "secret_key": secret_key,
                "region_host": region_host,
                "connected_by_email": request.user.email or "",
                "is_active": True,
            },
        )
        logger.info("crm: LeadSquared connected for account %s", owner.id)
        return Response({"leadsquared": _leadsquared_payload(owner)})


class LeadSquaredDisconnectView(APIView):
    """POST /api/v1/crm/leadsquared/disconnect/ — drop keys, keep history."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        owner = account_owner(request.user)
        # Hard-delete: encrypted keys must not linger after disconnect.
        # Sync records go with the connection (CASCADE) — the leads stay.
        deleted, _ = CrmConnection.objects.filter(
            user=owner, provider=CrmConnection.PROVIDER_LEADSQUARED,
        ).delete()
        logger.info("crm: LeadSquared disconnected for account %s", owner.id)
        return Response({"leadsquared": _leadsquared_payload(owner)})
