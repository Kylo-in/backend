# apps/users/tokens.py
import secrets


def generate_token_string(length: int = 48) -> str:
    """Generate a secure random token string."""
    return secrets.token_urlsafe(length)
