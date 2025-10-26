# File: apps/users/middleware.py

class FedCMMiddleware:
    """
    Middleware to add headers required for Federated Credential Management (FedCM)
    This enables Google Sign-In to work properly with the Google Identity Services
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        
        # Add FedCM permissions policy header
        response['Permissions-Policy'] = 'identity-credentials-get=*, browsing-topics=()'
        
        # Add additional CORS headers for FedCM
        if request.headers.get('Origin'):
            response['Access-Control-Allow-Credentials'] = 'true'
        
        return response