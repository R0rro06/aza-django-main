from django.conf import settings


def site_metadata(request):
    return {
        "app_version": getattr(settings, "APP_VERSION", "1.0.0"),
        "app_author": getattr(settings, "APP_AUTHOR", "Equipo de desarrollo"),
    }
