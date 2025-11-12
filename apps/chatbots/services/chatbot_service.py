# ==========================================================
# File: apps/chatbots/services/chatbot_service.py
# ==========================================================
import openai
import asyncio
import logging
import tiktoken
from django.conf import settings
from typing import List, Dict, Optional
from apps.knowledgebase.models import Embedding
from apps.knowledgebase.services.embedding_service import EmbeddingService
from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)
openai.api_key = settings.OPENAI_API_KEY


class ChatbotService:
    """
    Robust RAG-based chatbot service.
    Retrieves relevant chunks using embeddings and crafts a contextual LLM response.
    Supports OpenAI streaming, retry logic, and token-safe context truncation.
    """

    QUERY_EMBED_MODEL = EmbeddingService.EMBEDDING_MODEL
    TOKEN_LIMIT = 6000  # safety margin for GPT-4-Turbo

    # -----------------------------------------------------
    # Embedding retrieval
    # -----------------------------------------------------
    @staticmethod
    async def _generate_query_embedding(query: str, retries: int = 3) -> Optional[List[float]]:
        """Generate embedding for the query with retry + logging."""
        for attempt in range(retries):
            try:
                return await EmbeddingService._generate_embedding(query)
            except Exception as e:
                logger.warning(f"Query embedding attempt {attempt + 1}/3 failed: {e}")
                await asyncio.sleep(1 + attempt)
        logger.error("Failed to generate query embedding after retries.")
        return None

    # -----------------------------------------------------
    # Retrieval via pgvector (preferred) or in-memory fallback
    # -----------------------------------------------------
    @staticmethod
    async def retrieve_similar_chunks(
        query_embedding: List[float],
        knowledge_source_ids: List[str],
        limit: int = 5,
    ) -> List[Dict]:
        """
        Retrieve similar chunks from DB (pgvector if available).
        Fallback: in-memory cosine search.
        """
        try:
            # pgvector cosine distance query (if pgvector is installed)
            if hasattr(Embedding.objects, "order_by_cosine_distance"):
                embeddings = (
                    Embedding.objects.filter(knowledge_source_id__in=knowledge_source_ids)
                    .order_by_cosine_distance("embedding_vector", query_embedding)[:limit]
                )
                results = []
                for emb in embeddings:
                    results.append({
                        "id": str(emb.id),
                        "content": emb.content,
                        "metadata": emb.metadata,
                        "similarity": emb.cosine_similarity(query_embedding),
                        "page": emb.page,
                        "document": emb.document,
                    })
                return results

            # fallback to Python cosine search
            embeddings_qs = await sync_to_async(list)(
                Embedding.objects.filter(knowledge_source_id__in=knowledge_source_ids)
                .only("id", "content", "embedding_vector", "metadata", "page", "document")
            )

            data = [
                {
                    "id": str(e.id),
                    "content": e.content,
                    "embedding": e.embedding_vector,
                    "metadata": e.metadata,
                    "page": e.page,
                    "document": e.document,
                }
                for e in embeddings_qs
            ]

            results = EmbeddingService.search_similar_chunks(query_embedding, data, limit=limit)
            return results

        except Exception as e:
            logger.error(f"Error retrieving similar chunks: {e}")
            return []

    # -----------------------------------------------------
    # Context formatting & token management
    # -----------------------------------------------------
    @staticmethod
    def _token_count(text: str, model: str = "gpt-4-turbo") -> int:
        """Count tokens using tiktoken for model-safe truncation."""
        try:
            enc = tiktoken.encoding_for_model(model)
            return len(enc.encode(text))
        except Exception:
            return len(text.split())

    @staticmethod
    def trim_context_to_token_limit(context: str, model: str, limit: int) -> str:
        """Truncate context text to stay within safe model token limits."""
        tokens = ChatbotService._token_count(context, model)
        if tokens <= limit:
            return context
        excess_ratio = limit / tokens
        cutoff = int(len(context) * excess_ratio)
        return context[:cutoff] + "\n...[context trimmed for brevity]"

    @staticmethod
    def format_context(chunks: List[Dict]) -> str:
        """Format chunks into readable context for system prompt."""
        context_parts = []
        for i, chunk in enumerate(chunks, 1):
            meta = chunk.get("metadata", {})
            src = meta.get("url") or meta.get("filename") or meta.get("title", f"Source {i}")
            snippet = chunk["content"].strip()
            context_parts.append(f"[{i}] ({src})\n{snippet}\n")
        return "\n".join(context_parts)

    # -----------------------------------------------------
    # Citation extraction
    # -----------------------------------------------------
    @staticmethod
    def extract_citations(chunks: List[Dict]) -> List[Dict]:
        """Generate citation objects for UI rendering."""
        citations = []
        for ch in chunks:
            meta = ch.get("metadata", {})
            if "url" in meta:
                citations.append({
                    "type": "website",
                    "title": meta.get("title", "Untitled"),
                    "url": meta["url"],
                    "excerpt": ch["content"][:200],
                })
            elif "filename" in meta:
                citations.append({
                    "type": "document",
                    "filename": meta["filename"],
                    "page": meta.get("page_num", 0),
                    "excerpt": ch["content"][:200],
                })
        return citations

    # -----------------------------------------------------
    # Core RAG Response Generation
    # -----------------------------------------------------
    @staticmethod
    async def generate_response(
        chatbot,
        user_message: str,
        conversation_history: Optional[List[Dict]] = None,
        stream: bool = False,
    ) -> Dict:
        """
        Generate chatbot response using RAG (retrieval-augmented generation).
        Supports streaming mode for live token output.
        """
        try:
            # Step 1: Collect source IDs
            source_ids = list(chatbot.knowledge_sources.values_list("id", flat=True))
            if not source_ids:
                return {
                    "answer": "I don’t have any knowledge sources yet. Please add a website or document.",
                    "sources": [],
                }

            # Step 2: Generate query embedding
            query_embedding = await ChatbotService._generate_query_embedding(user_message)
            if not query_embedding:
                return {"answer": "Failed to generate query embedding.", "sources": []}

            # Step 3: Retrieve relevant chunks
            chunks = await ChatbotService.retrieve_similar_chunks(query_embedding, source_ids, limit=5)
            if not chunks:
                return {
                    "answer": "I couldn't find relevant information in my knowledge base.",
                    "sources": [],
                }

            # Step 4: Build trimmed context
            context = ChatbotService.format_context(chunks)
            context = ChatbotService.trim_context_to_token_limit(context, chatbot.model, ChatbotService.TOKEN_LIMIT)

            # Step 5: Construct messages
            messages = [
                {"role": "system", "content": chatbot.system_prompt},
                {"role": "system", "content": f"Context from knowledge base:\n{context}"},
            ]
            if conversation_history:
                messages.extend(conversation_history[-6:])
            messages.append({"role": "user", "content": user_message})

            # Step 6: Query OpenAI
            if stream:
                return ChatbotService._stream_response(chatbot, messages, chunks)
            else:
                response = await asyncio.to_thread(
                    openai.chat.completions.create,
                    model=chatbot.model,
                    messages=messages,
                    temperature=chatbot.temperature,
                    max_tokens=600,
                )
                answer = response.choices[0].message.content
                sources = ChatbotService.extract_citations(chunks)
                return {"answer": answer, "sources": sources}

        except Exception as e:
            logger.exception(f"RAG pipeline error: {e}")
            return {
                "answer": "Sorry, I encountered an internal error while processing your question.",
                "sources": [],
            }

    # -----------------------------------------------------
    # Streaming support
    # -----------------------------------------------------
    @staticmethod
    async def _stream_response(chatbot, messages: List[Dict], chunks: List[Dict]):
        """Return async generator for token streaming."""
        try:
            stream = await asyncio.to_thread(
                openai.chat.completions.create,
                model=chatbot.model,
                messages=messages,
                stream=True,
                temperature=chatbot.temperature,
            )
            async for event in stream:
                if "content" in event["choices"][0]["delta"]:
                    yield event["choices"][0]["delta"]["content"]
        except Exception as e:
            logger.error(f"Streaming error: {e}")
            yield f"[Error] {e}"
