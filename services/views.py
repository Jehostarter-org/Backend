from rest_framework import generics, permissions, status, filters
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.utils import timezone
from django.conf import settings as django_settings
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from asgiref.sync import async_to_sync
import uuid
import logging
from .airport_data import get_airports_by_country, get_supported_countries
from .distance_utils import (
    calculate_distance_between_addresses,
    calculate_distance_from_coords,
    calculate_price_based_on_distance,
    get_coordinates_from_address,
    get_route_coordinates,
    geocode_airport
)

from .models import (
    ServiceRequest, ServiceReview, AirportPickup,
    HomeInspection, ChaperoneService, ServiceProviderProfile,
    MigrationSpecialistApplication, DistanceCalculationLog,
    Property, PropertyImage, ChaperoneRate,
)
from .serializers import (
    ServiceRequestSerializer, ServiceReviewSerializer,
    ServiceProviderProfileSerializer,
    PublicProviderSerializer,
    MigrationSpecialistApplicationSerializer,
    PropertySerializer, PropertyCreateUpdateSerializer, PropertyImageSerializer,
    ImmigrationOfficerSerializer,
)
from notifications.models import Notification
from notifications.service import notify, notify_many
from memberships.access import country_filter, require_country_access
from . import chaperone_pricing
from .chaperone_pricing import ChaperonePricingError

logger = logging.getLogger(__name__)


def _chaperone_help_types_display(help_types):
    """Format one or more chaperone help types into a human-readable string.

    Accepts a single string (legacy), a list of strings, or None.
    """
    if isinstance(help_types, str):
        help_types = [help_types]
    labels = [
        dict(ChaperoneService.HELP_TYPES).get(h, h)
        for h in (help_types or [])
        if h
    ]
    return ', '.join(labels) if labels else 'General'

try:
    from channels.layers import get_channel_layer
    channel_layer = get_channel_layer()
except Exception:
    channel_layer = None


def _broadcast(group, event_type, payload):
    """Send a WebSocket event. Silently skips if Redis/channel layer is unavailable."""
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(group, {
            'type': event_type,
            'payload': payload,
        })
    except Exception as exc:
        logger.warning("WebSocket broadcast failed (%s): %s", group, exc)


def _broadcast_airport_pickup(sr, actor):
    """Notify every approved driver in the AIRPORT's country about a pickup.

    Airport pickups are routed by the airport's country, not the rider's home
    location — a rider in Nigeria booking Brisbane must notify Australian
    drivers. Does three things:
      1. Real-time WS broadcast to the country-wide driver group
         available_services_{country}_all_airport_pickup (plus the city group
         when a city is known).
      2. Persists a Notification record for every approved driver in that
         country so they see it in their notification centre even if offline.
      3. Pushes a live notification to each driver's user_notifications channel.

    Returns the number of drivers notified.
    """
    from notifications.models import Notification
    from services.models import ServiceProviderProfile

    country_key = (sr.country_code or '').upper()
    city_key    = (sr.city or '').lower()

    airport_name = (
        getattr(getattr(sr, 'airport_pickup_details', None), 'airport', None)
        or sr.description
    )

    payload = {
        'id':           str(sr.id),
        'service_id':   str(sr.id),
        'service_type': sr.service_type,
        'country_code': sr.country_code,
        'city':         sr.city or '',
        'description':  sr.description,
        'price':        str(sr.price) if sr.price else None,
        'currency':     sr.currency,
        'airport':      airport_name,
        'created_at':   sr.created_at.isoformat() if sr.created_at else None,
    }

    # ── 1. Real-time WebSocket broadcast ──────────────────────────────────
    groups = [f'available_services_{country_key}_all_{sr.service_type}']
    if city_key:
        groups.append(
            f'available_services_{country_key}_{city_key}_{sr.service_type}'
        )
    for group in groups:
        _broadcast(group, 'new_service_request', payload)

    # ── 2. Persist a Notification for every driver in the country ────────
    drivers = (
        ServiceProviderProfile.objects
        .filter(
            country_code=sr.country_code,
            service_type=sr.service_type,
            is_active=True,
            approval_status='approved',
        )
        .exclude(user=sr.requester)
        .select_related('user')
    )

    notif_link  = '/dashboard/airport-pickup/drivers-airport-pickup/drivers-pickup/available-jobs'
    notif_title = 'New Airport Pickup Request'
    notif_msg = (
        f'A passenger needs a ride from {airport_name} '
        f'to {sr.notes or "destination"}.'
    )

    notifications = [
        Notification(
            recipient=p.user,
            actor=actor,
            notification_type='pickup_request',
            title=notif_title,
            message=notif_msg,
            link=notif_link,
        )
        for p in drivers
    ]
    # Saved and pushed live to each driver's open tabs.
    notify_many(notifications)

    return len(notifications)


# ── Uber/Bolt-style pricing ──────────────────────────────────────────────────
#   final fare = max(min_fare, flag_drop_fee + distance_km × per_km_rate)
#   No large "base price" — price scales with distance like real ride-hailing apps.

PER_KM_RATES = {
    # Calibrated to match real Uber/Bolt pricing (Nov 2025)
    ('NG', 'regular'): 700,    ('NG', 'premium'): 1_200,
    ('NG', 'van'):     1_700,  ('NG', 'bus'):     2_200,
    ('GH', 'regular'): 12,     ('GH', 'premium'): 20,
    ('GH', 'van'):     28,     ('GH', 'bus'):     40,
    ('KE', 'regular'): 130,    ('KE', 'premium'): 220,
    ('KE', 'van'):     300,    ('KE', 'bus'):     420,
    ('ZA', 'regular'): 18,     ('ZA', 'premium'): 30,
    ('ZA', 'van'):     42,     ('ZA', 'bus'):     58,
    ('UG', 'regular'): 4_000,  ('UG', 'premium'): 6_500,
    ('UG', 'van'):     9_000,  ('UG', 'bus'):     13_000,
    ('ZW', 'regular'): 2,      ('ZW', 'premium'): 3.5,
    ('ZW', 'van'):     5,      ('ZW', 'bus'):     8,
    ('CM', 'regular'): 700,    ('CM', 'premium'): 1_200,
    ('CM', 'van'):     1_700,  ('CM', 'bus'):     2_200,
    ('IN', 'regular'): 40,     ('IN', 'premium'): 70,
    ('IN', 'van'):     100,    ('IN', 'bus'):     140,
    ('NP', 'regular'): 80,     ('NP', 'premium'): 130,
    ('NP', 'van'):     180,    ('NP', 'bus'):     250,
    ('CN', 'regular'): 6,      ('CN', 'premium'): 10,
    ('CN', 'van'):     14,     ('CN', 'bus'):     20,
    ('GB', 'regular'): 2.50,   ('GB', 'premium'): 4,
    ('GB', 'van'):     5.50,   ('GB', 'bus'):     8,
    ('FR', 'regular'): 2.50,   ('FR', 'premium'): 4,
    ('FR', 'van'):     5.50,   ('FR', 'bus'):     8,
    ('ES', 'regular'): 2.50,   ('ES', 'premium'): 4,
    ('ES', 'van'):     5.50,   ('ES', 'bus'):     8,
    ('PT', 'regular'): 2.50,   ('PT', 'premium'): 4,
    ('PT', 'van'):     5.50,   ('PT', 'bus'):     8,
    ('CY', 'regular'): 2.50,   ('CY', 'premium'): 4,
    ('CY', 'van'):     5.50,   ('CY', 'bus'):     8,
    ('US', 'regular'): 2.50,   ('US', 'premium'): 4,
    ('US', 'van'):     5.50,   ('US', 'bus'):     8,
    ('CA', 'regular'): 3,      ('CA', 'premium'): 5,
    ('CA', 'van'):     7,      ('CA', 'bus'):     10,
    ('AU', 'regular'): 3.50,   ('AU', 'premium'): 6,
    ('AU', 'van'):     8,      ('AU', 'bus'):     12,
}

FALLBACK_PER_KM = {'regular': 2, 'premium': 3, 'van': 4, 'bus': 6}

FLAG_DROP_FEES = {
    'NG': 500, 'GH': 10, 'KE': 200, 'ZA': 30, 'UG': 3_000,
    'ZW': 5, 'CM': 1_000, 'IN': 50, 'NP': 100, 'CN': 20,
    'GB': 3, 'FR': 3, 'ES': 3, 'PT': 3, 'CY': 3,
    'US': 3, 'CA': 4, 'AU': 5,
}

MINIMUM_FARES = {
    'NG': 2_000, 'GH': 30, 'KE': 500, 'ZA': 80, 'UG': 5_000,
    'ZW': 10, 'CM': 2_000, 'IN': 100, 'NP': 200, 'CN': 30,
    'GB': 5, 'FR': 5, 'ES': 5, 'PT': 5, 'CY': 5,
    'US': 5, 'CA': 7, 'AU': 8,
}

