# apps/knowledgebase/services/discovery_service.py
# Sitemap-first URL discovery for chatbot knowledge bases.
"""
Discovery flow:
  1. Fetch robots.txt → look for `Sitemap:` directives.
  2. Try /sitemap.xml and /sitemap_index.xml at the root.
  3. Expand sitemap-index files recursively.
  4. Fall back to a small same-domain link crawl from the root page.

Returns a list of dicts: {url, is_junk, reason}.
Junk classification is heuristic-only — the user can override in the UI.
"""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from typing import Iterable, List, Optional, Set
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from apps.core.ssrf import safe_async_client, assert_public_url_async, SSRFError

logger = logging.getLogger(__name__)


# URL path fragments that almost never contain useful answers.
JUNK_PATTERNS = (
    "/login", "/signin", "/sign-in", "/log-in",
    "/signup", "/sign-up", "/register",
    "/logout", "/sign-out",
    "/contact", "/contact-us",
    "/privacy", "/privacy-policy",
    "/terms", "/tos", "/terms-of-service",
    "/cookie", "/cookies",
    "/legal",
    "/cart", "/checkout",
    "/wp-admin", "/wp-login",
    "/.well-known", "/cdn-cgi",
    "/robots.txt", "/sitemap",
)

# File extensions we never want.
JUNK_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
    ".css", ".js", ".woff", ".woff2", ".ttf", ".eot",
    ".pdf", ".zip", ".tar", ".gz", ".mp4", ".mp3", ".webm",
    ".xml", ".rss",
)

