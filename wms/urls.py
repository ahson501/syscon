from django.urls import path
from . import views

app_name = 'wms'
urlpatterns = [
    path('', views.dashboard, name='dashboard'),
]