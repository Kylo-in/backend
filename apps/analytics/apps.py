# apps/analytics/apps.py
from django.apps import AppConfig


class AnalyticsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name               = "apps.analytics"
    verbose_name       = "Analytics"

    def ready(self):
        # Connect signals that keep DailyStats / ConversationEvent fresh
        # whenever a Message lands or a Conversation closes.
        from apps.analytics import signals  # noqa: F401
