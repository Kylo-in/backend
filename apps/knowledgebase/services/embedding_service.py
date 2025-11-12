# ==========================================================
# File: apps/knowledgebase/services/embedding_service.py
# ==========================================================
import asyncio
import logging
import numpy as np
import openai
from django.conf import settings
from django.db import transaction
from apps.knowledgebase.models import Embedding, KnowledgeSource, Document, CrawledPage
from apps.core.models import Job
from typing import List, Dict, Optional

logger = logging.getLogger(__name__)

openai.api_key = settings.OPENAI_API_KEY


class EmbeddingService:
    """
    Handles chunking, embedding generation, persistence, and similarity search.
    Integrated with Django models and supports async generation + batching.
    """

    EMBEDDING_MODEL = "text-embedding-3-small"
    CHUNK_SIZE = 1000
    CHUNK_OVERLAP = 200
    RATE_LIMIT_DELAY = 0.2  # seconds between requests
    MAX_CONCURRENT_REQUESTS = 5  # control concurrency

    # -----------------------------------------------------
    # TEXT CHUNKING
    # -----------------------------------------------------
    @staticmethod
    def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> List[str]:
        """Split text into overlapping chunks to retain semantic continuity."""
        if not text or not text.strip():
            return []

        sentences = text.replace(".\n", ". ").replace("\n", " ").split(". ")
        chunks, current_chunk, current_length = [], [], 0

        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue

            if current_length + len(sentence) > chunk_size and current_chunk:
                chunks.append(". ".join(current_chunk) + ".")
                # Create overlap region
                overlap_sentences = []
                overlap_len = 0
                for s in reversed(current_chunk):
                    if overlap_len + len(s) < overlap:
                        overlap_sentences.insert(0, s)
                        overlap_len += len(s)
                    else:
                        break
                current_chunk = overlap_sentences
                current_length = overlap_len

            current_chunk.append(sentence)
            current_length += len(sentence)

        if current_chunk:
            chunks.append(". ".join(current_chunk) + ".")

        return chunks

    # -----------------------------------------------------
    # SINGLE EMBEDDING GENERATION (ASYNC)
    # -----------------------------------------------------
    @staticmethod
    async def _generate_embedding(text: str, retries: int = 3) -> Optional[List[float]]:
        """Generate a single embedding with retries and exponential backoff."""
        for attempt in range(retries):
            try:
                response = await asyncio.to_thread(
                    openai.embeddings.create,
                    model=EmbeddingService.EMBEDDING_MODEL,
                    input=text[:8000]  # truncate to model limit
                )
                return response.data[0].embedding
            except Exception as e:
                logger.warning(f"Embedding retry {attempt + 1}/3 failed: {e}")
                await asyncio.sleep(1 + attempt * 2)
        logger.error("Failed to generate embedding after retries.")
        return None

    # -----------------------------------------------------
    # BATCH EMBEDDING GENERATION (ASYNC)
    # -----------------------------------------------------
    @staticmethod
    async def generate_embeddings_batch(texts: List[str]) -> List[Optional[List[float]]]:
        """
        Generate embeddings for a batch of texts concurrently.
        Returns a list of embedding vectors (or None for failed ones).
        Handles rate limiting and parallelism automatically.
        """
        if not texts:
            return []

        semaphore = asyncio.Semaphore(EmbeddingService.MAX_CONCURRENT_REQUESTS)

        async def _embed_with_limit(text):
            async with semaphore:
                embedding = await EmbeddingService._generate_embedding(text)
                await asyncio.sleep(EmbeddingService.RATE_LIMIT_DELAY)
                return embedding

        tasks = [asyncio.create_task(_embed_with_limit(t)) for t in texts]
        embeddings = await asyncio.gather(*tasks, return_exceptions=False)
        return embeddings

    # -----------------------------------------------------
    # EMBEDDING GENERATION FOR SOURCE (USED BY OLDER CALLS)
    # -----------------------------------------------------
    @staticmethod
    async def generate_embeddings_for_source(job: Job, source: KnowledgeSource):
        """
        Generate embeddings for all text chunks from a KnowledgeSource.
        Handles both website and document types.
        Updates Job progress in real-time.
        """
        logger.info(f"Starting embeddings for source: {source.title}")

        # Collect text chunks
        if source.source_type == KnowledgeSource.SOURCE_TYPE_WEBSITE:
            pages = list(source.website_crawl.pages.filter(is_embedded=False))
            text_chunks = []
            page_refs = []
            for page in pages:
                chunks = EmbeddingService.chunk_text(page.content_text)
                for idx, chunk in enumerate(chunks):
                    text_chunks.append(chunk)
                    page_refs.append((page, idx))
        elif source.source_type == KnowledgeSource.SOURCE_TYPE_DOCUMENT:
            doc = source.document
            chunks = EmbeddingService.chunk_text(doc.extracted_text)
            text_chunks = chunks
            page_refs = [(doc, i) for i in range(len(chunks))]
        else:
            job.mark_failed("Unsupported knowledge source type for embedding generation.")
            return

        total_chunks = len(text_chunks)
        if total_chunks == 0:
            job.mark_failed("No content available for embedding.")
            return

        job.update_progress(0, total_chunks, "Generating embeddings...")

        created_count = 0
        failed_chunks = 0

        # Batch processing using new async batch generator
        batch_size = 50
        for start in range(0, total_chunks, batch_size):
            batch_texts = text_chunks[start:start + batch_size]
            batch_refs = page_refs[start:start + batch_size]

            batch_embeddings = await EmbeddingService.generate_embeddings_batch(batch_texts)

            for i, embedding in enumerate(batch_embeddings):
                if not embedding:
                    failed_chunks += 1
                    continue

                try:
                    with transaction.atomic():
                        ref_obj, idx = batch_refs[i]
                        Embedding.objects.create(
                            knowledge_source=source,
                            page=ref_obj if isinstance(ref_obj, CrawledPage) else None,
                            document=ref_obj if isinstance(ref_obj, Document) else None,
                            content=batch_texts[i],
                            chunk_index=idx,
                            embedding_vector=embedding,
                            metadata={
                                "source_type": source.source_type,
                                "ref_id": str(ref_obj.pk),
                                "chunk_index": idx,
                            },
                        )
                    created_count += 1
                except Exception as e:
                    failed_chunks += 1
                    logger.error(f"DB error while saving embedding: {e}")

            job.update_progress(
                current=min(start + batch_size, total_chunks),
                total=total_chunks,
                message=f"Embedded {min(start + batch_size, total_chunks)}/{total_chunks} chunks"
            )

        # Finalize
        source.is_indexed = True
        source.save(update_fields=["is_indexed"])
        job.mark_completed()

        logger.info(f"Embeddings complete for {source.title}. "
                    f"Created: {created_count}, Failed: {failed_chunks}")

    # -----------------------------------------------------
    # SIMILARITY SEARCH
    # -----------------------------------------------------
    @staticmethod
    def cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
        """Compute cosine similarity between two vectors."""
        try:
            a, b = np.array(vec1), np.array(vec2)
            denom = (np.linalg.norm(a) * np.linalg.norm(b))
            return float(np.dot(a, b) / denom) if denom else 0.0
        except Exception as e:
            logger.error(f"Error in cosine similarity: {e}")
            return 0.0

    @staticmethod
    def search_similar_chunks(query_embedding: List[float], source_ids: List[str], limit: int = 5) -> List[Dict]:
        """
        Perform cosine similarity search across embeddings in DB.
        Uses in-memory fallback; replace with pgvector query in production.
        """
        embeddings = Embedding.objects.filter(knowledge_source_id__in=source_ids)
        results = []
        for emb in embeddings:
            sim = EmbeddingService.cosine_similarity(query_embedding, emb.embedding_vector)
            results.append({
                "id": str(emb.id),
                "similarity": sim,
                "content": emb.content,
                "metadata": emb.metadata,
            })
        results.sort(key=lambda x: x["similarity"], reverse=True)
        return results[:limit]
