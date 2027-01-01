from django.urls import path
from . import views

app_name = "wms"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("api/receive/", views.api_receive_lot, name="api_receive"),
    path("api/qc/", views.api_qc_decision, name="api_qc"),
    path("api/dispatch/", views.api_dispatch, name="api_dispatch"),
]