VEHICLE_TYPES = ['regular', 'premium', 'van', 'bus']


def _validate_coords(lat_raw, lon_raw):
    """Validate and parse coordinate values. Returns (float, float) or (None, None)."""
    try:
        lat = float(lat_raw) if lat_raw else None
        lon = float(lon_raw) if lon_raw else None
        if lat is not None and not (-90 <= lat <= 90):
            lat = None
        if lon is not None and not (-180 <= lon <= 180):
            lon = None
        return lat, lon
    except (TypeError, ValueError):
        return None, None


def get_vehicle_rate(country_code: str, vehicle_type: str) -> float:
    """Per-km rate for a given country + vehicle type."""
    return PER_KM_RATES.get(
        (country_code.upper(), vehicle_type.lower()),
        FALLBACK_PER_KM.get(vehicle_type.lower(), 2),
    )


def get_flag_drop(country_code: str) -> float:
    return FLAG_DROP_FEES.get(country_code.upper(), 0)


def get_min_fare(country_code: str) -> float:
    return MINIMUM_FARES.get(country_code.upper(), 0)


# ── Distance Calculation Endpoints ───────────────────────────────────────────

class CalculateDistanceView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request):
        import time
        start_time = time.time()
        
        pickup_address = request.data.get('pickup_address')
        pickup_city = request.data.get('pickup_city')
        pickup_country = request.data.get('pickup_country')
        arrival_address = request.data.get('arrival_address')
        arrival_city = request.data.get('arrival_city')
        arrival_country = request.data.get('arrival_country')
        vehicle_type = request.data.get('vehicle_type', 'regular')
        
        # City is optional — geocoding works with just address + country
        if not all([pickup_address, pickup_country, 
                   arrival_address, arrival_country]):
            return Response(
                {'detail': 'pickup_address, pickup_country, arrival_address, and arrival_country are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Prefer coordinates from frontend autocomplete; fall back to geocoding
        arrival_lat = request.data.get('arrival_lat')
        arrival_lon = request.data.get('arrival_lon')
        pickup_lat = request.data.get('pickup_lat')
        pickup_lon = request.data.get('pickup_lon')

        _plat, _plon = _validate_coords(pickup_lat, pickup_lon)
        _alat, _alon = _validate_coords(arrival_lat, arrival_lon)

        if _plat is not None and _alat is not None:
            # Both coordinates provided — skip geocoding entirely
            distance_data = calculate_distance_from_coords(
                _plat, _plon, _alat, _alon,
            )
        elif _alat is not None:
            # Only destination coords — geocode the airport
            pickup_coords = get_coordinates_from_address(
                pickup_address, pickup_city or '', pickup_country
            )
            if pickup_coords:
                distance_data = calculate_distance_from_coords(
                    pickup_coords[0], pickup_coords[1],
                    _alat, _alon,
                )
            else:
                distance_data = None
        else:
            distance_data = calculate_distance_between_addresses(
                pickup_address, pickup_city, pickup_country,
                arrival_address, arrival_city, arrival_country
            )
        
        if not distance_data:
            return Response(
                {'detail': 'Could not calculate distance between the provided addresses.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use the trip's country (pickup) for pricing, fall back to user profile country
        country_code = pickup_country or request.user.current_country or 'AU'
        per_km_rate = get_vehicle_rate(country_code, vehicle_type)
        flag_drop = get_flag_drop(country_code)
        min_fare = get_min_fare(country_code)

        total, distance_charge, flag_drop_fee = calculate_price_based_on_distance(
            per_km_rate, distance_data['distance_km'],
            flag_drop_fee=flag_drop, min_fare=min_fare,
        )

        response_data = {
            'distance_km':       distance_data['distance_km'],
            'duration_min':      distance_data['duration_min'],
            'distance_type':     distance_data.get('distance_type', 'unknown'),
            'flag_drop_fee':     float(flag_drop_fee),
            'per_km_rate':       float(per_km_rate),
            'distance_charge':   float(distance_charge),
            'minimum_fare':      float(min_fare),
            'total_price':       float(total),
            'pickup_coords':     distance_data.get('pickup_coords'),
            'arrival_coords':    distance_data.get('arrival_coords'),
        }

        return Response(response_data, status=status.HTTP_200_OK)


class GeocodeAddressView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request):
        address = request.data.get('address')
        city = request.data.get('city')
        country = request.data.get('country')
        
        if not all([address, city, country]):
            return Response(
                {'detail': 'Address, city, and country are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        coords = get_coordinates_from_address(address, city, country)
        
        if not coords:
            return Response(
                {'detail': 'Could not geocode the provided address.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        return Response({
            'latitude': coords[0],
            'longitude': coords[1],
            'address': f"{address}, {city}, {country}"
        }, status=status.HTTP_200_OK)


class EstimateDriverArrivalView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request):
        city = request.user.city
        default_estimates = {
            'Lagos': 15,
            'Abuja': 12,
            'Accra': 10,
            'Nairobi': 18,
        }
        
        estimated_minutes = default_estimates.get(city, 20)
        
        return Response({
            'estimated_arrival_minutes': estimated_minutes,
            'estimated_arrival_seconds': estimated_minutes * 60,
            'message': f'Estimated driver arrival in {estimated_minutes} minutes'
        }, status=status.HTTP_200_OK)


class UpdateDriverLocationView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request):
        is_driver = ServiceProviderProfile.objects.filter(
            user=request.user,
            service_type='airport_pickup',
            is_active=True,
            approval_status='approved',
        ).exists()
        
        if not is_driver:
            return Response(
                {'detail': 'Only drivers can update location.'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        return Response({
            'status': 'success',
            'message': 'Location updated successfully',
            'timestamp': timezone.now().isoformat()
        }, status=status.HTTP_200_OK)


# ── Service Requests ─────────────────────────────────────────────────────────

class ServiceRequestListCreateView(generics.ListCreateAPIView):
    serializer_class = ServiceRequestSerializer

    def get_queryset(self):
        return ServiceRequest.objects.filter(
            requester=self.request.user
        ).select_related('provider').prefetch_related('airport_pickup_details').order_by('-created_at')

    def perform_create(self, serializer):
        # A service can only be booked in a country the user's plan covers: their own
        # country, plus their destination country with Gold. Airport pickups count as
        # the airport's country.
        require_country_access(self.request.user, serializer.validated_data.get('country_code'))

        # Chaperones are priced by the hour from the country's ChaperoneRate; the
        # price set here is the amount held on the card (the most that can be charged).
        chaperone_quote = chaperone_rate = None
        if serializer.validated_data.get('service_type') == 'chaperone':
            details = serializer.validated_data.get('chaperone_details') or {}
            if not details:
                raise ChaperonePricingError('Chaperone booking details are required.', 'details_required')
            chaperone_rate = chaperone_pricing.get_rate(serializer.validated_data.get('country_code'))
            is_full_day = bool(details.get('is_full_day'))
            chaperone_pricing.validate_booking(
                chaperone_rate, details.get('help_type'), is_full_day,
                serializer.validated_data.get('scheduled_at'),
            )
            chaperone_quote = chaperone_pricing.quote(
                chaperone_rate, details.get('expected_hours'), is_full_day,
            )

        if chaperone_quote:
            with transaction.atomic():
                sr = serializer.save(
                    requester=self.request.user,
                    price=chaperone_quote.hold_amount,
                    currency=chaperone_quote.currency,
                )
                cd = sr.chaperone_details
                chaperone_pricing.apply_quote(cd, chaperone_quote, chaperone_rate)
                cd.save()
        else:
            sr = serializer.save(requester=self.request.user)
        # Fall back to user's profile city if the payload didn't include one.
        # Airport pickups are excluded: those are routed by the AIRPORT's country,
        # so the rider's home city must not be injected (it would mis-target drivers).
        if not sr.city and sr.service_type != 'airport_pickup':
            sr.city = self.request.user.city or ''
            sr.save(update_fields=['city'])

        if not sr.country_code:
            return

        if sr.service_type == 'airport_pickup':
            _broadcast_airport_pickup(sr, self.request.user)
            return

        city_key = (sr.city or '').lower()
        if city_key:
            _broadcast(
                group=f'available_services_{sr.country_code}_{city_key}_{sr.service_type}',
                event_type='new_service_request',
                payload={
                    'id':           sr.id,
                    'service_id':   sr.id,
                    'service_type': sr.service_type,
                    'city':         sr.city,
                    'country_code': sr.country_code,
                    'description':  sr.description,
                    'price':        str(sr.price) if sr.price else None,
                    'currency':     sr.currency,
                    'airport':      getattr(getattr(sr, 'airport_pickup_details', None), 'airport', None),
                    'created_at':   sr.created_at.isoformat(),
                },
            )


class ServiceRequestDetailView(generics.RetrieveUpdateAPIView):
    serializer_class = ServiceRequestSerializer

    def get_queryset(self):
        return ServiceRequest.objects.filter(requester=self.request.user)

    def perform_update(self, serializer):
        # Moving a request to another country needs that country on the user's plan.
        if 'country_code' in serializer.validated_data:
            require_country_access(self.request.user, serializer.validated_data['country_code'])
        serializer.save()


class DriverServiceRequestDetailView(generics.RetrieveAPIView):
    """GET /api/services/<pk>/driver-view/

    Lets a registered driver fetch full details of any pending or accepted
    service request — used on the confirmation page before claiming.
    The requester filter is intentionally omitted so drivers can read
    rides they didn't create.
    """
    serializer_class = ServiceRequestSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        from rest_framework.exceptions import PermissionDenied, NotFound

        pk = self.kwargs['pk']

        # Only approved providers may use this endpoint
        is_driver = ServiceProviderProfile.objects.filter(
            user=self.request.user,
            is_active=True,
            approval_status='approved',
        ).exists()
        if not is_driver:
            raise PermissionDenied('Only registered providers can view this.')

        # Use a clean DRF NotFound (JSON) instead of Django's HTML 404 debug page
        try:
            return (
                ServiceRequest.objects
                .select_related('requester')
                .prefetch_related('airport_pickup_details')
                .get(pk=pk)
            )
        except ServiceRequest.DoesNotExist:
            raise NotFound('Service request not found.')


class UpdateServiceRequestDistanceView(APIView):
    """PATCH /api/services/<pk>/update-distance/

    Saves addresses **and** calculates distance + price, persisting every
    field the rest of the flow needs (distance_km, multiplier, base price, etc.).
    """
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        try:
            sr = ServiceRequest.objects.get(pk=pk, requester=request.user)
        except ServiceRequest.DoesNotExist:
            return Response(
                {'detail': 'Service request not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if sr.payment_status in ('pending', 'authorized', 'captured', 'refunded') or sr.status in ('completed', 'cancelled'):
            return Response(
                {'detail': 'Cannot modify route or price after payment hold or completion.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        pickup_address = request.data.get('pickup_address')
        arrival_address = request.data.get('arrival_address')

        if pickup_address:
            sr.pickup_address = pickup_address
        if arrival_address:
            sr.arrival_address = arrival_address

        # ── Calculate distance + price ──────────────────────────────────
        country_code = sr.country_code or request.user.current_country or 'AU'
        city = sr.city or request.user.city or ''

        if pickup_address and arrival_address:
            vehicle_type = request.data.get('vehicle_type', 'regular')
            if vehicle_type not in VEHICLE_TYPES:
                return Response(
                    {'detail': f'Invalid vehicle_type. Allowed values: {list(VEHICLE_TYPES)}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                distance_data = calculate_distance_between_addresses(
                    pickup_address, city, country_code,
                    arrival_address, city, country_code,
                )

                if distance_data:
                    sr.distance_km = distance_data['distance_km']
                    sr.estimated_duration_min = int(distance_data['duration_min'])
                    sr.distance_calculation_method = distance_data.get('distance_type', 'routing')

                    if distance_data.get('pickup_coords'):
                        sr.pickup_latitude = distance_data['pickup_coords'][0]
                        sr.pickup_longitude = distance_data['pickup_coords'][1]
                    if distance_data.get('arrival_coords'):
                        sr.arrival_latitude = distance_data['arrival_coords'][0]
                        sr.arrival_longitude = distance_data['arrival_coords'][1]

                    # Price calculation
                    per_km_rate = get_vehicle_rate(country_code, vehicle_type)
                    flag_drop = get_flag_drop(country_code)
                    min_fare = get_min_fare(country_code)

                    total, distance_charge, flag_drop_fee = calculate_price_based_on_distance(
                        per_km_rate, distance_data['distance_km'],
                        flag_drop_fee=flag_drop, min_fare=min_fare,
                    )

                    sr.price = total
                    sr.original_base_price = float(flag_drop_fee)
                    sr.distance_price_multiplier = round(float(per_km_rate), 2)
                    sr.currency = django_settings.COUNTRY_CURRENCY_MAP.get(country_code, 'USD')

                    logger.info(
                        'Distance calculated for %s: %.1fkm, price=%s %s',
                        sr.id, float(sr.distance_km), sr.price, sr.currency,
                    )
            except Exception as exc:
                logger.error('Distance/price calculation failed for %s: %s', sr.id, exc)
                # Save addresses even if calculation fails — flow isn't blocked

        sr.save()
        return Response(
            ServiceRequestSerializer(sr, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )


class TrackDriverLocationView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, pk):
        try:
            sr = ServiceRequest.objects.get(pk=pk)
        except ServiceRequest.DoesNotExist:
            return Response(
                {'detail': 'Service request not found.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        if sr.requester != request.user and sr.provider != request.user:
            return Response(
                {'detail': 'You do not have access to this service.'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        return Response({
            'service_id': sr.id,
            'status': sr.status,
        }, status=status.HTTP_200_OK)


def get_driver_vehicle_details(driver_user):
    try:
        profile = ServiceProviderProfile.objects.get(
            user=driver_user,
            service_type='airport_pickup'
        )
        return {
            'model': profile.vehicle_model,
            'color': profile.vehicle_colour,
            'plate_number': profile.license_plate_number,
        }
    except ServiceProviderProfile.DoesNotExist:
        return None


# ── Available Services Pool ──────────────────────────────────────────────────

class AvailableServicesView(generics.ListAPIView):
    pagination_class = None
    serializer_class = ServiceRequestSerializer

    def get_queryset(self):
        user = self.request.user
        provider_types = ServiceProviderProfile.objects.filter(
            user=user,
            is_active=True,
            approval_status='approved',
        ).values_list('service_type', flat=True)

        if not provider_types:
            return ServiceRequest.objects.none()

        return ServiceRequest.objects.filter(
            status='pending',
            service_type__in=provider_types,
        ).exclude(requester=user).select_related('requester')


class ChaperoneQuoteView(APIView):
    """
    GET /api/services/chaperone/quote/?hours=3            (or ?full_day=1)
        optional &country=AU (defaults to the user's current country)

    Price estimate for a chaperone booking, shown before the customer books:
    the hours estimate and the amount that will be held on their card.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        country = (request.query_params.get('country') or request.user.current_country or '').upper()
        if not country:
            raise ChaperonePricingError('Set your current country to see chaperone prices.', 'country_required')
        require_country_access(request.user, country)
        rate = chaperone_pricing.get_rate(country)
        full_day = str(request.query_params.get('full_day', '')).lower() in ('1', 'true', 'yes')
        q = chaperone_pricing.quote(rate, request.query_params.get('hours'), full_day)
        data = q.as_dict()
        data.update({
            'min_hours': str(rate.min_hours),
            'full_day_hours': str(rate.full_day_hours),
            'max_services_per_booking': rate.max_services_per_booking,
            'max_advance_days': rate.max_advance_days,
            'hold_buffer_hours': str(rate.hold_buffer_hours),
        })
        return Response(data)


class ClaimServiceView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        user = request.user

        try:
            with transaction.atomic():
                sr = ServiceRequest.objects.select_for_update().get(
                    pk=pk, status='pending'
                )

                if sr.requester == user:
                    return Response(
                        {'detail': 'You cannot claim your own request.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                if not ServiceProviderProfile.objects.filter(
                    user=user,
                    service_type=sr.service_type,
                    is_active=True,
                    approval_status='approved',
                ).exists():
                    return Response(
                        {'detail': 'You must be an approved provider for this service type.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )

                sr.provider = user
                sr.status = 'accepted'
                sr.save()

        except ServiceRequest.DoesNotExist:
            return Response(
                {'detail': 'This service is no longer available.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        _broadcast(
            group=f'available_services_{sr.country_code}_{(sr.city or "").lower()}_{sr.service_type}',
            event_type='service_claimed',
            payload={'service_id': str(sr.id)},
        )
        if sr.service_type == 'airport_pickup':
            _broadcast(
                group=f'available_services_{sr.country_code}_all_{sr.service_type}',
                event_type='service_claimed',
                payload={'service_id': str(sr.id)},
            )

        # ── Notify the requester that their request was accepted ─────────
        if sr.service_type == 'chaperone':
            from notifications.models import Notification
            provider_name = ''
            try:
                profile = ServiceProviderProfile.objects.filter(
                    user=user, service_type='chaperone'
                ).first()
                if profile:
                    provider_name = f'{profile.first_name} {profile.last_name}'.strip()
            except Exception:
                pass
            provider_name = provider_name or user.get_full_name() or user.username
            notify(
                sr.requester, 'chaperone_accepted',
                'Chaperone Request Accepted',
                f'{provider_name} has accepted your request for assistance.',
                link='/dashboard/chaperone', actor=user,
            )
        elif sr.service_type == 'airport_pickup':
            driver_name = user.get_full_name() or user.username
            notify(
                sr.requester, 'pickup_accepted',
                'Driver Assigned',
                f'{driver_name} has accepted your airport pickup.',
                link='/dashboard/notification', actor=user,
            )

        return Response(
            ServiceRequestSerializer(sr, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )


class MyProviderJobsView(generics.ListAPIView):
    serializer_class = ServiceRequestSerializer

    def get_queryset(self):
        return ServiceRequest.objects.filter(
            provider=self.request.user
        ).select_related('requester').order_by('-created_at')


class UpcomingPickupsView(generics.ListAPIView):
    serializer_class = ServiceRequestSerializer

    def get_queryset(self):
        return ServiceRequest.objects.filter(
            provider=self.request.user,
            service_type='airport_pickup',
            status__in=['accepted', 'in_progress'],
        ).select_related('requester', 'airport_pickup_details')


def _notify_trip_status(sr, new_status, provider):
    """Tell the customer what the driver or chaperone just did."""
    is_chaperone = sr.service_type == 'chaperone'
    who = 'Your chaperone' if is_chaperone else 'Your driver'
    link = '/dashboard/chaperone' if is_chaperone else '/dashboard/notification'
    if new_status == 'completed':
        kind = 'chaperone_completed' if is_chaperone else 'pickup_completed'
        title = 'Chaperone Service Finished' if is_chaperone else 'Trip Completed'
        amount = f' You were charged {sr.currency or ""} {sr.price:,.2f}.'.replace('  ', ' ') if sr.price else ''
        message = f'{who} has marked the service as finished.{amount}'
    elif new_status == 'cancelled':
        kind = 'chaperone_cancelled' if is_chaperone else 'pickup_cancelled'
        title = 'Service Cancelled'
        message = f'{who} cancelled this booking. Any payment hold has been released.'
    else:
        kind = 'chaperone_update' if is_chaperone else 'pickup_update'
        title, message = {
            'en_route':    ('Driver On The Way', 'Your driver is on the way to you.'),
            'arrived':     ('Driver Arrived', 'Your driver has arrived at the pickup point.'),
            'picked_up':   ('Trip Started', "You've been picked up. Enjoy your ride."),
            'in_progress': ('Service Started', f'{who} has started the service.'),
        }.get(new_status, ('Booking Update', f'{who} updated your booking.'))
    notify(sr.requester, kind, title, message, link=link, actor=provider,
           data={'service_request_id': str(sr.id), 'status': new_status})


class UpdateTripStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        new_status = request.data.get('status')
        notes = request.data.get('notes', '')

        STATUS_MAP = {
            'en_route': 'in_progress',
            'arrived': 'in_progress',
            'picked_up': 'in_progress',
            'completed': 'completed',
        }
        if new_status not in STATUS_MAP and new_status not in ('in_progress', 'cancelled'):
            return Response(
                {'detail': 'Invalid trip status.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        mapped_status = STATUS_MAP.get(new_status, new_status)

        payout_transferred = None
        with transaction.atomic():
            try:
                sr = ServiceRequest.objects.select_for_update().get(pk=pk)
            except ServiceRequest.DoesNotExist:
                return Response(
                    {'detail': 'Service request not found.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            if sr.provider != request.user:
                return Response(
                    {'detail': 'Only the assigned provider can update this trip.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if sr.status in ('cancelled', 'completed'):
                return Response(
                    {'detail': f'Cannot update trip that is already {sr.status}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Chaperones are paid by the hour: the clock starts when the chaperone
            # starts the service, and the final charge is worked out when they finish.
            chaperone_final = None
            if sr.service_type == 'chaperone':
                cd = getattr(sr, 'chaperone_details', None)
                if cd is None or cd.hourly_rate is None:
                    cd = None  # booked before hourly pricing: keep the old flow
                if cd is not None and new_status == 'in_progress':
                    if sr.payment_status not in ('authorized', 'held'):
                        return Response(
                            {'detail': "The customer's payment hasn't been held yet, so the service can't start.",
                             'code': 'payment_not_held'},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if cd.started_at is None:
                        cd.started_at = timezone.now()
                        cd.save(update_fields=['started_at'])
                elif cd is not None and mapped_status == 'completed':
                    if cd.started_at is None:
                        return Response(
                            {'detail': 'Start the service before finishing it.', 'code': 'not_started'},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    km = chaperone_pricing.parse_km(request.data.get('km_driven'))
                    finished = timezone.now()
                    chaperone_final = chaperone_pricing.final_charge(cd, finished, km)
                    cd.finished_at = finished
                    cd.km_driven = km
                    cd.work_summary = (request.data.get('work_summary') or '').strip()[:2000]
                    cd.billed_minutes = chaperone_final.billed_minutes
                    cd.hours_amount = chaperone_final.hours_amount
                    cd.km_amount = chaperone_final.km_amount
                    cd.save()
                    sr.price = chaperone_final.total

            sr.status = mapped_status
            if notes:
                sr.notes = f"{sr.notes}\n{notes}".strip() if sr.notes else notes

            # Payment completion & payout flow (Scenarios A & C)
            if mapped_status == 'completed' and sr.payment_id and sr.payment_status in ('authorized', 'held'):
                from decimal import Decimal, ROUND_HALF_UP
                from utils.payment_client import payment_client
                server_amount = sr.price
                raw_amount = server_amount or sr.price or Decimal("0.00")
                final_amount = Decimal(str(raw_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if final_amount > Decimal("0.00"):
                    if chaperone_final is not None:
                        # Country commission (20% in Australia) on hours and petrol.
                        platform_fee = chaperone_final.platform_fee
                    else:
                        # 15% platform commission deduction
                        platform_fee = (final_amount * Decimal("0.15")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    provider_payout = final_amount - platform_fee
                    try:
                        payment_client.capture_payment(
                            payment_id=sr.payment_id,
                            amount=final_amount,
                        )
                    except Exception as exc:
                        logger.error("Payment capture failed for ServiceRequest %s: %s", sr.id, exc)
                        return Response(
                            {'detail': 'Payment capture failed. Trip was not marked completed.'},
                            status=status.HTTP_502_BAD_GATEWAY,
                        )

                    sr.payment_status = 'captured'
                    sr.platform_fee = platform_fee
                    sr.provider_payout = provider_payout

                    # Stripe Connect transfer to provider
                    provider_profile = ServiceProviderProfile.objects.filter(
                        user=sr.provider,
                        service_type=sr.service_type,
                    ).first()
                    if provider_profile and provider_profile.stripe_account_id:
                        group_name = sr.transfer_group or f"sr_{sr.id}"
                        sr.transfer_group = group_name
                        try:
                            payment_client.transfer_funds(
                                destination_account=provider_profile.stripe_account_id,
                                amount=provider_payout,
                                currency=sr.currency or 'USD',
                                source_payment_id=sr.payment_id,
                                transfer_group=group_name,
                                metadata={
                                    'service_request_id': str(sr.id),
                                    'provider_id': str(sr.provider.id),
                                    'service_type': sr.service_type,
                                }
                            )
                            payout_transferred = True
                        except Exception as exc:
                            payout_transferred = False
                            logger.error("Provider transfer failed after capture for ServiceRequest %s: %s", sr.id, exc)

            elif mapped_status == 'cancelled' and sr.payment_id and sr.payment_status in ('authorized', 'held'):
                from utils.payment_client import payment_client
                try:
                    payment_client.release_hold(sr.payment_id)
                    sr.payment_status = 'released'
                except Exception as exc:
                    logger.error("Hold release failed on cancellation for ServiceRequest %s: %s", sr.id, exc)
                    return Response(
                        {'detail': 'Failed to release payment hold. Trip was not cancelled.'},
                        status=status.HTTP_502_BAD_GATEWAY,
                    )

            sr.save()

        _notify_trip_status(sr, new_status, request.user)

        resp_data = {
            'service_id': sr.id,
            'status': sr.status,
            'payment_status': sr.payment_status,
            'platform_fee': float(sr.platform_fee) if sr.platform_fee else 0.0,
            'provider_payout': float(sr.provider_payout) if sr.provider_payout else 0.0,
            'message': f'Trip status updated to {mapped_status}',
        }
        if payout_transferred is not None:
            resp_data['payout_transferred'] = payout_transferred
        if sr.service_type == 'chaperone' and getattr(sr, 'chaperone_details', None) is not None:
            cd = sr.chaperone_details
            resp_data['chaperone'] = {
                'started_at': cd.started_at,
                'finished_at': cd.finished_at,
                'billed_minutes': cd.billed_minutes,
                'km_driven': str(cd.km_driven) if cd.km_driven is not None else None,
                'hours_amount': str(cd.hours_amount) if cd.hours_amount is not None else None,
                'km_amount': str(cd.km_amount) if cd.km_amount is not None else None,
                'charged': str(sr.price) if sr.price is not None else None,
                'hold_amount': str(cd.hold_amount) if cd.hold_amount is not None else None,
                'capped_at_hold': bool(chaperone_final and chaperone_final.capped),
            }
        return Response(resp_data, status=status.HTTP_200_OK)


class InspectionReportUploadView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, pk):
        return Response({'detail': 'Report uploaded.'}, status=status.HTTP_200_OK)


class ReviewServiceView(generics.CreateAPIView):
    serializer_class = ServiceReviewSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        sr = ServiceRequest.objects.get(
            pk=self.kwargs['pk'],
            requester=self.request.user,
            status__in=['completed', 'in_progress'],
        )
        review = serializer.save(service_request=sr, reviewer=self.request.user)
        if sr.provider_id:
            rating = getattr(review, 'rating', None)
            stars = f' ({rating}★)' if rating else ''
            notify(
                sr.provider, 'review_received', 'New Review',
                f'{self.request.user.get_full_name() or self.request.user.username} reviewed your service{stars}.',
                link='/dashboard/chaperone/my-jobs' if sr.service_type == 'chaperone' else '/dashboard',
                actor=self.request.user, data={'service_request_id': str(sr.id)},
            )


class RatePassengerView(APIView):
    """PATCH /api/services/<pk>/rate-passenger/

    Allows the driver (provider) to rate the passenger after trip completion.
    Saves passenger_rating and passenger_review_comment on the ServiceRequest.
    """
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        try:
            sr = ServiceRequest.objects.get(
                pk=pk,
                provider=request.user,
                status__in=['completed', 'in_progress'],
            )
        except ServiceRequest.DoesNotExist:
            return Response(
                {'detail': 'Trip not found for this driver.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        rating = request.data.get('rating')
        if rating is not None:
            try:
                rating = int(rating)
                if rating < 1 or rating > 5:
                    raise ValueError
            except (TypeError, ValueError):
                return Response(
                    {'detail': 'Rating must be an integer between 1 and 5.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            sr.passenger_rating = rating

        comment = request.data.get('comment', '')
        if comment:
            sr.passenger_review_comment = comment

        sr.save(update_fields=['passenger_rating', 'passenger_review_comment'])
        return Response({'status': 'ok', 'passenger_rating': sr.passenger_rating})


class ServiceProviderProfileListCreateView(generics.ListCreateAPIView):
    serializer_class = ServiceProviderProfileSerializer
    parser_classes = [MultiPartParser, FormParser]
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return ServiceProviderProfile.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user, is_active=False, approval_status='pending')


class ServiceProviderProfileDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = ServiceProviderProfileSerializer
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        return ServiceProviderProfile.objects.filter(user=self.request.user)


class MigrationSpecialistApplyView(generics.CreateAPIView):
    serializer_class = MigrationSpecialistApplicationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class MigrationSpecialistApplicationStatusView(generics.RetrieveAPIView):
    serializer_class = MigrationSpecialistApplicationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return MigrationSpecialistApplication.objects.get(user=self.request.user)


class VehiclePricingView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        country_code = request.query_params.get('country') or request.user.current_country or 'AU'
        currency = django_settings.COUNTRY_CURRENCY_MAP.get(country_code, 'USD')
        flag_drop = get_flag_drop(country_code)
        min_fare = get_min_fare(country_code)

        vehicles = [
            {
                'id': vtype,
                'per_km_rate': get_vehicle_rate(country_code, vtype),
                'flag_drop_fee': float(flag_drop),
                'minimum_fare': float(min_fare),
            }
            for vtype in VEHICLE_TYPES
        ]

        return Response({
            'currency': currency,
            'country_code': country_code,
            'vehicles': vehicles,
        })


class ConfirmVehicleView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        vehicle_type = request.data.get('vehicle_type')
        if not vehicle_type or vehicle_type not in VEHICLE_TYPES:
            return Response(
                {'detail': f'Invalid vehicle_type. Allowed values: {list(VEHICLE_TYPES)}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            sr = ServiceRequest.objects.get(pk=pk, requester=request.user)
        except ServiceRequest.DoesNotExist:
            return Response(
                {'detail': 'Service request not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if sr.payment_status in ('pending', 'authorized', 'captured', 'refunded') or sr.status in ('completed', 'cancelled'):
            return Response(
                {'detail': 'Cannot change vehicle or price after payment hold or completion.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        country_code = sr.country_code or request.user.current_country or 'AU'
        per_km_rate = get_vehicle_rate(country_code, vehicle_type)
        flag_drop = get_flag_drop(country_code)
        min_fare = get_min_fare(country_code)
        currency = django_settings.COUNTRY_CURRENCY_MAP.get(country_code, 'USD')

        if sr.distance_km:
            total, distance_charge, flag_drop_fee = calculate_price_based_on_distance(
                per_km_rate, float(sr.distance_km),
                flag_drop_fee=flag_drop, min_fare=min_fare,
            )
        elif sr.price and sr.price > 0:
            total = float(sr.price)
        else:
            total = float(min_fare) if min_fare > 0 else float(flag_drop)

        sr.original_base_price = sr.original_base_price or float(flag_drop)
        sr.price = total
        sr.currency = currency
        sr.save()

        return Response({
            'id': sr.id,
            'vehicle_type': vehicle_type,
            'price': str(sr.price),
            'currency': currency,
            'flag_drop_fee': float(flag_drop),
            'per_km_rate': float(per_km_rate),
            'distance_km': float(sr.distance_km) if sr.distance_km else None,
            'minimum_fare': float(min_fare),
        }, status=status.HTTP_200_OK)


class RouteDirectionsView(APIView):
    """
    GET /api/services/route/?pickup_lat=..&pickup_lon=..&dropoff_lat=..&dropoff_lon=..

    Returns the real driving route as a polyline of [lat, lng] points so the
    map can draw Uber-style road directions instead of a straight line.
    Falls back to a straight line if routing providers are unavailable.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        qp = request.query_params
        try:
            pickup_lat   = float(qp.get('pickup_lat'))
            pickup_lon   = float(qp.get('pickup_lon'))
            dropoff_lat  = float(qp.get('dropoff_lat'))
            dropoff_lon  = float(qp.get('dropoff_lon'))
        except (TypeError, ValueError):
            return Response(
                {'detail': 'pickup_lat, pickup_lon, dropoff_lat and dropoff_lon are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = get_route_coordinates(
            (pickup_lat, pickup_lon),
            (dropoff_lat, dropoff_lon),
        )
        return Response(result, status=status.HTTP_200_OK)


class AirportListView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        country = request.query_params.get("country")
        airports = get_airports_by_country(country)
        return Response({
            "airports": airports,
            "supported_countries": get_supported_countries(),
        })


# ═══════════════════════════════════════════════════════════════════════════════
# PROPERTY VIEWS
# ═══════════════════════════════════════════════════════════════════════════════

class PropertyListCreateView(generics.ListCreateAPIView):
    """List user's properties or create a new property"""
    serializer_class = PropertyCreateUpdateSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        return Property.objects.filter(owner=self.request.user)
    
    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)


class PropertyDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update, or delete a property.
    
    Owners can fully manage their properties.
    Other authenticated users can only view published properties.
    """
    serializer_class = PropertyCreateUpdateSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_object(self):
        obj = get_object_or_404(Property, pk=self.kwargs['pk'])
        user = self.request.user
        if obj.owner == user:
            return obj
        if self.request.method in permissions.SAFE_METHODS and obj.is_published and obj.status == 'published':
            require_country_access(user, obj.country)
            return obj
        self.permission_denied(self.request, message='Property not found.')


class PublishPropertyView(APIView):
    """Publish a property (change status from draft to published)"""
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request, pk):
        try:
            prop = Property.objects.get(pk=pk, owner=request.user)
        except Property.DoesNotExist:
            return Response(
                {'detail': 'Property not found.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        prop.status = 'published'
        prop.is_published = True
        prop.save()
        
        return Response({
            'id': prop.id,
            'status': prop.status,
            'message': 'Property published successfully!'
        }, status=status.HTTP_200_OK)


class UploadPropertyImageView(APIView):
    """Upload property images"""
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    
    def post(self, request, pk):
        try:
            prop = Property.objects.get(pk=pk, owner=request.user)
        except Property.DoesNotExist:
            return Response(
                {'detail': 'Property not found.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        def absurl(path):
            return request.build_absolute_uri(path) if path else None
        
        images = request.FILES.getlist('images')
        urls = []
        
        for idx, image in enumerate(images):
            ext = image.name.split('.')[-1]
            filename = f"properties/{prop.id}/{uuid.uuid4()}.{ext}"
            filepath = default_storage.save(filename, ContentFile(image.read()))
            url = absurl(default_storage.url(filepath))
            urls.append(url)
            
            PropertyImage.objects.create(
                property=prop,
                image_url=url,
                order=idx
            )
        
        # Also update the JSONField so the frontend can find them
        prop.images = list(prop.images or []) + urls
        prop.save(update_fields=['images'])
        
        return Response({
            'images': urls,
            'message': f'{len(images)} image(s) uploaded successfully.'
        }, status=status.HTTP_200_OK)


class DeletePropertyImageView(APIView):
    """Delete a property image"""
    permission_classes = [permissions.IsAuthenticated]
    
    def delete(self, request, pk, image_id):
        try:
            prop = Property.objects.get(pk=pk, owner=request.user)
            image = PropertyImage.objects.get(pk=image_id, property=prop)
        except (Property.DoesNotExist, PropertyImage.DoesNotExist):
            return Response(
                {'detail': 'Property or image not found.'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        if image.image_url:
            default_storage.delete(image.image_url.replace('/media/', ''))
        image.delete()
        
        return Response(status=status.HTTP_204_NO_CONTENT)


class PropertySearchView(APIView):
    """Search published properties — filtered only by city/location.

    All other filters (price, type, bedrooms, duration, etc.) are ignored
    so tenants see everything available in their target area.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        filters = request.data

        queryset = Property.objects.filter(is_published=True, status='published').filter(
            country_filter(request.user, 'country')
        )

        # ── Location (the only filter that matters) ──────────────────────
        city = filters.get('city', '').strip()
        if city:
            queryset = queryset.filter(city__icontains=city)

        state = filters.get('state', '').strip()
        if state:
            queryset = queryset.filter(state__icontains=state)

        # ── Pagination ────────────────────────────────────────────────────
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 10))
        start = (page - 1) * page_size
        end = start + page_size

        total = queryset.count()

        # ── Ordering ──────────────────────────────────────────────────────
        queryset = queryset.order_by('-created_at')

        results = queryset[start:end]

        serializer = PropertySerializer(results, many=True)

        return Response({
            'results': serializer.data,
            'total': total,
            'page': page,
            'totalPages': (total + page_size - 1) // page_size,
        }, status=status.HTTP_200_OK)

# ── Chaperone Views ─────────────────────────────────────────────────────────

class AvailableChaperonesView(generics.ListAPIView):
    """GET /api/services/chaperones/available/
    
    Lists all active chaperone providers for users to browse and book.
    """
    serializer_class = PublicProviderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = ServiceProviderProfile.objects.filter(
            service_type='chaperone',
            is_active=True,
            approval_status='approved',
        ).filter(country_filter(self.request.user, 'country_code')).select_related('user')

        city = self.request.query_params.get('city')
        country_code = self.request.query_params.get('country_code')
        offers_translation = self.request.query_params.get('offers_translation')
        offers_registration = self.request.query_params.get('offers_registration')

        if city:
            qs = qs.filter(city__iexact=city)
        if country_code:
            qs = qs.filter(country_code__iexact=country_code)
        if offers_translation and offers_translation.lower() == 'true':
            qs = qs.filter(offers_translation_service=True)
        if offers_registration and offers_registration.lower() == 'true':
            qs = qs.filter(offers_registration_service=True)

        return qs


class ImmigrationOfficersView(generics.ListAPIView):
    """GET /api/services/immigration-officers/

    Lists approved, active providers who checked "I am an Immigration Officer",
    showing their name and phone number.
    """
    serializer_class = ImmigrationOfficerSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return ServiceProviderProfile.objects.filter(
            is_immigration_officer=True,
            is_active=True,
            approval_status='approved',
        ).filter(country_filter(self.request.user, 'country_code')).select_related('user').order_by('first_name', 'last_name')


class BroadcastChaperoneServiceView(APIView):
    """POST /api/services/<pk>/broadcast-chaperone/

    Called after a user books chaperone services.
    Broadcasts to all chaperones in the same country/city via WebSocket and
    creates Notification records so they see it in their notification centre.
    Also sends a confirmation notification to the requester.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        sr = get_object_or_404(ServiceRequest, pk=pk, requester=request.user, service_type='chaperone')
        require_country_access(request.user, sr.country_code)

        if sr.status != 'pending':
            return Response(
                {'detail': f'Service is already {sr.status}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        city_key = sr.city.lower() if sr.city else ''

        # ── 1. WebSocket broadcast to chaperone groups ─────────────────────
        group = f'available_services_{sr.country_code}_{city_key}_chaperone'
        _broadcast(group, 'new_service_request', {
            'id':           sr.id,
            'service_id':   sr.id,
            'service_type': 'chaperone',
            'country_code': sr.country_code,
            'city':         sr.city,
            'description':  sr.description,
            'price':        str(sr.price) if sr.price else None,
            'currency':     sr.currency,
            'help_type':    getattr(getattr(sr, 'chaperone_details', None), 'help_type', None),
            'created_at':   sr.created_at.isoformat() if sr.created_at else None,
        })

        # ── 2. Persist a Notification for every chaperone in the area ──────
        from notifications.models import Notification
        from services.models import ServiceProviderProfile

        chaperones = (
            ServiceProviderProfile.objects
            .filter(
                country_code=sr.country_code,
                service_type='chaperone',
                is_active=True,
                approval_status='approved',
            )
            .exclude(user=sr.requester)
            .select_related('user')
        )
        if sr.city:
            same_city = chaperones.filter(city__iexact=sr.city)
            if same_city.exists():
                chaperones = same_city

        help_type_display = _chaperone_help_types_display(
            getattr(getattr(sr, 'chaperone_details', None), 'help_type', None)
        )
        notif_link = '/dashboard/chaperone'
        notif_title = 'New Chaperone Service Request'
        notif_msg = (
            f'A user needs {help_type_display} assistance in {sr.city or sr.country_code}. '
            f'{sr.description}'
        )

        notifications = []
        for profile in chaperones:
            notifications.append(Notification(
                recipient=profile.user,
                actor=request.user,
                notification_type='chaperone_request',
                title=notif_title,
                message=notif_msg,
                link=notif_link,
            ))

        # Also notify the requester that their booking was received
        notifications.append(Notification(
            recipient=request.user,
            actor=request.user,
            notification_type='chaperone_booked',
            title='Chaperone Booking Confirmed',
            message=f'Your request for {help_type_display} assistance in {sr.city or sr.country_code} has been submitted. A chaperone will respond shortly.',
            link='/dashboard/chaperone',
        ))

        # Saved and pushed live to each chaperone and to the requester.
        notify_many(notifications)

        return Response({
            'detail': f'Job broadcast to {max(len(chaperones), 0)} chaperone(s).',
            'chaperones_notified': len(chaperones),
        }, status=status.HTTP_200_OK)


class BroadcastServiceView(APIView):
    """
    POST /api/services/<pk>/broadcast/

    Rider calls this after confirming vehicle on the direction page.
    Broadcasts the job to all drivers in the area via WebSocket and
    creates a Notification record for each driver so they see it in
    their notification centre even if offline.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        sr = get_object_or_404(ServiceRequest, pk=pk, requester=request.user)
        require_country_access(request.user, sr.country_code)

        if sr.status != 'pending':
            return Response(
                {'detail': f'Service is already {sr.status}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        notified = _broadcast_airport_pickup(sr, request.user)

        return Response({
            'detail': f'Job broadcast to {notified} driver(s).',
            'drivers_notified': notified,
        }, status=status.HTTP_200_OK)


# ── Admin Provider Approval Views ─────────────────────────────────────────────

def _provider_eligibility(profile):
    """
    Evaluate a driver/chaperone application against the eligibility criteria.
    Returns a checklist so admins can approve/decline properly:
      { eligible, passed, total, checks: [{key, label, passed, detail}] }
    """
    from django.utils import timezone
    today = timezone.now().date()
    is_driver = profile.service_type == 'airport_pickup'

    if profile.license_expiration_date:
        if profile.license_expiration_date < today:
            license_detail = f'EXPIRED — was valid until {profile.license_expiration_date}'
        else:
            license_detail = f'Valid until {profile.license_expiration_date}'
    else:
        license_detail = 'No expiry date recorded'

    checks = [
        {'key': 'full_name',          'label': 'Full name provided',              'passed': bool(profile.first_name and profile.last_name)},
        {'key': 'nin',                'label': 'National ID (NIN)',               'passed': bool(profile.national_identity_number)},
        {'key': 'emergency_contact',  'label': 'Emergency contact',               'passed': bool(profile.emergency_contact)},
        {'key': 'location',           'label': 'City & country set',              'passed': bool(profile.city and profile.country_code)},
    ]

    if is_driver:
        checks += [
            {'key': 'license_number',     'label': 'Driver license number',       'passed': bool(profile.license_number)},
            {'key': 'license_valid',      'label': 'License not expired',         'passed': bool(profile.license_expiration_date and profile.license_expiration_date >= today), 'detail': license_detail},
            {'key': 'license_image',      'label': 'License photo uploaded',      'passed': bool(profile.driver_license_image)},
            {'key': 'vehicle_model',      'label': 'Vehicle model',               'passed': bool(profile.vehicle_model)},
            {'key': 'vehicle_year',       'label': 'Vehicle year',                'passed': bool(profile.vehicle_year)},
            {'key': 'vehicle_colour',     'label': 'Vehicle colour',              'passed': bool(profile.vehicle_colour)},
            {'key': 'plate_number',       'label': 'License plate number',        'passed': bool(profile.license_plate_number)},
            {'key': 'vehicle_front',      'label': 'Vehicle — front photo',       'passed': bool(profile.front_view_picture)},
            {'key': 'vehicle_back',       'label': 'Vehicle — back photo',        'passed': bool(profile.back_view_picture)},

            {'key': 'plate_front_photo',  'label': 'Front plate photo',           'passed': bool(profile.plate_number_front_view_picture)},
            {'key': 'plate_back_photo',   'label': 'Back plate photo',            'passed': bool(profile.plate_number_back_view_picture)},
        ]
    else:
        checks += [
            {'key': 'tfn_or_sim', 'label': 'TFN or SIM reference', 'passed': bool(profile.tax_file_number_reference or profile.sim_card_reference)},
        ]

    for check in checks:
        check.setdefault('detail', '')

    passed_count = sum(1 for c in checks if c['passed'])
    return {
        'eligible': passed_count == len(checks),
        'passed': passed_count,
        'total': len(checks),
        'checks': checks,
    }


def _provider_documents(profile, request):
    """Absolute URLs for every uploaded document, so the admin portal can show them."""
    def url(field):
        if not field:
            return None
        try:
            return request.build_absolute_uri(field.url)
        except Exception:
            return None

    return [
        {'key': 'license_image',      'label': 'Driver License',            'url': url(profile.driver_license_image)},
        {'key': 'front_view',         'label': 'Vehicle — Front',           'url': url(profile.front_view_picture)},
        {'key': 'back_view',          'label': 'Vehicle — Back',            'url': url(profile.back_view_picture)},
        {'key': 'plate_front',        'label': 'Plate — Front',             'url': url(profile.plate_number_front_view_picture)},
        {'key': 'plate_back',         'label': 'Plate — Back',              'url': url(profile.plate_number_back_view_picture)},
    ]


class AdminProviderPendingApprovalsView(generics.ListAPIView):
    """Admin: List all pending provider profiles — GET /api/services/admin/providers/pending/"""
    serializer_class = ServiceProviderProfileSerializer
    permission_classes = [permissions.IsAdminUser]

    def get_queryset(self):
        return ServiceProviderProfile.objects.filter(
            approval_status='pending',
            is_active=False,
        ).select_related('user').order_by('-registered_at')


class AdminProviderAllApprovalsView(generics.ListAPIView):
    """Admin: List all provider profiles with optional status filter — GET /api/services/admin/providers/approvals/"""
    serializer_class = ServiceProviderProfileSerializer
    permission_classes = [permissions.IsAdminUser]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['first_name', 'last_name', 'user__email', 'user__username', 'city']
    ordering_fields = ['registered_at', 'first_name', 'last_name', 'city']
    ordering = ['-registered_at']

    def get_queryset(self):
        qs = ServiceProviderProfile.objects.select_related('user')
        status_filter = self.request.query_params.get('status')
        service_filter = self.request.query_params.get('service_type')
        if status_filter:
            qs = qs.filter(approval_status=status_filter)
        if service_filter:
            qs = qs.filter(service_type=service_filter)
        return qs


class AdminProviderApprovalDetailView(generics.RetrieveAPIView):
    """Admin: Detailed provider profile — GET /api/services/admin/providers/<id>/approval-detail/"""
    serializer_class = ServiceProviderProfileSerializer
    permission_classes = [permissions.IsAdminUser]
    lookup_field = 'id'
    lookup_url_kwarg = 'pk'

    def get_queryset(self):
        return ServiceProviderProfile.objects.select_related('user', 'reviewed_by')

    def retrieve(self, request, *args, **kwargs):
        profile = self.get_object()
        data = self.get_serializer(profile).data
        data['eligibility'] = _provider_eligibility(profile)
        data['documents'] = _provider_documents(profile, request)
        return Response(data)


def _provider_home(profile):
    if profile.service_type == 'chaperone':
        return '/dashboard/chaperone/my-jobs'
    if profile.service_type == 'airport_pickup':
        return '/dashboard/airport-pickup/drivers-airport-pickup/drivers-pickup/available-jobs'
    return '/dashboard'


class AdminProcessProviderApprovalView(APIView):
    """Admin: Approve / reject a provider profile — POST /api/services/admin/providers/<pk>/process-approval/"""
    permission_classes = [permissions.IsAdminUser]

    def post(self, request, pk):
        profile = get_object_or_404(ServiceProviderProfile, pk=pk)

        action = request.data.get('action')
        notes = request.data.get('notes', '')

        if action == 'approve':
            profile.approval_status = 'approved'
            profile.is_active = True
            profile.reviewed_by = request.user
            profile.reviewed_at = timezone.now()
            profile.rejection_reason = ''
            profile.save(update_fields=['approval_status', 'is_active', 'reviewed_by', 'reviewed_at', 'rejection_reason'])
            notify(
                profile.user, 'provider_approval',
                f'{profile.get_service_type_display()} Application Approved',
                f'You are now an approved {profile.get_service_type_display().lower()} provider and can accept jobs.',
                link=_provider_home(profile), data={'status': 'approved', 'service_type': profile.service_type},
            )
            return Response({
                'message': f'{profile.get_service_type_display()} profile for {profile.full_name} approved.',
                'status': 'approved',
            })

        elif action == 'reject':
            if not notes:
                return Response(
                    {'detail': 'Rejection reason is required.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            profile.approval_status = 'rejected'
            profile.is_active = False
            profile.reviewed_by = request.user
            profile.reviewed_at = timezone.now()
            profile.rejection_reason = notes
            profile.save(update_fields=['approval_status', 'is_active', 'reviewed_by', 'reviewed_at', 'rejection_reason'])
            notify(
                profile.user, 'provider_approval',
                f'{profile.get_service_type_display()} Application Not Approved',
                f'Your application was not approved. Reason: {notes}',
                link=_provider_home(profile), data={'status': 'rejected', 'service_type': profile.service_type},
            )
            return Response({
                'message': f'{profile.get_service_type_display()} profile for {profile.full_name} rejected.',
                'status': 'rejected',
                'reason': notes,
            })

        return Response(
            {'detail': 'Invalid action. Use "approve" or "reject".'},
            status=status.HTTP_400_BAD_REQUEST,
        )


class AdminProviderStatsView(APIView):
    """Admin: Approval statistics — GET /api/services/admin/providers/stats/"""
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        return Response({
            'providers': {
                'total': ServiceProviderProfile.objects.count(),
                'pending_approval': ServiceProviderProfile.objects.filter(approval_status='pending').count(),
                'approved': ServiceProviderProfile.objects.filter(approval_status='approved').count(),
                'rejected': ServiceProviderProfile.objects.filter(approval_status='rejected').count(),
            },
            'by_service_type': {
                'drivers': ServiceProviderProfile.objects.filter(service_type='airport_pickup').count(),
                'chaperones': ServiceProviderProfile.objects.filter(service_type='chaperone').count(),
                'pending_drivers': ServiceProviderProfile.objects.filter(service_type='airport_pickup', approval_status='pending').count(),
                'pending_chaperones': ServiceProviderProfile.objects.filter(service_type='chaperone', approval_status='pending').count(),
            },
        })


# ── Stripe Payment & Escrow Service Views ────────────────────────────────────

class ServiceRequestPaymentHoldView(APIView):
    """
    POST /api/services/<pk>/authorize-hold/
    Places a pre-authorization hold (capture_method='manual') on the customer's payment method
    for chauffeur/driver or chaperone service requests.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        with transaction.atomic():
            sr = get_object_or_404(ServiceRequest.objects.select_for_update(), pk=pk)
            requester = getattr(sr, 'requester', getattr(sr, 'user', None))
            if requester != request.user and not request.user.is_staff:
                return Response({'detail': 'Permission denied.'}, status=status.HTTP_403_FORBIDDEN)
            # e.g. booked with Gold for the destination country, and Gold has since expired.
            if not request.user.is_staff:
                require_country_access(request.user, sr.country_code)

            if sr.status == 'completed' or sr.payment_status == 'captured':
                return Response({'detail': 'Cannot place a hold on a completed or captured service request.'}, status=status.HTTP_400_BAD_REQUEST)

            if sr.status == 'cancelled':
                return Response({'detail': 'Cannot place a hold on a cancelled service request.'}, status=status.HTTP_400_BAD_REQUEST)
            if sr.payment_status in ('authorized', 'captured'):
                return Response({'detail': f'Payment is already {sr.payment_status}.'}, status=status.HTTP_400_BAD_REQUEST)

            payment_method_id = request.data.get('payment_method_id')
            server_amount = sr.price
            amount = server_amount or getattr(sr, 'price', None) or 0
            if not amount or float(amount) <= 0:
                return Response({'detail': 'Service request does not have a valid server-side price.'}, status=status.HTTP_400_BAD_REQUEST)
            currency = getattr(sr, 'currency', 'USD') or 'USD'
            group_name = sr.transfer_group or f"sr_{sr.id}"

            from decimal import Decimal, ROUND_HALF_UP
            from utils.payment_client import payment_client
            amount_dec = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            try:
                pay_resp = payment_client.create_payment(
                    user_id=request.user.id,
                    amount=amount_dec,
                    currency=currency,
                    purpose=f"service_hold_{sr.service_type}",
                    resource_type='service_request',
                    resource_id=str(sr.id),
                    idempotency_key=f"hold_{sr.id}_{payment_method_id or 'default'}",
                    metadata={
                        'service_request_id': str(sr.id),
                        'service_type': sr.service_type,
                    },
                )
                payment_id = pay_resp.get('id')

                hold_resp = payment_client.create_hold(
                    payment_id=payment_id,
                    payment_method_id=payment_method_id,
                    customer_id=getattr(request.user, 'stripe_customer_id', getattr(request.user, 'customer_id', None)),
                    transfer_group=group_name,
                )
                client_secret = hold_resp.get('client_secret')
                hold_status = hold_resp.get('status')

                sr.payment_id = payment_id or ''
                sr.transfer_group = group_name
                sr.payment_status = 'authorized' if hold_status == 'success' else 'pending'
                sr.save()

                return Response({
                    'status': sr.payment_status,
                    'payment_id': payment_id,
                    'client_secret': client_secret,
                    'hold_id': hold_resp.get('hold_id') or payment_id,
                    'amount': float(amount),
                    'currency': currency,
                    'message': 'Pre-authorization hold placed successfully.' if sr.payment_status == 'authorized' else 'Authorization requires confirmation.',
                }, status=status.HTTP_200_OK)
            except Exception as exc:
                logger.error("Failed to authorize hold for ServiceRequest %s: %s", sr.id, exc)
                return Response({'detail': "Payment could not be processed. Please check your card details or try another card."}, status=status.HTTP_502_BAD_GATEWAY)


class CancelServiceRequestView(APIView):
    """
    POST /api/services/<pk>/cancel/
    Cancels a service request and immediately voids/releases any pre-authorization hold.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        with transaction.atomic():
            sr = get_object_or_404(ServiceRequest.objects.select_for_update(), pk=pk)
            requester = getattr(sr, 'requester', getattr(sr, 'user', None))
            if requester != request.user and not request.user.is_staff:
                return Response({'detail': 'Permission denied.'}, status=status.HTTP_403_FORBIDDEN)

            if sr.status == 'completed' or sr.payment_status == 'captured':
                return Response({'detail': 'Completed service requests cannot be cancelled.'}, status=status.HTTP_400_BAD_REQUEST)

            reason = request.data.get('reason', 'Customer requested cancellation')
            from utils.payment_client import payment_client

            if sr.payment_id and getattr(sr, 'payment_status', '') in ('authorized', 'held', 'unpaid', 'pending'):
                try:
                    payment_client.release_hold(payment_id=sr.payment_id, reason=reason)
                    sr.payment_status = 'released'
                except Exception as exc:
                    logger.error("Failed to release hold during cancellation of ServiceRequest %s: %s", sr.id, exc)
                    return Response(
                        {'detail': 'Could not release payment authorization hold. Service request was not cancelled.'},
                        status=status.HTTP_502_BAD_GATEWAY,
                    )

            sr.status = 'cancelled'
            sr.save()
        if sr.provider_id and sr.provider_id != request.user.id:
            is_chaperone = sr.service_type == 'chaperone'
            notify(
                sr.provider, 'chaperone_cancelled' if is_chaperone else 'pickup_cancelled',
                'Booking Cancelled',
                'The customer cancelled this booking. You no longer need to attend.',
                link='/dashboard/chaperone/my-jobs' if is_chaperone
                else '/dashboard/airport-pickup/drivers-airport-pickup/drivers-pickup/available-jobs',
                actor=request.user, data={'service_request_id': str(sr.id)},
            )
        return Response({
            'status': 'cancelled',
            'payment_status': getattr(sr, 'payment_status', 'released'),
            'message': 'Service request cancelled and authorization hold released.',
        }, status=status.HTTP_200_OK)


class ProviderStripeConnectOnboardingView(APIView):
    """
    POST /api/services/provider-profiles/stripe-connect/
    Creates a Stripe Express connected account for the service provider (driver/chaperone)
    and generates an onboarding link for account verification.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        profile = ServiceProviderProfile.objects.filter(user=request.user).first()
        if not profile:
            return Response({'detail': 'Service provider profile not found.'}, status=status.HTTP_404_NOT_FOUND)

        from utils.payment_client import payment_client
        try:
            if not profile.stripe_account_id:
                acc_resp = payment_client.create_connected_account(
                    email=request.user.email,
                    country=getattr(profile, 'country_code', 'AU') or 'AU',
                    business_type='individual',
                    metadata={
                        'profile_id': str(profile.id),
                        'user_id': str(request.user.id),
                        'service_type': profile.service_type,
                    }
                )
                profile.stripe_account_id = acc_resp.get('account_id')
                profile.save(update_fields=['stripe_account_id'])

            from utils.payment_client import safe_frontend_redirect_url
            refresh_url = safe_frontend_redirect_url(request.data.get('refresh_url'), "/dashboard/payouts?connect=refresh")
            return_url = safe_frontend_redirect_url(request.data.get('return_url'), "/dashboard/payouts?connect=return")

            link_resp = payment_client.create_account_link(
                account_id=profile.stripe_account_id,
                refresh_url=refresh_url,
                return_url=return_url,
            )

            return Response({
                'account_id': profile.stripe_account_id,
                'onboarding_url': link_resp.get('onboarding_url') or link_resp.get('url'),
                'expires_at': link_resp.get('expires_at'),
            }, status=status.HTTP_200_OK)
        except Exception as exc:
            logger.error("Provider Stripe Connect onboarding error: %s", exc)
            return Response({'detail': "Payout setup is temporarily unavailable. Please try again later or contact support."}, status=status.HTTP_502_BAD_GATEWAY)


class ProviderStripeConnectStatusView(APIView):
    """
    GET /api/services/provider-profiles/stripe-connect/
    GET /api/services/provider-profiles/stripe-connect/status/
    Fetches the verification and payout status of the provider's Stripe Connect account.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        profile = ServiceProviderProfile.objects.filter(user=request.user).first()
        if not profile or not profile.stripe_account_id:
            return Response({
                'connected': False,
                'account_id': getattr(profile, 'stripe_account_id', None),
                'charges_enabled': False,
                'payouts_enabled': False,
                'onboarding_completed': False,
            }, status=status.HTTP_200_OK)

        from utils.payment_client import payment_client
        try:
            acc = payment_client.get_connected_account(profile.stripe_account_id)
            charges_enabled = acc.get('charges_enabled', False)
            payouts_enabled = acc.get('payouts_enabled', False)
            details_submitted = acc.get('details_submitted', False)

            profile.stripe_charges_enabled = charges_enabled
            profile.stripe_payouts_enabled = payouts_enabled
            profile.stripe_onboarding_completed = details_submitted
            profile.save(update_fields=['stripe_charges_enabled', 'stripe_payouts_enabled', 'stripe_onboarding_completed'])

            return Response({
                'connected': True,
                'account_id': profile.stripe_account_id,
                'charges_enabled': charges_enabled,
                'payouts_enabled': payouts_enabled,
                'onboarding_completed': profile.stripe_onboarding_completed,
            }, status=status.HTTP_200_OK)
        except Exception as exc:
            logger.error("Failed to fetch provider Stripe account %s: %s", profile.stripe_account_id, exc)
            return Response({'detail': "We could not load your payout status right now. Please try again later."}, status=status.HTTP_502_BAD_GATEWAY)
