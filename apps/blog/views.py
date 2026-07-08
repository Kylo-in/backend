# apps/blog/views.py
#
# Public, read-only blog API for the marketing site + a build-time SEO feed for
# the static prerender, plus the newsletter/lead-capture endpoint. All read
# endpoints are AllowAny with auth/throttle disabled (a marketing blog must be
# crawlable and browsable without limits); only the write (subscribe) endpoint
# is throttled.

from rest_framework import filters, generics, permissions, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.blog.models import Category, Post, Tag
from apps.blog.serializers import (
    CategorySerializer,
    PostDetailSerializer,
    PostListSerializer,
    SubscribeSerializer,
    TagSerializer,
)


def _live_posts():
    return (
        Post.objects.live()
        .select_related("author", "category")
        .prefetch_related("tags")
    )


class BlogPagination(PageNumberPagination):
    page_size = 9
    page_size_query_param = "page_size"
    max_page_size = 50


class _PublicRead:
    """Mixin: truly public, uncounted, unthrottled reads."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []


class PostListView(_PublicRead, generics.ListAPIView):
    serializer_class = PostListSerializer
    pagination_class = BlogPagination
    filter_backends = [filters.SearchFilter]
    search_fields = ["title", "excerpt", "body_markdown", "tags__name", "category__name"]

    def get_queryset(self):
        qs = _live_posts()
        p = self.request.query_params
        if p.get("category"):
            qs = qs.filter(category__slug=p["category"])
        if p.get("tag"):
            qs = qs.filter(tags__slug=p["tag"])
        if p.get("featured") in ("1", "true", "yes"):
            qs = qs.filter(featured=True)
        return qs.distinct()


class PostDetailView(_PublicRead, generics.RetrieveAPIView):
    serializer_class = PostDetailSerializer
    lookup_field = "slug"

    def get_queryset(self):
        return _live_posts()


class CategoryListView(_PublicRead, generics.ListAPIView):
    serializer_class = CategorySerializer

    def get_queryset(self):
        # Only categories that actually have live posts.
        live_ids = Post.objects.live().values_list("category_id", flat=True)
        return Category.objects.filter(id__in=live_ids).distinct()


class TagListView(_PublicRead, generics.ListAPIView):
    serializer_class = TagSerializer

    def get_queryset(self):
        live_ids = Post.objects.live().values_list("id", flat=True)
        return Tag.objects.filter(posts__in=live_ids).distinct()


class SeoFeedView(_PublicRead, APIView):
    """Everything the static prerender needs in ONE call: full detail for every
    live post (meta, body_html, images, dates) + the live categories. Used at
    build time to generate per-post static HTML, sitemap.xml and rss.xml."""

    def get(self, request):
        posts = _live_posts().order_by("-published_at")
        categories = CategoryListView().get_queryset()
        return Response({
            "site": request.build_absolute_uri("/").rstrip("/"),
            "count": posts.count(),
            "posts": PostDetailSerializer(posts, many=True, context={"request": request}).data,
            "categories": CategorySerializer(categories, many=True).data,
        })


class SubscribeThrottle(AnonRateThrottle):
    scope = "blog_subscribe"
    rate = "20/hour"


class SubscribeView(APIView):
    """Newsletter / post-CTA signup → lead. Public + throttled."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [SubscribeThrottle]

    def post(self, request):
        serializer = SubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        subscriber = serializer.save()

        from apps.blog.services.leads import capture_subscriber
        capture_subscriber(subscriber, request=request)

        return Response(
            {"detail": "You're subscribed — thanks!", "email": subscriber.email},
            status=status.HTTP_201_CREATED if serializer._created else status.HTTP_200_OK,
        )
