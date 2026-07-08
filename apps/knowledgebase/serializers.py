# apps/knowledgebase/serializers.py
from rest_framework import serializers
from django.db import transaction
from django.utils.text import slugify
from urllib.parse import urlparse
from apps.knowledgebase.models import (
    KnowledgeSource, WebsiteCrawl, CrawledPage, Document, TextSnippet,
)
from apps.core.models import Job
from apps.core.tasks import trigger_queue_processing


# Hard cap on uploaded file size (per file). 25 MB is more than enough
# for a typical KB document; anything bigger should be split client-side.
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def _sha256_file(f) -> str:
    """Streaming SHA-256 of an uploaded file's bytes (the document identity for
    dedupe). Rewinds before and after so downstream saves still read from 0."""
    import hashlib
    h = hashlib.sha256()
    try:
        f.seek(0)
    except Exception:
        pass
    for chunk in f.chunks() if hasattr(f, "chunks") else iter(lambda: f.read(1024 * 1024), b""):
        h.update(chunk)
    try:
        f.seek(0)
    except Exception:
        pass
    return h.hexdigest()


def _account_owner(context):
    """Resolve the ACCOUNT OWNER for the requesting user.

    Knowledge sources belong to the account owner (exactly like chatbots), so
    a team member's uploads land on the owner's account and the whole team —
    plus the billing gates and RAG retrieval — operate on one shared knowledge
    base. Without this, a member's sources were keyed to the member and stayed
    invisible to the owner and the rest of the team.
    """
    from apps.users.services.team import account_owner
    request = context.get("request")
    user = getattr(request, "user", None)
    return account_owner(user) if user is not None else None
ALLOWED_EXTENSIONS = {"pdf", "docx", "txt"}

# Pasted-text bounds. Min keeps junk/empty out of the index; max bounds
# embedding cost + keeps a single source within sane token budgets.
TEXT_MIN_CHARS = 20
TEXT_MAX_CHARS = 100_000


def _normalize_text(value: str) -> str:
    """Trim and normalize newlines so hashing + chunking are stable."""
    value = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    return value.strip()


def _validate_text_content(value: str) -> str:
    text = _normalize_text(value)
    if len(text) < TEXT_MIN_CHARS:
        raise serializers.ValidationError(
            f"Text is too short — please paste at least {TEXT_MIN_CHARS} characters."
        )
    if len(text) > TEXT_MAX_CHARS:
        raise serializers.ValidationError(
            f"Text is too long ({len(text):,} chars). "
            f"Maximum is {TEXT_MAX_CHARS:,}. Split it into multiple text sources."
        )
    return text


# ----------------------------------------------------------
# Basic Serializers (Read-Only)
# ----------------------------------------------------------
class CrawledPageSerializer(serializers.ModelSerializer):
    """Serializer for crawled pages."""
    class Meta:
        model = CrawledPage
        fields = [
            "id", "url", "title", "word_count", "depth",
            "status_code", "status", "is_embedded", "crawled_at"
        ]
        read_only_fields = fields


class WebsiteCrawlSerializer(serializers.ModelSerializer):
    """Serializer for website crawl metadata."""
    pages = CrawledPageSerializer(many=True, read_only=True)
    pages_count = serializers.SerializerMethodField()

    class Meta:
        model = WebsiteCrawl
        fields = [
            "base_url", "max_pages", "max_depth", "status",
            "pages_found", "pages_crawled", "pages_failed",
            "current_url", "started_at", "completed_at",
            "pages", "pages_count",
        ]
        read_only_fields = [
            "status", "pages_found", "pages_crawled", "pages_failed",
            "current_url", "started_at", "completed_at",
        ]

    def get_pages_count(self, obj):
        return obj.pages.count()


class DocumentSerializer(serializers.ModelSerializer):
    """Read serializer for an uploaded document (no extracted_text in payload)."""
    file_url = serializers.SerializerMethodField()

    class Meta:
        model  = Document
        fields = [
            "file_name", "file_type", "file_size",
            "word_count", "page_count", "is_embedded",
            "uploaded_at", "processed_at", "file_url",
        ]
        read_only_fields = fields

    def get_file_url(self, obj):
        # Return the storage URL if a request is in context (absolute URL),
        # otherwise the bare path. The frontend usually doesn't need this
        # but it's cheap and helps debugging.
        try:
            url = obj.file.url if obj.file else None
        except Exception:
            return None
        if not url:
            return None
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request else url


