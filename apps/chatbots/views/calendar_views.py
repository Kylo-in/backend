# apps/chatbots/views/calendar_views.py
"""
Google Calendar connect flow (book_meeting skill).

Two endpoints:
  GoogleCalendarAuthUrlView — authed; validates the caller owns the agent,
      signs {chatbot_id, user_id} into `state`, and returns the Google consent
      URL for the frontend to open.
  google_calendar_callback  — public (Google redirects the owner's BROWSER
      here); verifies the signed state, exchanges the code, stores the refresh
      token encrypted on a ChannelConnection, and bounces back to the Skills
      tab with ?calendar=connected|error.

Only the refresh token is persisted (ChannelConnection.access_token, encrypted
at rest); short-lived access tokens are minted on demand by the service.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.http import HttpResponseRedirect

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.chatbots.models import Chatbot, ChannelConnection
from apps.chatbots.services import google_calendar
from apps.users.services.team import account_owner

logger = logging.getLogger(__name__)

# Salt scopes the signed state to this flow; 10 min is ample for a consent screen.
_STATE_SALT = "gcal-connect"
_STATE_MAX_AGE = 600


def _redirect_uri(request) -> str:
    """The registered OAuth redirect URI. Env wins; otherwise derive from the
    request so dev setups work without configuration."""
    configured = getattr(settings, "GOOGLE_OAUTH_REDIRECT_URI", "") or ""
    if configured:
        return configured
    return request.build_absolute_uri("/api/v1/chatbots/channels/google-calendar/callback/")


def _skills_url(chatbot_id, status: str) -> str:
    base = getattr(settings, "FRONTEND_URL", "http://localhost:1111").rstrip("/")
    if chatbot_id:
        return f"{base}/chatbots/{chatbot_id}/skills?calendar={status}"
    return f"{base}/chatbots?calendar={status}"


class GoogleCalendarAuthUrlView(APIView):
    """GET /channels/google-calendar/auth-url/?chatbot_id=… → {auth_url}."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not (getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "") and
                getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "")):
            return Response(
                {"detail": "Google Calendar is not configured on this server. Set "
                           "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET."},
                status=400,
            )

        owner = account_owner(request.user)
        chatbot_id = request.query_params.get("chatbot_id")
        if not chatbot_id:
            return Response({"detail": "chatbot_id is required."}, status=400)

        chatbot = Chatbot.objects.filter(id=chatbot_id, user=owner, is_deleted=False).first()
        if not chatbot:
            return Response({"detail": "Agent not found."}, status=404)

        state = signing.dumps(
            {"chatbot_id": str(chatbot.id), "user_id": str(request.user.id)},
            salt=_STATE_SALT,
        )
        return Response({
            "auth_url": google_calendar.build_auth_url(state, redirect_uri=_redirect_uri(request)),
        })


def google_calendar_callback(request):
    """GET /channels/google-calendar/callback/ — Google redirects here.

    Public by necessity (the browser arrives without our auth header); the
    signed, short-lived `state` is what proves the flow was started by an
    authenticated owner of this agent.
    """
    state = request.GET.get("state") or ""
    code = request.GET.get("code") or ""

    try:
        payload = signing.loads(state, salt=_STATE_SALT, max_age=_STATE_MAX_AGE)
    except signing.BadSignature:
        logger.warning("gcal callback: bad/expired state")
        return HttpResponseRedirect(_skills_url(None, "error"))

    chatbot_id = payload.get("chatbot_id")
    user_id = payload.get("user_id")

    if not code:  # user denied consent, or Google returned ?error=
        return HttpResponseRedirect(_skills_url(chatbot_id, "error"))

    User = get_user_model()
    user = User.objects.filter(id=user_id).first()
    chatbot = None
    if user is not None:
        chatbot = Chatbot.objects.filter(
            id=chatbot_id, user=account_owner(user), is_deleted=False,
        ).first()
    if chatbot is None:
        logger.warning("gcal callback: chatbot %s not found for user %s", chatbot_id, user_id)
        return HttpResponseRedirect(_skills_url(chatbot_id, "error"))

    tokens = google_calendar.exchange_code(code, redirect_uri=_redirect_uri(request))
    if not tokens or not tokens.get("refresh_token"):
        return HttpResponseRedirect(_skills_url(chatbot_id, "error"))

    email = tokens.get("email") or f"google-account-{chatbot_id}"
    ChannelConnection.objects.update_or_create(
        platform=ChannelConnection.PLATFORM_GOOGLE_CALENDAR, external_id=email,
        defaults=dict(
            chatbot=chatbot,
            external_name=email,
            access_token=tokens["refresh_token"],   # refresh token, encrypted at rest
            status=ChannelConnection.STATUS_CONNECTED,
            connected_by=user,
            metadata={"calendar_id": "primary"},
        ),
    )
    return HttpResponseRedirect(_skills_url(chatbot_id, "connected"))
