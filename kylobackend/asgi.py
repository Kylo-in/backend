# kylobackend/asgi.py
"""
ASGI config for kylobackend.

Serves Django over HTTP *and* the widget chat WebSocket (token-scoped) via
Channels. Run under an ASGI server — e.g. gunicorn with the uvicorn worker:

    gunicorn kylobackend.asgi:application \
        -k uvicorn.workers.UvicornWorker --bind 127.0.0.1:8000 --workers 3

Note: the knowledgebase CrawlProgressConsumer is intentionally NOT routed here.
It has no tenant authorization (see CODE_REVIEW) and stays unwired until that is
fixed — only the public, token-scoped widget chat consumer is exposed.
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings.base")

# Initialise Django (populate the app registry) BEFORE importing any module that
# touches models/consumers.
django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from django.urls import re_path  # noqa: E402

from apps.chatbots.consumers import WidgetChatConsumer  # noqa: E402

# Matches the URL minted in widget_views: ws[s]://<host>/ws/widget/<token>/
websocket_urlpatterns = [
    re_path(r"ws/widget/(?P<token>[^/]+)/$", WidgetChatConsumer.as_asgi()),
]

# No OriginValidator on purpose: the widget is embedded on arbitrary customer
# domains, so the WS Origin is third-party by design (same open posture as the
# REST widget endpoint). Abuse is bounded by the per-token/IP rate guards the
# consumer already enforces.
application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": URLRouter(websocket_urlpatterns),
})
