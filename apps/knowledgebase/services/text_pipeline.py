# apps/knowledgebase/services/text_pipeline.py
#
# Pasted-text ingestion: chunk → embed → persist.
# This is DocumentPipeline minus the parse step — the content is already
# plain text, so we skip extraction and go straight to chunking.

from __future__ import annotations

import asyncio
import logging
from typing import Callable, List, Optional

from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone

from apps.knowledgebase.models import Embedding, KnowledgeSource, TextSnippet
from apps.knowledgebase.services.embedding_service import EmbeddingService
from apps.knowledgebase.services.pipeline_service import (
    CHUNK_MAX,
    chunk_with_context,
)

logger = logging.getLogger(__name__)


class TextPipeline:
    """
    Orchestrates ingest for one TextSnippet: chunk → embed → save.

    Re-index safe: new embeddings are written tagged with this run's job_id,
    then embeddings from prior runs are dropped — so the old index keeps
    serving until the new one is in place (no retrieval blackout, and a
    failed re-embed leaves the previous index intact).
    """

    def __init__(
        self,
        knowledge_source: KnowledgeSource,
        snippet: TextSnippet,
        job_id: str,
        progress_cb: Optional[Callable[[int, str], "asyncio.Future"]] = None,
    ):
        self.ks      = knowledge_source
        self.snippet = snippet
        self.job_id  = job_id
        self._cb     = progress_cb or (lambda p, m: asyncio.sleep(0))

    async def _progress(self, percent: int, message: str):
        try:
            await self._cb(percent, message)
        except Exception:
            logger.exception("progress callback failed")

    async def run(self) -> dict:
        await self._progress(5, "Starting text ingest…")

        text = (self.snippet.content or "").strip()
        if len(text) < 10:
            raise RuntimeError("Text is too short to index.")

        # PHASE 1 — Chunk (5 → 30%)
        chunks = self._chunk(text)
        if not chunks:
            raise RuntimeError("Text produced zero chunks after splitting.")
        await self._progress(30, f"Split into {len(chunks)} chunk(s).")

        # KB-character cap (Plan.max_kb_characters). Refuse BEFORE we pay
        # OpenAI for embeddings. The task wrapper catches PermissionDenied
        # and surfaces the customer-facing message.
        #
        # NOTE: wrap the WHOLE call (incl. `self.ks.user` FK lookup) — passing
        # `self.ks.user` as a positional arg evaluates it eagerly in the
        # async context and trips SynchronousOnlyOperation on the FK descriptor.
        chars_in_text = sum(len(c) for c in chunks)
        from apps.billing.services.gates_service import check_kb_characters_limit
        from asgiref.sync import sync_to_async

        @sync_to_async
        def _enforce_kb_cap():
            # exclude_source: a re-index replaces this source's embeddings,
            # so don't count its current rows on top of chars_in_text.
            check_kb_characters_limit(
                self.ks.user, chars_to_add=chars_in_text, exclude_source=self.ks.id,
            )

        await _enforce_kb_cap()

        # PHASE 2 — Embed (30 → 85%)
        await self._progress(40, f"Generating embeddings for {len(chunks)} chunk(s)…")
        vectors = await EmbeddingService.generate_embeddings_batch(chunks)
        successful = [(c, v) for c, v in zip(chunks, vectors) if v is not None]
        if not successful:
            raise RuntimeError("Embedding service returned no vectors.")
        await self._progress(85, f"Embedded {len(successful)}/{len(chunks)} chunk(s).")

        # PHASE 3 — Save + swap (85 → 100%)
        await self._save_embeddings(successful)
        await self._progress(100, "Done.")

        return {"chunks_total": len(chunks), "chunks_indexed": len(successful)}

    def _chunk(self, text: str) -> List[str]:
        # Safety net: chunk_with_context splits on blank lines / sentences, so a
        # wall of text with no punctuation and no newlines could yield one
        # oversized chunk. Pre-insert paragraph breaks every CHUNK_MAX chars so
        # the chunker always has boundaries to work with.
        if "\n\n" not in text and len(text) > CHUNK_MAX:
            text = "\n\n".join(
                text[i:i + CHUNK_MAX] for i in range(0, len(text), CHUNK_MAX)
            )
        return chunk_with_context(
            content    = text,
            page_title = self.ks.title or "Text",
            page_url   = "",
        )

    @sync_to_async
    def _save_embeddings(self, pairs: List[tuple]):
        from apps.billing.services.gates_service import check_kb_characters_limit

        title = self.ks.title or "Text"
        chars = sum(len(chunk) for chunk, _ in pairs)
        rows = [
            Embedding(
                knowledge_source = self.ks,
                document         = None,
                page             = None,
                content          = chunk,
                chunk_index      = idx,
                embedding_vector = vector,
                metadata = {
                    "job_id":      str(self.job_id),
                    "source_type": "text",
                    "title":       title,
                },
            )
            for idx, (chunk, vector) in enumerate(pairs)
        ]
        with transaction.atomic():
            # Final, authoritative cap check under a per-user Subscription lock,
            # in the same transaction as the insert + stale-swap — closes the
            # race where two ingestions both passed the pre-embed check (H4).
            # exclude_source so this source's prior rows (deleted just below)
            # don't count against the incoming batch.
            check_kb_characters_limit(
                self.ks.user, chars_to_add=chars,
                exclude_source=self.ks.id, lock=True,
            )
            Embedding.objects.bulk_create(rows, batch_size=200)

            # Swap out embeddings from any prior ingest run for this source.
            stale = (
                Embedding.objects
                .filter(knowledge_source=self.ks)
                .exclude(metadata__job_id=str(self.job_id))
            )
            count = stale.count()
            if count:
                stale.delete()
                logger.info(
                    "[TextIngest:%s] Swapped out %d stale embeddings",
                    self.job_id, count,
                )

            self.snippet.is_embedded = True
            self.snippet.processed_at = timezone.now()
            self.snippet.save(update_fields=["is_embedded", "processed_at"])
