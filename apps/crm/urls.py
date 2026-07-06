# apps/crm/urls.py

from django.urls import path

from . import views

urlpatterns = [
    path("integrations/", views.IntegrationsStatusView.as_view(), name="crm-integrations"),
    path("leadsquared/connect/", views.LeadSquaredConnectView.as_view(), name="crm-lsq-connect"),
    path("leadsquared/disconnect/", views.LeadSquaredDisconnectView.as_view(), name="crm-lsq-disconnect"),
]
