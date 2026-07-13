# apps/billing/admin.py
from django.contrib import admin
from django.utils.html import format_html
from .models import (
    Invoice,
    InvoiceCounter,
    Payment,
    Plan,
    Subscription,
    UsageTracker,
    WebhookEvent,
)


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = [
        "name", "display_name", "version", "price_inr",
        "max_chatbots", "max_conversations_per_month", "max_pages_scraped",
        "model_tier", "is_trial", "requires_sales_call", "is_active", "sort_order",
    ]
    list_filter  = ["is_trial", "requires_sales_call", "is_active", "model_tier"]
    search_fields = ["name", "display_name"]
    ordering     = ["sort_order", "version"]
    readonly_fields = ["created_at"]

    # Prevent accidental limit edits on active plans — show a warning in the change form
    def get_readonly_fields(self, request, obj=None):
        if obj and obj.is_active and not obj.is_trial:
            # Limits are immutable on active paid plans; retire + create new version instead
            return [
                "max_chatbots", "max_conversations_per_month",
                "max_pages_scraped", "max_documents", "created_at",
            ]
        return ["created_at"]


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = [
        "user", "plan", "status_badge", "comped", "trial_end",
        "trial_messages_used", "trial_messages_total",
        "current_period_end", "cancel_at_period_end", "created_at",
    ]
    list_filter   = ["status", "plan"]
    search_fields = ["user__email", "razorpay_subscription_id", "razorpay_customer_id"]
    raw_id_fields = ["user"]
    readonly_fields = ["created_at", "updated_at"]

    def comped(self, obj):
        """Which feature overrides are set, e.g. '+analytics −leads'."""
        ov = obj.feature_overrides or {}
        if not ov:
            return ""
        return " ".join(("+" if v else "−") + k for k, v in sorted(ov.items()))
    comped.short_description = "Overrides"

    def status_badge(self, obj):
        colors = {
            "trial":          "#3b82f6",
            "trial_expired":  "#f59e0b",
            "active":         "#10b981",
            "halted":         "#ef4444",
            "cancelled":      "#6b7280",
            "pending":        "#8b5cf6",
            "expired":        "#9ca3af",
            "paused":         "#0ea5e9",
        }
        color = colors.get(obj.status, "#6b7280")
        return format_html(
            '<span style="background:{};color:white;padding:2px 8px;border-radius:20px;font-size:11px;font-weight:600">{}</span>',
            color, obj.get_status_display()
        )
    status_badge.short_description = "Status"


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display  = ["razorpay_payment_id", "subscription", "amount_inr", "status", "event_type", "created_at"]
    list_filter   = ["status", "event_type"]
    search_fields = ["razorpay_payment_id", "subscription__user__email"]
    readonly_fields = ["created_at", "raw_payload"]


@admin.register(UsageTracker)
class UsageTrackerAdmin(admin.ModelAdmin):
    list_display  = ["user", "messages_used", "period_start", "updated_at"]
    search_fields = ["user__email"]
    readonly_fields = ["updated_at"]


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    """Support tool: inspect Razorpay deliveries + see why a handler failed."""
    list_display    = [
        "event_id", "event_type", "status_badge", "received_at", "processed_at",
    ]
    list_filter     = ["status", "event_type"]
    search_fields   = ["event_id", "event_type"]
    readonly_fields = [
        "event_id", "event_type", "raw_payload", "received_at", "processed_at",
    ]
    ordering        = ["-received_at"]

    def status_badge(self, obj):
        colors = {
            "received":  "#3b82f6",
            "processed": "#10b981",
            "failed":    "#ef4444",
            "ignored":   "#9ca3af",
        }
        color = colors.get(obj.status, "#6b7280")
        return format_html(
            '<span style="background:{};color:white;padding:2px 8px;border-radius:20px;font-size:11px;font-weight:600">{}</span>',
            color, obj.get_status_display(),
        )
    status_badge.short_description = "Status"


@admin.register(InvoiceCounter)
class InvoiceCounterAdmin(admin.ModelAdmin):
    list_display = ["fiscal_year", "last_number", "updated_at"]
    readonly_fields = ["updated_at"]


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display    = [
        "invoice_number", "subscription", "total_inr", "status",
        "place_of_supply", "issued_at",
    ]
    list_filter     = ["status", "place_of_supply"]
    search_fields   = ["invoice_number", "subscription__user__email", "gstin"]
    readonly_fields = [
        "invoice_number", "subtotal_inr", "cgst_inr", "sgst_inr", "igst_inr",
        "total_inr", "created_at", "updated_at",
    ]
    ordering        = ["-issued_at"]
