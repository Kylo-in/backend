# apps/knowledgebase/models.py
from django.db import models
from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.core.validators import MinValueValidator
import uuid
import hashlib
from pgvector.django import VectorField, HnswIndex  # <-- pgvector

from apps.knowledgebase.managers import KnowledgeSourceManager, CrawledPageManager


class KnowledgeSource(models.Model):
    """
    Unified knowledge container for websites and documents.
    Each source can spawn crawl, document, or embedding jobs.
    """

    SOURCE_TYPE_WEBSITE = "website"
    SOURCE_TYPE_DOCUMENT = "document"
    SOURCE_TYPE_TEXT = "text"

    SOURCE_TYPES = [
        (SOURCE_TYPE_WEBSITE, "Website"),
        (SOURCE_TYPE_DOCUMENT, "Document"),
        (SOURCE_TYPE_TEXT, "Text"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="knowledge_sources",
        db_index=True,
    )
    source_type = models.CharField(max_length=20, choices=SOURCE_TYPES, db_index=True)
    title = models.CharField(max_length=500)

    # LEGACY ownership pointer — superseded by ChatbotSourceAttachment (the
    # Library refactor: sources are account-owned, bots ATTACH them). Kept
    # populated for one release as the rollback path; new code must scope
    # through `attachments`. on_delete is SET_NULL because deleting a bot
    # must no longer delete library sources.
    chatbot = models.ForeignKey(
        "chatbots.Chatbot",
        on_delete=models.SET_NULL,
        related_name="knowledge_sources",
        null=True,
        blank=True,
        db_index=True,
    )

    is_processing = models.BooleanField(default=False, db_index=True)
    is_indexed = models.BooleanField(default=False)
    # Soft "pause" switch — when False the source still has its content but
    # is excluded from RAG retrieval. Lets a bot owner temporarily silence a
    # stale document without deleting the embeddings.
    is_active = models.BooleanField(default=True, db_index=True)
    error_message = models.TextField(blank=True)

    # Account-wide identity for dedupe ("train once, use everywhere"):
    #   website  -> "web:" + sha256(normalized_url)
    #   document -> "doc:" + file_hash
    #   text     -> "txt:" + content_hash
    # Unique per (user, content_key) — re-adding the same site/file/snippet
    # resolves to ONE source (attach, not re-train) and counts against the
    # plan's character budget once. Built by apps.knowledgebase.identity.
    # Nullable: legacy rows before backfill, and Postgres treats NULLs as
    # distinct so un-keyed rows never collide.
    content_key = models.CharField(max_length=100, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = KnowledgeSourceManager()

    class Meta:
        db_table = "knowledge_sources"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "source_type"]),
            models.Index(fields=["user", "is_indexed"]),
            models.Index(fields=["user", "is_processing"]),
        ]
        constraints = [
            # One source per identity per account. The composite unique index
            # also serves the (user, content_key) dedupe lookups, so no extra
            # single-column index is needed on content_key.
            models.UniqueConstraint(
                fields=["user", "content_key"],
                name="uniq_source_identity_per_account",
            ),
        ]

    def __str__(self):
        return f"{self.get_source_type_display()}: {self.title}"

    @property
    def total_content_size(self):
        """Aggregate total word count."""
        if self.source_type == self.SOURCE_TYPE_WEBSITE and hasattr(self, "website_crawl"):
            return self.website_crawl.pages.aggregate(total=models.Sum("word_count"))["total"] or 0
        if self.source_type == self.SOURCE_TYPE_DOCUMENT and hasattr(self, "document"):
            return self.document.word_count or 0
        if self.source_type == self.SOURCE_TYPE_TEXT and hasattr(self, "text_snippet"):
            return self.text_snippet.word_count or 0
        return 0

    @property
    def total_characters(self):
        """Characters this source counts against the plan's KB character cap.

        Sums the length of every embedded chunk for this source — the exact
        same quantity gates_service._kb_characters_used totals account-wide,
        so the per-source number the UI shows always reconciles with the
        usage bar and the limit. A source that hasn't finished indexing yet
        (no embeddings) contributes 0, which is correct: it isn't consuming
        the character quota until its chunks are stored.
        """
        from django.db.models.functions import Length
        return int(
            self.embeddings.aggregate(t=models.Sum(Length("content")))["t"] or 0
        )


