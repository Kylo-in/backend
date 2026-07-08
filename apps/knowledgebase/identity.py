# apps/knowledgebase/identity.py
#
# Canonical source identity for account-wide dedupe ("train once, use
# everywhere"). A source is uniquely identified WITHIN AN ACCOUNT by a
# namespaced `content_key`:
#
#     website   ->  "web:" + sha256(normalized_url)
#     document  ->  "doc:" + sha256(file_bytes)
#     text      ->  "txt:" + sha256(normalized_text)
#
# The key is stored on KnowledgeSource.content_key with a UniqueConstraint on
# (user, content_key) so two adds of the same thing resolve to ONE source
# (attach, don't re-train) and count against the plan's character budget once.
#
# This module is intentionally dependency-light (stdlib only) so it is safe to
# import from data migrations as well as request code.

from __future__ import annotations

import hashlib
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "normalize_url",
    "canonical_host",
    "website_key",
    "document_key",
    "text_key",
    "content_key_for",
]


def canonical_host(host: str | None) -> str:
    """Lower-case host, drop a trailing dot and a single leading ``www.``.

    NB: uses a real prefix strip — NOT ``str.lstrip("www.")``, which strips a
    *character set* and would mangle hosts like ``web.example.com`` ->
    ``eb.example.com``.
    """
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def normalize_url(raw: str | None) -> str:
    """Canonical form of a URL for identity matching.

    Collapses the differences the spec calls out (edge 6): scheme (http/https),
    a leading ``www.``, default ports, a trailing slash and the fragment all
    normalize away, so ``http://www.Example.com/`` and ``https://example.com``
    map to the same key. The query string is preserved (it can be meaningful),
    trimmed only of an empty ``?``.

    Returns ``""`` for empty/garbage input (caller treats that as "no key").
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""

    host = canonical_host(parts.hostname or "")
    if not host:
        return ""

    # Keep a non-default port; drop :80/:443.
    port = None
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not (port == 80 or port == 443):
        netloc = f"{host}:{port}"
    else:
        netloc = host

    path = parts.path or ""
    if len(path) > 1:
        path = path.rstrip("/")
    if path == "/":
        path = ""

    # Identity scheme is canonicalised to https; the real crawl URL is kept
    # separately on WebsiteCrawl.base_url, so this only affects matching.
    return urlunsplit(("https", netloc, path, parts.query, ""))


def _sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def website_key(url: str | None) -> str | None:
    norm = normalize_url(url)
    return f"web:{_sha256(norm)}" if norm else None


def document_key(file_hash: str | None) -> str | None:
    """`file_hash` is the SHA-256 hex of the file bytes (Document.file_hash)."""
    file_hash = (file_hash or "").strip().lower()
    return f"doc:{file_hash}" if file_hash else None


def text_key(content_hash: str | None) -> str | None:
    """`content_hash` is the SHA-256 hex of the normalized snippet text
    (TextSnippet.content_hash / TextSnippet.hash_content)."""
    content_hash = (content_hash or "").strip().lower()
    return f"txt:{content_hash}" if content_hash else None


def content_key_for(source_type, *, url=None, file_hash=None, content_hash=None) -> str | None:
    """Dispatch helper: return the identity key for a source of `source_type`.

    Kept generic (string source_type) so it works with both the real model
    constants and the historical models used inside migrations.
    """
    if source_type == "website":
        return website_key(url)
    if source_type == "document":
        return document_key(file_hash)
    if source_type == "text":
        return text_key(content_hash)
    return None
