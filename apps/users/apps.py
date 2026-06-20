# apps/users/apps.py
from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.users'  # ✅ must match folder path exactly
    label = 'users'      # optional but recommended for clarity

    def ready(self):
        # Connect signals (ensures every new user gets a Personal workspace).
        from apps.users import signals  # noqa: F401
