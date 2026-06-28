# apps/core/encryption.py
"""
At-rest encryption for sensitive model fields (e.g. channel access tokens).

Uses Fernet (AES-128-CBC + HMAC) from `cryptography`. The key is
settings.FIELD_ENCRYPTION_KEY when set, otherwise derived deterministically from
SECRET_KEY. Stored values carry an "enc:v1:" prefix so encrypted and legacy
plaintext can be told apart and migrated transparently.

Graceful degradation: if `cryptography` isn't installed (or no key resolves),
the field stores plaintext and logs a loud warning instead of breaking. Install
cryptography (it's in requirements) + restart to activate encryption.
"""
from __future__ import annotations

import base64
import hashlib
import logging

from django.conf import settings
from django.db import models

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"
_warned = False


def _fernet():
    """Return a Fernet instance, or None if cryptography is unavailable."""
    try:
        from cryptography.fernet import Fernet
    except Exception:
        return None
    raw = getattr(settings, "FIELD_ENCRYPTION_KEY", "") or ""
    if raw:
        try:
            return Fernet(raw if isinstance(raw, bytes) else raw.encode())
        except Exception:
            logger.error("FIELD_ENCRYPTION_KEY is set but invalid; deriving a key from SECRET_KEY instead.")
    # Deterministic 32-byte urlsafe-base64 key derived from SECRET_KEY.
    digest = hashlib.sha256((settings.SECRET_KEY or "").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(text):
    if text is None or text == "":
        return text
    if isinstance(text, str) and text.startswith(_PREFIX):
        return text  # already encrypted
    f = _fernet()
    if f is None:
        global _warned
        if not _warned:
            logger.error(
                "cryptography not installed — storing a sensitive field UNENCRYPTED. "
                "Run `pip install -r requirements.txt` and restart to enable encryption."
            )
            _warned = True
        return text  # plaintext fallback (never break the write)
    return _PREFIX + f.encrypt(str(text).encode()).decode()


def decrypt(text):
    if not text or not isinstance(text, str) or not text.startswith(_PREFIX):
        return text  # legacy plaintext / empty — return as-is
    f = _fernet()
    if f is None:
        return text
    try:
        return f.decrypt(text[len(_PREFIX):].encode()).decode()
    except Exception:
        logger.error("Failed to decrypt a field value (key mismatch?).")
        return ""


class EncryptedTextField(models.TextField):
    """TextField that transparently encrypts at rest. The DB column stays text."""

    def get_prep_value(self, value):
        return encrypt(super().get_prep_value(value))

    def from_db_value(self, value, expression, connection):
        return decrypt(value)

    def to_python(self, value):
        if isinstance(value, str) and value.startswith(_PREFIX):
            return decrypt(value)
        return value
