"""
Mask secret-looking values in user-supplied JSON config (webhook headers,
chatbot tool_config) when serialising to API clients.

Why: these blobs hold third-party API keys / Authorization tokens in
plaintext. The objects are owner-scoped, but team members now share the
account (see the account_owner re-scoping), so echoing the raw secrets back
on every GET over-exposes them to non-owner members, logs, and devtools.

The masking is ROUND-TRIP SAFE: reads replace secret-looking values with a
sentinel; writes that send the sentinel back unchanged preserve the stored
value instead of overwriting the real secret with "••••". A client only ever
overwrites a secret by typing a new one.
"""
from __future__ import annotations

MASK = "••••••••"

# Substrings that mark a key as holding a secret value.
_SECRET_HINTS = (
    "authorization", "api-key", "apikey", "api_key", "x-api-key",
    "token", "secret", "password", "passwd", "bearer", "credential",
)


def looks_secret(key) -> bool:
    k = str(key or "").lower()
    return any(h in k for h in _SECRET_HINTS)


def mask_secrets(value):
    """Recursively return a copy of `value` with secret-looking string values
    (those under a secret-looking key) replaced by MASK."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if looks_secret(k) and isinstance(v, str) and v:
                out[k] = MASK
            else:
                out[k] = mask_secrets(v)
        return out
    if isinstance(value, list):
        return [mask_secrets(v) for v in value]
    return value


def unmask_secrets(new, old):
    """Recursively restore any value the client left as MASK, using `old`
    (the currently-stored config). Real new values pass through untouched."""
    if isinstance(new, dict):
        old = old if isinstance(old, dict) else {}
        out = {}
        for k, v in new.items():
            if v == MASK and k in old:
                out[k] = old[k]
            else:
                out[k] = unmask_secrets(v, old.get(k) if isinstance(old, dict) else None)
        return out
    if isinstance(new, list):
        if isinstance(old, list) and len(old) == len(new):
            return [unmask_secrets(n, o) for n, o in zip(new, old)]
        return [unmask_secrets(n, None) for n in new]
    return new
