from django.urls import path
from . import views

urlpatterns = [
    path("health/", views.health_check, name="health-check"),
    path("optimize-route/", views.optimize_route, name="optimize-route"),
]
