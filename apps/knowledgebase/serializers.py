# ==========================================================
# File: apps/knowledgebase/serializers.py
# ==========================================================
from rest_framework import serializers
from django.db import transaction
from django.utils.text import slugify
from apps.knowledgebase.models import (
    KnowledgeSource, WebsiteCrawl, CrawledPage, Document
)
from apps.core.models import Job
from apps.core.tasks import trigger_queue_processing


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
    """Serializer for uploaded documents."""
    file_url = serializers.SerializerMethodField()
    file_size_mb = serializers.SerializerMethodField()

    class Meta:
        model = Document
        fields = [
            "file", "file_name", "file_type", "file_size", "file_size_mb",
            "word_count", "page_count", "is_embedded",
            "uploaded_at", "processed_at", "file_url",
        ]
        read_only_fields = [
            "file_name", "file_type", "file_size", "word_count",
            "page_count", "is_embedded", "uploaded_at", "processed_at",
        ]

    def get_file_url(self, obj):
        if obj.file:
            request = self.context.get("request")
            if request:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None

    def get_file_size_mb(self, obj):
        return round(obj.file_size / (1024 * 1024), 2)


class KnowledgeSourceSerializer(serializers.ModelSerializer):
    """Serializer for unified knowledge sources."""
    website_crawl = WebsiteCrawlSerializer(read_only=True)
    document = DocumentSerializer(read_only=True)
    total_content_size = serializers.IntegerField(read_only=True)

    class Meta:
        model = KnowledgeSource
        fields = [
            "id", "source_type", "title", "is_processing", "is_indexed",
            "error_message", "created_at", "updated_at",
            "website_crawl", "document", "total_content_size",
        ]
        read_only_fields = [
            "id", "is_processing", "is_indexed", "error_message",
            "created_at", "updated_at",
        ]


# ----------------------------------------------------------
# Create Serializers (Write)
# ----------------------------------------------------------
from rest_framework import serializers
from django.db import transaction
from django.utils.text import slugify
from apps.knowledgebase.models import KnowledgeSource, WebsiteCrawl
from apps.core.models import Job
from apps.core.tasks import trigger_queue_processing


class WebsiteCrawlCreateSerializer(serializers.Serializer):
    """Serializer for initiating a website crawl job."""
    base_url = serializers.URLField(required=True)
    max_pages = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    max_depth = serializers.IntegerField(default=3, min_value=1, max_value=5)
    title = serializers.CharField(required=False, max_length=500)

    def validate_base_url(self, value):
        """Ensure URL starts with http/https and is normalized."""
        if not value.startswith(("http://", "https://")):
            value = f"https://{value}"
        return value.rstrip("/")

    def create(self, validated_data):
        """Create knowledge source, crawl, and job records."""
        user = self.context["request"].user
        base_url = validated_data["base_url"]
        max_pages = validated_data.get("max_pages")
        if not max_pages or int(max_pages) <= 0:
            max_pages = None  # Unlimited crawl
        max_depth = validated_data.get("max_depth", 3)
        title = validated_data.get("title") or slugify(base_url)

        # Prevent duplicate sources for same user & URL
        if KnowledgeSource.objects.filter(
            user=user,
            source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
            title=title
        ).exists():
            raise serializers.ValidationError(
                "This website is already being processed or indexed."
            )

        with transaction.atomic():
            # ✅ Create knowledge source
            knowledge_source = KnowledgeSource.objects.create(
                user=user,
                source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
                title=title,
                is_processing=False,
            )

            # ✅ Create website crawl entry
            WebsiteCrawl.objects.create(
                knowledge_source=knowledge_source,
                base_url=base_url,
                max_pages=max_pages,
                max_depth=max_depth,
            )

            # ✅ Create crawling job
            Job.objects.create(
                user=user,
                job_type=Job.JOB_TYPE_CRAWL,
                knowledge_source=knowledge_source,
                progress_total=max_pages or 0,  # 0 = unlimited tracking
            )

        # ✅ Trigger background processing
        trigger_queue_processing()
        return knowledge_source
    


class DocumentUploadSerializer(serializers.Serializer):
    """Serializer for uploading a document knowledge source."""
    file = serializers.FileField(required=True)
    title = serializers.CharField(required=False, max_length=500)

    def validate_file(self, value):
        allowed_extensions = [".pdf", ".docx", ".txt"]
        max_size = 5 * 1024 * 1024  # 5 MB
        name = value.name.lower()

        if value.size > max_size:
            raise serializers.ValidationError(f"File exceeds 5MB limit ({round(value.size / (1024 * 1024), 2)} MB)")

        if not any(name.endswith(ext) for ext in allowed_extensions):
            raise serializers.ValidationError("Unsupported file type. Allowed: PDF, DOCX, TXT")
        return value

    def create(self, validated_data):
        user = self.context["request"].user
        file = validated_data["file"]
        title = validated_data.get("title") or file.name

        # Determine file type
        ext = file.name.lower().split(".")[-1]
        file_type_map = {
            "pdf": Document.FILE_TYPE_PDF,
            "docx": Document.FILE_TYPE_DOCX,
            "txt": Document.FILE_TYPE_TXT,
        }
        file_type = file_type_map.get(ext)
        if not file_type:
            raise serializers.ValidationError("Unsupported file type")

        # Deduplicate per user + filename
        if KnowledgeSource.objects.filter(user=user, title=title, source_type=KnowledgeSource.SOURCE_TYPE_DOCUMENT).exists():
            raise serializers.ValidationError("A document with this title already exists.")

        with transaction.atomic():
            knowledge_source = KnowledgeSource.objects.create(
                user=user,
                source_type=KnowledgeSource.SOURCE_TYPE_DOCUMENT,
                title=title,
                is_processing=False,
            )

            Document.objects.create(
                knowledge_source=knowledge_source,
                file=file,
                file_name=file.name,
                file_type=file_type,
                file_size=file.size,
            )

            Job.objects.create(
                user=user,
                job_type=Job.JOB_TYPE_DOCUMENT,
                knowledge_source=knowledge_source,
                progress_total=100,
            )

        # Trigger background job processing
        trigger_queue_processing()
        return knowledge_source
