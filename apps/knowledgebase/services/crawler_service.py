# ==========================================================
# File: apps/knowledgebase/services/crawler_service.py (FIXED)
# ==========================================================
import httpx
import asyncio
import logging
import re
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, urlunparse, parse_qs
from typing import AsyncGenerator, Dict, Optional, Set, List
from django.utils import timezone
from asgiref.sync import sync_to_async
from apps.knowledgebase.models import WebsiteCrawl, CrawledPage
from apps.core.models import Job
from django.conf import settings
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

logger = logging.getLogger(__name__)


class CrawlerService:
    """
    SPA-AWARE Enhanced Crawler
    Handles React, Vue, Angular and other SPAs by analyzing JavaScript bundles
    """

    def __init__(self, job: Job, crawl: WebsiteCrawl):
        self.job = job
        self.crawl = crawl
        self.base_url = crawl.base_url.rstrip("/")
        self.max_pages = crawl.max_pages 
        self.max_depth = crawl.max_depth or 3
        self.base_domain = urlparse(self.base_url).netloc.replace("www.", "")
        
        self.channel_layer = get_channel_layer()
        self.group_name = f"crawl_{self.crawl.knowledge_source.id}"

        # Performance settings
        self.concurrent_requests = 15
        self.delay_between_requests = 0.1
        self.request_timeout = 15.0
        
        # Tracking
        self.visited_urls: Set[str] = set()
        self.queued_urls: Set[str] = set()
        self.failed_urls: Set[str] = set()
        self.discovered_routes: Set[str] = set()
        self.semaphore = asyncio.Semaphore(self.concurrent_requests)
        
        # SPA Detection
        self.is_spa = False
        self.js_bundles: List[str] = []
        self.homepage_html = None


    def broadcast_update(self, message: Dict):
    # Send real-time updates over WebSocket channel layer.
        try:
            async_to_sync(self.channel_layer.group_send)(
                self.group_name,
                {
                    "type": "crawl_update",
                    "message": message,
                },
            )
        except Exception as e:
            logger.warning(f"[Crawler] WebSocket broadcast failed: {e}")

    # -----------------------------------------------------
    # URL Normalization and Filtering
    # -----------------------------------------------------
    def normalize_url(self, url: str) -> str:
        """Normalize URLs for consistent comparison."""
        try:
            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            netloc = parsed.netloc.lower()
            path = parsed.path or '/'
            
            if path != '/' and path.endswith('/'):
                path = path.rstrip('/')
            
            query = parsed.query
            if query:
                params = parse_qs(query)
                tracking_params = {'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 
                                 'fbclid', 'gclid', 'ref', '_ga', 'mc_cid', 'mc_eid'}
                filtered_params = {k: v for k, v in params.items() if k not in tracking_params}
                if filtered_params:
                    query = '&'.join(f"{k}={v[0]}" for k, v in filtered_params.items())
                else:
                    query = ''
            
            normalized = urlunparse((scheme, netloc, path, parsed.params, query, ''))
            return normalized
        except Exception as e:
            logger.warning(f"Error normalizing URL {url}: {e}")
            return url

    def is_same_domain(self, url: str) -> bool:
        """Check if URL belongs to the same domain."""
        try:
            parsed = urlparse(url)
            domain = parsed.netloc.replace("www.", "").lower()
            base_parts = self.base_domain.split('.')
            url_parts = domain.split('.')
            
            if len(base_parts) >= 2 and len(url_parts) >= 2:
                return base_parts[-2:] == url_parts[-2:]
            
            return domain == self.base_domain
        except Exception:
            return False

    def should_crawl(self, url: str, depth: int) -> bool:
        """Determine if URL should be crawled."""
        normalized = self.normalize_url(url)
        
        if normalized in self.visited_urls or normalized in self.queued_urls:
            return False
        
        if depth > self.max_depth:
            return False
        
        if self.max_pages and len(self.visited_urls) + len(self.queued_urls) >= self.max_pages:
            return False
        
        parsed = urlparse(normalized)
        path_lower = parsed.path.lower()
        
        skip_exts = (
            ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".mp4", 
            ".avi", ".ico", ".json", ".xml", ".txt", ".doc", ".docx", 
            ".xls", ".xlsx", ".mp3", ".wav", ".woff", ".woff2", 
            ".ttf", ".eot", ".webp", ".bmp", ".zip"
        )
        if path_lower.endswith(skip_exts):
            return False
        
        skip_patterns = ('/cdn-cgi/', '/wp-admin/', '/wp-includes/', '/wp-content/uploads/',
                        '/feed/', '/rss/', '/wp-json/', '/.well-known/')
        if any(pattern in path_lower for pattern in skip_patterns):
            return False
        
        if not self.is_same_domain(url):
            return False

        return True

    # -----------------------------------------------------
    # SPA Detection and Route Extraction
    # -----------------------------------------------------
    def detect_spa(self, html: str) -> bool:
        """Detect if site is a Single Page Application."""
        html_lower = html.lower()
        
        # Framework indicators
        framework_indicators = [
            'react', 'vue', 'angular', 'svelte',
            'react-router', 'vue-router', '@angular/router',
            'createbrowserrouter', 'browserrouter',
            '__next_data__', '__nuxt__', 'ng-version'
        ]
        
        # Check for div with id="root" or id="app" (common in SPAs)
        spa_patterns = [
            '<div id="root"', '<div id="app"', 
            '<div id="__next"', 'data-reactroot',
            'data-react-helmet'
        ]
        
        has_framework = any(indicator in html_lower for indicator in framework_indicators)
        has_spa_pattern = any(pattern in html_lower for pattern in spa_patterns)
        
        return has_framework or has_spa_pattern

    def extract_js_bundles(self, html: str, base_url: str) -> List[str]:
        """Extract JavaScript bundle URLs from HTML."""
        soup = BeautifulSoup(html, "lxml")
        bundles = []
        
        for script in soup.find_all('script', src=True):
            src = script.get('src', '').strip()
            if src and '.js' in src:
                try:
                    full_url = urljoin(base_url, src)
                    # Include both same-domain and CDN bundles
                    if self.is_same_domain(full_url) or any(cdn in full_url for cdn in ['cloudflare', 'cdnjs']):
                        bundles.append(full_url)
                except Exception:
                    continue
        
        logger.info(f"[Crawler] Found {len(bundles)} JavaScript bundles")
        for bundle in bundles:
            logger.info(f"[Crawler] Bundle: {bundle}")
        
        return bundles

    async def analyze_js_bundle(self, client: httpx.AsyncClient, bundle_url: str) -> Set[str]:
        """Analyze JavaScript bundle to extract route definitions."""
        routes = set()
        
        try:
            logger.info(f"[Crawler] Analyzing JS bundle: {bundle_url}")
            
            response = await client.get(
                bundle_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/javascript, */*",
                    "Referer": self.base_url,
                }
            )
            
            if response.status_code != 200:
                logger.warning(f"[Crawler] Failed to fetch bundle: {response.status_code}")
                return routes
            
            js_content = response.text
            logger.info(f"[Crawler] Bundle size: {len(js_content)} bytes")
            
            # Enhanced patterns for React Router and modern frameworks
            patterns = [
                # React Router v6
                r'path:\s*["\']([/\w-]+)["\']',
                r'<Route\s+path=["\']([/\w-]+)["\']',
                r'createBrowserRouter\([^)]*path:\s*["\']([/\w-]+)["\']',
                
                # Navigation calls
                r'navigate\(["\']([/\w-]+)["\']',
                r'\.push\(["\']([/\w-]+)["\']',
                r'href:\s*["\']([/\w-]+)["\']',
                
                # Route definitions
                r'\{\s*path:\s*["\']([/\w-]+)["\']',
                r'to:\s*["\']([/\w-]+)["\']',
                
                # Link components
                r'<Link[^>]+to=["\']([/\w-]+)["\']',
                
                # File-based routing patterns (Next.js, etc.)
                r'/pages/([/\w-]+)',
                r'/app/([/\w-]+)',
            ]
            
            found_count = 0
            for pattern in patterns:
                matches = re.findall(pattern, js_content, re.IGNORECASE)
                for match in matches:
                    route = match.strip()
                    
                    # Skip invalid routes
                    if not route or len(route) < 2:
                        continue
                    
                    if route.startswith(('http', 'mailto:', 'tel:', '#', 'javascript:', 'data:')):
                        continue
                    
                    # Skip routes with dynamic segments or wildcards
                    if any(char in route for char in ['$', '{', '}', '*', ':', '?', '[', ']']):
                        continue
                    
                    # Ensure it starts with /
                    if not route.startswith('/'):
                        route = '/' + route
                    
                    # Build full URL
                    try:
                        full_url = urljoin(self.base_url, route)
                        if self.is_same_domain(full_url):
                            routes.add(full_url)
                            found_count += 1
                    except Exception:
                        continue
            
            logger.info(f"[Crawler] Extracted {found_count} unique routes from bundle")
            
            # Also look for common route names in the bundle
            common_routes = ['/about', '/contact', '/pricing', '/blog', '/docs', 
                           '/support', '/api', '/privacy', '/terms', '/faq']
            
            for common in common_routes:
                if common.lower() in js_content.lower():
                    try:
                        full_url = urljoin(self.base_url, common)
                        if self.is_same_domain(full_url):
                            routes.add(full_url)
                            logger.info(f"[Crawler] Found common route: {common}")
                    except Exception:
                        continue
            
            return routes
            
        except Exception as e:
            logger.error(f"[Crawler] Error analyzing JS bundle: {str(e)}")
            return routes

    # -----------------------------------------------------
    # Enhanced Link Extraction
    # -----------------------------------------------------
    def extract_links_from_html(self, html: str, base_url: str) -> Set[str]:
        """Extract all possible links from HTML."""
        try:
            soup = BeautifulSoup(html, "lxml")
            links = set()
            
            # Standard <a> tags
            for a in soup.find_all("a", href=True):
                href = a.get("href", "").strip()
                if self._is_valid_href(href):
                    try:
                        full_url = urljoin(base_url, href)
                        if self._is_http_url(full_url):
                            links.add(full_url)
                    except Exception:
                        continue
            
            # Data attributes
            for elem in soup.find_all(attrs={'data-href': True}):
                data_href = elem.get('data-href', '').strip()
                if data_href and not data_href.startswith('#'):
                    try:
                        full_url = urljoin(base_url, data_href)
                        if self._is_http_url(full_url):
                            links.add(full_url)
                    except Exception:
                        continue
            
            # Meta canonical
            for link in soup.find_all('link', rel=True):
                rel = link.get('rel', [])
                if isinstance(rel, list):
                    rel = ' '.join(rel)
                if 'canonical' in rel or 'alternate' in rel:
                    href = link.get('href', '').strip()
                    if href:
                        try:
                            full_url = urljoin(base_url, href)
                            if self._is_http_url(full_url):
                                links.add(full_url)
                        except Exception:
                            continue
            
            # Inline scripts
            for script in soup.find_all('script'):
                script_text = script.string if script.string else ''
                if script_text:
                    script_routes = self._extract_routes_from_script(script_text, base_url)
                    links.update(script_routes)
            
            return links
            
        except Exception as e:
            logger.warning(f"Error extracting links: {e}")
            return set()

    def _extract_routes_from_script(self, script_text: str, base_url: str) -> Set[str]:
        """Extract route patterns from JavaScript code."""
        routes = set()
        
        if not script_text or len(script_text) < 10:
            return routes
        
        patterns = [
            r'to[:\s]*["\']([/\w-]+)["\']',
            r'href[:\s]*["\']([/\w-]+)["\']',
            r'navigate\s*\(\s*["\']([/\w-]+)["\']',
            r'path[:\s]*["\']([/\w-]+)["\']',
        ]
        
        for pattern in patterns:
            matches = re.findall(pattern, script_text)
            for match in matches:
                route = match.strip()
                if route.startswith('/') and len(route) > 1:
                    if not any(c in route for c in ['$', '{', '}', '*', ':']):
                        try:
                            full_url = urljoin(base_url, route)
                            if self._is_http_url(full_url) and self.is_same_domain(full_url):
                                routes.add(full_url)
                        except Exception:
                            continue
        
        return routes

    def _is_valid_href(self, href: str) -> bool:
        """Quick validation of href attribute."""
        if not href or href[0] == '#':
            return False
        if href.startswith(("mailto:", "tel:", "javascript:", "data:", "ftp:", "file:")):
            return False
        return True

    def _is_http_url(self, url: str) -> bool:
        """Check if URL is HTTP/HTTPS."""
        try:
            parsed = urlparse(url)
            return parsed.scheme in ('http', 'https')
        except Exception:
            return False

    # -----------------------------------------------------
    # Page Fetching
    # -----------------------------------------------------
    async def fetch_page(self, client: httpx.AsyncClient, url: str, depth: int) -> Optional[Dict]:
        """Fetch single page."""
        async with self.semaphore:
            try:
                await asyncio.sleep(self.delay_between_requests)
                
                response = await client.get(
                    url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                        "Accept-Encoding": "gzip, deflate",
                    },
                )
                
                content_type = response.headers.get("content-type", "").lower()
                if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                    logger.debug(f"Skipping {url}: Non-HTML")
                    return None
                
                if response.status_code != 200:
                    logger.warning(f"Failed {url}: HTTP {response.status_code}")
                    return {"url": url, "depth": depth, "status": "failed", "status_code": response.status_code}
                
                html = response.text
                
                # Store homepage HTML for later analysis
                if depth == 0:
                    self.homepage_html = html
                    self.is_spa = self.detect_spa(html)
                    logger.info(f"[Crawler] SPA detected: {self.is_spa}")
                    
                    if self.is_spa:
                        self.js_bundles = self.extract_js_bundles(html, url)
                
                # Extract links
                links = self.extract_links_from_html(html, url)
                
                # Get title
                title = ""
                soup = BeautifulSoup(html, "lxml")
                title_tag = soup.find('title')
                if title_tag:
                    title = title_tag.get_text().strip()
                
                return {
                    "url": url,
                    "depth": depth,
                    "status": "discovered",
                    "status_code": response.status_code,
                    "title": title or url,
                    "timestamp": timezone.now(),
                    "links": links,
                }
                
            except httpx.TimeoutException:
                logger.warning(f"Timeout: {url}")
                return {"url": url, "depth": depth, "status": "failed"}
            except Exception as e:
                logger.warning(f"Error fetching {url}: {e}")
                return {"url": url, "depth": depth, "status": "failed"}

    # -----------------------------------------------------
    # Main Crawl Logic
    # -----------------------------------------------------
    async def crawl_stream(self) -> AsyncGenerator[Dict, None]:
        """Enhanced crawl with SPA support."""
        normalized_base = self.normalize_url(self.base_url)
        self.queued_urls.add(normalized_base)
        to_crawl: List[tuple] = [(self.base_url, 0)]
        
        logger.info(f"[Crawler] Starting SPA-AWARE crawl for {self.base_url}")
        
        limits = httpx.Limits(max_keepalive_connections=20, max_connections=30, keepalive_expiry=30.0)
        
        async with httpx.AsyncClient(timeout=self.request_timeout, follow_redirects=True, limits=limits) as client:
            
            # PHASE 1: Initial crawl
            while to_crawl and (not self.max_pages or len(self.visited_urls) < self.max_pages):
                batch_size = min(self.concurrent_requests, len(to_crawl))
                if self.max_pages:
                    batch_size = min(batch_size, self.max_pages - len(self.visited_urls))
                
                if batch_size <= 0:
                    break
                
                batch = []
                for _ in range(batch_size):
                    if not to_crawl:
                        break
                    url, depth = to_crawl.pop(0)
                    normalized = self.normalize_url(url)
                    
                    if normalized not in self.visited_urls:
                        batch.append((url, depth, normalized))
                        self.queued_urls.discard(normalized)
                        self.visited_urls.add(normalized)
                
                if not batch:
                    continue
                
                tasks = [self.fetch_page(client, url, depth) for url, depth, _ in batch]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                
                for (url, depth, normalized), result in zip(batch, results):
                    if isinstance(result, Exception) or result is None:
                        if isinstance(result, Exception):
                            logger.error(f"Exception: {url}")
                            self.failed_urls.add(normalized)
                        yield {"url": url, "depth": depth, "status": "failed"}
                        continue
                    
                    yield {
                        "url": result["url"],
                        "depth": result["depth"],
                        "status": result["status"],
                        "status_code": result.get("status_code"),
                        "title": result.get("title", ""),
                        "timestamp": result.get("timestamp"),
                        "links_found": len(result.get("links", [])),
                    }
                    self.broadcast_update({
                        "type": "page_discovered",
                        "url": result["url"],
                        "title": result.get("title", ""),
                        "status": result["status"],
                        "depth": result["depth"],
                        "links_found": len(result.get("links", [])),
                        "timestamp": str(result.get("timestamp")),
                    })
                    
                    if result["status"] == "failed":
                        self.failed_urls.add(normalized)
                        continue
                    
                    links = result.get("links", [])
                    for link in links:
                        if self.should_crawl(link, depth + 1):
                            normalized_link = self.normalize_url(link)
                            if normalized_link not in self.visited_urls and normalized_link not in self.queued_urls:
                                to_crawl.append((link, depth + 1))
                                self.queued_urls.add(normalized_link)
                
                logger.info(f"[Crawler] Progress: {len(self.visited_urls)} visited, {len(to_crawl)} queued")
            
            # PHASE 2: Analyze JS bundles if SPA detected
            if self.is_spa and self.js_bundles:
                logger.info(f"[Crawler] PHASE 2: Analyzing {len(self.js_bundles)} JavaScript bundles")
                
                all_routes = set()
                for bundle_url in self.js_bundles[:10]:  # Analyze up to 10 bundles
                    routes = await self.analyze_js_bundle(client, bundle_url)
                    all_routes.update(routes)
                
                logger.info(f"[Crawler] Total routes discovered from JS: {len(all_routes)}")
                
                # Add discovered routes to crawl queue
                for route in all_routes:
                    if self.should_crawl(route, 1):
                        normalized_route = self.normalize_url(route)
                        if normalized_route not in self.visited_urls:
                            to_crawl.append((route, 1))
                            self.queued_urls.add(normalized_route)
                            self.discovered_routes.add(normalized_route)
                
                logger.info(f"[Crawler] Added {len(self.discovered_routes)} new routes to queue")
                
                # PHASE 3: Crawl discovered routes
                while to_crawl and (not self.max_pages or len(self.visited_urls) < self.max_pages):
                    url, depth = to_crawl.pop(0)
                    normalized = self.normalize_url(url)
                    
                    if normalized in self.visited_urls:
                        continue
                    
                    self.visited_urls.add(normalized)
                    result = await self.fetch_page(client, url, depth)
                    
                    if result and result["status"] != "failed":
                        yield {
                            "url": result["url"],
                            "depth": result["depth"],
                            "status": "discovered",
                            "status_code": result.get("status_code"),
                            "title": result.get("title", ""),
                            "timestamp": result.get("timestamp"),
                            "links_found": 0,
                        }
                    
                    logger.info(f"[Crawler] Crawled JS route: {url}")
        
        logger.info(f"[Crawler] Completed: {len(self.visited_urls)} pages, {len(self.discovered_routes)} from JS")

    async def get_crawl_stats(self) -> Dict:
        """Get current crawl statistics."""
        return {
            "pages_found": len(self.visited_urls) + len(self.failed_urls),
            "pages_crawled": len(self.visited_urls),
            "pages_failed": len(self.failed_urls),
            "pages_queued": len(self.queued_urls),
            "routes_from_js": len(self.discovered_routes),
            "is_spa": self.is_spa,
        }