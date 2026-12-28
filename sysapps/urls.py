from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path('LIMS/', include(('LIMS.urls', 'lims'), namespace='lims')),
    path('lms/', include('lms.urls')),
    path('erp/', include('erp.urls')),
    path('wms/', include('wms.urls')),
    path('mes/', include('mes.urls')),
    path('qms/', include('qms.urls')),
    path('sysportal/', include('sysportal.urls')),
    path("forti/", include("fortireports.urls")),

]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    if hasattr(settings, "MEDIA_URL") and hasattr(settings, "MEDIA_ROOT"):
        urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)