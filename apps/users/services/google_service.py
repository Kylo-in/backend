import os
from google.oauth2 import id_token
from google.auth.transport import requests

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID")


def verify_google_id_token(id_token_str: str):
    """
    Verifies a Google ID token and returns decoded info.
    Raises ValueError if invalid.
    """
    return id_token.verify_oauth2_token(
        id_token_str, requests.Request(), GOOGLE_CLIENT_ID
    )
