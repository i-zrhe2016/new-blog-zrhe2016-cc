from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.views.generic import RedirectView

from blogs import mcp_http


urlpatterns = [
    path('admin/', admin.site.urls),
    path('accounts/', include('allauth.urls')),
    # Token-authenticated MCP publishing API; keep before the blog slug routes.
    path('mcp', mcp_http.mcp_endpoint, name='mcp'),
    path('mcp/', mcp_http.mcp_endpoint, name='mcp_slash'),
    path('', include('blogs.urls')),
]

if settings.DEBUG:
    import debug_toolbar
    urlpatterns = [
        path('__debug__/', include(debug_toolbar.urls)),
    ] + urlpatterns

handler404 = 'blogs.views.blog.not_found'
