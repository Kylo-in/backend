# apps/users/urls/website.py
# FILE: apps/users/urls/profile.py

from django.urls import path
from apps.users.views.website import (
    ContactFormView,
)

urlpatterns = [
    path("contact/", ContactFormView.as_view(), name="contact-form")
],