class TextSnippetSerializer(serializers.ModelSerializer):
    """Read serializer for a pasted-text source (includes content for editing)."""
    char_count = serializers.SerializerMethodField()

    class Meta:
        model  = TextSnippet
        fields = [
            "content", "char_count", "word_count",
            "is_embedded", "created_at", "processed_at",
        ]
        read_only_fields = fields

    def get_char_count(self, obj):
        return len(obj.content or "")


class KnowledgeSourceSerializer(serializers.ModelSerializer):
    """Serializer for unified knowledge sources."""
    website_crawl       = WebsiteCrawlSerializer(read_only=True)
    document            = DocumentSerializer(read_only=True)
    text_snippet        = TextSnippetSerializer(read_only=True)
    total_content_size  = serializers.IntegerField(read_only=True)
    total_characters    = serializers.IntegerField(read_only=True)
    latest_job          = serializers.SerializerMethodField()
    # Per-attachment pause for THIS bot — present only when the list view is
    # scoped with ?chatbot= (annotated there). Library refactor: is_active on
    # the source is global; the bot tab must show the attachment's state.
    attachment_active   = serializers.SerializerMethodField()

    class Meta:
        model = KnowledgeSource
        fields = [
            "id", "source_type", "title",
            "is_processing", "is_indexed", "is_active",
            "error_message", "created_at", "updated_at",
            "website_crawl", "document", "text_snippet", "total_content_size",
            "total_characters", "latest_job", "attachment_active",
        ]
        # `is_active` is writable so the frontend can pause/resume a source.
        # Everything else stays server-managed.
        read_only_fields = [
            "id", "is_processing", "is_indexed", "error_message",
            "created_at", "updated_at",
        ]

    def get_attachment_active(self, obj):
        val = getattr(obj, "attachment_active", None)
        return bool(val) if val is not None else None

    def get_latest_job(self, obj):
        """Surface the most recent Job row so the UI can render progress."""
        job = obj.jobs.order_by("-queued_at").first() if hasattr(obj, "jobs") else None
        if not job:
            return None
        return {
            "id":                  str(job.id),
            "job_type":            job.job_type,
            "status":              job.status,
            "progress_percentage": job.progress_percentage,
            "progress_message":    job.progress_message,
            "started_at":          job.started_at,
            "completed_at":        job.completed_at,
        }


