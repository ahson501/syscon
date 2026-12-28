from django.urls import path
from . import views

app_name = "fortireports"

urlpatterns = [
    path("", views.index, name="index"),
    path("all.pdf", views.download_pdf, name="download_pdf"),
    path("<slug:key>.csv", views.download_csv, name="download_csv"),
]