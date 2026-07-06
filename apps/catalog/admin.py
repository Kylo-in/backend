# apps/catalog/admin.py
from django.contrib import admin

from .models import Catalog, CatalogField, CatalogItem


class CatalogFieldInline(admin.TabularInline):
    model = CatalogField
    extra = 0


@admin.register(Catalog)
class CatalogAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "template_id", "created_at")
    search_fields = ("name", "user__email")
    inlines = [CatalogFieldInline]


@admin.register(CatalogItem)
class CatalogItemAdmin(admin.ModelAdmin):
    list_display = ("sku", "catalog", "active", "created_at")
    list_filter = ("active",)
    search_fields = ("sku",)
