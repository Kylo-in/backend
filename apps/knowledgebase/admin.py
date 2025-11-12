# ==========================================================
# File: apps/knowledgebase/admin.py
# ==========================================================
from django.contrib import admin
from .models import KnowledgeSource, WebsiteCrawl, CrawledPage, Document, Embedding


class EmbeddingInline(admin.TabularInline):
    """Inline display for embeddings under a KnowledgeSource."""
    model = Embedding
    extra = 0
    readonly_fields = ['content', 'chunk_index', 'created_at']
    can_delete = False
    show_change_link = True
    ordering = ['chunk_index']


@admin.register(KnowledgeSource)
class KnowledgeSourceAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'user', 'source_type', 'title',
        'is_processing', 'is_indexed', 'created_at'
    ]
    list_filter = ['source_type', 'is_processing', 'is_indexed', 'created_at']
    search_fields = ['user__email', 'title']
    readonly_fields = ['id', 'created_at', 'updated_at', 'total_content_size']
    ordering = ['-created_at']
    raw_id_fields = ['user']
    inlines = [EmbeddingInline]
    list_per_page = 50


@admin.register(WebsiteCrawl)
class WebsiteCrawlAdmin(admin.ModelAdmin):
    list_display = [
        'knowledge_source', 'base_url', 'status',
        'pages_crawled', 'pages_failed', 'started_at', 'completed_at'
    ]
    list_filter = ['status', 'started_at']
    search_fields = ['base_url', 'knowledge_source__user__email']
    readonly_fields = ['started_at', 'completed_at']
    ordering = ['-started_at']
    raw_id_fields = ['knowledge_source']
    list_per_page = 50


@admin.register(CrawledPage)
class CrawledPageAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'url', 'title', 'word_count',
        'status', 'is_embedded', 'crawled_at'
    ]
    list_filter = ['status', 'is_embedded', 'crawled_at']
    search_fields = ['url', 'title']
    readonly_fields = ['id', 'crawled_at']
    ordering = ['-crawled_at']
    raw_id_fields = ['crawl']
    list_per_page = 50


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = [
        'knowledge_source', 'file_name', 'file_type',
        'file_size', 'word_count', 'is_embedded', 'uploaded_at'
    ]
    list_filter = ['file_type', 'is_embedded', 'uploaded_at']
    search_fields = ['file_name', 'knowledge_source__user__email']
    readonly_fields = ['uploaded_at', 'processed_at']
    ordering = ['-uploaded_at']
    raw_id_fields = ['knowledge_source']
    list_per_page = 50


@admin.register(Embedding)
class EmbeddingAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'knowledge_source', 'chunk_index',
        'content_preview', 'page', 'document', 'created_at'
    ]
    list_filter = ['created_at']
    search_fields = ['knowledge_source__title', 'content']
    readonly_fields = ['id', 'created_at']
    ordering = ['knowledge_source', 'chunk_index']
    raw_id_fields = ['knowledge_source', 'page', 'document']
    list_per_page = 50

    def content_preview(self, obj):
        """Truncate long text for readability."""
        return obj.content[:100] + '...' if len(obj.content) > 100 else obj.content
    content_preview.short_description = 'Content'
