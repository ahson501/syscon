# LIMS/apps.py
from django.apps import AppConfig

class LimsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'LIMS'

    def ready(self):
        import LIMS.signals