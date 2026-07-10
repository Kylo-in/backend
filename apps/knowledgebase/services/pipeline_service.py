# apps/knowledgebase/services/pipeline_service.py
# Unified build pipeline: scrape → chunk → embed → save.
# Single progress 0–100; commits per page so the UI never sticks.

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Set, Tuple
from urllib.parse import urlparse

import httpx
import numpy as np
from bs4 import BeautifulSoup
from django.db import transaction

from apps.knowledgebase.models import (
    CrawledPage,
    Embedding,
    KnowledgeSource,
    WebsiteCrawl,
)
from apps.knowledgebase.services.embedding_service import EmbeddingService
from apps.core.ssrf import safe_async_client, assert_public_url_async, SSRFError

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (compatible; KyloBot/1.0; +https://kylo.in/bot) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Tunables.
#
# MAX_CONCURRENT_SCRAPES was 6, which combined with the Playwright SPA
# fallback (Chromium ~200MB resident) put the box into OOM territory
# during ingest — on a 4GB host that translates to Postgres being picked
# by the OOM killer, which is exactly the "database system is in recovery
# mode" crashes we were seeing mid-build. 3 keeps reasonable throughput
# while leaving headroom for Postgres + the embedding worker.
SCRAPE_TIMEOUT = 25.0
MAX_CONCURRENT_SCRAPES = 3
MIN_CONTENT_WORDS = 30
EMBED_BATCH = 20  # OpenAI calls happen in groups
SAVE_BATCH = 25   # DB writes happen in groups

# Playwright fallback for client-rendered SPAs. The Chromium runtime is the
# single biggest memory contributor during ingest, so it's a deliberate
# switch — but it must actually be reachable when an operator turns it on.
#
# Resolution order (evaluated at call time, not import time, so toggling the
# setting doesn't need a process restart and there's no import-order trap):
#   1. KYLO_ENABLE_PLAYWRIGHT env var, if set  → explicit override
#   2. else settings.USE_PLAYWRIGHT             → the operator-facing switch
#
# Previously this read ONLY the env var, so settings.USE_PLAYWRIGHT=True was a
# DEAD setting: SPA sites (which need rendering) silently failed every build
# with "No pages could be scraped successfully."
_TRUTHY = {"1", "true", "yes", "on"}


def playwright_enabled() -> bool:
    env = os.getenv("KYLO_ENABLE_PLAYWRIGHT")
    if env:
        return env.lower() in _TRUTHY
    from django.conf import settings as _dj
    return bool(getattr(_dj, "USE_PLAYWRIGHT", False))

# Cost ceilings — hard caps on how much one build can spend in OpenAI
# embedding calls. These are deliberately conservative defaults; ops can
# raise them via env once we have per-customer cost telemetry.
#
#   • MAX_URLS_PER_BUILD — absolute per-build safety backstop (cost ceiling).
#     This is NOT the user-facing limit: the real per-user cap is the plan's
#     max_pages_scraped, which is surfaced at discovery time and enforced in
#     ChatbotBuildView, and gates_service.page_limit_info folds THIS backstop
#     into the number shown to the user — so the pages a user selects always
#     equal the pages that get scraped (no silent trim below their selection).
#     Set to 10,000 to match the discovery ceiling; only unlimited-plan users
#     can reach it. Historically this was 300, which silently truncated large
#     selections and made the flow inaccurate.
#   • MAX_CHARS_PER_PAGE — caps the content text we feed into chunking
#     per page. A single 10MB HTML page (think auto-generated archive
#     listing) would otherwise produce thousands of chunks. 200k chars
#     is roughly 30k tokens — well above what any retrieval needs from
#     one page.
#   • MAX_CHUNKS_PER_BUILD — final safety net. If something slips past
#     the above two, this stops the embedding phase cold instead of
#     letting a runaway burn through OpenAI credits.
MAX_URLS_PER_BUILD     = int(os.getenv("KYLO_MAX_URLS_PER_BUILD",     "10000"))
MAX_CHARS_PER_PAGE     = int(os.getenv("KYLO_MAX_CHARS_PER_PAGE",     "200000"))
MAX_CHUNKS_PER_BUILD   = int(os.getenv("KYLO_MAX_CHUNKS_PER_BUILD",   "2000"))

# Canonical signal embedded in every over-the-KB-character-limit build-stop
# message. `core.views.JobStatusView` imports this to classify the failure as
# error_code="kb_character_limit" so the frontend can return the user to page
# selection. Defining it once (and building the message via the helper below)
# is what keeps the classifier from drifting — there's a test asserting it.
KB_LIMIT_STOP_SIGNAL = "Deselect some pages"


def kb_limit_stop_message(page_count: int, incoming_chars: int, headroom: int) -> str:
    """User-facing message for an over-the-character-limit build stop."""
    over = incoming_chars - headroom
    return (
        f"These {page_count} page(s) need ~{incoming_chars:,} characters, "
        f"but only ~{headroom:,} characters are left in your knowledge base "
        f"— about {over:,} over. {KB_LIMIT_STOP_SIGNAL} or upgrade, then "
        "build again."
    )


@dataclass
class PageResult:
    url: str
    title: str
    content: str
    word_count: int
    success: bool
    error: str = ""
    is_spa: bool = False


# ----------------------------------------------------------------------
# SCRAPING (hybrid)
# ----------------------------------------------------------------------
class HybridScraper:
    """
    httpx-first scraper. Falls back to Playwright only when the HTML
    looks like an unrendered SPA shell (root element exists but empty body).
    """

    def __init__(self):
        self._playwright = None
        self._browser = None

    async def __aenter__(self):
        self._client = safe_async_client(
            timeout=SCRAPE_TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        return self

    async def __aexit__(self, *exc):
        await self._client.aclose()
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass

    # --------------------------------------------------------------
    async def scrape(self, url: str) -> PageResult:
        # SSRF guard before either the httpx or the Playwright path runs.
        # (the httpx client also re-checks every redirect hop at the transport.)
        try:
            await assert_public_url_async(url)
        except SSRFError as exc:
            logger.warning("Blocked SSRF scrape target %s: %s", url, exc)
            return PageResult(url, "", "", 0, False, f"Blocked URL: {exc}")

        try:
            text, html = await self._fetch_static(url)
        except Exception as exc:
            return PageResult(url, "", "", 0, False, str(exc))

        if not html:
            return PageResult(url, "", "", 0, False, "Empty response")

        title, content = self._extract(html, url)
        word_count = len(content.split()) if content else 0

        # SPA heuristic: <div id="root|app|__next"> exists but body has no text
        is_spa = self._looks_like_spa(html) and word_count < MIN_CONTENT_WORDS

        if is_spa:
            logger.info("Falling back to Playwright for SPA: %s", url)
            playwright_html = await self._fetch_dynamic(url)
            if playwright_html:
                title, content = self._extract(playwright_html, url)
                word_count = len(content.split()) if content else 0

        ok = word_count >= MIN_CONTENT_WORDS
        return PageResult(
            url=url,
            title=title or self._title_from_url(url),
            content=content,
            word_count=word_count,
            success=ok,
            error="" if ok else f"Only {word_count} words extracted",
            is_spa=is_spa,
        )

    # --------------------------------------------------------------
    async def _fetch_static(self, url: str) -> Tuple[str, str]:
        resp = await self._client.get(url)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        return resp.text, resp.text  # (text, html) — same here

    async def _fetch_dynamic(self, url: str) -> Optional[str]:
        # Gated behind settings.USE_PLAYWRIGHT (env KYLO_ENABLE_PLAYWRIGHT
        # overrides). The Chromium runtime is the most memory-intensive piece
        # of the ingest pipeline, so it's kept behind a switch — but when an
        # operator turns it on, it must actually run. The static-HTML scrape
        # still handles server-rendered sites; this path is what rescues SPAs.
        if not playwright_enabled():
            logger.info("Playwright disabled (USE_PLAYWRIGHT off); skipping SPA scrape for %s", url)
            return None
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.warning("Playwright not installed; skipping SPA fallback for %s", url)
            return None

        try:
            if self._playwright is None:
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(headless=True)

            ctx = await self._browser.new_context(user_agent=USER_AGENT)
            page = await ctx.new_page()
            try:
                await page.goto(url, wait_until="networkidle", timeout=SCRAPE_TIMEOUT * 1000)
                # Block redirect-to-internal that Playwright followed on its own.
                await assert_public_url_async(page.url)
                await page.wait_for_timeout(1500)
                html = await page.content()
                return html
            finally:
                await page.close()
                await ctx.close()
        except Exception as exc:
            logger.warning("Playwright scrape failed for %s: %s", url, exc)
            return None

    # --------------------------------------------------------------
    @staticmethod
    def _looks_like_spa(html: str) -> bool:
        return bool(
            re.search(r'<div\s+id=["\'](root|app|__next|__nuxt)["\']', html, re.I)
        )

    @staticmethod
    def _extract(html: str, url: str) -> Tuple[str, str]:
        """Return (title, clean_text). Strips boilerplate."""
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            return "", ""

        title = ""
        if soup.title and soup.title.string:
            title = soup.title.string.strip()
        if not title:
            h1 = soup.find("h1")
            if h1:
                title = h1.get_text(strip=True)

        # Remove boilerplate elements
        for tag in soup.find_all(
            ["script", "style", "nav", "header", "footer", "aside",
             "iframe", "noscript", "svg", "form"]
        ):
            tag.decompose()

        # Pick main content container if available
        main = (
            soup.find("main")
            or soup.find("article")
            or soup.find(attrs={"role": "main"})
            or soup.find(id=re.compile("content|main", re.I))
            or soup.body
            or soup
        )

        # Collect text blocks with structural context preserved.
        # Headings get a prefix so they survive chunking.
        blocks: List[str] = []
        for el in main.find_all(["h1", "h2", "h3", "h4", "p", "li", "td", "blockquote"]):
            text = el.get_text(separator=" ", strip=True)
            if not text or len(text) < 3:
                continue
            tag = el.name
            if tag.startswith("h"):
                blocks.append(f"\n## {text}\n")
            else:
                blocks.append(text)

        content = "\n\n".join(blocks)
        content = re.sub(r"\n{3,}", "\n\n", content).strip()
        return title, content

    @staticmethod
    def _title_from_url(url: str) -> str:
        p = urlparse(url).path.strip("/")
        return p.replace("-", " ").replace("_", " ").title() if p else urlparse(url).netloc


# ----------------------------------------------------------------------
# CHUNKING — heading-aware, with context preservation
# ----------------------------------------------------------------------
CHUNK_TARGET = 900    # chars
CHUNK_OVERLAP = 150
CHUNK_MAX = 1200


def chunk_with_context(content: str, page_title: str, page_url: str) -> List[str]:
    """
    Split into ~900-char chunks at paragraph boundaries, never breaking
    mid-sentence. Each chunk is prefixed with page + section heading so
    retrieval has context even on isolated chunks.
    """
    if not content or not content.strip():
        return []

    paragraphs = [p.strip() for p in content.split("\n\n") if p.strip()]
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
    current_heading = ""

    def flush():
        if not current:
            return
        body = "\n\n".join(current).strip()
        if not body:
            return
        header_bits = [f"[Page: {page_title}]"]
        if current_heading:
            header_bits.append(f"[Section: {current_heading}]")
        prefix = " ".join(header_bits)
        chunks.append(f"{prefix}\n{body}")

    for para in paragraphs:
        # Track current heading so it carries forward into the chunk prefix.
        if para.startswith("## "):
            current_heading = para[3:].strip().split("\n")[0]
            continue

        if current_len + len(para) > CHUNK_TARGET and current:
            flush()
            # Carry overlap
            overlap_text = "\n\n".join(current)[-CHUNK_OVERLAP:]
            current = [overlap_text] if overlap_text.strip() else []
            current_len = len(overlap_text)

        # Hard cap on a single paragraph
        if len(para) > CHUNK_MAX:
            # Split monster paragraphs on sentence boundary
            sentences = re.split(r"(?<=[.!?])\s+", para)
            for sent in sentences:
                if current_len + len(sent) > CHUNK_TARGET and current:
                    flush()
                    current = []
                    current_len = 0
                current.append(sent)
                current_len += len(sent) + 1
        else:
            current.append(para)
            current_len += len(para) + 2

    flush()
    return chunks


# ----------------------------------------------------------------------
# PIPELINE
# ----------------------------------------------------------------------
class BuildPipeline:
    """
    Orchestrates the full build for a KnowledgeSource:
      scrape(selected_urls) → chunk → embed → save.

    Calls `progress_cb(percent, message)` after each meaningful step so
    the UI always shows movement.
    """

    def __init__(
        self,
        knowledge_source: KnowledgeSource,
        urls: List[str],
        job_id: str,
        progress_cb: Optional[Callable[[int, str], "asyncio.Future"]] = None,
    ):
        self.ks = knowledge_source
        # Dedupe + cap. The MAX_URLS_PER_BUILD ceiling protects us from
        # a discovery that returned thousands of URLs being built in one
        # go — without it, a single "Build all" click on a large site
        # could rack up hundreds of dollars in embedding charges. The
        # crawler-side max_pages is a separate, looser cap; this is the
        # final server-enforced backstop.
        deduped = list(dict.fromkeys(urls))
        if len(deduped) > MAX_URLS_PER_BUILD:
            logger.warning(
                "[Build:%s] Capping URL list %d → %d (MAX_URLS_PER_BUILD)",
                job_id, len(deduped), MAX_URLS_PER_BUILD,
            )
            deduped = deduped[:MAX_URLS_PER_BUILD]
        self.urls = deduped
        self.job_id = job_id
        self._cb = progress_cb or (lambda p, m: asyncio.sleep(0))

    async def _progress(self, percent: int, message: str):
        try:
            await self._cb(percent, message)
        except Exception:
            logger.exception("progress callback failed")

    # --------------------------------------------------------------
    async def run(self) -> dict:
        if not self.urls:
            raise ValueError("No URLs selected to build from.")

        logger.info("[Build:%s] Starting pipeline for %d URLs", self.job_id, len(self.urls))
        await self._progress(2, f"Starting build of {len(self.urls)} pages...")

        # PHASE 1 — Scrape (0 → 50%)
        pages = await self._scrape_all()

        successful = [p for p in pages if p.success]
        failed = [p for p in pages if not p.success]
        logger.info("[Build:%s] Scrape done: %d ok / %d failed",
                    self.job_id, len(successful), len(failed))

        if not successful:
            # Distinguish "this site is a JavaScript app we couldn't render"
            # from a generic scrape failure — the fix is completely different
            # (enable Playwright vs. check the URL). If every failure was an
            # SPA page and the renderer is off, say so explicitly.
            if failed and all(getattr(p, "is_spa", False) for p in failed):
                if not playwright_enabled():
                    raise RuntimeError(
                        "This site is JavaScript-rendered (a single-page app), so its "
                        "pages have no readable text in the raw HTML. Enable rendering "
                        "by setting USE_PLAYWRIGHT=True (and installing the Chromium "
                        "runtime: `playwright install chromium`) on the worker, then "
                        "re-run the build."
                    )
                raise RuntimeError(
                    "This site is JavaScript-rendered and could not be rendered even "
                    "with Playwright. The Chromium runtime may be missing — run "
                    "`playwright install chromium` on the worker — or the pages return "
                    "no content."
                )
            raise RuntimeError("No pages could be scraped successfully.")

        await self._progress(52, f"Scraped {len(successful)} pages, chunking...")

        # Cap per-page content before chunking. A pathological 10MB HTML
        # page would otherwise produce thousands of chunks, each one a
        # paid embedding call. 200k chars (~30k tokens) is well above
        # what any retrieval pipeline can usefully consume from one
        # page. Truncating loses long-tail content but prevents cost
        # runaway from a single mis-detected page.
        for p in successful:
            if p.content and len(p.content) > MAX_CHARS_PER_PAGE:
                logger.warning(
                    "[Build:%s] Truncating page %s from %d to %d chars",
                    self.job_id, p.url, len(p.content), MAX_CHARS_PER_PAGE,
                )
                p.content = p.content[:MAX_CHARS_PER_PAGE]

        # NOTE: scraped pages are deliberately NOT persisted yet. We chunk and
        # run the character-budget gate first (below), and only write rows once
        # the build is known to fit. "Weigh before packing" — a rejected build
        # leaves nothing in the DB to clean up.

        # PHASE 2 — Chunk (50 → 55%)
        all_chunks: List[dict] = []
        for page in successful:
            for idx, chunk in enumerate(chunk_with_context(page.content, page.title, page.url)):
                all_chunks.append({
                    "content": chunk,
                    "chunk_index": idx,
                    "page_url": page.url,
                    "page_title": page.title,
                })

        if not all_chunks:
            raise RuntimeError("Scraped pages produced no chunks.")

        # Final cost backstop. If the per-URL and per-page caps somehow
        # both leaked, this stops the embedding phase cold instead of
        # billing OpenAI for runaway chunks. Logs the overflow so we
        # can investigate the leak without losing customer trust.
        if len(all_chunks) > MAX_CHUNKS_PER_BUILD:
            logger.warning(
                "[Build:%s] Chunk count %d exceeds MAX_CHUNKS_PER_BUILD=%d; truncating",
                self.job_id, len(all_chunks), MAX_CHUNKS_PER_BUILD,
            )
            all_chunks = all_chunks[:MAX_CHUNKS_PER_BUILD]

        logger.info("[Build:%s] Produced %d chunks", self.job_id, len(all_chunks))

        # KB-character cap — HARD, all-or-nothing gate. No "index what fits":
        # if the selection doesn't fit, we stop and tell the user.
        #
        # We now know the EXACT character cost of the selection — the real
        # chunk content we're about to embed, measured AFTER scraping, not a
        # per-page estimate. We check BEFORE persisting any page or paying for
        # a single embedding, so a rejected build leaves nothing in the DB to
        # clean up, and a re-crawl that overflows never touches the source's
        # previously-indexed (still-live) content.
        from apps.billing.services.gates_service import kb_characters_headroom
        from asgiref.sync import sync_to_async

        # exclude_source=self.ks.id: a rebuild replaces THIS source's own
        # embeddings, so they mustn't count against it.
        #
        # NOTE: access `self.ks.user` INSIDE the sync_to_async body. Passing it
        # as a positional arg evaluates the lazy FK in this async context and
        # trips "You cannot call this from an async context" (SynchronousOnly-
        # Operation). Same guard the document/text pipelines use.
        @sync_to_async
        def _compute_headroom():
            return kb_characters_headroom(self.ks.user, exclude_source=self.ks.id)

        headroom = await _compute_headroom()
        incoming_chars = sum(len(c.get("content") or "") for c in all_chunks)
        if headroom is not None and incoming_chars > headroom:
            from django.core.exceptions import PermissionDenied
            over = incoming_chars - headroom
            page_count = len({c["page_url"] for c in all_chunks})
            logger.info(
                "[Build:%s] KB cap stop: selection needs %d chars, headroom %d "
                "(%d over) — refusing build, no pages/embeddings written",
                self.job_id, incoming_chars, headroom, over,
            )
            # Message carries KB_LIMIT_STOP_SIGNAL → core.views classifies it as
            # error_code="kb_character_limit" → frontend returns to selection.
            raise PermissionDenied(
                kb_limit_stop_message(page_count, incoming_chars, headroom)
            )
        skipped_budget = 0  # retained for the return contract; no silent trim now.

        # The whole selection fits — persist the pages, then embed. _save_pages
        # is authoritative (drops any stale rows for this crawl).
        await self._save_pages(successful)

        await self._progress(55, f"Embedding {len(all_chunks)} chunks...")

        # PHASE 3 — Embed (55 → 90%)
        embedded = await self._embed_all(all_chunks)

        # PHASE 4 — Save (90 → 100%)
        await self._save_embeddings(embedded)

        done_msg = f"Built {len(successful)} pages, {len(embedded)} chunks."
        if skipped_budget:
            done_msg += (
                f" {skipped_budget} page(s) skipped — knowledge-base "
                "character limit reached."
            )
        await self._progress(100, done_msg)
        return {
            "pages_total": len(self.urls),
            "pages_successful": len(successful),
            "pages_failed": len(failed),
            "pages_skipped_budget": skipped_budget,
            "chunks": len(embedded),
        }

    # --------------------------------------------------------------
    # PHASE 1 — SCRAPE
    # --------------------------------------------------------------
    async def _scrape_all(self) -> List[PageResult]:
        sem = asyncio.Semaphore(MAX_CONCURRENT_SCRAPES)
        results: List[PageResult] = []
        done_count = 0
        total = len(self.urls)

        async with HybridScraper() as scraper:
            async def one(u: str):
                nonlocal done_count
                async with sem:
                    result = await scraper.scrape(u)
                done_count += 1
                # 0 → 50% across the scrape phase
                percent = int((done_count / total) * 50)
                await self._progress(
                    max(2, percent),
                    f"Scraped {done_count}/{total}: {self._short(u)}",
                )
                return result

            results = await asyncio.gather(
                *[one(u) for u in self.urls], return_exceptions=False
            )
        return results

    # --------------------------------------------------------------
    # PERSIST scraped pages
    # --------------------------------------------------------------
    async def _save_pages(self, pages: List[PageResult]):
        from asgiref.sync import sync_to_async

        @sync_to_async
        def _save():
            with transaction.atomic():
                crawl, _ = WebsiteCrawl.objects.get_or_create(
                    knowledge_source=self.ks,
                    defaults={
                        "base_url": self.urls[0] if self.urls else "",
                        "status": WebsiteCrawl.STATUS_COMPLETED,
                        "pages_found": len(pages),
                    },
                )
                # Refresh counts
                crawl.status = WebsiteCrawl.STATUS_COMPLETED
                crawl.pages_found = len(pages)
                crawl.pages_crawled = sum(1 for p in pages if p.success)
                crawl.pages_failed = sum(1 for p in pages if not p.success)
                crawl.save(update_fields=[
                    "status", "pages_found", "pages_crawled", "pages_failed",
                ])

                for p in pages:
                    CrawledPage.objects.update_or_create(
                        crawl=crawl,
                        url=p.url[:2000],
                        defaults={
                            "title": (p.title or "")[:500],
                            "content_text": p.content or "",
                            "content_html": "",
                            "word_count": p.word_count,
                            "status": (
                                CrawledPage.STATUS_SUCCESS if p.success
                                else CrawledPage.STATUS_FAILED
                            ),
                            "is_embedded": False,
                        },
                    )

                # Authoritative write: these `pages` ARE the source's pages now.
                # Drop any leftover rows (un-built discovery placeholders, or
                # pages dropped by the "keep what fits" character trim) so the
                # source only ever lists what's actually indexed — no orphans.
                keep_urls = {p.url[:2000] for p in pages}
                CrawledPage.objects.filter(crawl=crawl).exclude(
                    url__in=keep_urls
                ).delete()
        await _save()

    # --------------------------------------------------------------
    # PHASE 3 — EMBED
    # --------------------------------------------------------------
    async def _embed_all(self, chunks: List[dict]) -> List[dict]:
        embedded: List[dict] = []
        total = len(chunks)
        done = 0
        for i in range(0, total, EMBED_BATCH):
            slice_ = chunks[i:i + EMBED_BATCH]
            texts = [c["content"] for c in slice_]
            vectors = await EmbeddingService.generate_embeddings_batch(texts)

            for c, v in zip(slice_, vectors):
                if v is None:
                    continue
                embedded.append({**c, "vector": v})

            done = min(i + EMBED_BATCH, total)
            # Map 55 → 90
            percent = 55 + int((done / total) * 35)
            await self._progress(percent, f"Embedded {done}/{total} chunks")

        if not embedded:
            raise RuntimeError("All embedding calls failed.")
        return embedded

    # --------------------------------------------------------------
    # PHASE 4 — SAVE EMBEDDINGS
    # --------------------------------------------------------------
    async def _save_embeddings(self, embedded: List[dict]):
        from asgiref.sync import sync_to_async

        # Idempotency guard. Celery tasks can re-execute on worker death,
        # network blip, or soft-timeout. Without this delete-then-insert,
        # a retry would call OpenAI a second time AND insert a duplicate
        # set of embeddings into the vector table — doubling cost and
        # doubling retrieval noise. Scoping the delete to (ks, job_id)
        # means concurrent re-runs for the same job clean up after each
        # other, while previous jobs' embeddings (different job_id) are
        # untouched.
        @sync_to_async
        def _purge_prior_attempts():
            qs = Embedding.objects.filter(
                knowledge_source_id=self.ks.id,
                metadata__job_id=str(self.job_id),
            )
            n = qs.count()
            if n:
                qs.delete()
                logger.warning(
                    "[Build:%s] Purged %d embeddings from a previous attempt of this job",
                    self.job_id, n,
                )

        await _purge_prior_attempts()

        # Authoritative KB-cap re-check UNDER a per-user Subscription lock,
        # against post-commit totals. The build's hard gate (see run()) already
        # confirmed the selection fits, but that was before this point; this
        # second pass catches the race where ANOTHER of the user's ingestions
        # committed in the meantime and ate the headroom (H4). All-or-nothing,
        # to match the build gate: if it no longer fits we RAISE (the failure
        # handler rolls back the pages saved this run) rather than silently
        # indexing a subset.
        #
        # Limitation, stated plainly: the website save is async + batched with
        # a retry/backoff loop, so the row lock can't be held across the whole
        # insert (it would span `await`s). We take the DECISION under the lock
        # against committed totals here, then write. The document/text
        # pipelines — single-batch — hold the lock across the insert for an
        # exact-boundary guarantee.
        @sync_to_async
        def _enforce_cap(items):
            from apps.billing.services.gates_service import (
                lock_subscription, kb_characters_headroom,
            )
            from django.core.exceptions import PermissionDenied
            with transaction.atomic():
                lock_subscription(self.ks.user)  # serialise this user's ingests
                headroom = kb_characters_headroom(
                    self.ks.user, exclude_source=self.ks.id,
                )
            if headroom is None:
                return  # unlimited plan
            incoming = sum(len(c.get("content") or "") for c in items)
            if incoming > headroom:
                over = incoming - headroom
                raise PermissionDenied(
                    f"Your knowledge base filled up while this crawl was "
                    f"running — this build needs ~{incoming:,} characters but "
                    f"only ~{headroom:,} are left (about {over:,} over). "
                    "Deselect some pages or upgrade, then build again."
                )

        await _enforce_cap(embedded)

        # Resolve page lookup map (url → page id) once
        @sync_to_async
        def _page_map():
            crawl = WebsiteCrawl.objects.get(knowledge_source=self.ks)
            return {p.url: p.id for p in crawl.pages.all()}

        url_to_page = await _page_map()

        @sync_to_async
        def _save_batch(batch):
            t0 = time.time()
            objs = []
            page_ids: Set = set()
            for c in batch:
                page_id = url_to_page.get(c["page_url"])
                objs.append(
                    Embedding(
                        knowledge_source_id=self.ks.id,
                        page_id=page_id,
                        content=c["content"],
                        chunk_index=c["chunk_index"],
                        embedding_vector=np.asarray(c["vector"], dtype=np.float32),
                        metadata={
                            "url": c["page_url"],
                            "title": c["page_title"],
                            "type": "website",
                            "job_id": str(self.job_id),
                        },
                    )
                )
                if page_id:
                    page_ids.add(page_id)

            with transaction.atomic():
                Embedding.objects.bulk_create(objs, batch_size=SAVE_BATCH)
                if page_ids:
                    CrawledPage.objects.filter(id__in=page_ids).update(is_embedded=True)
            logger.info("[Build:%s] Saved %d embeddings in %.2fs",
                        self.job_id, len(objs), time.time() - t0)
            return len(objs)

        # Save embeddings with transient-DB retry. Up to this point the
        # build has already paid the OpenAI bill for every chunk — losing
        # them to a 30-second Postgres recovery window is the worst
        # outcome: cost incurred, no result, user re-runs and pays again.
        # We retry the save batch on OperationalError with exponential
        # backoff so a short crash-and-recover cycle doesn't kill a
        # build that's 90% complete. The job_id-scoped purge at the top
        # of this function makes retries idempotent — a successful
        # second attempt overwrites the first attempt's rows cleanly.
        from django.db.utils import OperationalError
        SAVE_RETRY_ATTEMPTS = 5
        SAVE_RETRY_BACKOFF  = (5, 10, 20, 40, 60)  # seconds; total ~135s

        total = len(embedded)
        saved = 0
        for i in range(0, total, SAVE_BATCH):
            batch = embedded[i:i + SAVE_BATCH]
            last_err: Optional[Exception] = None
            for attempt in range(SAVE_RETRY_ATTEMPTS):
                try:
                    created = await asyncio.wait_for(_save_batch(batch), timeout=60.0)
                    break
                except asyncio.TimeoutError:
                    raise RuntimeError(f"DB save timed out on batch starting at {i}")
                except OperationalError as exc:
                    # The signature error message for "Postgres is
                    # rebooting" is the same recovery-mode trace we've
                    # been chasing. Retry instead of failing the build
                    # so we don't lose the work behind these embeddings.
                    last_err = exc
                    delay = SAVE_RETRY_BACKOFF[min(attempt, len(SAVE_RETRY_BACKOFF) - 1)]
                    logger.warning(
                        "[Build:%s] Save batch %d hit OperationalError (attempt %d/%d): %s — retrying in %ds",
                        self.job_id, i, attempt + 1, SAVE_RETRY_ATTEMPTS, exc, delay,
                    )
                    await self._progress(
                        90 + int((saved / total) * 9),
                        f"Database is recovering — will retry in {delay}s",
                    )
                    await asyncio.sleep(delay)
            else:
                # All retries exhausted. Re-raise the last OperationalError
                # so the task fails clearly. The job_id-scoped purge means
                # the user can simply re-crawl without quota leakage; the
                # second run's first save will clean up this run's partial.
                raise RuntimeError(
                    f"DB save failed after {SAVE_RETRY_ATTEMPTS} attempts on "
                    f"batch starting at {i}: {last_err}"
                )

            saved += created
            # 90 → 99
            percent = 90 + int((saved / total) * 9)
            await self._progress(percent, f"Saved {saved}/{total} chunks to DB")

    # --------------------------------------------------------------
    @staticmethod
    def _short(url: str) -> str:
        try:
            p = urlparse(url)
            path = p.path or "/"
            return path[:40]
        except Exception:
            return url[:40]