# ----------------------------------------------------------
# Create Serializers (Write)
# ----------------------------------------------------------
class WebsiteCrawlCreateSerializer(serializers.Serializer):
    """Serializer for initiating a website crawl job."""
    base_url = serializers.URLField(required=True)
    max_pages = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    max_depth = serializers.IntegerField(default=3, min_value=1, max_value=5)
    title = serializers.CharField(required=False, max_length=500)
    # Required: every source must belong to a chatbot now.
    chatbot = serializers.UUIDField(required=True)

    def validate_base_url(self, value):
        """Ensure URL is http/https, normalized, and points at a PUBLIC host.

        The crawl result is stored in the KB and surfaced through the public
        chat widget, so an unguarded URL is a read-SSRF/exfiltration vector
        (cloud metadata, localhost, RFC-1918). Block non-public targets at the
        door; the fetch transport re-checks every redirect/discovered URL too.
        """
        from apps.core.ssrf import assert_public_url, SSRFError

        if not value.startswith(("http://", "https://")):
            value = f"https://{value}"
        value = value.rstrip("/")
        try:
            assert_public_url(value)
        except SSRFError:
            raise serializers.ValidationError(
                "That address can't be crawled. Use a public website URL — "
                "internal, localhost, and private-network addresses aren't allowed."
            )
        return value

    def validate_chatbot(self, value):
        from apps.chatbots.models import Chatbot
        user = _account_owner(self.context)
        try:
            return Chatbot.objects.get(id=value, user=user, is_deleted=False)
        except Chatbot.DoesNotExist:
            raise serializers.ValidationError("Chatbot not found or not owned by this user.")

    def create(self, validated_data):
        """Create knowledge source, crawl, and job records."""
        user = _account_owner(self.context)
        from django.conf import settings
        cap = getattr(settings, "MAX_CRAWL_PAGES", 500)
        base_url = validated_data["base_url"]
        max_pages = validated_data.get("max_pages")
        if not max_pages or int(max_pages) <= 0:
            # Blank → use the cap as the default, NOT an unbounded crawl.
            max_pages = cap
        else:
            # Never let a client request more than the configured ceiling.
            max_pages = min(int(max_pages), cap)
        max_depth = validated_data.get("max_depth", 3)
        # Don't slugify the URL — that mangles "https://kylo.in" into
        # "httpskyloin". Use the hostname (path included for sub-paths) so
        # the title is something a human will recognise. The full base_url
        # is still stored separately on WebsiteCrawl.
        provided_title = (validated_data.get("title") or "").strip()
        if provided_title:
            title = provided_title
        else:
            parsed = urlparse(base_url)
            hostname = parsed.netloc or base_url
            path = parsed.path.rstrip("/")
            title = (hostname + path)[:500] if path and path != "/" else hostname[:500]
        chatbot = validated_data["chatbot"]

        # Account-wide identity. The VIEW attaches an existing same-URL source
        # before gating, so reaching create() normally means it's new for the
        # account; the try/except only guards the rare create-time race (two
        # members add the same URL at once) — the loser attaches the winner's
        # source instead of duplicating the crawl.
        from django.db import IntegrityError
        from apps.knowledgebase.identity import website_key
        from apps.knowledgebase.services.library_service import reuse_if_exists

        content_key = website_key(base_url)
        by_user = getattr(self.context.get("request"), "user", None)
        self._reused = False

        try:
            with transaction.atomic():
                knowledge_source = KnowledgeSource.objects.create(
                    user=user,
                    chatbot=chatbot,
                    source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
                    title=title,
                    is_processing=False,
                    content_key=content_key,
                )

                WebsiteCrawl.objects.create(
                    knowledge_source=knowledge_source,
                    base_url=base_url,
                    max_pages=max_pages,
                    max_depth=max_depth,
                )

                # Legacy code path — no longer auto-queues a job. The new flow
                # requires the client to call /discover then /build explicitly.
        except IntegrityError:
            existing = reuse_if_exists(user, chatbot, content_key, by_user=by_user)
            if existing is None:
                raise
            self._reused = True
            return existing

        return knowledge_source


