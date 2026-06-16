# apps/chatbots/services/preview_token.py
#
# Signed, short-lived tokens that authorise an EPHEMERAL preview/test chat.
#
# The widget message endpoint is public (token-based, no login), so we can't
# trust a plain `preview=true` flag from the client — anyone could send it to
# run the owner's AI off the books (unmetered, unlogged). Instead the dashboard
# (where the owner IS authenticated) mints a signed token tied to the specific
# chatbot. The widget echoes it back on each send; the endpoint verifies the
# signature before running in ephemeral mode.
#
# Tokens are stateless (django.core.signing / HMAC over SECRET_KEY) so there's
# nothing to store or revoke — they simply expire.

from __future__ import annotations

from django.core import signing

_SALT = "chatbots.widget.preview.v1"

# Long enough for a real test session, short enough that a leaked token is
# useless within the hour.
PREVIEW_TOKEN_TTL_SECONDS = 60 * 60  # 1 hour


def make_preview_token(chatbot) -> str:
    """Mint a signed preview token for `chatbot` (call from an owner-auth view)."""
    return signing.dumps(
        {"cid": str(chatbot.id), "tok": chatbot.embed_token},
        salt=_SALT,
    )


def is_valid_preview_token(token: str | None, chatbot) -> bool:
    """
    True iff `token` is a well-formed, unexpired preview token minted for THIS
    chatbot. Never raises — any problem (missing, tampered, expired, wrong bot)
    returns False.
    """
    if not token:
        return False
    try:
        data = signing.loads(token, salt=_SALT, max_age=PREVIEW_TOKEN_TTL_SECONDS)
    except signing.BadSignature:
        return False
    except Exception:
        return False
    return (
        data.get("cid") == str(chatbot.id)
        and data.get("tok") == chatbot.embed_token
    )
