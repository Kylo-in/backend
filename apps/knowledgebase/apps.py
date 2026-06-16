# apps/knowledgebase/apps.py
from django.apps import AppConfig


class KnowledgebaseConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.knowledgebase'
    verbose_name = 'Knowledge Base'

    def ready(self):
        """
        Import and connect signals when the app is ready.
        This ensures models are fully loaded before signal connection.
        """
        from apps.knowledgebase.signals import connect_signals
        connect_signals()