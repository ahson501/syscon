from django.apps import AppConfig


class SysportalConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'sysportal'



def ready(self):
        import sysportal.signals  # noqa: F401