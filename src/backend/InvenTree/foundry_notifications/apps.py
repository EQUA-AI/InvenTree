"""AppConfig for the 'foundry_notifications' app."""

from django.apps import AppConfig


class FoundryNotificationsConfig(AppConfig):
    """AppConfig class for the 'foundry_notifications' app."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'foundry_notifications'
    verbose_name = 'Foundry shadow notifications'
