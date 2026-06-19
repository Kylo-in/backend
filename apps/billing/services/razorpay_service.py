# apps/billing/services/razorpay_service.py
#
# Razorpay API client wrapper + HMAC signature verification.
# All Razorpay SDK calls go through this module — never directly from views.

from __future__ import annotations

import hashlib
import hmac
import logging

import razorpay
from django.conf import settings

logger = logging.getLogger(__name__)

# ── Client factory ────────────────────────────────────────────────────────────

def get_client() -> razorpay.Client:
    """Return a configured Razorpay client using settings credentials."""
    return razorpay.Client(
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
    )


# ── Signature verification ────────────────────────────────────────────────────

def verify_payment_signature(razorpay_order_id: str, razorpay_payment_id: str,
                              razorpay_signature: str) -> bool:
    """
    Verify HMAC SHA256 payment signature.
    Returns True if valid, False otherwise.
    """
    message = f"{razorpay_order_id}|{razorpay_payment_id}".encode()
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        message,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, razorpay_signature)


def verify_subscription_signature(razorpay_payment_id: str, razorpay_subscription_id: str,
                                  razorpay_signature: str) -> bool:
    """
    Verify HMAC SHA256 signature for a SUBSCRIPTION checkout.

    Razorpay signs subscriptions with the fields in the OPPOSITE order from
    one-time orders: the message is `payment_id|subscription_id` (orders use
    `order_id|payment_id`). Using the order-style helper for a subscription
    concatenates the fields backwards, so the signature never matches and
    verify-payment 400s on every successful checkout.
    """
    message = f"{razorpay_payment_id}|{razorpay_subscription_id}".encode()
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        message,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, razorpay_signature)


def verify_webhook_signature(payload: bytes, signature: str) -> bool:
    """
    Verify HMAC SHA256 webhook signature from Razorpay dashboard secret.

    Fails CLOSED when the secret isn't configured: returning True there would
    let any caller hit /webhook/razorpay/ with a forged payload and mutate
    subscriptions. The earlier "skip in dev" shortcut was a footgun if the
    same setting accidentally shipped to prod.
    """
    secret = getattr(settings, "RAZORPAY_WEBHOOK_SECRET", "")
    if not secret:
        logger.error(
            "RAZORPAY_WEBHOOK_SECRET not set — rejecting webhook. "
            "Configure the secret in your environment before going live."
        )
        return False
    if not signature:
        return False
    expected = hmac.new(
        secret.encode(),
        payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


# ── Subscription helpers ──────────────────────────────────────────────────────

def create_subscription(plan_id: str, total_count: int = 12) -> dict:
    """
    Create a Razorpay subscription for the given plan_id.
    Returns the raw Razorpay subscription dict.
    """
    client = get_client()
    return client.subscription.create({
        "plan_id":     plan_id,
        "total_count": total_count,
        "quantity":    1,
    })


def cancel_subscription(razorpay_subscription_id: str, cancel_at_cycle_end: bool = True) -> dict:
    """Cancel a Razorpay subscription, optionally at the end of the current cycle."""
    client = get_client()
    return client.subscription.cancel(
        razorpay_subscription_id,
        {"cancel_at_cycle_end": 1 if cancel_at_cycle_end else 0},
    )
