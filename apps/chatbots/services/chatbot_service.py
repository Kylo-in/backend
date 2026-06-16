# apps/chatbots/services/chatbot_service.py
import openai
import asyncio
import json
import logging
import tiktoken
import time
from django.conf import settings
from typing import List, Dict, Optional
from apps.knowledgebase.models import Embedding
from apps.knowledgebase.services.embedding_service import EmbeddingService
from asgiref.sync import sync_to_async
from pgvector.django import CosineDistance

logger = logging.getLogger(__name__)
openai.api_key = settings.OPENAI_API_KEY


# ----------------------------------------------------------
# System-prompt rendering
# ----------------------------------------------------------
class _SafeFormatDict(dict):
    """Leaves unknown {placeholders} untouched instead of raising KeyError."""
    def __missing__(self, key):
        return "{" + key + "}"


def _resolve_bot_name(chatbot) -> str:
    """
    The name the bot should call itself — kept identical to the widget header.

    The header renders `widget_config.bot_name` first (see chatbot_widget.html),
    so we read the same field first to guarantee the AI's stated identity
    matches what the user typed and sees. Falls back to display_name / name.
    """
    wc = getattr(chatbot, "widget_config", None) or {}
    return (
        (wc.get("bot_name") or "").strip()
        or getattr(chatbot, "avatar_name", None)
        or getattr(chatbot, "display_name", None)
        or getattr(chatbot, "name", None)
        or "Assistant"
    )


def render_system_prompt(chatbot) -> str:
    """
    Fill the chatbot's system prompt template.

    Template prompts contain BOTH {bot_name} and {business_context}. The old
    code only passed bot_name, so .format() raised KeyError on
    business_context and fell back to the RAW template — the model then saw a
    literal "{bot_name}" and named itself generically ("AI Assistant").

    We substitute every known placeholder, leave unknown ones intact, and
    degrade gracefully if the prompt contains stray/literal braces.
    """
    raw = getattr(chatbot, "system_prompt", None)
    bot_name = _resolve_bot_name(chatbot)
    if not raw:
        return f"You are {bot_name}, a helpful AI assistant."

    business_context = (getattr(chatbot, "business_context", "") or "the business")
    fields = _SafeFormatDict(bot_name=bot_name, business_context=business_context)
    try:
        return raw.format_map(fields)
    except (ValueError, IndexError):
        # Stray/unbalanced braces in the prompt — fall back to targeted replace
        # so the name is still injected.
        return (raw.replace("{bot_name}", bot_name)
                   .replace("{business_context}", business_context))


