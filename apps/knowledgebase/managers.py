# apps/knowledgebase/managers.py
#
# Custom QuerySets + Managers for knowledgebase-domain models.

from __future__ import annotations
from django.db import models


# ── KnowledgeSource ───────────────────────────────────────────────────────────

class KnowledgeSourceQuerySet(models.QuerySet):
    def indexed(self):
        return self.filter(is_indexed=True)

    def processing(self):
        return self.filter(is_processing=True)

    def for_user(self, user):
        return self.filter(user=user)

    def websites(self):
        return self.filter(source_type="website")

    def documents(self):
        return self.filter(source_type="document")


KnowledgeSourceManager = models.Manager.from_queryset(KnowledgeSourceQuerySet)


# ── CrawledPage ───────────────────────────────────────────────────────────────

class CrawledPageQuerySet(models.QuerySet):
    def embedded(self):
        return self.filter(is_embedded=True)

    def pending_embed(self):
        return self.filter(is_embedded=False, status="success")

    def for_crawl(self, crawl):
        return self.filter(crawl=crawl)


CrawledPageManager = models.Manager.from_queryset(CrawledPageQuerySet)
