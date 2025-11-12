from django.contrib import admin
from django.urls import path, include
from django.http import JsonResponse


def root_health_check(request):
    """Simple health check endpoint for testing and monitoring."""
    return JsonResponse({
        "status": "ok",
        "message": "Kylo backend is running 🚀",
    })


urlpatterns = [
    # ✅ Admin Panel
    path('admin/', admin.site.urls),

    # ✅ API Root Health Check
    path('', root_health_check, name='health-check'),

    # ✅ Authentication (EPIC 1)
    path('api/v1/auth/', include('apps.users.urls')),

    # API routes grouped by app
    path("api/v1/core/", include("apps.core.urls")),
    path("api/v1/knowledgebase/", include("apps.knowledgebase.urls")),
    path("api/v1/chatbots/", include("apps.chatbots.urls")),

]