# ----------------------------------------------------------
# Document Upload Serializer
# ----------------------------------------------------------
class DocumentUploadSerializer(serializers.Serializer):
    """
    Accepts a multipart file + optional title + the target chatbot id.
    Creates the KnowledgeSource(type=document) scoped to that bot, the
    Document row, and a Job, then returns a KnowledgeSourceSerializer.
    """
    file    = serializers.FileField(required=True)
    title   = serializers.CharField(required=False, allow_blank=True, max_length=500)
    chatbot = serializers.UUIDField(required=True)

    def validate_chatbot(self, value):
        from apps.chatbots.models import Chatbot
        user = _account_owner(self.context)
        try:
            return Chatbot.objects.get(id=value, user=user, is_deleted=False)
        except Chatbot.DoesNotExist:
            raise serializers.ValidationError("Chatbot not found or not owned by this user.")

    def validate_file(self, file):
        # Size cap
        if file.size and file.size > MAX_UPLOAD_BYTES:
            raise serializers.ValidationError(
                f"File is too large. Maximum size is {MAX_UPLOAD_BYTES // (1024*1024)} MB."
            )
        # Extension check — we trust extension for routing, but the parser
        # will fail loudly on a corrupt file regardless.
        name = (file.name or "").lower()
        ext = name.rsplit(".", 1)[-1] if "." in name else ""
        if ext not in ALLOWED_EXTENSIONS:
            raise serializers.ValidationError(
                f"Unsupported file type '.{ext}'. Allowed: PDF, DOCX, TXT."
            )
        return file

    def create(self, validated_data):
        from django.utils import timezone
        from django.db import IntegrityError
        from apps.knowledgebase.identity import document_key
        from apps.knowledgebase.services.library_service import reuse_if_exists

        user    = _account_owner(self.context)
        file    = validated_data["file"]
        title   = (validated_data.get("title") or "").strip()
        chatbot = validated_data["chatbot"]

        ext = file.name.rsplit(".", 1)[-1].lower()
        file_type = ext if ext in ALLOWED_EXTENSIONS else "txt"

        # Derive a stable title — fall back to the file name minus extension.
        if not title:
            title = file.name.rsplit(".", 1)[0][:500] or "Untitled document"

        # Content identity = SHA-256 of the file bytes, so the SAME file dedupes
        # even under a different filename (edge 7), and two different files that
        # happen to share a name stay distinct (edge 8). The view attaches an
        # existing copy before gating and passes the hash it already computed so
        # we don't re-read a large upload.
        file_hash = getattr(self, "_precomputed_file_hash", None) or _sha256_file(file)
        content_key = document_key(file_hash)
        by_user = getattr(self.context.get("request"), "user", None)
        self._reused = False

        try:
            with transaction.atomic():
                knowledge_source = KnowledgeSource.objects.create(
                    user           = user,
                    chatbot        = chatbot,
                    source_type    = KnowledgeSource.SOURCE_TYPE_DOCUMENT,
                    title          = title,
                    is_processing  = True,
                    is_indexed     = False,
                    content_key    = content_key,
                )

                document = Document.objects.create(
                    knowledge_source = knowledge_source,
                    file             = file,
                    file_name        = file.name[:500],
                    file_type        = file_type,
                    file_size        = file.size or 0,
                    file_hash        = file_hash,
                )

                job = Job.objects.create(
                    user             = user,
                    job_type         = Job.JOB_TYPE_DOCUMENT,
                    knowledge_source = knowledge_source,
                    status           = Job.STATUS_QUEUED,
                    progress_total   = 100,
                    queued_at        = timezone.now(),
                )
                document.job = job
                document.save(update_fields=["job"])
        except IntegrityError:
            existing = reuse_if_exists(user, chatbot, content_key, by_user=by_user)
            if existing is None:
                raise
            self._reused = True
            self._created_source = existing
            self._created_job    = None
            return existing

        # Kick the queue after the row is committed so the worker sees it.
        def _kick():
            try:
                trigger_queue_processing()
            except Exception:
                pass

        transaction.on_commit(_kick)

        # Stash so create() in the view can return a nested payload.
        self._created_source = knowledge_source
        self._created_job    = job
        return knowledge_source


# ----------------------------------------------------------
# Pasted-Text Source Serializers
# ----------------------------------------------------------
def _queue_text_job(user, knowledge_source, snippet):
    """Create + enqueue a JOB_TYPE_TEXT job and kick the worker on commit."""
    from django.utils import timezone

    job = Job.objects.create(
        user             = user,
        job_type         = Job.JOB_TYPE_TEXT,
        knowledge_source = knowledge_source,
        status           = Job.STATUS_QUEUED,
        progress_total   = 100,
        queued_at        = timezone.now(),
    )
    snippet.job = job
    snippet.save(update_fields=["job"])

    def _kick():
        try:
            trigger_queue_processing()
        except Exception:
            pass

    transaction.on_commit(_kick)
    return job


