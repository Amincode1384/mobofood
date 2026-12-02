from django.contrib import admin
from django.urls import path, include, re_path
from django.views.static import serve

from django.conf import settings
from django.conf.urls.static import static


urlpatterns = [

    path("", include("restaurant.urls")),

    path("admin/", admin.site.urls),

]


if settings.DEBUG:

    urlpatterns += static(
        settings.MEDIA_URL,
        document_root=settings.MEDIA_ROOT
    )
else:
    # در حالت اجرای واقعی (DEBUG=False) هم WhiteNoise فقط STATIC_ROOT را
    # سرو می‌کند؛ تصاویر آپلودی غذا داخل MEDIA_ROOT هستند و باید سرو شوند.
    urlpatterns += [
        re_path(
            r"^media/(?P<path>.*)$",
            serve,
            {"document_root": settings.MEDIA_ROOT},
        ),
    ]