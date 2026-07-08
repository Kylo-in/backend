# apps/blog/serializers.py
from rest_framework import serializers

from apps.blog.models import Author, Category, Tag, Post, NewsletterSubscriber


def _abs_media(context, filefield):
    """Absolute URL for an image field (needed for OG tags + the static site)."""
    if not filefield:
        return None
    url = filefield.url
    request = context.get("request") if context else None
    if request is not None:
        return request.build_absolute_uri(url)
    return url


class AuthorSerializer(serializers.ModelSerializer):
    avatar = serializers.SerializerMethodField()

    class Meta:
        model = Author
        fields = ["name", "slug", "title", "bio", "avatar", "twitter", "linkedin", "website"]

    def get_avatar(self, obj):
        return _abs_media(self.context, obj.avatar)


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["name", "slug", "description"]


class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ["name", "slug"]


class PostListSerializer(serializers.ModelSerializer):
    author = AuthorSerializer(read_only=True)
    category = CategorySerializer(read_only=True)
    tags = TagSerializer(many=True, read_only=True)
    cover_image = serializers.SerializerMethodField()

    class Meta:
        model = Post
        fields = [
            "id", "title", "slug", "excerpt",
            "cover_image", "cover_image_alt",
            "author", "category", "tags",
            "published_at", "reading_time", "featured",
        ]

    def get_cover_image(self, obj):
        return _abs_media(self.context, obj.cover_image)


class PostDetailSerializer(PostListSerializer):
    body_html = serializers.CharField(read_only=True)
    seo_title = serializers.CharField(read_only=True)
    seo_description = serializers.CharField(read_only=True)
    seo_image = serializers.SerializerMethodField()
    canonical_url = serializers.CharField(read_only=True)
    noindex = serializers.BooleanField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    related = serializers.SerializerMethodField()

    class Meta(PostListSerializer.Meta):
        fields = PostListSerializer.Meta.fields + [
            "body_html", "seo_title", "seo_description", "seo_image",
            "canonical_url", "noindex", "updated_at", "related",
        ]

    def get_seo_image(self, obj):
        return _abs_media(self.context, obj.og_image or obj.cover_image)

    def get_related(self, obj):
        qs = (
            Post.objects.live()
            .select_related("author", "category")
            .prefetch_related("tags")
            .exclude(pk=obj.pk)
        )
        if obj.category_id:
            related = list(qs.filter(category_id=obj.category_id)[:3])
        else:
            related = []
        if len(related) < 3:
            seen = {p.pk for p in related} | {obj.pk}
            for p in qs.exclude(pk__in=seen)[: 3 - len(related)]:
                related.append(p)
        return PostListSerializer(related, many=True, context=self.context).data


class SubscribeSerializer(serializers.Serializer):
    email = serializers.EmailField()
    name = serializers.CharField(required=False, allow_blank=True, max_length=120)
    source = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def save(self):
        email = self.validated_data["email"].strip().lower()
        name = (self.validated_data.get("name") or "").strip()
        source = (self.validated_data.get("source") or "blog").strip()[:200]
        sub, created = NewsletterSubscriber.objects.get_or_create(
            email=email,
            defaults={"name": name, "source": source},
        )
        if not created and not sub.is_active:
            # Re-subscribe a previously unsubscribed address.
            sub.is_active = True
            sub.unsubscribed_at = None
            sub.save(update_fields=["is_active", "unsubscribed_at"])
        self.instance = sub
        self._created = created
        return sub
