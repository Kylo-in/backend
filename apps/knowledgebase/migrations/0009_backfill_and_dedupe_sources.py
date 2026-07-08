# One-time backfill of KnowledgeSource.content_key + account-wide de-dupe.
#
# Self-contained (historical models + the stdlib-only identity helpers) so it
# stays correct regardless of later model changes. After this runs, every
# (user, content_key) with a non-null key is unique, so 0010 can safely add the
# UniqueConstraint.
#
# Duplicate groups whose embedded-size diverges by >50% are NOT merged (spec
# edge 16); their losers get a ":dup-<rand>" suffix on content_key so the
# constraint holds and an operator can reconcile them later via the
# `dedupe_sources` command.

import hashlib
import uuid
from collections import defaultdict

from django.db import migrations
from django.db.models import Sum
from django.db.models.functions import Length

PAGE_DIFF_THRESHOLD = 0.5


def _txt_hash(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def backfill_and_dedupe(apps, schema_editor):
    from apps.knowledgebase.identity import content_key_for

    KnowledgeSource = apps.get_model("knowledgebase", "KnowledgeSource")
    WebsiteCrawl = apps.get_model("knowledgebase", "WebsiteCrawl")
    Document = apps.get_model("knowledgebase", "Document")
    TextSnippet = apps.get_model("knowledgebase", "TextSnippet")
    Embedding = apps.get_model("knowledgebase", "Embedding")
    Attachment = apps.get_model("knowledgebase", "ChatbotSourceAttachment")

    # 1) Backfill content_key from each source's identity-bearing child row.
    for ks in KnowledgeSource.objects.all().iterator():
        key = None
        if ks.source_type == "website":
            c = WebsiteCrawl.objects.filter(knowledge_source_id=ks.id).first()
            key = content_key_for("website", url=(c.base_url if c else None))
        elif ks.source_type == "document":
            d = Document.objects.filter(knowledge_source_id=ks.id).first()
            key = content_key_for("document", file_hash=(d.file_hash if d else None))
        elif ks.source_type == "text":
            t = TextSnippet.objects.filter(knowledge_source_id=ks.id).first()
            if t is not None:
                ch = t.content_hash or _txt_hash(t.content)
                key = content_key_for("text", content_hash=ch)
        if key and ks.content_key != key:
            ks.content_key = key
            ks.save(update_fields=["content_key"])

    # 2) Resolve duplicate groups per (user, content_key).
    def chars(source_id):
        return int(
            Embedding.objects.filter(knowledge_source_id=source_id)
            .aggregate(t=Sum(Length("content")))["t"] or 0
        )

    buckets = defaultdict(list)
    for ks in (
        KnowledgeSource.objects.exclude(content_key__isnull=True).exclude(content_key="")
    ):
        buckets[(ks.user_id, ks.content_key)].append(ks)

    for (_uid, key), items in buckets.items():
        if len(items) <= 1:
            continue
        ranked = sorted(items, key=lambda k: (chars(k.id), k.created_at), reverse=True)
        sizes = [chars(k.id) for k in ranked]
        hi, lo = max(sizes), min(sizes)
        divergent = hi > 0 and (hi - lo) / hi > PAGE_DIFF_THRESHOLD
        survivor, losers = ranked[0], ranked[1:]

        if divergent:
            # Keep both, disambiguate the losers so the constraint can be added.
            # Trim the base (not the random suffix) so two losers can never
            # truncate back to the same 100-char value (content_key max_length).
            for l in losers:
                l.content_key = key[:87] + ":dup-" + uuid.uuid4().hex[:8]
                l.save(update_fields=["content_key"])
            continue

        for l in losers:
            # Re-point attachments onto the survivor, honoring the unique pair.
            for att in Attachment.objects.filter(source_id=l.id):
                dup = Attachment.objects.filter(
                    chatbot_id=att.chatbot_id, source_id=survivor.id
                ).first()
                if dup:
                    if att.is_active and not dup.is_active:
                        dup.is_active = True
                        dup.save(update_fields=["is_active"])
                    att.delete()
                else:
                    att.source_id = survivor.id
                    att.save(update_fields=["source"])
            l.delete()  # cascades embeddings / pages / child rows


def noop_reverse(apps, schema_editor):
    # Merge is not reversible (deleted duplicates are gone); leave keys in place.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("knowledgebase", "0008_knowledgesource_content_key"),
    ]

    operations = [
        migrations.RunPython(backfill_and_dedupe, noop_reverse),
    ]
