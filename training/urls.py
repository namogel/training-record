from django.urls import path

from . import views

app_name = "training"

urlpatterns = [
    path("", views.session_list, name="session_list"),
    path("api/sessions.json", views.session_data, name="session_data"),
    path("api/sync-polar", views.sync_polar, name="sync_polar"),
]
