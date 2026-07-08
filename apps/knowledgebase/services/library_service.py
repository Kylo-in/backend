# apps/knowledgebase/services/library_service.py
#
# Small helpers shared by the "add source" endpoints to implement account-wide
# dedupe ("train once, use everywhere"): look a source up by its identity key,
# and attach an existing library source to a bot (instant, no re-train).

from __future__ import annotations


def find_existing_source(owner, content_key):
    """Return the account's source with this identity key, or None."""
    if not content_key:
        return None
    from apps.knowledgebase.models import KnowledgeSource
    return KnowledgeSource.objects.filter(user=owner, content_key=content_key).first()


def attach_source(source, chatbot, by_user=None):
    """Attach a library source to a bot. Idempotent per (bot, source); a paused
    attachment is re-activated. Returns (attachment, created)."""
    from apps.knowledgebase.models import ChatbotSourceAttachment
    att, created = ChatbotSourceAttachment.objects.get_or_create(
        chatbot=chatbot, source=source,
        defaults={"attached_by": by_user},
    )
    if not created and not att.is_active:
        att.is_active = True
        att.save(update_fields=["is_active"])
    return att, created


def reuse_if_exists(owner, chatbot, content_key, by_user=None):
    """If a source with `content_key` already exists in the account, attach it
    to `chatbot` and return it (the caller should skip creating/training a
    duplicate). Otherwise return None.

    Attaching is free — callers must run this BEFORE any ingestion/character
    gate so a re-add never gets blocked by a full quota (edge 10)."""
    existing = find_existing_source(owner, content_key)
    if existing is None:
        return None
    attach_source(existing, chatbot, by_user=by_user)
    return existing
