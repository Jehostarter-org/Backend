"""Which countries a user may see and use: the one place that decides it.

Plan rules:
- Regular (free): only the user's current country.
- Gold: the current country plus the destination country on their profile.

This applies to everything users browse or buy: shops, listings, orders, properties,
chaperones, immigration officers and service bookings. Gold is read from the active
membership, so expired Gold counts as Regular. To give Gold more countries later,
change allowed_countries() only.

Anonymous users and users with no current country are not restricted (None), which
keeps the behaviour these endpoints had before these rules.
"""
from django.db.models import Q
from rest_framework import status
from rest_framework.exceptions import APIException


def _code(value):
    return (value or "").strip().upper()


def allowed_countries(user):
    """The country codes this user may access, or None for no restriction."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    current = _code(user.current_country)
    if not current:
        return None
    countries = {current}
    if user.membership_plan == "gold":
        destination = _code(user.destination_country)
        if destination:
            countries.add(destination)
    return frozenset(countries)


def can_access_country(user, country_code):
    allowed = allowed_countries(user)
    return allowed is None or _code(country_code) in allowed


def country_filter(user, field):
    """A Q filter on `field` limited to the user's allowed countries (empty Q = no limit)."""
    allowed = allowed_countries(user)
    if allowed is None:
        return Q()
    return Q(**{f"{field}__in": sorted(allowed)}) | Q(**{f"{field}__in": [c.lower() for c in allowed]})


class CountryAccessDenied(APIException):
    """403 for something in a country this user's plan doesn't cover."""

    status_code = status.HTTP_403_FORBIDDEN
    default_code = "country_not_available"

    def __init__(self, user, country_code):
        country = _code(country_code)
        destination = _code(getattr(user, "destination_country", ""))
        if country and country == destination:
            code = "gold_required"
            detail = "Gold membership is needed to use services in your destination country."
        else:
            code = "country_not_available"
            detail = "This isn't available in your country."
        super().__init__({"code": code, "detail": detail, "country_code": country}, code)


def require_country_access(user, country_code):
    """Raise CountryAccessDenied unless the user may use this country."""
    if not can_access_country(user, country_code):
        raise CountryAccessDenied(user, country_code)
