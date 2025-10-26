# apps/users/services/google_service.py

from google.oauth2 import id_token
from google.auth.transport import requests
from django.conf import settings

def verify_google_id_token(id_token_str: str):
    """Verify Google ID token and return user info"""
    client_id = settings.GOOGLE_OAUTH_CLIENT_ID
    if not client_id:
        raise ValueError("GOOGLE_OAUTH_CLIENT_ID not configured in settings")

    try:
        # Verify the token with clock skew tolerance of 60 seconds
        idinfo = id_token.verify_oauth2_token(
            id_token_str,
            requests.Request(),
            client_id,
            clock_skew_in_seconds=60  # Allow 60 seconds of clock skew
        )
        
        # Additional validation
        if idinfo['iss'] not in ['accounts.google.com', 'https://accounts.google.com']:
            raise ValueError('Wrong issuer.')
            
        return idinfo
        
    except ValueError as e:
        # Token is invalid
        raise ValueError(f"Invalid token: {str(e)}")