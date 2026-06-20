# apps/knowledgebase/services/scraper_service.py
"""
Enhanced scraper using Playwright for JavaScript-rendered content.
Falls back to httpx for simple pages.
"""

import httpx
import asyncio
import logging
from bs4 import BeautifulSoup
from typing import Dict, Optional, List
from urllib.parse import urlparse
from django.utils import timezone

from apps.core.ssrf import assert_public_url_async, safe_async_client, SSRFError

logger = logging.getLogger(__name__)

# Try to import playwright
try:
    from playwright.async_api import async_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    logger.warning("Playwright not available. Install with: pip install playwright")


class ScraperService:
    """
    Hybrid scraper: Uses Playwright for SPAs, httpx for static sites.
    """

    def __init__(self, timeout: float = 30.0, use_playwright: bool = True):
        self.timeout = timeout
        self.use_playwright = use_playwright and PLAYWRIGHT_AVAILABLE
        self.user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )

    async def scrape_url(self, url: str, force_playwright: bool = False) -> Dict[str, any]:
        """
        Fetch and scrape content. Auto-detects if JavaScript rendering is needed.
        """
        # SSRF guard — blocks private/loopback/metadata targets before EITHER
        # the httpx or the Playwright path touches the network.
        try:
            await assert_public_url_async(url)
        except SSRFError as e:
            logger.warning("Blocked SSRF scrape target %s: %s", url, e)
            return self._error_result(url, f"Blocked URL: {e}")

        # Try simple httpx first for speed
        if not force_playwright and self.use_playwright:
            simple_result = await self._scrape_with_httpx(url)
            
            # If we got good content, return it
            if simple_result['success'] and simple_result['word_count'] >= 50:
                logger.info(f"Simple scraping worked for {url}")
                return simple_result
            
            # Otherwise, try Playwright
            logger.info(f"Simple scraping gave {simple_result['word_count']} words, trying Playwright for {url}")
            playwright_result = await self._scrape_with_playwright(url)
            return playwright_result
        
        elif self.use_playwright or force_playwright:
            return await self._scrape_with_playwright(url)
        else:
            return await self._scrape_with_httpx(url)

    async def _scrape_with_httpx(self, url: str) -> Dict[str, any]:
        """Fast scraping for static HTML pages."""
        try:
            async with safe_async_client(timeout=self.timeout, follow_redirects=True) as client:
                response = await client.get(
                    url,
                    headers={
                        "User-Agent": self.user_agent,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    }
                )
                
                if response.status_code != 200:
                    return self._error_result(url, f'HTTP {response.status_code}')
                
                html = response.text
                result = self._extract_text_from_html(html, url)
                result['method'] = 'httpx'
                result['scraped_at'] = timezone.now()
                return result
                
        except Exception as e:
            logger.error(f"httpx scraping error for {url}: {e}")
            return self._error_result(url, str(e))

    async def _scrape_with_playwright(self, url: str) -> Dict[str, any]:
        """JavaScript-aware scraping with Playwright."""
        if not PLAYWRIGHT_AVAILABLE:
            logger.error("Playwright not available")
            return self._error_result(url, "Playwright not installed")
        
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(
                    user_agent=self.user_agent,
                    viewport={'width': 1920, 'height': 1080}
                )
                page = await context.new_page()
                
                # Navigate and wait for page to fully load
                await page.goto(url, wait_until='networkidle', timeout=self.timeout * 1000)

                # Re-check after navigation: a public URL can 302 into an
                # internal host, which Playwright follows on its own.
                await assert_public_url_async(page.url)

                # Give JS time to render
                await page.wait_for_timeout(2000)
                
                # Get the rendered HTML
                html = await page.content()
                
                await browser.close()
                
                # Extract text from rendered HTML
                result = self._extract_text_from_html(html, url)
                result['method'] = 'playwright'
                result['scraped_at'] = timezone.now()
                
                logger.info(f"Playwright extracted {result['word_count']} words from {url}")
                return result
                
        except Exception as e:
            logger.error(f"Playwright scraping error for {url}: {e}")
            return self._error_result(url, str(e))

    def _extract_text_from_html(self, html: str, url: str) -> Dict[str, any]:
        """Extract clean text from HTML (works for both static and rendered HTML)."""
        try:
            soup = BeautifulSoup(html, "lxml")
            
            # Extract metadata
            title = ""
            title_tag = soup.find('title')
            if title_tag:
                title = title_tag.get_text().strip()
            
            meta_description = ""
            for meta in soup.find_all('meta'):
                if meta.get('name') in ['description'] or meta.get('property') in ['og:description']:
                    if meta.get('content'):
                        meta_description = meta.get('content').strip()
                        break
            
            # Remove non-content elements
            for element in soup.find_all(['script', 'style', 'nav', 'header', 
                                         'footer', 'aside', 'iframe', 'noscript', 'svg']):
                element.decompose()
            
            # Find main content
            main_content = None
            selectors = [
                'main', 'article', '#content', '#main', '.content',
                '[role="main"]', '#root', '#app', '#__next', 'body'
            ]
            
            for selector in selectors:
                main_content = soup.select_one(selector)
                if main_content and len(main_content.get_text(strip=True)) > 100:
                    break
            
            if not main_content:
                main_content = soup
            
            # Extract text
            content_text = self._extract_clean_text(main_content)
            content_html = str(main_content)[:100000]
            word_count = len(content_text.split())
            
            return {
                'success': True,
                'content_text': content_text,
                'content_html': content_html,
                'title': title or self._generate_title_from_url(url),
                'word_count': word_count,
                'meta_description': meta_description,
            }
            
        except Exception as e:
            logger.error(f"Text extraction error: {e}")
            return self._error_result(url, str(e))

    def _extract_clean_text(self, element) -> str:
        """Extract clean, readable text."""
        text_blocks = []
        
        for tag in element.find_all(['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'td', 'div', 'span']):
            text = tag.get_text(separator=' ', strip=True)
            if text and len(text) > 5:
                text_blocks.append(text)
        
        if not text_blocks:
            text_blocks = [element.get_text(separator=' ', strip=True)]
        
        content = '\n\n'.join(text_blocks)
        content = ' '.join(content.split())
        return content

    def _generate_title_from_url(self, url: str) -> str:
        """Generate title from URL."""
        try:
            parsed = urlparse(url)
            path = parsed.path.strip('/')
            if path:
                return path.replace('-', ' ').replace('_', ' ').title()
            return parsed.netloc
        except Exception:
            return url

    def _error_result(self, url: str, error: str) -> Dict:
        """Return error result structure."""
        return {
            'success': False,
            'error': error,
            'content_text': '',
            'content_html': '',
            'title': self._generate_title_from_url(url),
            'word_count': 0,
            'meta_description': '',
        }

    async def scrape_urls_batch(self, urls: List[str], max_concurrent: int = 5) -> List[Dict]:
        """
        Scrape multiple URLs concurrently.
        Note: Reduced concurrency when using Playwright.
        """
        semaphore = asyncio.Semaphore(max_concurrent)
        
        async def scrape_with_limit(url):
            async with semaphore:
                result = await self.scrape_url(url)
                await asyncio.sleep(0.5)
                return result
        
        tasks = [scrape_with_limit(url) for url in urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        processed_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                processed_results.append(self._error_result(urls[i], str(result)))
            else:
                processed_results.append(result)
        
        return processed_results

    @staticmethod
    def is_content_valid(content_text: str, min_words: int = 50) -> bool:
        """Validate content quality."""
        if not content_text or not content_text.strip():
            return False
        
        word_count = len(content_text.split())
        if word_count < min_words:
            return False
        
        words = content_text.lower().split()
        unique_words = set(words)
        uniqueness_ratio = len(unique_words) / len(words) if words else 0
        
        if uniqueness_ratio < 0.2:
            return False
        
        return True

    @staticmethod
    def estimate_reading_time(word_count: int, wpm: int = 200) -> int:
        """Estimate reading time in minutes."""
        if word_count <= 0:
            return 0
        return max(1, round(word_count / wpm))