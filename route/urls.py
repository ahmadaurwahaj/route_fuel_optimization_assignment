from django.urls import path

from route.views import RouteView

urlpatterns = [
    path("route/", RouteView.as_view(), name="route"),
]
