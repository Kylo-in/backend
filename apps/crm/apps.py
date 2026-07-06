# apps/crm/apps.py

from django.apps import AppConfig


class CrmConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.crm"
    verbose_name = "CRM Integrations"

    def ready(self):
        # Register the LeadCapture post_save hook that enqueues CRM pushes.
        from . import signals  # noqa: F401