class TextSourceCreateSerializer(serializers.Serializer):
    """Create a KnowledgeSource(type=text) + TextSnippet + queue a text job."""
    title   = serializers.CharField(required=False, allow_blank=True, max_length=500)
    content = serializers.CharField(required=True)
    chatbot = serializers.UUIDField(required=True)

    def validate_content(self, value):
        return _validate_text_content(value)

    def validate_chatbot(self, value):
        from apps.chatbots.models import Chatbot
        user = _account_owner(self.context)
        try:
            return Chatbot.objects.get(id=value, user=user, is_deleted=False)
        except Chatbot.DoesNotExist:
            raise serializers.ValidationError("Chatbot not found or not owned by this user.")

    def create(self, validated_data):
        from django.db import IntegrityError
        from apps.knowledgebase.identity import text_key
        from apps.knowledgebase.services.library_service import reuse_if_exists

        user    = _account_owner(self.context)
        content = validated_data["content"]   # already normalized + validated
        chatbot = validated_data["chatbot"]
        title   = (validated_data.get("title") or "").strip()
        if not title:
            # Derive a title from the first line / words of the content.
            first_line = content.splitlines()[0].strip() if content else ""
            title = (first_line[:80] or "Pasted text")[:500]

        content_hash = TextSnippet.hash_content(content)
        content_key  = text_key(content_hash)
        by_user = getattr(self.context.get("request"), "user", None)
        self._reused = False

        # Account-wide dedupe: identical text already trained anywhere in the
        # account → attach it to this bot instead of re-embedding (edge 7 for
        # text). Runs before the create so it never re-indexes a duplicate.
        existing = reuse_if_exists(user, chatbot, content_key, by_user=by_user)
        if existing is not None:
            self._reused = True
            self._created_source = existing
            self._created_job    = None
            return existing

        try:
            with transaction.atomic():
                knowledge_source = KnowledgeSource.objects.create(
                    user          = user,
                    chatbot       = chatbot,
                    source_type   = KnowledgeSource.SOURCE_TYPE_TEXT,
                    title         = title,
                    is_processing = True,
                    is_indexed    = False,
                    content_key   = content_key,
                )
                snippet = TextSnippet.objects.create(
                    knowledge_source = knowledge_source,
                    content          = content,
                    content_hash     = content_hash,
                    word_count       = len(content.split()),
                )
                job = _queue_text_job(user, knowledge_source, snippet)
        except IntegrityError:
            existing = reuse_if_exists(user, chatbot, content_key, by_user=by_user)
            if existing is None:
                raise
            self._reused = True
            self._created_source = existing
            self._created_job    = None
            return existing

        self._created_source = knowledge_source
        self._created_job    = job
        return knowledge_source


class TextSourceUpdateSerializer(serializers.Serializer):
    """
    Edit a text source. `title` and/or `content` are optional.
    A content change triggers an atomic re-index; an unchanged content hash
    is a no-op (no re-embed). Title-only edits don't re-index.
    """
    title   = serializers.CharField(required=False, allow_blank=True, max_length=500)
    content = serializers.CharField(required=False)

    def validate_content(self, value):
        return _validate_text_content(value)

    def update(self, instance, validated_data):
        # instance is the KnowledgeSource
        user    = _account_owner(self.context)
        snippet = instance.text_snippet
        changed_fields = []
        reindex = False

        if "title" in validated_data:
            new_title = (validated_data["title"] or "").strip()
            if new_title and new_title != instance.title:
                instance.title = new_title
                changed_fields.append("title")

        if "content" in validated_data:
            from apps.knowledgebase.identity import text_key
            from apps.knowledgebase.services.library_service import find_existing_source
            new_content = validated_data["content"]  # normalized + validated
            new_hash = TextSnippet.hash_content(new_content)
            if new_hash != snippet.content_hash:
                # Identity follows content. If the edited text now matches a
                # DIFFERENT library source, refuse rather than violate the
                # (user, content_key) uniqueness — the user should attach that
                # source instead of duplicating it.
                new_key = text_key(new_hash)
                clash = find_existing_source(user, new_key)
                if clash is not None and clash.id != instance.id:
                    raise serializers.ValidationError(
                        "That exact text already exists as another source in your "
                        "library. Attach that source instead of duplicating it."
                    )
                snippet.content      = new_content
                snippet.content_hash = new_hash
                snippet.word_count   = len(new_content.split())
                snippet.is_embedded  = False
                snippet.save(update_fields=[
                    "content", "content_hash", "word_count", "is_embedded",
                ])
                instance.content_key = new_key
                changed_fields.append("content_key")
                reindex = True

        if changed_fields:
            from django.db import IntegrityError
            try:
                instance.save(update_fields=changed_fields + ["updated_at"])
            except IntegrityError:
                # Lost a race: another source claimed this content_key between
                # the pre-check above and this save. Surface the same clean
                # guidance instead of a 500.
                raise serializers.ValidationError(
                    "That exact text already exists as another source in your "
                    "library. Attach that source instead of duplicating it."
                )

        if reindex:
            with transaction.atomic():
                instance.is_processing = True
                instance.is_indexed    = False
                instance.error_message = ""
                instance.save(update_fields=[
                    "is_processing", "is_indexed", "error_message", "updated_at",
                ])
                self._job = _queue_text_job(user, instance, snippet)
        else:
            self._job = None

        self._reindexed = reindex
        return instance
