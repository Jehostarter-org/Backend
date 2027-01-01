"""Tell staff when the app can't send an email, so a broken mail setup is noticed quickly."""
import logging

from django.contrib.auth import get_user_model
from django.core.cache import cache

logger = logging.getLogger(__name__)

ALERT_EVERY_SECONDS = 60 * 60  # at most one alert per hour


def alert_email_failure(kind: str, exc: Exception) -> None:
    """Log the failure and, at most once an hour, notify every active staff account in-app."""
    logger.error('Could not send %s email: %s', kind, exc)
    try:
        if not cache.add('email_failure_alert', 1, ALERT_EVERY_SECONDS):
            return
        from notifications.service import notify
        staff = get_user_model().objects.filter(is_staff=True, is_active=True)
        for user in staff:
            notify(
                user, 'system_alert', 'Emails are not sending',
                f'A {kind} email just failed to send ({type(exc).__name__}). '
                'Check the email settings (Gmail app password) on the server.',
                data={'kind': kind, 'error': type(exc).__name__},
            )
    except Exception as alert_exc:  # an alert must never break the request
        logger.warning('Could not send the email-failure alert: %s', alert_exc)