def improve_system_instructions(chatbot, draft: str = "") -> str:
    """
    One-shot LLM rewrite of a chatbot's system instructions (powers the
    "Improve with AI" button in the Behaviour tab). Returns the improved text.

    Uses the unsaved draft from the editor when provided, else the bot's saved
    system_instructions. Raises RuntimeError if OpenAI isn't configured, and
    propagates OpenAI errors to the caller (the view maps them to a 502).
    """
    if not settings.OPENAI_API_KEY:
        raise RuntimeError("OpenAI is not configured.")

    bot_name = _resolve_bot_name(chatbot)
    context = (
        getattr(chatbot, "description", "")
        or getattr(chatbot, "business_context", "")
        or getattr(chatbot, "display_name", "")
        or "the business"
    )
    base = (draft or getattr(chatbot, "system_instructions", "") or "").strip()

    system_msg = (
        "You are an expert prompt engineer for customer-support chatbots. "
        "Rewrite the user's system instructions so they are clear, specific, "
        "and well-structured, while preserving their original intent and any "
        "rules they stated. Keep it concise (under ~180 words). Return ONLY "
        "the improved instructions as plain text — no preamble, no quotes, no "
        "markdown headings."
    )
    user_msg = (
        f"Chatbot name: {bot_name}\n"
        f"Business / context: {context}\n\n"
        "Current instructions:\n"
        f"{base if base else '(none yet — write a strong starting set for this bot)'}"
    )

    response = openai.chat.completions.create(
        model=getattr(chatbot, "model", None) or "gpt-4o-mini",
        messages=[
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.4,
        max_tokens=450,
    )
    return (response.choices[0].message.content or "").strip()


# ----------------------------------------------------------
# 💰 Cost per 1M tokens (update as OpenAI pricing changes)
# ----------------------------------------------------------
MODEL_COSTS = {
    # input cost, output cost (per 1M tokens)
    "gpt-4-turbo":          (10.00, 30.00),
    "gpt-4-turbo-preview":  (10.00, 30.00),
    "gpt-4o":               (2.50,  10.00),
    "gpt-4o-mini":          (0.15,  0.60),
    "gpt-3.5-turbo":        (0.50,  1.50),
    "gpt-4":                (30.00, 60.00),
}


def _estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> Dict:
    """Calculate USD cost based on token usage and model pricing."""
    input_rate, output_rate = MODEL_COSTS.get(model, (0.0, 0.0))
    input_cost  = (prompt_tokens     / 1_000_000) * input_rate
    output_cost = (completion_tokens / 1_000_000) * output_rate
    total_cost  = input_cost + output_cost
    return {
        "input_cost_usd":  round(input_cost,  6),
        "output_cost_usd": round(output_cost, 6),
        "total_cost_usd":  round(total_cost,  6),
    }


class ChatbotService:
    """
    Robust RAG-based chatbot service.
    Retrieves relevant chunks using embeddings and crafts a contextual LLM response.
    Supports OpenAI streaming, retry logic, and token-safe context truncation.

    ✅ Enhanced logging: question, answer, token counts, cost analysis.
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
    # Async-safe retrieval
    # -----------------------------------------------------
    @staticmethod
    async def retrieve_similar_chunks(
        query_embedding: List[float],
        chatbot,
        limit: int = 5,
    ) -> List[Dict]:
        """
        Retrieve similar chunks across EVERY KnowledgeSource attached to this
        chatbot. Each KS has Embedding rows with a FK back to it; we filter
        through the KS to the bot. A bot with no sources returns an empty
        list.
        """
        try:
            @sync_to_async
            def _query():
                return list(
                    Embedding.objects
                    .filter(
                        knowledge_source__chatbot=chatbot,
                        knowledge_source__is_active=True,   # exclude paused sources
                    )
                    .annotate(distance=CosineDistance("embedding_vector", query_embedding))
                    .order_by("distance")[:limit]
                    .select_related("page", "document", "knowledge_source")
                )

            embeddings = await _query()

            results = []
            for emb in embeddings:
                metadata = emb.metadata.copy() if emb.metadata else {}
                if emb.page:
                    metadata.update({"url": emb.page.url, "title": emb.page.title, "type": "website"})
                elif emb.document:
                    metadata.update({"filename": emb.document.file_name, "type": "document"})

                results.append({
                    "id": str(emb.id),
                    "content": emb.content,
                    "metadata": metadata,
                    "page": emb.page,
                    "document": emb.document,
                })

            return results

        except Exception as e:
            logger.error(f"Error retrieving similar chunks: {e}")
            return []

    # -----------------------------------------------------
    # Context formatting & token management
    # -----------------------------------------------------
    # In-process encoder cache: avoid re-resolving (and on a cold cache,
    # re-downloading) the BPE vocab on every _token_count call.
    _ENCODER_CACHE: Dict[str, "tiktoken.Encoding"] = {}

    @staticmethod
    def _token_count(text: str, model: str = "gpt-4-turbo") -> int:
        try:
            enc = ChatbotService._ENCODER_CACHE.get(model)
            if enc is None:
                try:
                    enc = tiktoken.encoding_for_model(model)
                except KeyError:
                    # Unknown/new model name — fall back to the 4o-family vocab.
                    enc = tiktoken.get_encoding("o200k_base")
                ChatbotService._ENCODER_CACHE[model] = enc
            return len(enc.encode(text))
        except Exception:
            return len(text.split())

    @staticmethod
    def trim_context_to_token_limit(context: str, model: str, limit: int) -> str:
        tokens = ChatbotService._token_count(context, model)
        if tokens <= limit:
            return context
        excess_ratio = limit / tokens
        cutoff = int(len(context) * excess_ratio)
        return context[:cutoff] + "\n...[context trimmed for brevity]"

    @staticmethod
    def format_context(chunks: List[Dict]) -> str:
        context_parts = []
        for i, chunk in enumerate(chunks, 1):
            meta = chunk.get("metadata", {})
            src  = meta.get("url") or meta.get("filename") or meta.get("title", f"Source {i}")
            snippet = chunk["content"].strip()
            context_parts.append(f"[{i}] ({src})\n{snippet}\n")
        return "\n".join(context_parts)

    # -----------------------------------------------------
    # Citation extraction
    # -----------------------------------------------------
    @staticmethod
    def extract_citations(chunks: List[Dict]) -> List[Dict]:
        citations = []
        seen = set()
        for ch in chunks:
            meta = ch.get("metadata", {})
            if "url" in meta:
                url = meta["url"]
                if url not in seen:
                    citations.append({
                        "type": "website",
                        "title": meta.get("title", "Untitled"),
                        "url": url,
                        "excerpt": ch["content"][:200] + "..." if len(ch["content"]) > 200 else ch["content"],
                    })
                    seen.add(url)
            elif "filename" in meta:
                filename = meta["filename"]
                if filename not in seen:
                    citations.append({
                        "type": "document",
                        "filename": filename,
                        "page": meta.get("page_num", 0),
                        "excerpt": ch["content"][:200] + "..." if len(ch["content"]) > 200 else ch["content"],
                    })
                    seen.add(filename)
            elif meta.get("source_type") == "text":
                # Pasted-text chunks have no URL or filename — cite by title.
                title = meta.get("title", "Pasted text")
                key = f"text:{title}"
                if key not in seen:
                    citations.append({
                        "type": "text",
                        "title": title,
                        "excerpt": ch["content"][:200] + "..." if len(ch["content"]) > 200 else ch["content"],
                    })
                    seen.add(key)
        return citations

    # -----------------------------------------------------
    # Async-safe helper
    # -----------------------------------------------------
    @staticmethod
    @sync_to_async
    def _check_embeddings_exist(chatbot) -> bool:
        """True iff at least one ACTIVE knowledge source attached to this
        bot has any embedded chunks. Paused sources are ignored."""
        return Embedding.objects.filter(
            knowledge_source__chatbot=chatbot,
            knowledge_source__is_active=True,
        ).exists()

    # -----------------------------------------------------
    # LLM-only fallback (no knowledge source / no embeddings)
    # Uses system prompt + conversation history, no RAG context.
    # -----------------------------------------------------
    @staticmethod
    async def _llm_only_response(
        chatbot,
        user_message: str,
        conversation_history: Optional[List[Dict]] = None,
    ) -> Dict:
        try:
            base_prompt = render_system_prompt(chatbot)

            system_content = base_prompt
            if getattr(chatbot, "system_instructions", None):
                system_content += f"\n\nAdditional Instructions:\n{chatbot.system_instructions}"

            messages = [{"role": "system", "content": system_content}]
            if conversation_history:
                messages.extend(conversation_history[-6:])
            messages.append({"role": "user", "content": user_message})

            @sync_to_async
            def _call():
                return openai.chat.completions.create(
                    model=chatbot.model,
                    messages=messages,
                    temperature=chatbot.temperature,
                    max_tokens=600,
                )

            response = await _call()
            answer = response.choices[0].message.content
            logger.info(f"[{chatbot.id}] LLM-only response generated.")
            return {"answer": answer, "sources": []}
        except Exception as e:
            logger.exception(f"[{chatbot.id}] LLM-only fallback failed: {e}")
            return {"answer": "I'm here to help! Could you rephrase your question?", "sources": []}

    # -----------------------------------------------------
    # ✅ Core RAG Response Generation — with detailed logging
    # -----------------------------------------------------
    @staticmethod
    async def generate_response(
        chatbot,
        user_message: str,
        conversation_history: Optional[List[Dict]] = None,
        stream: bool = False,
        conversation=None,
    ) -> Dict:
        """
        Generate chatbot response using RAG.
        Logs: question, retrieved chunks, prompt tokens, completion tokens, cost, latency.
        """
        start_time = time.perf_counter()

        # ── Separator makes each request easy to find in log files ──────────
        logger.info("=" * 70)
        logger.info(f"📨 NEW REQUEST  | Chatbot: {chatbot.name} ({chatbot.id})")
        logger.info(f"❓ QUESTION     | {user_message}")
        logger.info("=" * 70)

        # ── Tool-calling path (Skills) ──────────────────────────────────────
        # If the bot has capabilities enabled, run the agentic loop instead of
        # the plain RAG pipeline. RAG still happens — it's the knowledge_search
        # tool the model calls when it needs the knowledge base. Streaming is
        # not supported in the tool loop yet, so we fall through to it only for
        # non-streaming requests.
        if getattr(chatbot, "enabled_tools", None) and not stream:
            return await ChatbotService.generate_with_tools(
                chatbot, user_message, conversation_history, conversation=conversation
            )

        try:
            # Chatbot ↔ KnowledgeSource is now FK (one bot → many sources).
            # RAG retrieval spans every source attached to this bot.
            has_embeddings = await ChatbotService._check_embeddings_exist(chatbot)

            # ── No knowledge / no embeddings — plain LLM fallback ───────────
            if not has_embeddings:
                logger.info(f"[{chatbot.id}] No knowledge / no embeddings — using LLM-only mode.")
                return await ChatbotService._llm_only_response(
                    chatbot, user_message, conversation_history
                )

            # ── Embedding for query ──────────────────────────────────────────
            query_embedding = await ChatbotService._generate_query_embedding(user_message)
            if not query_embedding:
                return {"answer": "Failed to generate query embedding.", "sources": []}

            # ── Retrieve chunks across all of the bot's sources ─────────────
            chunks = await ChatbotService.retrieve_similar_chunks(
                query_embedding, chatbot, limit=5
            )
            logger.info(f"🔍 RETRIEVAL    | {len(chunks)} chunks retrieved from knowledge base")

            if chunks:
                for i, ch in enumerate(chunks, 1):
                    meta   = ch.get("metadata", {})
                    source = meta.get("url") or meta.get("filename") or meta.get("title", "unknown")
                    preview = ch["content"][:120].replace("\n", " ")
                    logger.info(f"   Chunk {i}: [{source}] {preview}...")
            else:
                return {
                    "answer": "I couldn't find relevant information in my knowledge base to answer that question.",
                    "sources": [],
                }

            # ── Build context & prompt ───────────────────────────────────────
            context = ChatbotService.format_context(chunks)
            context = ChatbotService.trim_context_to_token_limit(
                context, chatbot.model, ChatbotService.TOKEN_LIMIT
            )

            # Build final system prompt
            base_prompt = render_system_prompt(chatbot)
            if chatbot.system_instructions:
                formatted_system_prompt = f"{base_prompt}\n\nAdditional Instructions:\n{chatbot.system_instructions}"
            else:
                formatted_system_prompt = base_prompt
                
            messages = [
                {"role": "system", "content": formatted_system_prompt},
                {"role": "system", "content": f"Context from knowledge base:\n{context}"},
            ]
            if conversation_history:
                messages.extend(conversation_history[-6:])
            messages.append({"role": "user", "content": user_message})

            # ── Log prompt token estimate before sending ─────────────────────
            full_prompt_text = " ".join(m["content"] for m in messages)
            estimated_prompt_tokens = ChatbotService._token_count(full_prompt_text, chatbot.model)
            logger.info(f"📤 SENDING      | Model: {chatbot.model} | ~{estimated_prompt_tokens} estimated prompt tokens")

            # ── Call OpenAI ──────────────────────────────────────────────────
            if stream:
                return ChatbotService._stream_response(chatbot, messages, chunks)

            llm_start = time.perf_counter()

            @sync_to_async
            def _call_openai():
                return openai.chat.completions.create(
                    model=chatbot.model,
                    messages=messages,
                    temperature=chatbot.temperature,
                    max_tokens=800,
                )

            response = await _call_openai()
            llm_latency = time.perf_counter() - llm_start

            # ── Extract answer ───────────────────────────────────────────────
            answer  = response.choices[0].message.content
            sources = ChatbotService.extract_citations(chunks)

            # ── Token usage (exact, from OpenAI response) ────────────────────
            usage            = response.usage
            prompt_tokens    = usage.prompt_tokens
            completion_tokens = usage.completion_tokens
            total_tokens     = usage.total_tokens
            cost             = _estimate_cost(chatbot.model, prompt_tokens, completion_tokens)

            total_latency = time.perf_counter() - start_time

            # ── Structured cost/performance log ─────────────────────────────
            logger.info("-" * 70)
            logger.info(f"💬 ANSWER       | {answer[:300]}{'...' if len(answer) > 300 else ''}")
            logger.info("-" * 70)
            logger.info(f"📊 TOKEN USAGE  | Prompt: {prompt_tokens} | Completion: {completion_tokens} | Total: {total_tokens}")
            logger.info(
                f"💰 COST (USD)   | Input: ${cost['input_cost_usd']:.6f} | "
                f"Output: ${cost['output_cost_usd']:.6f} | "
                f"Total: ${cost['total_cost_usd']:.6f}"
            )
            logger.info(f"⏱  LATENCY      | LLM: {llm_latency:.2f}s | Total pipeline: {total_latency:.2f}s")
            logger.info(f"✅ DONE         | Chatbot: {chatbot.id} | Sources: {len(sources)}")
            logger.info("=" * 70)

            return {"answer": answer, "sources": sources}

        except Exception as e:
            total_latency = time.perf_counter() - start_time
            logger.exception(
                f"❌ RAG PIPELINE ERROR | Chatbot: {chatbot.id} | "
                f"After {total_latency:.2f}s | Error: {e}"
            )
            return {
                "answer": "Sorry, I encountered an internal error. Please try again.",
                "sources": [],
            }

    # -----------------------------------------------------
    # Streaming support
    # -----------------------------------------------------
    @staticmethod
    async def _stream_response(chatbot, messages: List[Dict], chunks: List[Dict]):
        """Return async generator for token streaming."""
        try:
            @sync_to_async
            def _call_openai_stream():
                return openai.chat.completions.create(
                    model=chatbot.model,
                    messages=messages,
                    stream=True,
                    temperature=chatbot.temperature,
                )

            stream = await _call_openai_stream()

            for event in stream:
                if hasattr(event.choices[0].delta, "content") and event.choices[0].delta.content:
                    yield event.choices[0].delta.content

        except Exception as e:
            logger.error(f"Streaming error for chatbot {chatbot.id}: {e}")
            yield f"[Error] {e}"

    # -----------------------------------------------------
    # ✅ Tool-calling loop (Skills / capabilities)
    # -----------------------------------------------------
    MAX_TOOL_ITERS = 4

    @staticmethod
    def _build_system_prompt(chatbot) -> str:
        """Shared system-prompt builder (name formatting + custom instructions)."""
        base_prompt = render_system_prompt(chatbot)
        if getattr(chatbot, "system_instructions", None):
            base_prompt += f"\n\nAdditional Instructions:\n{chatbot.system_instructions}"
        return base_prompt

    @staticmethod
    async def generate_with_tools(
        chatbot,
        user_message: str,
        conversation_history: Optional[List[Dict]] = None,
        conversation=None,
    ) -> Dict:
        """
        Agentic loop: expose the bot's enabled tools to the model, let it call
        them, feed results back, repeat until it produces a final answer or we
        hit MAX_TOOL_ITERS. RAG is the `search_knowledge_base` tool.
        """
        from apps.chatbots.tools import (
            ToolContext,
            get_tool_instances,
            build_openai_tools,
        )

        instances = get_tool_instances(
            getattr(chatbot, "enabled_tools", []) or [],
            getattr(chatbot, "tool_config", {}) or {},
        )

        # No usable tools resolved (e.g. all require config) — fall back to LLM.
        if not instances:
            return await ChatbotService._llm_only_response(
                chatbot, user_message, conversation_history
            )

        tools_schema = build_openai_tools(instances)
        ctx = ToolContext(
            chatbot=chatbot,
            user_message=user_message,
            conversation=conversation,
            conversation_history=conversation_history or [],
            tool_config=getattr(chatbot, "tool_config", {}) or {},
        )

        # ── Pre-retrieve knowledge-base context ─────────────────────────────
        # The tool loop alone can't be trusted to fetch context: a heavily
        # business-flavoured system prompt + a narrow tool description can
        # make the model decide retrieval isn't relevant for a given turn.
        # Injecting the top-k chunks up-front guarantees the LLM always has
        # the most relevant material in scope. The `search_knowledge_base`
        # tool remains available for explicit follow-up queries.
        preloaded_context = ""
        if await ChatbotService._check_embeddings_exist(chatbot):
            q_emb = await ChatbotService._generate_query_embedding(user_message)
            if q_emb:
                chunks = await ChatbotService.retrieve_similar_chunks(
                    q_emb, chatbot, limit=5,
                )
                if chunks:
                    ctx.sources.extend(ChatbotService.extract_citations(chunks))
                    ctx_str = ChatbotService.format_context(chunks)
                    preloaded_context = ChatbotService.trim_context_to_token_limit(
                        ctx_str, chatbot.model, ChatbotService.TOKEN_LIMIT,
                    )
                    logger.info(
                        f"🔍 PRELOAD      | {len(chunks)} chunks injected into tools-path context"
                    )

        messages: List[Dict] = [
            {"role": "system", "content": ChatbotService._build_system_prompt(chatbot)}
        ]
        if preloaded_context:
            messages.append({
                "role": "system",
                "content": f"Context from knowledge base:\n{preloaded_context}",
            })
        if conversation_history:
            messages.extend(conversation_history[-6:])
        messages.append({"role": "user", "content": user_message})

        logger.info(
            f"🛠  TOOLS        | {len(instances)} enabled: {list(instances.keys())}"
        )

        try:
            for iteration in range(ChatbotService.MAX_TOOL_ITERS):

                @sync_to_async
                def _call():
                    return openai.chat.completions.create(
                        model=chatbot.model,
                        messages=messages,
                        tools=tools_schema,
                        tool_choice="auto",
                        temperature=chatbot.temperature,
                        max_tokens=800,
                    )

                response = await _call()
                msg = response.choices[0].message

                # No tool calls -> final answer.
                if not getattr(msg, "tool_calls", None):
                    answer = msg.content or ""
                    logger.info(f"✅ DONE (tools) | iters={iteration} | sources={len(ctx.sources)}")
                    return {
                        "answer": answer,
                        "sources": ctx.sources,
                        "handoff": ctx.handoff,
                        "lead_id": str(ctx.lead.id) if ctx.lead else None,
                    }

                # Echo the assistant's tool-call turn back into the transcript.
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )

                # Execute each requested tool.
                for tc in msg.tool_calls:
                    fn_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}

                    tool = instances.get(fn_name)
                    if tool is None:
                        result = {"error": f"unknown_tool:{fn_name}"}
                    else:
                        logger.info(f"   → tool call: {fn_name}({args})")
                        try:
                            result = await tool.execute(args, ctx)
                        except Exception as e:
                            logger.exception(f"tool {fn_name} crashed: {e}")
                            result = {"error": "tool_execution_failed"}

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(result)[:6000],
                        }
                    )

            # Loop exhausted — ask the model to answer with what it has.
            messages.append(
                {
                    "role": "system",
                    "content": "Provide your best final answer now without calling more tools.",
                }
            )

            @sync_to_async
            def _final():
                return openai.chat.completions.create(
                    model=chatbot.model,
                    messages=messages,
                    temperature=chatbot.temperature,
                    max_tokens=800,
                )

            final = await _final()
            return {
                "answer": final.choices[0].message.content or "",
                "sources": ctx.sources,
                "handoff": ctx.handoff,
                "lead_id": str(ctx.lead.id) if ctx.lead else None,
            }

        except Exception as e:
            logger.exception(f"❌ TOOL LOOP ERROR | Chatbot: {chatbot.id} | {e}")
            return {
                "answer": "Sorry, I hit an internal error. Please try again.",
                "sources": [],
            }