class ChatbotSourceAttachment(models.Model):
    """Library link table — WHICH bots answer from WHICH sources.

    A source is account-owned (KnowledgeSource.user) and trained once; bots
    attach it instead of owning it ("train once, use everywhere"). Attaching
    is instant — a row insert, no re-crawl, no re-embed. `is_active` is the
    per-attachment pause: muting a source on bot A must not silence it on
    bot B (the old source-level is_active couldn't express that).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    chatbot = models.ForeignKey(
        "chatbots.Chatbot",
        on_delete=models.CASCADE,
        related_name="source_attachments",
        db_index=True,
    )
    source = models.ForeignKey(
        KnowledgeSource,
        on_delete=models.CASCADE,
        related_name="attachments",
        db_index=True,
    )
    is_active = models.BooleanField(default=True, db_index=True)
    attached_at = models.DateTimeField(auto_now_add=True)
    attached_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "chatbot_source_attachments"
        constraints = [
            models.UniqueConstraint(
                fields=["chatbot", "source"], name="uniq_attachment_per_pair"
            ),
        ]
        indexes = [
            # Explicit name matches migration 0007 (kb_attach_bot_active_idx);
            # without it makemigrations perpetually proposes a rename.
            models.Index(fields=["chatbot", "is_active"], name="kb_attach_bot_active_idx"),
        ]

    def __str__(self):
        return f"{self.chatbot_id} ↔ {self.source_id}"


class WebsiteCrawl(models.Model):
    """
    Tracks crawling configuration and status for a website.
    """

    STATUS_PENDING = "pending"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_IN_PROGRESS, "In Progress"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
    ]

    knowledge_source = models.OneToOneField(
        KnowledgeSource,
        on_delete=models.CASCADE,
        related_name="website_crawl",
        primary_key=True,
    )

    # Optional: associate with job that started this crawl
    job = models.ForeignKey(
        "core.Job",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crawl_task",
    )

    base_url = models.URLField(max_length=2000)
    max_pages = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Maximum number of pages to crawl. Leave blank for unlimited."
    )  
    max_depth = models.PositiveIntegerField(default=3, validators=[MinValueValidator(1)])

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    pages_found = models.PositiveIntegerField(default=0)
    pages_crawled = models.PositiveIntegerField(default=0)
    pages_failed = models.PositiveIntegerField(default=0)
    current_url = models.URLField(max_length=2000, blank=True)

    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "website_crawls"
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["base_url"]),
        ]

    def __str__(self):
        return f"Crawl: {self.base_url}"


class CrawledPage(models.Model):
    """
    Represents an individual web page crawled.
    """

    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"
    STATUS_SKIPPED = "skipped"

    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    crawl = models.ForeignKey(
        WebsiteCrawl,
        on_delete=models.CASCADE,
        related_name="pages",
        db_index=True,
    )

    url = models.URLField(max_length=2000)
    title = models.CharField(max_length=1000, blank=True)
    content_text = models.TextField(blank=True)
    content_html = models.TextField(blank=True)

    word_count = models.PositiveIntegerField(default=0)
    depth = models.PositiveIntegerField(default=0)
    status_code = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_SUCCESS)

    is_embedded = models.BooleanField(default=False)
    crawled_at = models.DateTimeField(auto_now_add=True)

    objects = CrawledPageManager()

    class Meta:
        db_table = "crawled_pages"
        ordering = ["-crawled_at"]
        unique_together = [("crawl", "url")]
        indexes = [
            models.Index(fields=["crawl", "is_embedded"]),
            models.Index(fields=["url"]),
            models.Index(fields=["status"]),
        ]

    def __str__(self):
        return f"{self.title or self.url}"


class Document(models.Model):
    """
    Represents an uploaded document (PDF, DOCX, TXT).
    """

    FILE_TYPE_PDF = "pdf"
    FILE_TYPE_DOCX = "docx"
    FILE_TYPE_TXT = "txt"

    FILE_TYPES = [
        (FILE_TYPE_PDF, "PDF"),
        (FILE_TYPE_DOCX, "DOCX"),
        (FILE_TYPE_TXT, "TXT"),
    ]

    knowledge_source = models.OneToOneField(
        KnowledgeSource,
        on_delete=models.CASCADE,
        related_name="document",
        primary_key=True,
    )

    job = models.ForeignKey(
        "core.Job",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="document_task",
    )

    file = models.FileField(upload_to="documents/%Y/%m/%d/")
    file_name = models.CharField(max_length=500)
    file_type = models.CharField(max_length=10, choices=FILE_TYPES)
    file_size = models.BigIntegerField(validators=[MinValueValidator(1)])
    file_hash = models.CharField(max_length=64, blank=True, db_index=True)  # SHA256 checksum

    extracted_text = models.TextField(blank=True)
    word_count = models.PositiveIntegerField(default=0)
    page_count = models.PositiveIntegerField(default=0)

    is_embedded = models.BooleanField(default=False)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "documents"
        indexes = [
            models.Index(fields=["file_type"]),
            models.Index(fields=["is_embedded"]),
        ]

    def __str__(self):
        return self.file_name

    def save(self, *args, **kwargs):
        if self.file and not self.file_hash:
            self.file_hash = hashlib.sha256(self.file.read()).hexdigest()
        super().save(*args, **kwargs)


class TextSnippet(models.Model):
    """
    A block of text pasted directly into the knowledge base.

    Parallels Document / WebsiteCrawl: a OneToOne child of KnowledgeSource
    that holds the raw content. No file, no crawl — the user types/pastes the
    text and we chunk + embed it directly. `content_hash` lets edits skip a
    re-index when the text is unchanged.
    """

    knowledge_source = models.OneToOneField(
        KnowledgeSource,
        on_delete=models.CASCADE,
        related_name="text_snippet",
        primary_key=True,
    )

    job = models.ForeignKey(
        "core.Job",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="text_task",
    )

    content = models.TextField()
    content_hash = models.CharField(max_length=64, blank=True, db_index=True)  # SHA256 of content
    word_count = models.PositiveIntegerField(default=0)

    is_embedded = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "text_snippets"
        indexes = [
            models.Index(fields=["is_embedded"]),
            models.Index(fields=["content_hash"]),
        ]

    def __str__(self):
        return f"TextSnippet ({self.knowledge_source.title})"

    @staticmethod
    def hash_content(text: str) -> str:
        return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


EMBED_DIM = 1536  # text-embedding-3-small
class Embedding(models.Model):
    """
    Vector embeddings for text chunks (document or website content).
    Uses pgvector's VectorField + HNSW index for fast ANN search.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    knowledge_source = models.ForeignKey(
        KnowledgeSource,
        on_delete=models.CASCADE,
        related_name="embeddings",
        db_index=True,
    )
    page = models.ForeignKey(
        CrawledPage,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="embeddings",
    )
    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="embeddings",
    )

    content = models.TextField()
    chunk_index = models.PositiveIntegerField(default=0)

    # ✅ Vector field instead of JSON
    embedding_vector = VectorField(dimensions=EMBED_DIM)

    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "embeddings"
        ordering = ["knowledge_source", "chunk_index"]
        indexes = [
            # helpful secondary indexes you already had
            models.Index(fields=["knowledge_source", "chunk_index"]),
            models.Index(fields=["page"]),
            models.Index(fields=["document"]),
            GinIndex(fields=["metadata"]),
            # ✅ HNSW ANN index - opclass goes in the name parameter
            HnswIndex(
                name="embeddings_vector_idx",  # Add explicit name
                fields=["embedding_vector"],
                m=16,
                ef_construction=200,
                opclasses=["vector_cosine_ops"],  # Note: opclasses (plural) as a list
            ),
        ]
        constraints = [
            models.CheckConstraint(
                check=~models.Q(chunk_index__lt=0),
                name="embedding_chunk_index_nonnegative",
            ),
        ]

    def __str__(self):
        return f"Embedding {self.chunk_index} ({self.knowledge_source.title})"