# Ensure the Celery app is loaded when Django starts, so that shared_task()
# decorators bind to the configured app (and route to the Redis broker)
# rather than a default in-memory app. Without this, .delay()/.apply_async()
# from the web process can silently dispatch to the wrong broker.
from .celery import app as celery_app

__all__ = ("celery_app",)
