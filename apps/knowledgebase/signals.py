# apps/knowledgebase/signals.py
import logging
from django.db.models.signals import post_save, pre_delete, post_delete
from django.dispatch import receiver
from django.db import transaction

logger = logging.getLogger(__name__)


# NOTE: a previous post_save handler used to auto-create an empty website
# KnowledgeSource for every new Chatbot. It was both broken (used the wrong
# reverse accessor — `knowledge_sources` plural, where the actual reverse
# is the singular `knowledge_source` for the OneToOne) and unwanted (left
# a stuck "Processing" row in the UI for every new bot). Removed. Bots now
# start without a knowledge source; the owner attaches one explicitly.


def handle_chatbot_pre_delete_handler(sender, instance, **kwargs):
    """
    Pre-delete hook for Chatbot. Logs the cascade and warns if the bot's
    knowledge source is mid-processing. Chatbot ↔ KnowledgeSource is a
    reverse OneToOne, so the accessor is the singular `knowledge_source`
    (a previous version of this hook used the plural form, which always
    raised AttributeError and was silently swallowed).
    """
    try:
        sources = list(instance.knowledge_sources.all())
        if not sources:
            return
        logger.info(
            "Chatbot %s deletion will cascade to %d KnowledgeSource(s)",
            instance.id, len(sources),
        )
        for ks in sources:
            if ks.is_processing:
                logger.warning(
                    "KnowledgeSource %s is currently processing and will be deleted", ks.id
                )
    except Exception:
        logger.exception("Error handling chatbot pre-delete for %s", getattr(instance, "id", None))


def cleanup_knowledge_source_files_handler(sender, instance, **kwargs):
    """
    After a KnowledgeSource is deleted, perform any side-cleanup.
    (Document handling removed — only website sources are supported.)
    """
    return


def delete_related_db_records(sender, instance, **kwargs):
    """
    Ensure all DB rows that belong to this KnowledgeSource are removed.
    This is a safety-net in case DB-level ON DELETE CASCADE is missing or inconsistent.
    Runs after the KnowledgeSource is deleted (post_delete).
    """
    try:
        from apps.knowledgebase.models import Embedding, CrawledPage, WebsiteCrawl

        with transaction.atomic():
            ks_id = getattr(instance, "id", None)

            emb_qs = Embedding.objects.filter(knowledge_source_id=ks_id)
            emb_count = emb_qs.count()
            if emb_count:
                emb_qs.delete()
                logger.info("Deleted %d Embedding rows for KnowledgeSource %s", emb_count, ks_id)

            crawl = None
            try:
                crawl = WebsiteCrawl.objects.filter(knowledge_source_id=ks_id).first()
            except Exception:
                logger.exception("Error fetching WebsiteCrawl for KnowledgeSource %s", ks_id)

            if crawl:
                pages_qs = CrawledPage.objects.filter(crawl_id=crawl.id)
                pages_count = pages_qs.count()
                if pages_count:
                    pages_qs.delete()
                    logger.info("Deleted %d CrawledPage rows for KnowledgeSource %s", pages_count, ks_id)

    except Exception as exc:
        logger.exception(
            "Error in delete_related_db_records for KnowledgeSource %s: %s",
            getattr(instance, "id", None),
            exc,
        )


def auto_attach_on_create_handler(sender, instance, created, **kwargs):
    """Library refactor: every create flow (wizard crawl, sources tab upload,
    pasted text) still stamps the legacy chatbot FK — mirror it into a
    ChatbotSourceAttachment row so the source is attached to the creating bot
    AND lands in the account Library. One signal covers all create paths."""
    if not created or not instance.chatbot_id:
        return
    try:
        from apps.knowledgebase.models import ChatbotSourceAttachment
        ChatbotSourceAttachment.objects.get_or_create(
            chatbot_id=instance.chatbot_id,
            source=instance,
            defaults={"attached_by_id": instance.user_id},
        )
    except Exception:
        logger.exception("Auto-attach failed for source %s", instance.id)


def connect_signals():
    """
    Connect all signal handlers to their respective models.
    Call this from AppConfig.ready() to avoid circular imports.
    """
    from apps.chatbots.models import Chatbot
    from apps.knowledgebase.models import KnowledgeSource

    post_save.connect(
        auto_attach_on_create_handler,
        sender=KnowledgeSource,
        dispatch_uid="auto_attach_on_create",
    )

    # Connect Chatbot signals
    # (Auto-create-default-KS post_save handler intentionally removed —
    # see the comment near the top of this module.)

    pre_delete.connect(
        handle_chatbot_pre_delete_handler,
        sender=Chatbot,
        dispatch_uid="handle_chatbot_pre_delete",
    )

    # Connect KnowledgeSource signals
    post_delete.connect(
        cleanup_knowledge_source_files_handler,
        sender=KnowledgeSource,
        dispatch_uid="cleanup_knowledge_source_files",
    )

    # Defensive DB-cleanup handler (same post_delete; explicit connect)
    post_delete.connect(
        delete_related_db_records,
        sender=KnowledgeSource,
        dispatch_uid="ks_delete_cleanup_db_records",
    )

    logger.info("Knowledge base signals connected successfully")
