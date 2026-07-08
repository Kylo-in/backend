# apps/knowledgebase/services/dedupe_service.py
#
# Account-wide source de-duplication ("train once, use everywhere").
#
# Two sources are duplicates when they share a non-null `content_key` under the
# same account (KnowledgeSource.user). Merging keeps the most complete/newest
# source (the "survivor"), re-points every attachment from the losers onto it
# (respecting the unique (chatbot, source) pair), then deletes the losers —
# which cascades their embeddings/pages/child rows and frees the character
# quota they occupied.
#
# Groups whose sizes diverge by more than PAGE_DIFF_THRESHOLD are NOT merged
# automatically (spec edge 16); they're reported for manual review so we never
# silently drop a substantially different crawl.
#
# Used by the `dedupe_sources` management command. The one-time historical
# backfill/merge lives self-contained in migration 0009 so it stays pinned to
# the schema at that point in time.

from __future__ import annotations

import logging
from collections import defaultdict

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Length

logger = logging.getLogger(__name__)

PAGE_DIFF_THRESHOLD = 0.5  # >50% size divergence => flag for manual review


def _chars(source_id) -> int:
    from apps.knowledgebase.models import Embedding
    return int(
        Embedding.objects.filter(knowledge_source_id=source_id)
        .aggregate(t=Sum(Length("content")))["t"] or 0
    )


def _iter_accounts(owner=None):
    """Yield each account owner that has at least one keyed source."""
    from apps.knowledgebase.models import KnowledgeSource
    if owner is not None:
        yield owner
        return
    from django.contrib.auth import get_user_model
    User = get_user_model()
    ids = (
        KnowledgeSource.objects.exclude(content_key__isnull=True)
        .exclude(content_key="")
        .values_list("user_id", flat=True)
        .distinct()
    )
    for u in User.objects.filter(id__in=list(ids)):
        yield u


def _duplicate_groups(owner):
    """Return [[KnowledgeSource, ...], ...] — same content_key, size > 1."""
    from apps.knowledgebase.models import KnowledgeSource
    buckets = defaultdict(list)
    qs = (
        KnowledgeSource.objects.filter(user=owner)
        .exclude(content_key__isnull=True)
        .exclude(content_key="")
    )
    for ks in qs:
        buckets[ks.content_key].append(ks)
    return [items for items in buckets.values() if len(items) > 1]


def _repoint_attachments(loser_id, survivor_id):
    """Move loser's attachments onto the survivor without breaking the unique
    (chatbot, source) constraint. If the survivor is already attached to that
    bot, keep whichever attachment is active and drop the duplicate."""
    from apps.knowledgebase.models import ChatbotSourceAttachment
    for att in ChatbotSourceAttachment.objects.filter(source_id=loser_id):
        dup = ChatbotSourceAttachment.objects.filter(
            chatbot_id=att.chatbot_id, source_id=survivor_id
        ).first()
        if dup:
            if att.is_active and not dup.is_active:
                dup.is_active = True
                dup.save(update_fields=["is_active"])
            att.delete()
        else:
            att.source_id = survivor_id
            att.save(update_fields=["source"])


def merge_account_duplicates(owner=None, apply=False):
    """De-duplicate one account (or all when owner=None).

    Returns a report dict. With apply=False it's a dry run (no writes).
    """
    report = {
        "accounts": 0,
        "groups": 0,
        "merged_sources": 0,
        "chars_freed": 0,
        "flagged_groups": 0,
        "details": [],
    }
    for account in _iter_accounts(owner):
        groups = _duplicate_groups(account)
        if groups:
            report["accounts"] += 1
        for items in groups:
            report["groups"] += 1
            size = {k.id: _chars(k.id) for k in items}  # one aggregate per source
            ranked = sorted(items, key=lambda k: (size[k.id], k.created_at), reverse=True)
            sizes = [size[k.id] for k in ranked]
            hi, lo = max(sizes), min(sizes)
            divergent = hi > 0 and (hi - lo) / hi > PAGE_DIFF_THRESHOLD
            survivor, losers = ranked[0], ranked[1:]
            freed = sum(size[l.id] for l in losers)
            detail = {
                "account": str(getattr(account, "id", account)),
                "content_key": survivor.content_key,
                "survivor": str(survivor.id),
                "survivor_title": survivor.title,
                "losers": [str(l.id) for l in losers],
                "chars_freed": freed,
                "action": "flagged_manual_review" if divergent else "merge",
            }
            if divergent:
                report["flagged_groups"] += 1
                report["details"].append(detail)
                logger.info(
                    "[dedupe] FLAGGED %s (sizes %s) — manual review", survivor.content_key, sizes
                )
                continue
            if apply:
                with transaction.atomic():
                    for l in losers:
                        _repoint_attachments(l.id, survivor.id)
                        l.delete()  # cascades embeddings/pages/child rows
                report["merged_sources"] += len(losers)
                report["chars_freed"] += freed
            report["details"].append(detail)
    return report
