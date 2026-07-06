# apps/catalog/urls.py

from django.urls import path

from . import views

urlpatterns = [
    path("", views.CatalogListCreateView.as_view(), name="catalog-list"),
    path("<uuid:catalog_id>/", views.CatalogDetailView.as_view(), name="catalog-detail"),
    path("<uuid:catalog_id>/fields/", views.FieldListCreateView.as_view(), name="catalog-fields"),
    path("<uuid:catalog_id>/fields/<slug:field_key>/", views.FieldDetailView.as_view(), name="catalog-field-detail"),
    path("<uuid:catalog_id>/items/", views.ItemListCreateView.as_view(), name="catalog-items"),
    path("<uuid:catalog_id>/import/", views.ItemImportView.as_view(), name="catalog-import"),
    path("<uuid:catalog_id>/items/<uuid:item_id>/", views.ItemDetailView.as_view(), name="catalog-item-detail"),
]
