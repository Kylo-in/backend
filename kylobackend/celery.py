# ==========================================================
# File: kylobackend/celery.py
# ==========================================================
import os
from celery import Celery
from celery.signals import setup_logging

# ---------------------------------------------------------------------
# Set default Django settings module
# ---------------------------------------------------------------------
# IMPORTANT: Use the correct module path for your Django settings.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings.base")

# ---------------------------------------------------------------------
# Create Celery app
# ---------------------------------------------------------------------
app = Celery("kylobackend")

# Load config from Django settings, using the CELERY_ namespace
app.config_from_object("django.conf:settings", namespace="CELERY")

# Auto-discover tasks across all installed apps
app.autodiscover_tasks()


# ---------------------------------------------------------------------
# Optional: Configure logging for Celery tasks
# ---------------------------------------------------------------------
@setup_logging.connect
def config_loggers(*args, **kwargs):
    """Ensure Celery logs integrate with Django logging."""
    import logging.config
    from django.conf import settings
    logging.config.dictConfig(settings.LOGGING)


# ---------------------------------------------------------------------
# Debug utility task (for testing)
# ---------------------------------------------------------------------
@app.task(bind=True)
def debug_task(self):
    print(f"[Celery Debug] Task executed successfully! Request: {self.request!r}")
