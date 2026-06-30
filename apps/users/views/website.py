# apps/users/views/website.py
# -------------------------------------------------------------------
# Website Contact Form 
# -------------------------------------------------------------------

from rest_framework.throttling import AnonRateThrottle
from rest_framework import status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from apps.users.services.email import send_contact_form_admin_notification, send_contact_form_user_confirmation
import logging


logger = logging.getLogger(__name__)

class ContactFormRateThrottle(AnonRateThrottle):
    """Limit contact form to 5 submissions per hour per IP."""
    rate = "5/hour"


class ContactFormView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ContactFormRateThrottle]

    def post(self, request):
        data = request.data

        full_name = (data.get("full_name") or "").strip()
        email = (data.get("email") or "").strip().lower()
        company = (data.get("company") or "").strip()
        message = (data.get("message") or "").strip()

        errors = {}
        if not full_name:
            errors["full_name"] = "Full name is required."
        if not email or "@" not in email:
            errors["email"] = "A valid email address is required."
        if not message:
            errors["message"] = "Message cannot be empty."

        if errors:
            return Response({"errors": errors}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # 1. Notify admin
            send_contact_form_admin_notification(
                full_name=full_name,
                user_email=email,
                message=message,
                company=company,
            )
        except Exception as e:
            logger.error(f"Failed to send admin contact notification: {e}")

        try:
            # 2. Confirm to user
            send_contact_form_user_confirmation(
                user_email=email,
                full_name=full_name,
                message=message,
            )
        except Exception as e:
            logger.error(f"Failed to send user contact confirmation to {email}: {e}")

        return Response(
            {"detail": "Message received. We'll be in touch shortly."},
            status=status.HTTP_200_OK,
        )