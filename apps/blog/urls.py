# apps/blog/urls.py
from django.urls import path

from apps.blog import views

urlpatterns = [
    path("posts/", views.PostListView.as_view(), name="blog-post-list"),
    path("posts/<slug:slug>/", views.PostDetailView.as_view(), name="blog-post-detail"),
    path("categories/", views.CategoryListView.as_view(), name="blog-category-list"),
    path("tags/", views.TagListView.as_view(), name="blog-tag-list"),
    path("seo-feed/", views.SeoFeedView.as_view(), name="blog-seo-feed"),
    path("subscribe/", views.SubscribeView.as_view(), name="blog-subscribe"),
]
