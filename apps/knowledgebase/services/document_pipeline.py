# apps/knowledgebase/services/document_pipeline.py
#
# Document ingestion: parse → chunk → embed → persist.
# Mirrors the shape of BuildPipeline (websites) but writes Embedding rows
# with FK to Document instead of CrawledPage.

from __future__ import annotations

import asyncio
import logging
from typing import Callable, List, Optional

from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone

from apps.knowledgebase.models import Document, Embedding, KnowledgeSource
from apps.knowledgebase.services.embedding_service import EmbeddingService
from apps.knowledgebase.services.pipeline_service import chunk_with_context

logger = logging.getLogger(__name__)


class DocumentPipeline:
    """
    Orchestrates the full ingest for one uploaded Document:
      parse(file) → chunk → embed → save.

    Calls `progress_cb(percent, message)` after each meaningful step so
    the UI gets continuous movement on the progress bar.
    """

    def __init__(
        self,
        knowledge_source: KnowledgeSource,
        document: Document,
        job_id: str,
        progress_cb: Optional[Callable[[int, str], "asyncio.Future"]] = None,
    ):
        self.ks       = knowledge_source
        self.doc      = document
        self.job_id   = job_id
        self._cb      = progress_cb or (lambda p, m: asyncio.sleep(0))

    async def _progress(self, percent: int, message: str):
        try:
            await self._cb(percent, message)
        except Exception:
            logger.exception("progress callback failed")

    # --------------------------------------------------------------
    async def run(self) -> dict:
        await self._progress(2, "Starting document ingest…")

        # PHASE 1 — Parse (0 → 25%)
        await self._progress(8, f"Extracting text from {self.doc.file_name}…")
        text, word_count, page_count = await self._parse()

        if not text or len(text.strip()) < 10:
            raise RuntimeError(
                "Could not extract any usable text from the file. "
                "If it's a scanned PDF, OCR is required (not supported yet)."
            )

        await self._save_extracted(text, word_count, page_count)
        await self._progress(25, f"Extracted {word_count:,} words across {page_count} page(s).")

        # PHASE 2 — Chunk (25 → 35%)
        chunks = self._chunk(text)
        if not chunks:
            raise RuntimeError("Document produced zero chunks after splitting.")
        await self._progress(35, f"Split into {len(chunks)} chunks.")

        # KB-character cap (Plan.max_kb_characters). Check BEFORE we pay
        # OpenAI for embeddings. Raises PermissionDenied; the task wrapper
        # catches and surfaces the customer-facing message.
        #
        # NOTE: wrap the WHOLE call (incl. `self.ks.user` FK lookup) — passing
        # `self.ks.user` as a positional arg evaluates it eagerly in the
        # async context and trips SynchronousOnlyOperation on the FK descriptor.
        chars_in_doc = sum(len(c) for c in chunks)
        from apps.billing.services.gates_service import check_kb_characters_limit
        from asgiref.sync import sync_to_async

        @sync_to_async
        def _enforce_kb_cap():
            # exclude_source: a re-ingest replaces this source's embeddings,
            # so don't count its current rows on top of chars_in_doc.
            check_kb_characters_limit(
                self.ks.user, chars_to_add=chars_in_doc, exclude_source=self.ks.id,
            )

        await _enforce_kb_cap()

        # PHASE 3 — Embed (35 → 90%)
        await self._progress(45, f"Generating embeddings for {len(chunks)} chunks…")
        vectors = await EmbeddingService.generate_embeddings_batch(chunks)

        successful = [(c, v) for c, v in zip(chunks, vectors) if v is not None]
        if not successful:
            raise RuntimeError("Embedding service returned no vectors.")

        await self._progress(85, f"Embedded {len(successful)}/{len(chunks)} chunks.")

        # PHASE 4 — Save (90 → 100%)
        await self._save_embeddings(successful)
        await self._progress(100, "Done.")

        return {
            "chunks_total":   len(chunks),
            "chunks_indexed": len(successful),
            "word_count":     word_count,
            "page_count":     page_count,
        }

    # --------------------------------------------------------------
    @sync_to_async
    def _parse(self):
        from apps.knowledgebase.services.document_parser import parse_document
        return parse_document(self.doc.file, self.doc.file_type)

    @sync_to_async
    def _save_extracted(self, text: str, word_count: int, page_count: int):
        self.doc.extracted_text = text
        self.doc.word_count     = word_count
        self.doc.page_count     = page_count
        self.doc.processed_at   = timezone.now()
        self.doc.save(update_fields=[
            "extracted_text", "word_count", "page_count", "processed_at",
        ])

    def _chunk(self, text: str) -> List[str]:
        # Reuse the website chunker — heading-aware, ~900 chars, overlap.
        # We pass the document title as the "page title" so chunk prefixes
        # carry context into retrieval.
        return chunk_with_context(
            content    = text,
            page_title = self.doc.file_name or self.ks.title or "Document",
            page_url   = "",  # not applicable for files; chunker tolerates empty
        )

    @sync_to_async
    def _save_embeddings(self, pairs: List[tuple]):
        """
        pairs: list of (chunk_text, embedding_vector)
        """
        from apps.billing.services.gates_service import check_kb_characters_limit

        chars = sum(len(chunk) for chunk, _ in pairs)
        rows = [
            Embedding(
                knowledge_source = self.ks,
                document         = self.doc,
                page             = None,
                content          = chunk,
                chunk_index      = idx,
                embedding_vector = vector,
                metadata = {
                    "job_id":      str(self.job_id),
                    "source_type": "document",
                    "file_name":   self.doc.file_name,
                    "file_type":   self.doc.file_type,
                },
            )
            for idx, (chunk, vector) in enumerate(pairs)
        ]
        with transaction.atomic():
            # Final, authoritative cap check UNDER a per-user Subscription lock,
            # in the SAME transaction as the insert. The pre-embed check above
            # avoids paying OpenAI when obviously over budget; this one closes
            # the race where two ingestions both passed that check and would
            # otherwise both commit past the cap (H4). exclude_source so this
            # source's soon-to-be-replaced rows don't count against themselves.
            check_kb_characters_limit(
                self.ks.user, chars_to_add=chars,
                exclude_source=self.ks.id, lock=True,
            )
            Embedding.objects.bulk_create(rows, batch_size=200)
            self.doc.is_embedded = True
            self.doc.save(update_fields=["is_embedded"])
