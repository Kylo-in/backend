# apps/chatbots/views/channel_views.py
"""
Meta channels (Messenger + Instagram + WhatsApp Cloud API).

All three share the webhook: Meta signs every delivery with the same app
secret, and iter_message_events dispatches on payload["object"].

Public webhook:
  meta_webhook        — GET verify handshake + POST inbound events.

Authed connect/management (used by the Deploy tab):
  MetaAppConfigView   — is the Meta app configured? (drives the Connect buttons)
  MetaListPagesView   — exchange the FB-login token, list the user's Pages
  MetaConnectView     — link a chosen Page (+ its IG) to an agent
  ChannelListView     — list an agent's connected channels
  ChannelDisconnectView — disconnect a channel

OAuth flow: the frontend uses the Facebook JS SDK to obtain a short-lived user
token, POSTs it to MetaListPagesView (we exchange + cache it server-side, never
exposing page tokens to the browser), the user picks a Page, then MetaConnectView
stores the connection and subscribes the Page to our webhook.
"""
import json
import logging

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.chatbots.models import Chatbot, ChannelConnection
from apps.chatbots.services import meta_client
from apps.users.services.team import account_owner

logger = logging.getLogger(__name__)

_PAGES_CACHE_TTL = 600  # 10 min — long enough to pick a Page after login


# ── Public webhook ──────────────────────────────────────────────────────────
@csrf_exempt
def meta_webhook(request):
    if request.method == "GET":
        mode = request.GET.get("hub.mode")
        token = request.GET.get("hub.verify_token")
        challenge = request.GET.get("hub.challenge", "")
        if mode == "subscribe" and token and token == getattr(settings, "META_VERIFY_TOKEN", ""):
            return HttpResponse(challenge, content_type="text/plain")
        return HttpResponse("forbidden", status=403)

    if request.method != "POST":
        return HttpResponse(status=405)

    raw = request.body  # raw body required for signature verification
    if not meta_client.verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        logger.warning("Meta webhook: signature verification failed")
        return HttpResponse("forbidden", status=403)

    try:
        payload = json.loads(raw or b"{}")
    except (ValueError, TypeError):
        return HttpResponse("bad request", status=400)

    try:
        from apps.chatbots.tasks import process_meta_event
        process_meta_event.delay(payload)
    except Exception as e:
        logger.error("Meta webhook: could not enqueue processing: %s", e)

    return JsonResponse({"status": "EVENT_RECEIVED"})


# ── Authed connect / management ─────────────────────────────────────────────
class MetaAppConfigView(APIView):
    """Tell the frontend whether the Meta app is configured + the app id for the SDK."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        app_id = getattr(settings, "META_APP_ID", "") or ""
        secret = getattr(settings, "META_APP_SECRET", "") or ""
        return Response({
            "configured": bool(app_id and secret),
            "app_id": app_id,
            "graph_version": getattr(settings, "META_GRAPH_VERSION", "v21.0"),
            # Gates the Instagram connect card until App Review clears.
            "instagram_enabled": bool(getattr(settings, "KYLO_INSTAGRAM_ENABLED", False)),
        })


class MetaListPagesView(APIView):
    """Exchange the FB-login user token, list the user's Pages (+ linked IG)."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user_token = request.data.get("user_access_token") or ""
        if not user_token:
            return Response({"detail": "Missing user_access_token."}, status=400)

        long_token = meta_client.exchange_long_lived_user_token(user_token) or user_token
        pages = meta_client.list_pages(long_token)
        if not pages:
            return Response({"pages": []})

        # Cache the full list (incl. page tokens) server-side; return metadata only.
        cache.set(f"meta_pages:{request.user.id}", pages, _PAGES_CACHE_TTL)
        out = [{
            "id": p.get("id"),
            "name": p.get("name"),
            "instagram": bool(p.get("instagram_business_account")),
            "instagram_username": (p.get("instagram_business_account") or {}).get("username"),
        } for p in pages if p.get("id")]
        return Response({"pages": out})


