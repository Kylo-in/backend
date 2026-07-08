# apps/blog/admin.py
#
# The Django admin IS the blog CMS: write posts in Markdown, manage taxonomy,
# publish/schedule, and review captured leads.

import csv

from django.contrib import admin
from django.conf import settings
from django.utils import timezone
from django.utils.html import format_html

from apps.blog.models import Author, Category, Tag, Post, NewsletterSubscriber

MARKETING_SITE_URL = getattr(settings, "MARKETING_SITE_URL", "https://kylo.in").rstrip("/")


@admin.register(Author)
class AuthorAdmin(admin.ModelAdmin):
    list_display = ("name", "title", "slug")
    search_fields = ("name", "title", "bio")
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields = ("user",)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "post_count")
    search_fields = ("name", "description")
    prepopulated_fields = {"slug": ("name",)}

    @admin.display(description="posts")
    def post_count(self, obj):
        return obj.posts.count()


@admin.register(Tag)
class TagAdmin(admin.ModelAdmin):
    list_display = ("name", "slug")
    search_fields = ("name",)
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Post)
class PostAdmin(admin.ModelAdmin):
    list_display = ("title", "status_badge", "category", "author", "published_at", "featured")
    list_filter = ("status", "featured", "category", "tags")
    search_fields = ("title", "excerpt", "body_markdown")
    prepopulated_fields = {"slug": ("title",)}
    autocomplete_fields = ("author", "category")
    filter_horizontal = ("tags",)
    date_hierarchy = "published_at"
    list_select_related = ("category", "author")
    readonly_fields = ("reading_time", "created_at", "updated_at", "preview_link", "html_preview")
    actions = ("make_published", "make_draft", "mark_featured", "unmark_featured")
    save_on_top = True

    fieldsets = (
        ("Content", {
            "fields": ("title", "slug", "excerpt", "body_markdown", "html_preview"),
        }),
        ("Media", {
            "fields": ("cover_image", "cover_image_alt"),
        }),
        ("Taxonomy & byline", {
            "fields": ("author", "category", "tags"),
        }),
        ("Publishing", {
            "fields": ("status", "published_at", "featured", "reading_time", "preview_link"),
        }),
        ("SEO", {
            "classes": ("collapse",),
            "fields": ("meta_title", "meta_description", "canonical_url", "og_image", "noindex"),
            "description": "Leave blank to fall back to title/excerpt/cover image.",
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields": ("created_at", "updated_at"),
        }),
    )

    @admin.display(description="status")
    def status_badge(self, obj):
        colors = {"published": "#16a34a", "scheduled": "#d97706", "draft": "#6b7280"}
        label = obj.get_status_display()
        if obj.status == Post.STATUS_PUBLISHED and not obj.is_live:
            label = "Published (future)"
        return format_html(
            '<b style="color:{}">{}</b>', colors.get(obj.status, "#6b7280"), label
        )

    @admin.display(description="View")
    def preview_link(self, obj):
        if not obj.slug:
            return "—"
        url = f"{MARKETING_SITE_URL}/blog/{obj.slug}"
        return format_html('<a href="{}" target="_blank" rel="noopener">Open /blog/{} ↗</a>', url, obj.slug)

    @admin.display(description="Rendered preview")
    def html_preview(self, obj):
        if not obj.body_html:
            return "Save to render the Markdown."
        return format_html(
            '<div style="max-width:760px;max-height:420px;overflow:auto;border:1px solid #e5e7eb;'
            'border-radius:8px;padding:12px 16px;background:#fff">{}</div>',
            format_html(obj.body_html),
        )

    @admin.action(description="Publish selected posts")
    def make_published(self, request, queryset):
        n = 0
        for post in queryset:
            post.status = Post.STATUS_PUBLISHED
            if post.published_at is None:
                post.published_at = timezone.now()
            post.save()
            n += 1
        self.message_user(request, f"Published {n} post(s).")

    @admin.action(description="Move selected posts to draft")
    def make_draft(self, request, queryset):
        n = queryset.update(status=Post.STATUS_DRAFT)
        self.message_user(request, f"Moved {n} post(s) to draft.")

    @admin.action(description="Mark as featured")
    def mark_featured(self, request, queryset):
        queryset.update(featured=True)

    @admin.action(description="Remove featured")
    def unmark_featured(self, request, queryset):
        queryset.update(featured=False)


@admin.register(NewsletterSubscriber)
class NewsletterSubscriberAdmin(admin.ModelAdmin):
    list_display = ("email", "name", "source", "is_active", "synced_to_crm", "created_at")
    list_filter = ("is_active", "synced_to_crm", "consent")
    search_fields = ("email", "name", "source")
    readonly_fields = ("created_at", "updated_at")
    actions = ("export_csv",)

    @admin.action(description="Export selected as CSV")
    def export_csv(self, request, queryset):
        from django.http import HttpResponse
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = "attachment; filename=subscribers.csv"
        w = csv.writer(resp)
        w.writerow(["email", "name", "source", "is_active", "synced_to_crm", "created_at"])
        for s in queryset:
            w.writerow([s.email, s.name, s.source, s.is_active, s.synced_to_crm, s.created_at.isoformat()])
        return resp
