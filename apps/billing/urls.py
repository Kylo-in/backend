# apps/billing/urls.py
from django.urls import path
from .views import (
    PlansListView,
    SubscriptionDetailView,
    CreateSubscriptionView,
    VerifyPaymentView,
    CancelSubscriptionView,
    UncancelSubscriptionView,
    DowngradeView,
    ReactivateSubscriptionView,
    UpgradeQuoteView,
    CreateUpgradeView,
    VerifyUpgradeView,
    InvoiceListView,
    InvoicePdfView,
    razorpay_webhook,
)

urlpatterns = [
    # Plans
    path("plans/",            PlansListView.as_view(),          name="billing-plans"),

    # Subscription management
    path("subscription/",     SubscriptionDetailView.as_view(), name="billing-subscription"),
    path("subscribe/",        CreateSubscriptionView.as_view(), name="billing-subscribe"),
    path("verify-payment/",   VerifyPaymentView.as_view(),      name="billing-verify-payment"),
    path("cancel/",           CancelSubscriptionView.as_view(), name="billing-cancel"),
    path("uncancel/",         UncancelSubscriptionView.as_view(), name="billing-uncancel"),
    path("downgrade/",        DowngradeView.as_view(),          name="billing-downgrade"),
    path("reactivate/",       ReactivateSubscriptionView.as_view(), name="billing-reactivate"),

    # Mid-cycle upgrade (proration via one-shot Razorpay Order)
    path("upgrade-quote/",    UpgradeQuoteView.as_view(),       name="billing-upgrade-quote"),
    path("upgrade/",          CreateUpgradeView.as_view(),      name="billing-upgrade"),
    path("verify-upgrade/",   VerifyUpgradeView.as_view(),      name="billing-verify-upgrade"),

    # GST invoices — list + per-row PDF lookup (synchronous re-render fallback
    # if the Celery job hadn't completed before the user clicked Download)
    path("invoices/",                       InvoiceListView.as_view(),     name="billing-invoices"),
    path("invoices/<int:invoice_id>/pdf/",  InvoicePdfView.as_view(),      name="billing-invoice-pdf"),

    # Razorpay webhook — no auth, signature-verified
    path("webhook/razorpay/", razorpay_webhook,                 name="billing-webhook-razorpay"),
]
