"""
Custom DRF throttle classes for auth endpoints.
"""

from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle, UserRateThrottle


class SignUpRateThrottle(AnonRateThrottle):
    scope = 'signup'
    rate = '3/hour'


class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'
    rate = '10/min'


class ForgotPasswordRateThrottle(AnonRateThrottle):
    """Per connection (IP). Looser, so people sharing a network don't block each other."""
    scope = 'forgot_password'
    rate = '10/hour'


class ForgotPasswordEmailThrottle(SimpleRateThrottle):
    """Per email address typed in: stops one inbox being flooded with reset emails."""
    scope = 'forgot_password_email'
    rate = '3/hour'

    def get_cache_key(self, request, view):
        email = str(request.data.get('email') or '').strip().lower() if hasattr(request, 'data') else ''
        if not email:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': email}


class ResendVerificationRateThrottle(UserRateThrottle):
    scope = 'resend_verification'
    rate = '3/hour'
