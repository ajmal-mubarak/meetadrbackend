"""MeetAdr URL Configuration."""
from django.contrib import admin
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import path, include
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
    SpectacularRedocView,
)
from config.health_views import HealthCheckView


def custom_404_view(request, exception=None):
    """Return themed HTML 404 for browser views or JSON 404 for API clients."""
    accept = request.META.get('HTTP_ACCEPT', '')
    is_html = 'text/html' in accept and 'application/json' not in accept
    if is_html:
        home_url = getattr(settings, 'FRONTEND_URL', '/') or '/'
        return render(
            request,
            '404.html',
            {
                'status_code': 404,
                'badge_text': 'Page Not Found',
                'heading_text': "Sorry, we couldn't find that page",
                'body_text': 'The link or resource you requested is unavailable. Return to the MeetAdr home page or reload to try again.',
                'home_url': home_url,
            },
            status=404,
        )
    return JsonResponse({'error': 'NotFound', 'detail': 'The requested endpoint was not found.'}, status=404)


def custom_500_view(request):
    """Return themed HTML error page for browser views or JSON 500 for API clients."""
    accept = request.META.get('HTTP_ACCEPT', '')
    is_html = 'text/html' in accept and 'application/json' not in accept
    if is_html:
        home_url = getattr(settings, 'FRONTEND_URL', '/') or '/'
        return render(
            request,
            '404.html',
            {
                'status_code': 500,
                'badge_text': 'Server Error',
                'heading_text': 'Something went wrong on our end',
                'body_text': 'An unexpected error occurred while processing your request. Please reload or return to the MeetAdr home page.',
                'home_url': home_url,
            },
            status=500,
        )
    return JsonResponse({'error': 'ServerError', 'detail': 'An unexpected server error occurred.'}, status=500)


handler404 = custom_404_view
handler500 = custom_500_view

urlpatterns = [
    path('admin/', admin.site.urls),
    # Container & Orchestrator Health Check
    path('api/v1/health/', HealthCheckView.as_view(), name='health_check'),

    # OpenAPI 3.0 Documentation Endpoints
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/redoc/', SpectacularRedocView.as_view(url_name='schema'), name='redoc'),

    # Versioned API root
    path('api/v1/auth/', include('apps.accounts.urls')),
    path('api/v1/patient/', include('apps.accounts.patient_urls')),
    path('api/v1/', include('apps.facilities.urls')),
    path('api/v1/', include('apps.doctors.urls')),
    path('api/v1/', include('apps.appointments.urls')),
    path('api/v1/prescriptions/', include('apps.prescriptions.urls')),
    path('api/v1/provider-requests/', include('apps.onboarding.urls')),
    path('api/v1/admin/', include('apps.onboarding.admin_urls')),
    path('api/v1/facility/', include('apps.facilities.facility_urls')),
    path('api/v1/hospital/', include('apps.facilities.facility_urls')),
    path('api/v1/notifications/', include('apps.notifications.urls')),
    # Direct alias for provider administrator appointment operations
    path('api/hospital-admin/appointments/', include('apps.appointments.hospital_admin_urls')),
]
