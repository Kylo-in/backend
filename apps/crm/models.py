# apps/crm/models.py
#
# Account-level CRM connections + per-lead sync bookkeeping.
#
# A CrmConnection belongs to the ACCOUNT OWNER (one per provider), not to a
# chatbot — a business has one CRM, many agents. Leads flow out through a
# Celery task on every capture event; LeadSyncRecord makes pushes idempotent
# (retries update the same row instead of creating CRM duplicates) and feeds
# the sync stats on the Integrations page.

import uuid

from django.conf import settings
from django.db import models

from apps.core.encryption import EncryptedTextField


class CrmConnection(models.Model):
    PROVIDER_LEADSQUARED = "leadsquared"
    PROVIDER_CHOICES = [
        (PROVIDER_LEADSQUARED, "LeadSquared"),
    ]

    # LeadSquared regional API hosts. Kept as a strict allowlist — the host
    # is used for outbound requests, so free-text would be an SSRF vector.
    LEADSQUARED_HOSTS = [
        ("api-in21.leadsquared.com", "India / SEA (api-in21)"),
        ("api.leadsquared.com", "Default (api)"),
        ("api-us11.leadsquared.com", "US (api-us11)"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="crm_connections",
        help_text="Account owner this connection belongs to.",
    )
    provider = models.CharField(
        max_length=30, choices=PROVIDER_CHOICES, default=PROVIDER_LEADSQUARED,
    )

    # Credentials — encrypted at rest, never serialized back to the client.
    access_key = EncryptedTextField()
    secret_key = EncryptedTextField()
    region_host = models.CharField(max_length=100)

    # Display metadata for the Integrations page.
    connected_by_email = models.CharField(max_length=320, blank=True, default="")

    is_active = models.BooleanField(default=True)
    last_push_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "crm_connections"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "provider"], name="uniq_crm_connection_per_provider",
            ),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} — {self.user_id}"


class LeadSyncRecord(models.Model):
    """One row per (connection, lead): idempotency + audit for CRM pushes."""

    STATUS_PENDING = "pending"
    STATUS_SYNCED = "synced"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_SYNCED, "Synced"),
        (STATUS_FAILED, "Failed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    connection = models.ForeignKey(
        CrmConnection, on_delete=models.CASCADE, related_name="sync_records",
    )
    lead = models.ForeignKey(
        "flows.LeadCapture", on_delete=models.CASCADE, related_name="crm_syncs",
    )

    # Provider-side id (LeadSquared ProspectId) — proof of upsert.
    external_id = models.CharField(max_length=100, blank=True, default="")

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True,
    )
    error = models.TextField(blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    # Bumped on every successful push (a lead can sync repeatedly as new
    # capture events merge into it).
    synced_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "crm_lead_sync_records"
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "lead"], name="uniq_sync_record_per_lead",
            ),
        ]
        indexes = [
            models.Index(fields=["connection", "-updated_at"]),
        ]

    def __str__(self):
        return f"{self.lead_id} → {self.connection.provider} [{self.status}]"