class MetaConnectView(APIView):
    """Link a chosen Page (and its IG account, if present) to an agent."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        owner = account_owner(request.user)
        chatbot_id = request.data.get("chatbot_id")
        page_id = str(request.data.get("page_id") or "")
        want = set(request.data.get("platforms") or ["messenger"])
        # Instagram is gated until Meta App Review grants Advanced Access on
        # instagram_manage_messages — without it, DMs from real visitors are
        # never delivered, so connecting would look broken. Flip
        # KYLO_INSTAGRAM_ENABLED=true (env) once review clears.
        if "instagram" in want and not getattr(settings, "KYLO_INSTAGRAM_ENABLED", False):
            want.discard("instagram")
            if not want:
                return Response(
                    {"detail": "Instagram is coming soon — it will be available once "
                               "Meta completes our app review."},
                    status=403,
                )
        if not (chatbot_id and page_id):
            return Response({"detail": "chatbot_id and page_id are required."}, status=400)

        chatbot = Chatbot.objects.filter(id=chatbot_id, user=owner, is_deleted=False).first()
        if not chatbot:
            return Response({"detail": "Agent not found."}, status=404)

        pages = cache.get(f"meta_pages:{request.user.id}") or []
        page = next((p for p in pages if str(p.get("id")) == page_id), None)
        if not page:
            return Response({"detail": "Page session expired — reconnect with Facebook."}, status=400)
        page_token = page.get("access_token")
        if not page_token:
            return Response({"detail": "No page token returned by Meta."}, status=400)

        # Subscribe the Page to our webhook (messages field).
        meta_client.subscribe_page(page_id, page_token)

        connected = []
        if "messenger" in want:
            obj, _ = ChannelConnection.objects.update_or_create(
                platform=ChannelConnection.PLATFORM_MESSENGER, external_id=page_id,
                defaults=dict(
                    chatbot=chatbot, external_name=page.get("name", ""),
                    access_token=page_token, status=ChannelConnection.STATUS_CONNECTED,
                    connected_by=request.user,
                ),
            )
            connected.append({"id": str(obj.id), "platform": "messenger", "name": obj.external_name})

        ig = page.get("instagram_business_account") or {}
        if "instagram" in want and ig.get("id"):
            obj, _ = ChannelConnection.objects.update_or_create(
                platform=ChannelConnection.PLATFORM_INSTAGRAM, external_id=str(ig["id"]),
                defaults=dict(
                    chatbot=chatbot, external_name=ig.get("username", ""),
                    access_token=page_token, status=ChannelConnection.STATUS_CONNECTED,
                    connected_by=request.user,
                ),
            )
            connected.append({"id": str(obj.id), "platform": "instagram", "name": obj.external_name})

        cache.delete(f"meta_pages:{request.user.id}")
        return Response({"connected": connected})


class WhatsAppConnectView(APIView):
    """
    Connect a WhatsApp Business number to an agent (manual-credentials v1).

    The customer pastes their Phone Number ID + a permanent access token (and
    optionally their WABA ID) from the Meta developer dashboard. We validate the
    credentials against the Graph API before storing anything, subscribe the
    WABA to our webhooks when a WABA ID is provided, and store the token
    encrypted. Embedded Signup replaces this flow later without schema changes.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        owner = account_owner(request.user)
        chatbot_id = request.data.get("chatbot_id")
        phone_number_id = str(request.data.get("phone_number_id") or "").strip()
        access_token = str(request.data.get("access_token") or "").strip()
        waba_id = str(request.data.get("waba_id") or "").strip()

        if not (chatbot_id and phone_number_id and access_token):
            return Response(
                {"detail": "chatbot_id, phone_number_id and access_token are required."},
                status=400,
            )

        chatbot = Chatbot.objects.filter(id=chatbot_id, user=owner, is_deleted=False).first()
        if not chatbot:
            return Response({"detail": "Agent not found."}, status=404)

        # Validate before storing — a bad token/id must fail loudly here, not
        # silently at first inbound message.
        info = meta_client.get_whatsapp_number(access_token, phone_number_id)
        if not info:
            return Response(
                {"detail": "Meta rejected these credentials. Check the Phone Number ID "
                           "and access token, and that the token has whatsapp_business_messaging "
                           "permission."},
                status=400,
            )

        # Subscribe the WABA to our webhook so inbound messages are delivered.
        # Without a WABA ID we still connect, but warn — the customer must have
        # webhook subscription configured (true by default for Meta test numbers).
        waba_subscribed = meta_client.subscribe_waba(waba_id, access_token) if waba_id else None

        display = info.get("display_phone_number") or phone_number_id
        verified_name = info.get("verified_name") or ""
        obj, _ = ChannelConnection.objects.update_or_create(
            platform=ChannelConnection.PLATFORM_WHATSAPP, external_id=phone_number_id,
            defaults=dict(
                chatbot=chatbot,
                external_name=(f"{verified_name} ({display})" if verified_name else display),
                access_token=access_token,
                status=ChannelConnection.STATUS_CONNECTED,
                connected_by=request.user,
                metadata={
                    "waba_id": waba_id,
                    "display_phone_number": display,
                    "verified_name": verified_name,
                    "waba_subscribed": bool(waba_subscribed),
                },
            ),
        )
        return Response({
            "connected": [{"id": str(obj.id), "platform": "whatsapp", "name": obj.external_name}],
            "waba_subscribed": waba_subscribed,
        })


class ChannelListView(APIView):
    """List an agent's connected channels."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        owner = account_owner(request.user)
        qs = ChannelConnection.objects.filter(chatbot__user=owner)
        chatbot_id = request.query_params.get("chatbot_id")
        if chatbot_id:
            qs = qs.filter(chatbot_id=chatbot_id)
        return Response({"channels": [{
            "id": str(c.id), "platform": c.platform, "name": c.external_name,
            "external_id": c.external_id, "status": c.status, "chatbot_id": str(c.chatbot_id),
        } for c in qs]})


class ChannelDisconnectView(APIView):
    """Disconnect (remove) a channel connection."""
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        owner = account_owner(request.user)
        c = ChannelConnection.objects.filter(id=pk, chatbot__user=owner).first()
        if not c:
            return Response({"detail": "Not found."}, status=404)
        c.delete()
        return Response({"success": True})

    def post(self, request, pk):
        return self.delete(request, pk)
