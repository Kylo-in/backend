# apps/chatbots/apps.py
import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class ChatbotsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.chatbots'   # <- MUST match the package path on disk
    verbose_name = "Chatbots"

    def ready(self):
        """
        Warm up heavy modules at boot so the FIRST widget message doesn't pay
        the import + tiktoken-vocab cost on the user's hot path. All local
        work — no API calls, no cost.
        """
        # ── Prime tiktoken FIRST, in its own try ────────────────────────────
        # Kept independent of the service imports below: a failure there must
        # not skip vocab priming (that bug made message #1 download the vocab).
        #
        # Prime by ENCODING name, not model name. gpt-4-turbo uses cl100k_base
        # but the 4o family (gpt-4o, gpt-4o-mini) uses o200k_base — priming only
        # turbo left o200k_base to download cold on the first 4o message (~20s).
        # Prime both encodings so every current OpenAI model is covered.
        try:
            import tiktoken
            for enc_name in ("o200k_base", "cl100k_base"):
                tiktoken.get_encoding(enc_name)
            logger.info("tiktoken primed (o200k_base + cl100k_base).")
        except Exception as exc:
            logger.warning("tiktoken warm-up skipped: %s", exc)

        # ── Warm import of heavy services ───────────────────────────────────
        try:
            import apps.chatbots.services.chatbot_service  # noqa: F401
            import apps.flows.services.flow_engine          # noqa: F401
            logger.info("Chatbots service modules warmed.")
        except Exception as exc:  # never let warm-up break boot
            logger.warning("Service warm-up skipped: %s", exc)