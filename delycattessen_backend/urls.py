from pathlib import Path

from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from rest_framework_simplejwt.views import TokenRefreshView
from users.views import EmailTokenObtainPairView

urlpatterns = [
    path(settings.ADMIN_URL, admin.site.urls),
    path('api/users/', include('users.urls')),
    path('api/token/', EmailTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/wallet/', include('wallet.urls')),
    path('api/catalog/', include('catalog.urls')),
    path('api/pos/', include('pos.urls')),
]

if settings.DEBUG:
    # Only the public catalog images. Personal files (profiles/, exports/) are encrypted and
    # have no public route: they are served by authenticated views.
    urlpatterns += static(settings.MEDIA_URL + 'catalog/', document_root=Path(settings.MEDIA_ROOT) / 'catalog')