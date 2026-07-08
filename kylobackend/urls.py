# kylobackend/urls.py

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include, re_path
from django.http import JsonResponse

from apps.chatbots.views import widget_views


def root_health_check(request):
    return JsonResponse({"status": "ok", "message": "Kylo backend is running 🚀"})


urlpatterns = [
    path("admin/",                  admin.site.urls),
    path("",                        root_health_check, name="health-check"),

    # ── Public widget surface ────────────────────────────────────────────
    # These three endpoints are reachable from customer sites and from
    # share links shown to bot owners. They live at the root (not under
    # /api/v1/) so the URL a user copy-pastes looks like a public asset,
    # not an internal API path. The /api/v1/chatbots/widget/* aliases in
    # the chatbots URLconf still exist for backwards compatibility.
    path("widget/v1/widget.js",
         widget_views.serve_widget_js, name="public-widget-js"),
    path("widget/preview/<str:token>/",
         widget_views.serve_widget_preview, name="public-widget-preview"),
    path("widget/<str:token>/",
         widget_views.serve_widget_iframe, name="public-widget-iframe"),
    re_path(r"^embed/(?P<token>[A-Za-z0-9_-]+)\.js$",
            widget_views.serve_embed_js, name="public-embed-js"),

    # Auth — login, signup, google, tokens, verify, password reset
    path("api/v1/auth/",            include("apps.users.urls.auth")),
    path("api/v1/auth/",            include("apps.users.urls.website")),   # website contact form

    # User profile — me, update, password, 2fa, notifications
    path("api/v1/users/",           include("apps.users.urls.profile")),

    # Chatbots
    path("api/v1/chatbots/",        include("apps.chatbots.urls")),

    # Knowledge Base
    path("api/v1/knowledgebase/",   include("apps.knowledgebase.urls")),

    # Core (health utils, contact form, etc.)
    path("api/v1/core/",            include("apps.core.urls")),

    # Billing & Subscriptions
    path("api/v1/billing/",         include("apps.billing.urls")),

    # Flows — dynamic/static flows, webhooks, leads
    path("api/v1/flows/",           include("apps.flows.urls")),

    # Analytics
    path("api/v1/analytics/",        include("apps.analytics.urls")),

    # CRM integrations — LeadSquared connect + lead sync
    path("api/v1/crm/",              include("apps.crm.urls")),

    # Catalog — workspace item catalogs for the suggest_from_catalog skill
    path("api/v1/catalog/",          include("apps.catalog.urls")),

    # Blog — public marketing content + newsletter lead capture
    path("api/v1/blog/",             include("apps.blog.urls")),
]

# Serve user-uploaded media (invoice PDFs, avatars, etc.) directly from
# the runserver during development. In production we serve these via S3 /
# Cloudfront / a reverse proxy, NEVER through Django — so this branch is
# gated on DEBUG only.
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

