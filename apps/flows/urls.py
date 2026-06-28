# apps/flows/urls.py
from django.urls import path
from . import views

urlpatterns = [
    # ── Flow Definition ────────────────────────────────────
    path("chatbots/<uuid:chatbot_id>/flow/",
         views.FlowDefinitionView.as_view(), name="flow-definition"),

    path("chatbots/<uuid:chatbot_id>/flow/update/",
         views.FlowDefinitionUpdateView.as_view(), name="flow-definition-update"),

    path("chatbots/<uuid:chatbot_id>/flow/toggle/",
         views.FlowToggleView.as_view(), name="flow-toggle"),

    # ── Webhooks ───────────────────────────────────────────
    path("chatbots/<uuid:chatbot_id>/webhooks/",
         views.WebhookListCreateView.as_view(), name="webhook-list-create"),

    path("webhooks/<uuid:webhook_id>/",
         views.WebhookDetailView.as_view(), name="webhook-detail"),

    path("webhooks/<uuid:webhook_id>/test/",
         views.WebhookTestView.as_view(), name="webhook-test"),

    # ── Leads ──────────────────────────────────────────────
    # Account-wide (the Leads page). Static paths first so they win over the
    # <uuid> delete route below (a UUID converter wouldn't match these anyway).
    path("leads/", views.AccountLeadListView.as_view(), name="account-lead-list"),
    path("leads/stats/", views.LeadStatsView.as_view(), name="lead-stats"),
    path("leads/export/", views.LeadExportView.as_view(), name="lead-export"),

    # Per-bot list (used elsewhere) + delete.
    path("chatbots/<uuid:chatbot_id>/leads/",
         views.LeadListView.as_view(), name="lead-list"),

    path("leads/<uuid:lead_id>/",
         views.LeadDeleteView.as_view(), name="lead-delete"),

    # ── Webhook Logs ───────────────────────────────────────
    path("chatbots/<uuid:chatbot_id>/webhook-logs/",
         views.WebhookLogListView.as_view(), name="webhook-log-list"),
]
