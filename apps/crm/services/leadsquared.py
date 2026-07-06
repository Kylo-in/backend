# apps/crm/services/leadsquared.py
#
# Thin LeadSquared v2 REST client.
#
# Auth is accessKey/secretKey query params. `Lead.Capture` natively UPSERTS
# by EmailAddress (falls back to create), which matches Kylo's own
# email-deduped lead model — so repeated pushes of the same contact update
# one CRM record instead of stacking duplicates.
#
# The region host is always taken from CrmConnection.LEADSQUARED_HOSTS (a
# strict allowlist), never from free-text — outbound SSRF is not possible.

from __future__ import annotations

import logging
from typing import Any, Dict, List

import requests

logger = logging.getLogger(__name__)

TIMEOUT = 15


class LeadSquaredError(Exception):
    """Raised for non-retryable API failures (bad keys, bad payload)."""


def _url(host: str, endpoint: str, access_key: str, secret_key: str) -> str:
    return (
        f"https://{host}/v2/{endpoint}"
        f"?accessKey={requests.utils.quote(access_key)}"
        f"&secretKey={requests.utils.quote(secret_key)}"
    )


def verify_credentials(host: str, access_key: str, secret_key: str) -> bool:
    """Cheap auth check: quick-search with a throwaway key.

    Valid keys → 200 (empty result list). Invalid keys → 401. Anything else
    bubbles as LeadSquaredError so connect fails loudly, not at push time.
    """
    url = _url(host, "LeadManagement.svc/Leads.GetByQuickSearch", access_key, secret_key)
    try:
        r = requests.get(url, params={"key": "kylo_connection_test"}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise LeadSquaredError(f"Could not reach LeadSquared: {e}") from e
    if r.status_code == 200:
        return True
    if r.status_code in (401, 403):
        return False
    raise LeadSquaredError(f"Unexpected LeadSquared response ({r.status_code}).")


def _clean(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def build_attributes(lead) -> List[Dict[str, str]]:
    """Map a LeadCapture row onto LeadSquared's attribute array.

    Only standard schema fields are used (FirstName, EmailAddress, Phone,
    Source, Notes) so the push works on every LeadSquared tenant without
    custom mx_ fields. Qualifying answers (budget, location, interest,
    company…) are folded into Notes.
    """
    data = lead.data or {}
    attrs: List[Dict[str, str]] = []

    if lead.name:
        attrs.append({"Attribute": "FirstName", "Value": _clean(lead.name)})
    if lead.email:
        attrs.append({"Attribute": "EmailAddress", "Value": _clean(lead.email, 320)})
    if lead.phone:
        attrs.append({"Attribute": "Phone", "Value": _clean(lead.phone, 40)})

    bot_name = getattr(lead.chatbot, "name", "") or "agent"
    attrs.append({"Attribute": "Source", "Value": _clean(f"Kylo — {bot_name}", 100)})

    note_bits = []
    for key, label in (
        ("company", "Company"),
        ("budget", "Budget"),
        ("location", "Location"),
        ("interest", "Interest"),
        ("notes", "Notes"),
    ):
        v = _clean(data.get(key), 500)
        if v:
            note_bits.append(f"{label}: {v}")
    # Catalog items the visitor asked about in chat (leads tie-in) — sales
    # sees exactly which listings drove the enquiry.
    interests = data.get("catalog_interests") or []
    if interests:
        note_bits.append(
            "Asked about: " + ", ".join(str(i) for i in interests[:8])[:500]
        )
    if lead.source:
        note_bits.append(f"Captured via: {lead.source}")
    if note_bits:
        attrs.append({"Attribute": "Notes", "Value": " | ".join(note_bits)[:2000]})

    return attrs


def push_lead(host: str, access_key: str, secret_key: str, lead) -> str:
    """Upsert the lead into LeadSquared. Returns the ProspectId.

    Raises requests.RequestException for transient/network failures (the
    Celery task retries those) and LeadSquaredError for permanent ones.
    """
    url = _url(host, "LeadManagement.svc/Lead.Capture", access_key, secret_key)
    attrs = build_attributes(lead)

    r = requests.post(url, json=attrs, timeout=TIMEOUT)
    if r.status_code in (401, 403):
        raise LeadSquaredError("LeadSquared rejected the API keys.")
    if r.status_code == 429 or r.status_code >= 500:
        # Transient — surface as a retryable error.
        raise requests.RequestException(f"LeadSquared {r.status_code}: {r.text[:200]}")
    if r.status_code >= 400:
        raise LeadSquaredError(f"LeadSquared {r.status_code}: {r.text[:300]}")

    body = r.json() if r.content else {}
    message = body.get("Message") or {}
    external_id = str(
        message.get("Id") or message.get("RelatedId") or message.get("ProspectId") or ""
    )
    logger.info("leadsquared: pushed lead %s → %s", lead.id, external_id or "(no id)")
    return external_id