USER_AGENT = (
    "Mozilla/5.0 (compatible; KyloBot/1.0; +https://kylo.in/bot) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def classify(url: str) -> tuple[bool, str]:
    """Return (is_junk, reason). Heuristic only."""
    lower = url.lower()
    path = urlparse(lower).path

    for ext in JUNK_EXTENSIONS:
        if path.endswith(ext):
            return True, f"asset ({ext})"

    for pattern in JUNK_PATTERNS:
        if pattern in path:
            return True, f"matches {pattern}"

    return False, ""


def _normalize(url: str) -> str:
    """Strip fragment + trailing slash for dedup."""
    p = urlparse(url)
    path = (p.path or "/").rstrip("/") or "/"
    norm = f"{p.scheme}://{p.netloc.lower()}{path}"
    if p.query:
        norm = f"{norm}?{p.query}"
    return norm


def _same_host(a: str, b: str) -> bool:
    # Uses canonical_host (a real "www." prefix strip). The old
    # `.lstrip("www.")` stripped a CHARACTER SET, mangling hosts such as
    # "web.example.com" -> "eb.example.com" and "w3.org" -> "3.org", which
    # silently dropped legitimate same-host pages during discovery.
    from apps.knowledgebase.identity import canonical_host
    return canonical_host(urlparse(a).hostname or "") == canonical_host(urlparse(b).hostname or "")


def _registrable_domain(host: str) -> str:
    """Best-effort eTLD+1 so subdomains of the same site match.

    Handles the common two-part public suffixes (co.uk, com.au, …). This is a
    heuristic — not the full Public Suffix List — but covers the vast majority
    of real customer domains without pulling in an extra dependency.
    """
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    two_part_tlds = {
        "co.uk", "org.uk", "gov.uk", "ac.uk", "me.uk",
        "com.au", "net.au", "org.au", "co.nz", "co.in",
        "co.jp", "com.br", "co.za", "com.sg", "com.mx",
    }
    if ".".join(parts[-2:]) in two_part_tlds:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _same_domain(a: str, b: str) -> bool:
    """True if a and b share a registrable domain (subdomains included).

    Unlike `_same_host` (exact host match), this keeps blog./docs./help./
    support. subdomains — a frequent home for the very pages users complain go
    missing — while still dropping genuinely unrelated cross-domain entries.
    """
    ra = _registrable_domain(urlparse(a).hostname or "")
    rb = _registrable_domain(urlparse(b).hostname or "")
    return bool(ra) and ra == rb


async def _get_with_retry(client: "httpx.AsyncClient", url: str, retries: int = 1):
    """GET with a single retry on transient failure so a flaky fetch doesn't
    permanently drop a sitemap (and every URL inside it)."""
    last_exc = None
    for attempt in range(retries + 1):
        try:
            return await client.get(url)
        except Exception as exc:  # noqa: BLE001 — retry any transport error once
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(0.5)
    raise last_exc


class DiscoveryService:
    """Discovers indexable URLs for a website. Cap to `max_urls` results."""

    def __init__(self, base_url: str, max_urls: int = 200, timeout: float = 15.0):
        if not base_url.startswith(("http://", "https://")):
            base_url = f"https://{base_url}"
        self.base_url = base_url.rstrip("/")
        self.parsed = urlparse(self.base_url)
        self.root = f"{self.parsed.scheme}://{self.parsed.netloc}"
        self.max_urls = max_urls
        self.timeout = timeout

    # ------------------------------------------------------------------
    # PUBLIC API
    # ------------------------------------------------------------------
    async def discover(self) -> List[dict]:
        """
        Return a list of {url, is_junk, reason} dicts.
        Strategy: robots.txt sitemaps → /sitemap.xml → /sitemap_index.xml → crawl fallback.
        """
        logger.info("[Discovery] ===== Starting discovery for %s =====", self.base_url)
        async with safe_async_client(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            urls: Set[str] = set()

            # 1. robots.txt
            sitemap_urls = await self._sitemaps_from_robots(client)

            # 2. Common defaults
            for candidate in ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml"):
                sitemap_urls.append(urljoin(self.root, candidate))

            # Dedup
            sitemap_urls = list(dict.fromkeys(sitemap_urls))

            logger.info("[Discovery] Sitemap candidates: %s", sitemap_urls)
            for sm in sitemap_urls:
                if len(urls) >= self.max_urls:
                    break
                try:
                    fetched = await self._expand_sitemap(client, sm)
                    if fetched:
                        logger.info("[Discovery] Sitemap %s yielded %d urls", sm, len(fetched))
                    urls.update(fetched)
                except Exception as exc:
                    logger.debug("[Discovery] sitemap %s failed: %s", sm, exc)

            # Filter to the same registrable domain — this keeps subdomains
            # (blog./docs./help./support.) which are common knowledge homes,
            # while still dropping unrelated cross-domain sitemap entries.
            urls = {u for u in urls if _same_domain(u, self.base_url)}

            # 3. Fallback / augmentation: shallow same-domain crawl + SPA tricks.
            # Run this even when a sitemap WAS found (as long as we still have
            # budget) — sitemaps are frequently stale or partial, so unioning a
            # bounded crawl catches pages the sitemap omits. _crawl_fallback only
            # pays the heavy SPA/Playwright cost when the root looks like an
            # empty SPA shell, so it stays cheap for ordinary sites.
            if len(urls) < self.max_urls:
                if len(urls) <= 1:
                    logger.info(
                        "[Discovery] No usable sitemap for %s (got %d) — "
                        "falling back to crawl/SPA mode", self.base_url, len(urls),
                    )
                try:
                    urls.update(await self._crawl_fallback(client))
                except Exception as exc:
                    logger.warning("[Discovery] Crawl fallback failed for %s: %s", self.base_url, exc)

            # Always include the root itself
            urls.add(_normalize(self.base_url))

        # Filter to the same registrable domain, then order by importance so a
        # cap trims low-value deep pages rather than whatever sorts first
        # alphabetically. Depth = number of non-empty path segments, so the
        # home page and top-level sections rank first.
        same_site = [u for u in urls if _same_domain(u, self.base_url)]

        def _depth(u: str) -> int:
            return len([seg for seg in urlparse(u).path.split("/") if seg])

        same_site.sort(key=lambda u: (_depth(u), len(u), u))
        capped = same_site[: self.max_urls]

        results = []
        for u in capped:
            is_junk, reason = classify(u)
            results.append({"url": u, "is_junk": is_junk, "reason": reason})

        # Sort: useful URLs first, junk last (UI still shows all)
        results.sort(key=lambda r: (r["is_junk"], r["url"]))
        logger.info(
            "[Discovery] ===== DONE: %d urls (%d flagged junk) for %s =====",
            len(results), sum(1 for r in results if r["is_junk"]), self.base_url,
        )
        return results

    # ------------------------------------------------------------------
    # INTERNAL
    # ------------------------------------------------------------------
    async def _sitemaps_from_robots(self, client: httpx.AsyncClient) -> List[str]:
        try:
            resp = await _get_with_retry(client, urljoin(self.root, "/robots.txt"))
            if resp.status_code != 200:
                return []
            sitemaps = []
            for line in resp.text.splitlines():
                line = line.strip()
                if line.lower().startswith("sitemap:"):
                    sitemaps.append(line.split(":", 1)[1].strip())
            return sitemaps
        except Exception:
            return []

    async def _expand_sitemap(self, client: httpx.AsyncClient, sitemap_url: str) -> Set[str]:
        """Fetch a sitemap; expand sitemap-index files recursively (one level)."""
        urls: Set[str] = set()
        try:
            resp = await _get_with_retry(client, sitemap_url)
            if resp.status_code != 200 or not resp.text.strip():
                return urls

            root = self._parse_xml(resp.text)
            if root is None:
                return urls

            tag = root.tag.split("}")[-1]  # strip namespace

            if tag == "sitemapindex":
                # Recurse one level: collect every child <loc>
                child_sitemaps = [
                    el.text.strip()
                    for el in root.iter()
                    if el.tag.split("}")[-1] == "loc" and el.text
                ]
                # Cap child-sitemap expansion. Raised 25 → 200 so large,
                # sharded sitemaps (news / e-commerce) don't lose most of their
                # URLs; the overall list is still bounded by max_urls.
                child_sitemaps = child_sitemaps[:200]
                results = await asyncio.gather(
                    *[self._expand_sitemap(client, sm) for sm in child_sitemaps],
                    return_exceptions=True,
                )
                for r in results:
                    if isinstance(r, set):
                        urls.update(r)
            elif tag == "urlset":
                for el in root.iter():
                    if el.tag.split("}")[-1] == "loc" and el.text:
                        urls.add(_normalize(el.text.strip()))
                        if len(urls) >= self.max_urls:
                            break
        except Exception as exc:
            logger.debug("Sitemap parse failed for %s: %s", sitemap_url, exc)
        return urls

    @staticmethod
    def _parse_xml(text: str) -> Optional[ET.Element]:
        try:
            return ET.fromstring(text)
        except ET.ParseError:
            # Some sitemaps are gzipped (already decoded by httpx) or malformed.
            return None

    async def _crawl_fallback(self, client: httpx.AsyncClient) -> Set[str]:
        """
        Fallback when no sitemap exists. For static sites we follow
        same-host <a href>. For SPAs (React/Vue/Next/Nuxt) where the HTML
        is an empty shell we:
          1) parse route strings out of the JS bundles,
          2) optionally render with Playwright for live links,
          3) probe a small set of common paths as a last resort.
        """
        urls: Set[str] = set()
        urls.add(_normalize(self.base_url))

        # Static fetch of root
        root_html = ""
        try:
            resp = await client.get(self.base_url)
            if resp.status_code == 200:
                root_html = resp.text
        except Exception as exc:
            logger.debug("Root fetch error: %s", exc)

        # Extract links from static HTML
        first_level = self._extract_links_from_html(root_html, self.base_url)
        urls.update(first_level)

        # SPA detection: shell markers + thin link harvest
        spa_like = bool(
            root_html
            and re.search(r'<div\s+id=["\'](root|app|__next|__nuxt)["\']', root_html, re.I)
        )

        logger.info(
            "[Discovery] Root HTML: %d bytes, static <a href>: %d, SPA-shell: %s",
            len(root_html), len(first_level), spa_like,
        )

        if spa_like and len(first_level) <= 2:
            logger.info("[Discovery] %s looks like an SPA — running JS-bundle extraction",
                        self.base_url)

            # 1) Mine routes out of the JS bundles served by the shell.
            bundle_routes = await self._routes_from_bundles(client, root_html)
            logger.info("[Discovery] JS-bundle extraction yielded %d routes", len(bundle_routes))
            urls.update(bundle_routes)

            # 2) Render with Playwright as a parallel signal (if available).
            try:
                rendered = await asyncio.wait_for(
                    self._render_and_extract(self.base_url), timeout=self.timeout + 5
                )
                if rendered:
                    urls.update(rendered)
            except Exception as exc:
                logger.debug("Playwright render skipped/failed: %s", exc)

            # 3) Probe common paths as a last resort.
            if len(urls) <= 2:
                probed = await self._probe_common_paths(client)
                if probed:
                    logger.info("Discovery: probed common paths, found %d live", len(probed))
                    urls.update(probed)

        first_level = list(urls)

        # Cap to max
        if len(urls) >= self.max_urls:
            return set(list(urls)[: self.max_urls])

        # Second hop — fetch a few promising same-host pages in parallel.
        # Skipped for pure SPAs since hopping yields the same shell again.
        if not spa_like:
            promising = [u for u in first_level
                         if not classify(u)[0] and u != _normalize(self.base_url)][:10]
            if promising:
                results = await asyncio.gather(
                    *[self._collect_links(client, u) for u in promising],
                    return_exceptions=True,
                )
                for r in results:
                    if isinstance(r, set):
                        urls.update(r)
                        if len(urls) >= self.max_urls:
                            break

        return urls

    # ------------------------------------------------------------------
    # JS-BUNDLE ROUTE EXTRACTION (the kylo.in / Vite / CRA / Next case)
    # ------------------------------------------------------------------
    async def _routes_from_bundles(
        self, client: httpx.AsyncClient, html: str
    ) -> Set[str]:
        """
        Find <script src="..."> URLs in the shell HTML, fetch each bundle
        (capped), and grep route paths out of the JavaScript.
        """
        if not html:
            return set()

        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            return set()

        script_urls: List[str] = []
        for tag in soup.find_all("script", src=True):
            src = (tag.get("src") or "").strip()
            if not src:
                continue
            absolute = urljoin(self.base_url, src)
            # Only pull bundles from the same host (cross-CDN bundles are fine
            # but cross-host third-party scripts like analytics are not).
            if _same_host(absolute, self.base_url):
                script_urls.append(absolute)

        # Cap to 5 bundles, total budget bounded by timeouts.
        script_urls = script_urls[:5]

        if not script_urls:
            return set()

        # Fetch bundles in parallel.
        async def _fetch(u: str) -> str:
            try:
                r = await client.get(u)
                # Big bundles are a few MB; we still parse text but stop at 6 MB.
                if r.status_code == 200 and len(r.content) < 6_000_000:
                    return r.text
            except Exception as exc:
                logger.debug("Bundle fetch %s failed: %s", u, exc)
            return ""

        bodies = await asyncio.gather(*[_fetch(u) for u in script_urls])

        # Patterns mined from React Router (v5/v6), Next.js, Nuxt, Vue Router.
        # Order matters for false-positive suppression — specific first.
        patterns = [
            r'path\s*:\s*["\'](/[A-Za-z0-9_\-/]{1,80})["\']',     # path:"/about"
            r'to\s*:\s*["\'](/[A-Za-z0-9_\-/]{1,80})["\']',       # to:"/pricing"
            r'href\s*:\s*["\'](/[A-Za-z0-9_\-/]{1,80})["\']',     # href:"/blog"
            r'route\s*:\s*["\'](/[A-Za-z0-9_\-/]{1,80})["\']',    # route:"/x"
            r'["\'](/[A-Za-z][A-Za-z0-9_-]{1,30})["\']',          # generic — broad catch-all
        ]
        # Generic regex picks up junk strings like "/assets/foo" or "/api".
        # Filter against known bad prefixes so the catch-all stays useful.
        BAD_PREFIXES = (
            "/assets/", "/static/", "/_next/", "/_nuxt/", "/build/",
            "/dist/", "/node_modules/", "/api/", "/__/", "/.well-known/",
        )

        candidates: Set[str] = set()
        for body in bodies:
            if not body:
                continue
            for pat in patterns:
                for path in re.findall(pat, body):
                    p = path.strip()
                    if not p.startswith("/"):
                        continue
                    if any(p.startswith(bad) for bad in BAD_PREFIXES):
                        continue
                    if "." in p.rsplit("/", 1)[-1]:
                        # Looks like a filename ("/foo.svg"). Skip.
                        continue
                    if any(ch in p for ch in (":", "?", "*", "{", "}")):
                        # Wildcards / route params — keep the prefix only.
                        p = p.split(":")[0].rstrip("/")
                        if not p or p == "/":
                            continue
                    candidates.add(p)

        # Join each path onto the base URL → full absolute URL.
        absolute = {_normalize(urljoin(self.base_url, p)) for p in candidates}
        return {u for u in absolute if _same_host(u, self.base_url)}

    # ------------------------------------------------------------------
    # COMMON-PATH PROBE
    # ------------------------------------------------------------------
    COMMON_PATHS = (
        "/about", "/pricing", "/features", "/blog", "/docs",
        "/contact", "/faq", "/support", "/help", "/changelog",
        "/team", "/careers", "/company", "/customers",
    )

    async def _probe_common_paths(self, client: httpx.AsyncClient) -> Set[str]:
        """
        For SPAs that hide everything behind JS we don't understand, HEAD-probe
        a small list of common marketing-site paths. Keep the ones that 200.
        """
        out: Set[str] = set()

        async def _check(path: str):
            full = urljoin(self.base_url, path)
            try:
                # HEAD first; some servers don't support HEAD so fall back to GET.
                r = await client.head(full)
                if r.status_code >= 400 or r.status_code == 405:
                    r = await client.get(full)
                if r.status_code == 200:
                    out.add(_normalize(full))
            except Exception:
                pass

        await asyncio.gather(*[_check(p) for p in self.COMMON_PATHS])
        return out

    @staticmethod
    def _extract_links_from_html(html: str, base: str) -> Set[str]:
        out: Set[str] = set()
        if not html:
            return out
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            return out
        for a in soup.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            absolute = urljoin(base, href)
            if _same_host(absolute, base):
                out.add(_normalize(absolute))
        return out

    async def _render_and_extract(self, url: str) -> Set[str]:
        """Render a page with Playwright, return same-host links."""
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.warning("Playwright not installed; SPA discovery limited.")
            return set()

        urls: Set[str] = set()
        try:
            await assert_public_url_async(url)
        except SSRFError as exc:
            logger.warning("Blocked SSRF discovery target %s: %s", url, exc)
            return urls
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                try:
                    ctx = await browser.new_context(user_agent=USER_AGENT)
                    page = await ctx.new_page()
                    try:
                        # `networkidle` waits for JS to settle.
                        await page.goto(url, wait_until="networkidle",
                                        timeout=int(self.timeout * 1000))
                        # Re-check after redirects Playwright followed itself.
                        await assert_public_url_async(page.url)
                        # Give client-side router an extra moment to mount links.
                        await page.wait_for_timeout(1500)

                        # 1) DOM-level <a href> collection
                        anchors = await page.eval_on_selector_all(
                            "a[href]", "els => els.map(e => e.getAttribute('href'))"
                        )
                        for href in anchors:
                            if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
                                continue
                            absolute = urljoin(url, href)
                            if _same_host(absolute, self.base_url):
                                urls.add(_normalize(absolute))

                        # 2) Also peek at the rendered HTML in case of shadow DOM / odd routes
                        html = await page.content()
                        urls.update(self._extract_links_from_html(html, url))
                    finally:
                        await page.close()
                        await ctx.close()
                finally:
                    await browser.close()
        except Exception as exc:
            logger.warning("Playwright render failed for %s: %s", url, exc)
        return urls

    async def _collect_links(self, client: httpx.AsyncClient, url: str) -> Set[str]:
        out: Set[str] = set()
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                return out
            out = self._extract_links_from_html(resp.text, url)
            # If a deep page is also an SPA shell, try Playwright too.
            if len(out) <= 1 and re.search(
                r'<div\s+id=["\'](root|app|__next|__nuxt)["\']', resp.text, re.I
            ):
                rendered = await self._render_and_extract(url)
                out.update(rendered)
        except Exception:
            pass
        return out
