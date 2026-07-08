# apps/blog/services/markdown_render.py
#
# Markdown -> sanitized, SEO-friendly HTML for blog posts. Rendering happens
# once at save time (Post.save) and the result is cached on Post.body_html, so
# the public API and the static prerender never pay the render/sanitize cost.
#
# Even though posts are authored by trusted staff in the Django admin, we still
# sanitize (defense in depth) and post-process for good SEO/perf defaults:
# lazy-loaded images and rel="noopener" on external links.

from __future__ import annotations

import re

import bleach
import markdown as md
from bs4 import BeautifulSoup

# Tags allowed in rendered post bodies. Semantic + typographic elements only —
# no <script>, <style>, <iframe>, form controls, etc.
ALLOWED_TAGS = [
    "p", "br", "hr", "span", "div",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "s", "del", "ins", "mark", "small", "sub", "sup",
    "a", "img", "figure", "figcaption",
    "ul", "ol", "li", "dl", "dt", "dd",
    "blockquote", "pre", "code", "kbd", "samp",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col",
    "abbr", "cite", "q", "time",
]

ALLOWED_ATTRS = {
    "*": ["id", "class"],
    "a": ["href", "title", "rel", "target", "name"],
    "img": ["src", "alt", "title", "width", "height", "loading", "decoding"],
    "th": ["scope", "colspan", "rowspan"],
    "td": ["colspan", "rowspan"],
    "col": ["span"],
    "time": ["datetime"],
    "abbr": ["title"],
}

ALLOWED_PROTOCOLS = ["http", "https", "mailto", "tel"]

_MD_EXTENSIONS = [
    "extra",        # fenced_code, tables, footnotes, attr_list, def_list, abbr
    "toc",          # heading ids + a table of contents
    "sane_lists",
    "smarty",       # curly quotes / dashes / ellipses
]


def _render_md(text: str) -> str:
    engine = md.Markdown(
        extensions=_MD_EXTENSIONS,
        extension_configs={"toc": {"permalink": False, "baselevel": 2}},
        output_format="html5",
    )
    return engine.convert(text or "")


def _postprocess(html: str) -> str:
    """Add perf/SEO defaults: lazy images, safe external links."""
    if not html.strip():
        return html
    soup = BeautifulSoup(html, "html.parser")
    for img in soup.find_all("img"):
        # NB: BeautifulSoup Tags are not dicts — use item access, not setdefault.
        if not img.get("loading"):
            img["loading"] = "lazy"
        if not img.get("decoding"):
            img["decoding"] = "async"
    for a in soup.find_all("a"):
        href = a.get("href", "")
        if href.startswith("http"):
            rel = set((a.get("rel") or []))
            rel.update({"noopener", "noreferrer"})
            a["rel"] = " ".join(sorted(rel))
    return str(soup)


def render_markdown(text: str) -> str:
    """Markdown source -> clean, post-processed HTML string."""
    raw_html = _render_md(text)
    clean = bleach.clean(
        raw_html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
    )
    return _postprocess(clean)


def plain_text(html: str) -> str:
    """Strip tags to plain text (for excerpts / meta description fallbacks)."""
    if not html:
        return ""
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    return re.sub(r"\s+", " ", text).strip()


def truncate_words(text: str, max_len: int = 160) -> str:
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    cut = text[:max_len].rsplit(" ", 1)[0].rstrip(",.;:—-")
    return f"{cut}…"


def reading_time_minutes(text: str, wpm: int = 225) -> int:
    words = len(re.findall(r"\w+", text or ""))
    return max(1, round(words / wpm)) if words else 1
