"""Project-wide DRF exception handler: friendlier rate-limit replies."""
import math

from rest_framework.exceptions import Throttled
from rest_framework.views import exception_handler as drf_exception_handler


def wait_text(seconds):
    """'about a minute' / 'N minutes' / 'N hours' for a wait in seconds."""
    if seconds is None:
        return 'a little while'
    minutes = max(1, math.ceil(seconds / 60))
    if minutes < 60:
        return '1 minute' if minutes == 1 else f'{minutes} minutes'
    hours = math.ceil(minutes / 60)
    return '1 hour' if hours == 1 else f'{hours} hours'


def exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    if response is not None and isinstance(exc, Throttled):
        response.data = {
            'detail': f'Too many attempts. Please try again in {wait_text(exc.wait)}.',
            'code': 'throttled',
            'retry_after_seconds': math.ceil(exc.wait) if exc.wait is not None else None,
        }
    return response
