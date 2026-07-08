# apps/blog/models.py
#
# Marketing blog content model. Authored in the Django admin (the CMS),
# rendered from Markdown to sanitized HTML on save, served read-only to the
# public marketing site (kylo.in) which prerenders each post to static HTML for
# SEO. Lead capture (NewsletterSubscriber) lives here too so blog CTAs feed the
# account's lead pipeline.

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from apps.blog.services.markdown_render import (
    plain_text,
    reading_time_minutes,
    render_markdown,
    truncate_words,
)
from apps.blog.storages import public_media_storage


class TimeStamped(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


def _unique_slug(model, value, instance_pk, max_length=220):
    """A slugified, collision-free slug for `value` within `model`."""
    base = (slugify(value) or "post")[:max_length].rstrip("-")
    slug = base
    i = 2
    qs = model.objects.all()
    if instance_pk is not None:
        qs = qs.exclude(pk=instance_pk)
    while qs.filter(slug=slug).exists():
        suffix = f"-{i}"
        slug = f"{base[:max_length - len(suffix)]}{suffix}"
        i += 1
    return slug


class Author(TimeStamped):
    """A byline. Optionally linked to a User, but decoupled so marketing can
    publish under personas without every author being a dashboard account."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="blog_authors",
    )
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    title = models.CharField(max_length=140, blank=True, help_text="e.g. Head of Growth")
    bio = models.TextField(blank=True)
    avatar = models.ImageField(upload_to="blog/authors/", blank=True, null=True, storage=public_media_storage)
    twitter = models.URLField(blank=True)
    linkedin = models.URLField(blank=True)
    website = models.URLField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Author, self.name, self.pk, 140)
        super().save(*args, **kwargs)


class Category(TimeStamped):
    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    description = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Category, self.name, self.pk, 100)
        super().save(*args, **kwargs)


class Tag(TimeStamped):
    name = models.CharField(max_length=60, unique=True)
    slug = models.SlugField(max_length=80, unique=True, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Tag, self.name, self.pk, 80)
        super().save(*args, **kwargs)


class PublishedPostManager(models.Manager):
    def live(self):
        """Posts that should be publicly visible right now."""
        return self.filter(
            status=Post.STATUS_PUBLISHED,
            published_at__isnull=False,
            published_at__lte=timezone.now(),
        )


class Post(TimeStamped):
    STATUS_DRAFT = "draft"
    STATUS_SCHEDULED = "scheduled"
    STATUS_PUBLISHED = "published"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_SCHEDULED, "Scheduled"),
        (STATUS_PUBLISHED, "Published"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, blank=True,
                            help_text="URL: /blog/<slug>. Auto-filled from the title.")
    excerpt = models.CharField(
        max_length=300, blank=True,
        help_text="1–2 sentence summary for cards and search results.",
    )

    body_markdown = models.TextField(help_text="Write in Markdown.")
    body_html = models.TextField(blank=True, editable=False)

    cover_image = models.ImageField(upload_to="blog/covers/", blank=True, null=True, storage=public_media_storage)
    cover_image_alt = models.CharField(max_length=200, blank=True)

    author = models.ForeignKey(
        Author, on_delete=models.SET_NULL, null=True, blank=True, related_name="posts",
    )
    category = models.ForeignKey(
        Category, on_delete=models.SET_NULL, null=True, blank=True, related_name="posts",
    )
    tags = models.ManyToManyField(Tag, blank=True, related_name="posts")

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True,
    )
    published_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text="Set automatically when first published; editable for backdating/scheduling.",
    )
    featured = models.BooleanField(default=False, help_text="Pin to the top of the blog index.")
    reading_time = models.PositiveIntegerField(default=1, editable=False, help_text="Minutes.")

    # ── SEO overrides (fall back to title/excerpt/cover when blank) ──
    meta_title = models.CharField(max_length=70, blank=True, help_text="≤60 chars ideal. Defaults to title.")
    meta_description = models.CharField(max_length=200, blank=True, help_text="≤160 chars ideal. Defaults to excerpt.")
    canonical_url = models.URLField(blank=True, help_text="Only if this post is syndicated from elsewhere.")
    og_image = models.ImageField(upload_to="blog/og/", blank=True, null=True, storage=public_media_storage, help_text="Social share image; defaults to cover.")
    noindex = models.BooleanField(default=False, help_text="Hide from search engines.")

    objects = PublishedPostManager()

    class Meta:
        ordering = ["-published_at", "-created_at"]
        indexes = [
            models.Index(fields=["status", "published_at"]),
            models.Index(fields=["featured", "published_at"]),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Post, self.title, self.pk, 220)
        # Auto-stamp the first publish time.
        if self.status == self.STATUS_PUBLISHED and self.published_at is None:
            self.published_at = timezone.now()
        # Render + derive from Markdown every save so the cache never drifts.
        self.body_html = render_markdown(self.body_markdown)
        self.reading_time = reading_time_minutes(self.body_markdown)
        if not self.excerpt:
            self.excerpt = truncate_words(plain_text(self.body_html), 200)
        super().save(*args, **kwargs)

    # ── Convenience for serializers / prerender ──
    @property
    def is_live(self) -> bool:
        return (
            self.status == self.STATUS_PUBLISHED
            and self.published_at is not None
            and self.published_at <= timezone.now()
        )

    @property
    def seo_title(self) -> str:
        return self.meta_title or self.title

    @property
    def seo_description(self) -> str:
        return self.meta_description or self.excerpt or truncate_words(plain_text(self.body_html), 160)


class NewsletterSubscriber(TimeStamped):
    """A lead captured from the blog (newsletter box / post CTA). Kept simple:
    email + where it came from + a flag for downstream CRM sync."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=120, blank=True)
    source = models.CharField(
        max_length=200, blank=True,
        help_text="Where they subscribed, e.g. a post slug or 'blog-footer'.",
    )
    consent = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    synced_to_crm = models.BooleanField(default=False, db_index=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.email
