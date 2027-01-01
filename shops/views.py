import logging
import uuid
from notifications.service import notify
from verification.permissions import IsKycReviewer
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from django.conf import settings
from django.db import transaction
from django.contrib.gis.geos import Point
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.measure import D
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, permissions, filters, status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

from django.db.models import Q
from .models import (
    Shop, Category, ShopListing, BoostRequest, ShopDocument,
    ShopApprovalRequest, SavedListing, Order, InstallmentSchedule,
)
from .serializers import (
    ShopSerializer, CategorySerializer, ShopListingSerializer,
    BoostRequestSerializer, ShopCreateWithApprovalSerializer,
    ShopApprovalStatusSerializer, ShopApprovalRequestSerializer,
    AdminShopApprovalListSerializer, AdminShopApprovalDetailSerializer,
    AdminApprovalActionSerializer, DocumentReviewSerializer,
    ShopDocumentSerializer, SavedListingSerializer,
    AdminListingListItemSerializer, OrderSerializer, InstallmentScheduleSerializer,
)

from memberships.access import country_filter, require_country_access
from .filters import BoostedFirstOrderingFilter

# Default search radius
DEFAULT_RADIUS_KM = 50


class IsShopOwnerOrReadOnly(permissions.BasePermission):
    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.owner == request.user


class IsListingOwnerOrReadOnly(permissions.BasePermission):
    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.shop.owner == request.user


def _point_from_user(user):
    """Returns the user's PostGIS Point or None."""
    return user.location if user and user.is_authenticated and user.location else None


def _country_scope_filter(user):
    """
    Limits listings to the countries the user's plan covers: their own country, plus
    their destination country with Gold (memberships.access). Unauthenticated users
    are not limited.
    """
    return country_filter(user, 'shop__country_code')


def _nearby_shop_ids(user_point, radius_km=DEFAULT_RADIUS_KM):
    """
    Uses PostGIS ST_DWithin to find shop IDs within radius_km of user_point.
    geography=True on both models means distance is in metres.
    This is a single fast DB query — no Python math loops.
    """
    return Shop.objects.filter(
        is_active=True,
        location__dwithin=(user_point, D(km=radius_km)),
    ).annotate(
        distance=Distance('location', user_point)
    ).order_by('distance').values_list('id', flat=True)


class CategoryListView(generics.ListAPIView):
    queryset           = Category.objects.all()
    serializer_class   = CategorySerializer
    permission_classes = [permissions.AllowAny]


class ShopCreateView(generics.CreateAPIView):
    serializer_class   = ShopSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        user     = self.request.user
        currency = settings.COUNTRY_CURRENCY_MAP.get(user.current_country, 'USD')
        serializer.save(
            owner        = user,
            country_code = user.current_country,
            currency     = currency,
            location     = user.location,
            # Hidden until the seller's identity is verified (see verification/).
            is_active    = False,
        )


class ShopDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset           = Shop.objects.all()
    serializer_class   = ShopSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly, IsShopOwnerOrReadOnly]

    def get_object(self):
        shop = super().get_object()
        user = self.request.user
        if user.is_authenticated and shop.owner_id != user.id:
            require_country_access(user, shop.country_code)
        return shop


class MyShopView(generics.RetrieveAPIView):
    serializer_class   = ShopSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        if not hasattr(self.request.user, 'shop'):
            return None
        return self.request.user.shop

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance is None:
            return Response(None, status=200)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)


class NearbyShopsView(generics.ListAPIView):
    """
    GET /api/shops/nearby/
    Optional params:
      ?lat=6.52&lon=3.37   — explicit coords (map browsing)
      ?radius=20           — custom radius in km (default 50)
    """
    serializer_class   = ShopSerializer
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request, *args, **kwargs):
        user      = request.user
        try:
            radius_km = float(request.query_params.get('radius', DEFAULT_RADIUS_KM))
        except (ValueError, TypeError):
            radius_km = DEFAULT_RADIUS_KM

        lat = request.query_params.get('lat')
        lon = request.query_params.get('lon')

        if lat and lon:
            try:
                point = Point(float(lon), float(lat), srid=4326)
            except (ValueError, TypeError):
                return Response({'error': 'Invalid coordinates'}, status=400)
        else:
            point = _point_from_user(user)

        # Only shops in countries the user's plan covers (own country; plus destination with Gold)
        base_qs = Shop.objects.filter(is_active=True).filter(country_filter(user, 'country_code'))

        if point:
            qs = base_qs.filter(
                location__dwithin=(point, D(km=radius_km))
            ).annotate(
                distance=Distance('location', point)
            ).order_by('distance')
        else:
            qs = base_qs

        qs = qs.select_related('owner').prefetch_related('approval_request')
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)


class ShopListingListCreateView(generics.ListCreateAPIView):
    """
    GET  /api/shops/listings/  — proximity-aware listing browse
    POST /api/shops/listings/  — create listing (auth required, multipart for images)
    """
    serializer_class = ShopListingSerializer
    parser_classes   = [MultiPartParser, FormParser, JSONParser]
    filter_backends  = [filters.SearchFilter, BoostedFirstOrderingFilter]
    search_fields    = ['title', 'description']
    ordering_fields  = ['price', 'created_at']

    def get_permissions(self):
        if self.request.method == 'POST':
            return [permissions.IsAuthenticated()]
        return [permissions.AllowAny()]

    def get_queryset(self):
        request   = self.request
        user      = request.user if request.user.is_authenticated else None
        qs        = ShopListing.objects.select_related('shop', 'category').prefetch_related('images').filter(is_available=True, is_deleted=False, shop__on_hold=False)
        try:
            radius_km = float(request.query_params.get('radius', DEFAULT_RADIUS_KM))
        except (ValueError, TypeError):
            radius_km = DEFAULT_RADIUS_KM

        category = request.query_params.get('category')
        if category:
            qs = qs.filter(category__slug=category)

        subcategory = request.query_params.get('subcategory')
        if subcategory:
            qs = qs.filter(subcategory__iexact=subcategory)

        # Never show countries outside the user's plan, whichever way they browse.
        qs = qs.filter(_country_scope_filter(user))

        country = request.query_params.get('country')
        if country:
            return qs.filter(shop__country_code__iexact=country)

        lat = request.query_params.get('lat')
        lon = request.query_params.get('lon')
        if lat and lon:
            try:
                point    = Point(float(lon), float(lat), srid=4326)
                shop_ids = _nearby_shop_ids(point, radius_km)
                return qs.filter(shop__id__in=shop_ids)
            except (ValueError, TypeError):
                pass

        return qs

    def create(self, request, *args, **kwargs):
        # Checked before the form, so a held seller sees why rather than a validation error
        if getattr(getattr(request.user, 'shop', None), 'on_hold', False):
            raise PermissionDenied(
                "Your shop is on hold until you repay a refund you owe, so you can't add listings right now."
            )
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        user = self.request.user

        # Auto-create a shop behind the scenes (Facebook Marketplace style)
        if not hasattr(user, 'shop'):
            country_code = user.current_country

            # Fallback: detect country from IP if user has none set
            if not country_code:
                try:
                    from users.location_view import get_ip
                    import requests as req
                    ip = get_ip(self.request)
                    res = req.get(
                        f'http://ip-api.com/json/{ip or ""}?fields=status,countryCode',
                        timeout=5,
                    )
                    data = res.json()
                    if data.get('status') == 'success':
                        country_code = data.get('countryCode', '')
                except Exception:
                    pass

            currency = settings.COUNTRY_CURRENCY_MAP.get(country_code or '', 'USD')
            Shop.objects.create(
                owner=user,
                name=f"{user.first_name or user.username}'s Store",
                country_code=country_code or '',
                currency=currency,
                location=user.location,
                city=user.city or '',
                state_province=user.state_province or '',
                is_active=True,
            )
            user.refresh_from_db()

        else:
            # Fix existing shop with empty country_code
            shop = user.shop
            if not shop.country_code:
                country_code = user.current_country
                if not country_code:
                    try:
                        from users.location_view import get_ip
                        import requests as req
                        ip = get_ip(self.request)
                        res = req.get(
                            f'http://ip-api.com/json/{ip or ""}?fields=status,countryCode',
                            timeout=5,
                        )
                        data = res.json()
                        if data.get('status') == 'success':
                            country_code = data.get('countryCode', '')
                    except Exception:
                        pass
                if country_code:
                    shop.country_code = country_code
                    shop.save()  # save() automatically sets currency from country_code

        serializer.save(shop=user.shop, is_available=True)


class MyShopListingsView(generics.ListAPIView):
    """
    GET /api/shops/listings/my/ — listings belonging ONLY to the authenticated user's shop.
    Strictly owner-scoped: no other user's listings are ever returned.
    Used by seller inventory/dashboard screens.
    """
    serializer_class   = ShopListingSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends    = [filters.SearchFilter, filters.OrderingFilter]
    search_fields      = ['title', 'description']
    ordering_fields    = ['price', 'created_at']
    pagination_class   = None  # Disable pagination or use default DRF pagination

    def get_queryset(self):
        user = self.request.user
        
        # CRITICAL SECURITY: Only return listings for the authenticated user's shop
        # If user has no shop, return empty queryset - NEVER return all listings
        if not hasattr(user, 'shop'):
            return ShopListing.objects.none()
        
        # Double-lock: filter by both the shop's owner FK and shop relation
        return (
            ShopListing.objects
            .filter(
                shop__owner=user,  # This ensures only current user's listings
                is_deleted=False,
            )
            .select_related('shop', 'shop__owner', 'category')
            .prefetch_related('images')
            .order_by('-created_at')
        )

    def list(self, request, *args, **kwargs):
        # Safety check: if user has no shop, return empty list
        if not hasattr(request.user, 'shop'):
            return Response([], status=status.HTTP_200_OK)
        
        # Support pagination if enabled
        queryset = self.filter_queryset(self.get_queryset())
        
        # Check if pagination is configured
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


class ShopListingDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset           = ShopListing.objects.all()
    serializer_class   = ShopListingSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly, IsListingOwnerOrReadOnly]
    parser_classes     = [MultiPartParser, FormParser, JSONParser]

    def get_object(self):
        listing = super().get_object()
        user = self.request.user
        is_owner = user.is_authenticated and listing.shop.owner_id == user.id
        if listing.shop.on_hold and not is_owner and not getattr(user, 'is_staff', False):
            raise Http404
        if user.is_authenticated and not is_owner:
            require_country_access(user, listing.shop.country_code)
        return listing



BOOST_PLAN_PRICES = {
    7: Decimal("5.00"),
    14: Decimal("9.00"),
    30: Decimal("15.00"),
}
BOOST_PLAN_PRICES_BY_CURRENCY = {
    "USD": BOOST_PLAN_PRICES,
    "AUD": {7: Decimal("7.50"), 14: Decimal("13.50"), 30: Decimal("22.50")},
    "GBP": {7: Decimal("4.00"), 14: Decimal("7.00"), 30: Decimal("12.00")},
    "EUR": {7: Decimal("4.50"), 14: Decimal("8.00"), 30: Decimal("13.50")},
    "NGN": {7: Decimal("7500.00"), 14: Decimal("13500.00"), 30: Decimal("22500.00")},
}


def boost_prices_for(shop):
    """(currency, {days: amount}) a shop pays for boosts: its own currency when priced, else USD."""
    shop_currency = (getattr(shop, 'currency', None) or 'USD').upper()
    if shop_currency in BOOST_PLAN_PRICES_BY_CURRENCY:
        return shop_currency, BOOST_PLAN_PRICES_BY_CURRENCY[shop_currency]
    return 'USD', BOOST_PLAN_PRICES


class BoostListingView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        """GET /api/shops/listings/<pk>/boost/ — prices and current boost, for the seller only."""
        listing = ShopListing.objects.select_related('shop').filter(
            pk=pk, shop__owner=request.user, is_deleted=False,
        ).first()
        if not listing:
            return Response({'detail': 'Listing not found.'}, status=404)
        currency, prices = boost_prices_for(listing.shop)
        active = bool(listing.is_boosted and listing.boost_expires_at and listing.boost_expires_at > timezone.now())
        return Response({
            'currency': currency,
            'options': [{'days': d, 'amount': str(prices[d])} for d in sorted(prices)],
            'is_boosted': active,
            'boost_expires_at': listing.boost_expires_at if active else None,
            'shop_on_hold': listing.shop.on_hold,
        })

    def post(self, request, pk):
        try:
            listing = ShopListing.objects.select_related('shop').get(
                pk=pk,
                shop__owner=request.user,
                is_deleted=False,
                is_available=True,
            )
        except ShopListing.DoesNotExist:
            return Response({'detail': 'Listing not found.'}, status=404)
        if listing.shop.on_hold:
            return Response(
                {'detail': "Your shop is on hold until you repay a refund you owe, so listings can't be boosted.",
                 'code': 'shop_on_hold'},
                status=status.HTTP_409_CONFLICT,
            )
        serializer = BoostRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        duration_days = serializer.validated_data.get('duration_days', 7)
        if duration_days not in BOOST_PLAN_PRICES:
            return Response(
                {'detail': f"Invalid duration_days. Allowed values: {sorted(BOOST_PLAN_PRICES.keys())}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        currency, prices = boost_prices_for(listing.shop)
        amount = prices[duration_days]
        boost = serializer.save(
            listing=listing,
            user=request.user,
            approved=False,
            payment_reference='',
        )

        from utils.payment_client import payment_client
        frontend_base = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
        success_url = f"{frontend_base}/dashboard/sellers-product?boost_payment=success&session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{frontend_base}/dashboard/sellers-product?boost_payment=cancelled"

        try:
            pay_resp = payment_client.create_payment(
                user_id=request.user.id,
                amount=amount,
                currency=currency,
                purpose="listing_boost",
                resource_type="boost",
                resource_id=str(boost.id),
                idempotency_key=f"boost_{boost.id}",
                metadata={"listing_id": str(listing.id), "duration_days": duration_days},
            )
            payment_id = pay_resp.get("id")
            boost.payment_reference = payment_id or ""
            boost.save(update_fields=["payment_reference"])

            init_resp = payment_client.initiate_payment(
                payment_id=payment_id,
                provider="stripe",
                success_url=success_url,
                cancel_url=cancel_url,
                customer_email=request.user.email,
            )
            return Response({
                'boost_id': boost.id,
                'payment_id': payment_id,
                'checkout_url': init_resp.get('checkout_url'),
                'session_id': init_resp.get('session_id'),
                'amount': float(amount),
                'currency': currency,
                'detail': 'Boost checkout initiated. Listing will be boosted once payment is confirmed.',
            }, status=status.HTTP_200_OK)
        except Exception as exc:
            logger.error("Failed to initiate boost payment for BoostRequest %s: %s", boost.id, exc)
            boost.delete()
            return Response(
                {'detail': 'Boost payment could not be initiated. Please try again later.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )


class BoostedListingsView(generics.ListAPIView):
    """
    Boosted listings in the countries the user's plan covers.
    """
    serializer_class   = ShopListingSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        qs = ShopListing.objects.filter(
            is_boosted=True, is_available=True, boost_expires_at__gt=timezone.now(), shop__on_hold=False,
        ).select_related('shop', 'category').prefetch_related('images')

        qs = qs.filter(_country_scope_filter(user))

        return qs


class MySavedListingsView(generics.ListAPIView):
    """GET /api/shops/saved/ — buyer's bookmarked listings (cart)."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class   = SavedListingSerializer

    def get_queryset(self):
        return (
            SavedListing.objects
            .filter(user=self.request.user)
            .select_related('listing__shop', 'listing__category')
            .prefetch_related('listing__images')
            .order_by('-saved_at')
        )


class BookmarkListingView(APIView):
    """
    POST   /api/shops/listings/<pk>/bookmark/ — save listing to buyer cart
    DELETE /api/shops/listings/<pk>/bookmark/ — remove from buyer cart
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        listing = get_object_or_404(
            ShopListing,
            pk=pk,
            is_available=True,
            is_deleted=False,
        )
        _, created = SavedListing.objects.get_or_create(
            user=request.user,
            listing=listing,
        )
        serializer = ShopListingSerializer(listing, context={'request': request})
        if not created:
            return Response(
                {'detail': 'Already in your cart.', 'saved': True, 'listing': serializer.data},
                status=status.HTTP_200_OK,
            )
        return Response(
            {'detail': 'Added to your cart.', 'saved': True, 'listing': serializer.data},
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request, pk):
        deleted, _ = SavedListing.objects.filter(
            user=request.user,
            listing_id=pk,
        ).delete()
        if not deleted:
            return Response({'detail': 'Not in your cart.'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'detail': 'Removed from your cart.', 'saved': False})


class ShopCreateWithApprovalView(generics.CreateAPIView):
    """
    Create a shop — active immediately, no approval required.
    POST /api/shops/create-with-approval/
    Accepts multipart/form-data or JSON.
    """
    serializer_class   = ShopCreateWithApprovalSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser, JSONParser]

    def create(self, request, *args, **kwargs):
        if hasattr(request.user, 'shop'):
            return Response(
                {'detail': 'You already have a shop.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        shop = serializer.save()

        return Response(
            {
                'message': 'Shop created successfully.',
                'shop': ShopSerializer(shop, context={'request': request}).data,
            },
            status=status.HTTP_201_CREATED,
        )


class MyShopApprovalStatusView(generics.RetrieveAPIView):
    """
    Get current user's shop approval status
    GET /api/shops/my/approval-status/
    """
    serializer_class   = ShopApprovalStatusSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        if not hasattr(self.request.user, 'shop'):
            return None
        return self.request.user.shop

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance is None:
            return Response(
                {'has_shop': False, 'message': 'No shop created yet'},
                status=status.HTTP_200_OK,
            )
        serializer = self.get_serializer(instance)
        return Response({
            'has_shop': True,
            'is_ready': instance.is_active,
            'shop': serializer.data,
        })


class UploadShopDocumentView(generics.CreateAPIView):
    """
    Upload additional documents for existing shop
    POST /api/shops/<shop_id>/documents/
    """
    serializer_class   = ShopDocumentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        shop_id = self.kwargs.get('shop_id')
        shop    = get_object_or_404(Shop, id=shop_id, owner=self.request.user)
        serializer.save(shop=shop)


class DeleteShopDocumentView(generics.DestroyAPIView):
    """
    Delete a document (only if still pending)
    DELETE /api/shops/documents/<pk>/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return ShopDocument.objects.filter(shop__owner=self.request.user, status='pending')

    def destroy(self, request, *args, **kwargs):
        document = self.get_object()
        document.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ResubmitShopApprovalView(generics.UpdateAPIView):
    """
    Resubmit shop for approval after changes were requested
    PUT/PATCH /api/shops/my/resubmit/
    """
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return get_object_or_404(ShopApprovalRequest, shop__owner=self.request.user)

    def update(self, request, *args, **kwargs):
        approval_request = self.get_object()

        if approval_request.status != 'changes_requested':
            return Response(
                {'error': 'Cannot resubmit. Current status: ' + approval_request.status},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ShopApprovalRequestSerializer(approval_request, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        approval_request.submit_for_approval()

        return Response({
            'message': 'Shop resubmitted for approval successfully',
            'status': approval_request.status,
        })


# ──────────────────────────────────────────────────────────────────────────────
# ADMIN VIEWS
# ──────────────────────────────────────────────────────────────────────────────

class AdminPendingApprovalsView(generics.ListAPIView):
    """Admin: List all shops pending approval — GET /api/shops/admin/shops/pending/"""
    serializer_class   = AdminShopApprovalListSerializer
    permission_classes = [IsKycReviewer]

    def get_queryset(self):
        return Shop.objects.filter(
            is_active=False,
            approval_request__status__in=['pending', 'in_review'],
        ).select_related('owner', 'approval_request')


class AdminAllShopApprovalsView(generics.ListAPIView):
    """Admin: List all shop approval requests — GET /api/shops/admin/shops/approvals/"""
    serializer_class   = AdminShopApprovalListSerializer
    permission_classes = [IsKycReviewer]
    filter_backends    = [filters.SearchFilter, filters.OrderingFilter]
    search_fields      = ['name', 'owner__email', 'owner__first_name', 'owner__last_name']
    ordering_fields    = ['created_at', 'name']
    ordering           = ['-created_at']

    def get_queryset(self):
        queryset       = Shop.objects.select_related('owner', 'approval_request')
        status_filter  = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(approval_request__status=status_filter)
        return queryset


class AdminShopApprovalDetailView(generics.RetrieveAPIView):
    """Admin: Detailed shop approval info — GET /api/shops/admin/shops/<id>/approval-detail/"""
    serializer_class   = AdminShopApprovalDetailSerializer
    permission_classes = [IsKycReviewer]
    lookup_field       = 'id'

    def get_queryset(self):
        return Shop.objects.select_related('owner', 'approval_request').prefetch_related('documents')


class AdminProcessShopApprovalView(APIView):
    """Admin: Approve / reject / request changes — POST /api/shops/admin/shops/<shop_id>/process-approval/"""
    permission_classes = [IsKycReviewer]

    def post(self, request, shop_id):
        shop             = get_object_or_404(Shop, id=shop_id)
        approval_request = get_object_or_404(ShopApprovalRequest, shop=shop)

        serializer = AdminApprovalActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        action            = serializer.validated_data['action']
        notes             = serializer.validated_data.get('notes', '')
        changes_requested = serializer.validated_data.get('changes_requested', '')

        if action == 'approve':
            approval_request.approve(request.user, notes)
            notify(shop.owner, 'shop_status', 'Shop Approved', f'Your shop "{shop.name}" is approved and live.',
                   link='/dashboard/sellers-product', data={'shop_id': str(shop.id), 'status': 'approved'})
            return Response({'message': f'Shop "{shop.name}" approved.', 'status': 'approved'})

        elif action == 'reject':
            approval_request.reject(request.user, notes)
            notify(shop.owner, 'shop_status', 'Shop Not Approved',
                   f'Your shop "{shop.name}" was not approved.' + (f' Reason: {notes}' if notes else ''),
                   link='/dashboard/sellers-product', data={'shop_id': str(shop.id), 'status': 'rejected'})
            return Response({'message': f'Shop "{shop.name}" rejected.', 'status': 'rejected', 'reason': notes})

        elif action == 'request_changes':
            approval_request.request_changes(request.user, changes_requested)
            notify(shop.owner, 'shop_status', 'Changes Needed For Your Shop',
                   f'Please update your shop "{shop.name}": {changes_requested}',
                   link='/dashboard/sellers-product', data={'shop_id': str(shop.id), 'status': 'changes_requested'})
            return Response({
                'message': f'Changes requested for "{shop.name}".',
                'status': 'changes_requested',
                'changes_needed': changes_requested,
            })


class AdminReviewDocumentsView(APIView):
    """Admin: Review a single document — POST /api/shops/admin/shops/documents/review/"""
    permission_classes = [IsKycReviewer]

    def post(self, request):
        serializer = DocumentReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        document = get_object_or_404(
            ShopDocument,
            id=serializer.validated_data['document_id'],
            status='pending',
        )

        document.status           = serializer.validated_data['status']
        document.rejection_reason = serializer.validated_data.get('rejection_reason', '')
        document.reviewed_at      = timezone.now()
        document.reviewed_by      = request.user
        document.save()

        return Response({
            'message': f'Document "{document.get_document_type_display()}" marked as {document.status}.',
            'document': {
                'id': document.id,
                'status': document.status,
                'rejection_reason': document.rejection_reason,
            },
        })


class AdminShopStatsView(APIView):
    """Admin: Approval statistics — GET /api/shops/admin/shops/stats/"""
    permission_classes = [IsAdminUser]

    def get(self, request):
        return Response({
            'shops': {
                'total':            Shop.objects.count(),
                'active':           Shop.objects.filter(is_active=True).count(),
                'pending_approval': Shop.objects.filter(approval_request__status='pending').count(),
                'rejected':         Shop.objects.filter(approval_request__status='rejected').count(),
                'changes_requested':Shop.objects.filter(approval_request__status='changes_requested').count(),
            },
            'documents': {
                'total':        ShopDocument.objects.count(),
                'pending_review': ShopDocument.objects.filter(status='pending').count(),
            },
        })


class AdminListingListView(generics.ListAPIView):
    """Admin: List every item (listing) posted in shops.

    GET /api/shops/admin/items/?q=<search>&category=<slug>&status=<active|inactive>
    """
    serializer_class   = AdminListingListItemSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        qs = ShopListing.objects.select_related('shop', 'shop__owner', 'category').prefetch_related('images').order_by('-created_at')

        q = self.request.query_params.get('q')
        if q:
            qs = qs.filter(
                Q(title__icontains=q) | Q(shop__name__icontains=q) |
                Q(shop__owner__email__icontains=q) | Q(shop__owner__username__icontains=q)
            )

        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category__slug=category)

        status_filter = self.request.query_params.get('status')
        if status_filter == 'active':
            qs = qs.filter(is_available=True)
        elif status_filter == 'inactive':
            qs = qs.filter(is_available=False)

        return qs


class AdminListingDeleteView(APIView):
    """Admin: Delete a shop item. DELETE /api/shops/admin/items/<id>/"""
    permission_classes = [IsAdminUser]

    def delete(self, request, pk):
        listing = get_object_or_404(ShopListing, pk=pk)
        title = listing.title
        listing.delete()
        return Response({'message': f'Item "{title}" deleted.'})


# ── Scenario B: Marketplace Installments & Order Flows ───────────────────────

def _charge_installment(order, installment):
    """
    Charge one installment from the buyer's saved card (off-session). Stripe's card fee
    comes off first; of the rest Jehostarter keeps the plan's fee (2 % weekly / 3.5 %
    monthly) and the seller's share is transferred to their Stripe Connect account.
    Raises on any payment failure so the caller can report it; the installment is only
    marked paid when both the authorization and the capture succeeded.
    """
    from decimal import Decimal, ROUND_HALF_UP
    from utils.payment_client import payment_client

    from .instalments import split_amount
    charge_dec = Decimal(str(installment.amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    # Jehostarter's instalment fee comes out of the seller's share (2 % weekly / 3.5 % monthly by default)
    fee_dec, payout_dec = split_amount(charge_dec, order.fee_percent)
    charge_amount = float(charge_dec)
    fee_amount = float(fee_dec)
    seller_payout = float(payout_dec)
    group = order.transfer_group or f"order_{order.id}"

    retry_suffix = f"_{uuid.uuid4().hex[:6]}" if installment.status == 'failed' else ""
    pay_resp = payment_client.create_payment(
        user_id=order.buyer_id,
        amount=charge_dec,
        currency=order.currency or 'USD',
        purpose='shop_installment',
        resource_type='installment',
        resource_id=str(installment.id),
        idempotency_key=f"order_{order.id}_inst_{installment.installment_number}_{order.stripe_payment_method_id or 'default'}{retry_suffix}",
        metadata={
            'order_id': str(order.id),
            'installment_id': str(installment.id),
            'installment_number': installment.installment_number,
        },
    )
    payment_id = pay_resp.get('id')
    installment.payment_id = payment_id or ''
    installment.save(update_fields=['payment_id'])

    # Authorize with the stored payment method, then capture straight away.
    payment_client.create_hold(
        payment_id=payment_id,
        customer_id=order.stripe_customer_id or None,
        payment_method_id=order.stripe_payment_method_id or None,
        transfer_group=group,
    )
    try:
        capture = payment_client.capture_payment(payment_id=payment_id)
    except Exception:
        try:
            payment_client.release_hold(payment_id=payment_id, reason="capture_failed")
            installment.status = 'failed'
            installment.payment_id = ''
            installment.save(update_fields=['status', 'payment_id'])
        except Exception as rel_exc:
            logger.error("Failed to release hold %s after capture failure: %s", payment_id, rel_exc)
        raise

    # Stripe's card fee is taken off first, then the rest is split (seller / Jehostarter fee)
    from utils.card_fees import card_fee_from_capture, split_after_card_fee
    card_fee_dec, fee_dec, payout_dec = split_after_card_fee(
        charge_dec, card_fee_from_capture(capture), order.fee_percent,
    )
    fee_amount = float(fee_dec)
    seller_payout = float(payout_dec)

    installment.status = 'paid'
    installment.paid_at = timezone.now()
    installment.card_fee = card_fee_dec
    installment.platform_fee_amount = fee_dec
    installment.seller_amount = payout_dec
    installment.save()

    transferred = False
    shop = order.shop
    if shop.stripe_account_id:
        try:
            tr = payment_client.transfer_funds(
                destination_account=shop.stripe_account_id,
                amount=payout_dec,
                currency=order.currency or 'USD',
                source_payment_id=payment_id,
                transfer_group=group,
                metadata={
                    'order_id': str(order.id),
                    'installment_id': str(installment.id),
                    'shop_id': str(shop.id),
                },
            )
            transferred = True
            transfer_id = (tr or {}).get('provider_transfer_id') or (tr or {}).get('id') or ''
            if isinstance(transfer_id, str) and transfer_id:
                installment.transfer_id = transfer_id
                installment.save(update_fields=['transfer_id'])
        except Exception as tr_exc:
            logger.error(
                "Seller transfer failed for captured installment %s (payment %s): %s",
                installment.id, payment_id, tr_exc,
            )

    return {
        'installment_paid': installment.installment_number,
        'charged_amount': charge_amount,
        'card_fee': float(card_fee_dec),
        'platform_fee': fee_amount,
        'seller_payout': seller_payout,
        'payment_id': payment_id,
        'seller_transferred': transferred,
    }


def _shop_can_receive_payouts(shop):
    """
    Marketplace rule: a shop can only sell once its Stripe Connect payout account is
    ready, because the seller's share is transferred to that account when the buyer pays.
    Otherwise the money would stay on the platform account with no one to pay it to.
    Set REQUIRE_SELLER_PAYOUT_SETUP=False in settings to switch the rule off.
    """
    from django.conf import settings as dj_settings
    if not getattr(dj_settings, 'REQUIRE_SELLER_PAYOUT_SETUP', True):
        return True
    if not shop.stripe_account_id:
        return False
    if shop.stripe_onboarding_completed:
        return True
    # The stored flag can be stale (it is refreshed when the seller opens the payouts
    # page), so check with Stripe once before turning a buyer away.
    from utils.payment_client import payment_client
    try:
        acc = payment_client.get_connected_account(shop.stripe_account_id)
    except Exception as exc:
        logger.error("Could not verify payout account %s for shop %s: %s", shop.stripe_account_id, shop.id, exc)
        return False
    ready = bool(acc.get('payouts_enabled') or acc.get('charges_enabled'))
    if ready:
        shop.stripe_onboarding_completed = True
        shop.save(update_fields=['stripe_onboarding_completed'])
    return ready


class CreateOrderView(APIView):
    """
    POST /api/shops/orders/
    Starts an instalment purchase (the only kind of purchase that goes through Jehostarter;
    full-price sales are arranged directly between buyer and seller).
    Body: listing_id, plan ('weekly' | 'monthly').
    Creates the schedule and a SetupIntent so the card can be charged off-session.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .instalments import (plan_terms, build_schedule, listing_is_reserved, InstalmentError,
                                  buyer_can_propose, PROPOSAL_HOURS)
        listing_id = request.data.get('listing_id')
        if request.data.get('payment_type', 'installment') != 'installment':
            return Response(
                {'detail': "Jehostarter only handles instalment plans. To pay in full, contact the seller directly.",
                 'code': 'contact_seller'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        plan = request.data.get('plan') or request.data.get('interval') or 'monthly'
        try:
            count, interval_days, fee_percent = plan_terms(plan)
        except InstalmentError as exc:
            return Response({'detail': exc.detail, 'code': exc.code}, status=status.HTTP_400_BAD_REQUEST)

        listing = get_object_or_404(
            ShopListing,
            pk=listing_id,
            is_available=True,
            is_deleted=False,
            shop__is_active=True,
        )

        if listing.shop.owner == request.user:
            return Response({'detail': 'You cannot purchase items from your own shop.'}, status=status.HTTP_400_BAD_REQUEST)

        if getattr(listing.shop, 'on_hold', False):
            return Response({'detail': "This shop isn't taking orders right now."}, status=status.HTTP_409_CONFLICT)

        # Buying from another country needs that country on the user's plan.
        require_country_access(request.user, listing.shop.country_code)

        if not _shop_can_receive_payouts(listing.shop):
            return Response(
                {'detail': 'This seller has not finished setting up payouts yet, so this item cannot be purchased right now. Please try again later.'},
                status=status.HTTP_409_CONFLICT,
            )

        if listing_is_reserved(listing):
            return Response({'detail': 'Someone is already paying for this item in instalments.'}, status=status.HTTP_409_CONFLICT)

        # The buyer's documents are checked by a reviewer before anything is charged,
        # so they must have submitted an eligibility check first.
        if not buyer_can_propose(request.user):
            return Response(
                {'detail': 'Complete your eligibility check before proposing an instalment plan.',
                 'code': 'eligibility_required'},
                status=status.HTTP_403_FORBIDDEN,
            )
        # A proposal whose card was never saved (the card step failed or the buyer left checkout)
        # was never sent to the seller and nothing was charged, so start again instead of
        # blocking the buyer with "already have a proposal".
        Order.objects.filter(
            buyer=request.user, listing=listing, status='proposed', stripe_payment_method_id='',
        ).delete()
        if Order.objects.filter(buyer=request.user, listing=listing, status__in=('proposed', 'pending')).exists():
            return Response({'detail': 'You already have a proposal for this item.', 'code': 'duplicate'},
                            status=status.HTTP_409_CONFLICT)

        total_price = listing.price
        currency = listing.currency or 'USD'

        order = Order.objects.create(
            buyer=request.user,
            shop=listing.shop,
            listing=listing,
            total_price=total_price,
            currency=currency,
            payment_type='installment',
            plan=plan,
            fee_percent=fee_percent,
            status='proposed',
            proposal_expires_at=timezone.now() + timedelta(hours=PROPOSAL_HOURS),
            transfer_group=f"order_{uuid.uuid4().hex[:12]}",
        )
        build_schedule(order, count, interval_days)

        client_secret = None
        customer_id = ''
        from utils.payment_client import payment_client
        try:
            # customer_email makes the payment service create a Stripe Customer, which the
            # saved card must belong to, otherwise it cannot be charged later off-session.
            setup_res = payment_client.create_setup_intent(
                customer_email=request.user.email,
                customer_id=getattr(request.user, 'stripe_customer_id', '') or '',
                metadata={
                    'order_id': str(order.id),
                    'buyer_id': str(request.user.id),
                    'shop_id': str(listing.shop.id),
                    'resource_type': 'order',
                }
            )
            client_secret = setup_res.get('client_secret')
            customer_id = setup_res.get('customer_id') or ''
            if customer_id:
                order.stripe_customer_id = customer_id
                order.save(update_fields=['stripe_customer_id'])
        except Exception as exc:
            logger.error("SetupIntent creation failed for Order %s: %s", order.id, exc)
            order.delete()
            return Response(
                {'detail': 'Could not initialize payment setup. Please try again later.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response({
            'order': OrderSerializer(order, context={'request': request}).data,
            'client_secret': client_secret,
            'customer_id': customer_id,
        }, status=status.HTTP_201_CREATED)


class AttachOrderPaymentMethodView(APIView):
    """
    POST /api/shops/orders/<pk>/payment-method/
    Attaches confirmed Stripe PaymentMethod and Customer to order for future installment charges.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        payment_method_id = request.data.get('payment_method_id')
        if not payment_method_id:
            return Response({'detail': 'payment_method_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), pk=pk, buyer=request.user)
            if order.status != 'proposed' or order.stripe_payment_method_id:
                return Response(
                    {'detail': f"Cannot attach payment method to order in '{order.status}' status."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            order.stripe_payment_method_id = payment_method_id
            # The Stripe customer id is only ever taken from our own records (set server-side
            # when the SetupIntent was created, or stored on the user), never from the request.
            if not order.stripe_customer_id:
                order.stripe_customer_id = getattr(request.user, 'stripe_customer_id', '') or ''
            if not order.stripe_customer_id:
                return Response(
                    {'detail': 'No payment customer is linked to this order. Please restart checkout.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # The proposal is complete now: the seller has a day to accept or decline.
            order.proposal_expires_at = timezone.now() + timedelta(hours=24)
            order.save(update_fields=['stripe_payment_method_id', 'stripe_customer_id', 'proposal_expires_at'])

            data = {
                'order_id': order.id,
                'stripe_payment_method_id': order.stripe_payment_method_id,
                'stripe_customer_id': order.stripe_customer_id,
                'status': order.status,
                'message': 'Payment method successfully attached to order.',
            }

        plan = order.get_plan_display().lower() if order.plan else 'instalment'
        notify(order.shop.owner, 'order_placed', 'New Instalment Proposal',
               f'A buyer proposes to pay for {order.listing.title} in {plan} instalments. '
               'Accept or decline within 24 hours. Nothing is charged until you accept '
               'and we have checked the buyer.',
               link='/dashboard/orders', actor=request.user, data={'order_id': str(order.id)})
        notify(order.buyer, 'order_update', 'Proposal Sent',
               f'Your instalment proposal for {order.listing.title} was sent to the seller. '
               "They have 24 hours to answer. Nothing is charged yet.",
               link='/dashboard/orders', data={'order_id': str(order.id)})
        return Response(data, status=status.HTTP_200_OK)


class SellerRespondToProposalView(APIView):
    """
    POST /api/shops/orders/<pk>/respond/ {action: accept|decline, reason}
    The seller answers an instalment proposal. After accepting, a reviewer checks the buyer
    and only then is the first instalment charged.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from .instalments import respond_to_proposal, InstalmentError
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().select_related('shop', 'listing', 'buyer'),
                                      pk=pk, shop__owner=request.user)
            try:
                respond_to_proposal(order, request.user, request.data.get('action'), request.data.get('reason', ''))
            except InstalmentError as exc:
                return Response({'detail': exc.detail, 'code': exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={'request': request}).data)


class MyOrdersView(generics.ListAPIView):
    """GET /api/shops/orders/ — List orders placed by current user."""
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(buyer=self.request.user).prefetch_related('installments', 'listing', 'shop')


class OrderDetailView(generics.RetrieveAPIView):
    """GET /api/shops/orders/<pk>/ — Retrieve order details and installment schedule."""
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Order.objects.all().prefetch_related('installments', 'listing', 'shop')
        return Order.objects.filter(
            Q(buyer=user) | Q(shop__owner=user)
        ).prefetch_related('installments', 'listing', 'shop')


class AdminProcessOrderApprovalView(APIView):
    """
    POST /api/shops/admin/orders/<pk>/process-approval/
    Admin approves or rejects an installment order.
    On approve: automatically charges installment #1 off-session, retains 10% platform fee,
    and transfers seller net amount to shop's Stripe Connected Account.
    On reject: releases hold / marks order rejected.
    """
    permission_classes = [IsKycReviewer]

    def post(self, request, pk):
        action = request.data.get('action')
        reason = request.data.get('reason', '')

        if action not in ('approve', 'reject'):
            return Response({'detail': "Action must be 'approve' or 'reject'."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), pk=pk)

            if order.status != 'pending':
                return Response({'detail': f"Order cannot be processed in '{order.status}' status."}, status=status.HTTP_400_BAD_REQUEST)

            if action == 'reject':
                order.status = 'rejected'
                order.rejection_reason = reason
                order.save(update_fields=['status', 'rejection_reason'])
                notify(order.buyer, 'order_rejected', 'Order Declined',
                       f'Your instalment order for {order.listing.title} was not approved.'
                       + (f' Reason: {reason}' if reason else ''),
                       link='/dashboard/orders', data={'order_id': str(order.id)})
                return Response({
                    'order_id': order.id,
                    'status': order.status,
                    'rejection_reason': order.rejection_reason,
                    'message': 'Order rejected successfully.',
                }, status=status.HTTP_200_OK)

            if not order.stripe_payment_method_id:
                return Response(
                    {'detail': 'Buyer has not attached a payment method to this order yet.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if order.buyer_id == request.user.id or order.shop.owner_id == request.user.id:
                return Response({'detail': "You can't review your own order."}, status=status.HTTP_403_FORBIDDEN)

            # Only buyers whose eligibility check a reviewer approved can buy on instalments.
            from memberships.models import EligibilityCheck
            if not EligibilityCheck.objects.filter(user=order.buyer, status='approved').exists():
                return Response(
                    {'detail': "Approve the buyer's eligibility check first.", 'code': 'buyer_not_verified'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # ── Approve flow: Charge installment #1 ──────────────────────────────
            first_installment = order.installments.select_for_update().filter(installment_number=1).first()
            if not first_installment:
                return Response({'detail': 'No installment schedule found for this order.'}, status=status.HTTP_400_BAD_REQUEST)
            if first_installment.status == 'paid':
                return Response({'detail': 'First installment is already paid.'}, status=status.HTTP_400_BAD_REQUEST)

            from .instalments import reschedule_from_now, after_instalment_paid, listing_is_reserved
            if listing_is_reserved(order.listing, exclude=order):
                return Response({'detail': 'This item is already on another instalment plan.'}, status=status.HTTP_409_CONFLICT)
            try:
                reschedule_from_now(order)
                first_installment.refresh_from_db()
                result = _charge_installment(order, first_installment)
                order.status = 'approved'
                order.save(update_fields=['status'])
                after_instalment_paid(order)
                notify(order.buyer, 'order_approved', 'Order Approved',
                       f'Your instalment plan for {order.listing.title} is approved and the first payment was taken.',
                       link='/dashboard/orders', data={'order_id': str(order.id)})
                notify(order.shop.owner, 'order_approved', 'Order Approved',
                       f'The instalment order for {order.listing.title} is approved. The item is now reserved for the buyer.',
                       link='/dashboard/orders', data={'order_id': str(order.id)})
                return Response({
                    'order_id': order.id,
                    'status': order.status,
                    **result,
                    'message': 'Order approved and installment #1 processed.',
                }, status=status.HTTP_200_OK)
            except Exception as exc:
                logger.error("Failed to charge installment #1 for Order %s: %s", order.id, exc)
                return Response({'detail': "Payment could not be processed. Please check your card details or try another card."}, status=status.HTTP_502_BAD_GATEWAY)


class AdminOrderListView(generics.ListAPIView):
    """GET /api/shops/admin/orders/?status=pending — all orders, for the admin approval screen."""
    serializer_class = OrderSerializer
    permission_classes = [IsKycReviewer]

    def get_queryset(self):
        qs = Order.objects.all().prefetch_related('installments', 'listing', 'shop')
        order_status = self.request.query_params.get('status')
        if order_status:
            qs = qs.filter(status=order_status)
        return qs


class ShopOrdersView(generics.ListAPIView):
    """GET /api/shops/orders/shop/ — orders placed on the current user's shop (seller view)."""
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # A proposal only reaches the seller once the buyer has saved a card.
        return (Order.objects.filter(shop__owner=self.request.user)
                .exclude(status='proposed', stripe_payment_method_id='')
                .prefetch_related('installments', 'listing', 'shop'))


# ── Shop Seller Stripe Connect Onboarding ─────────────────────────────────────

class CancelOrderView(APIView):
    """
    POST /api/shops/orders/<pk>/cancel/   body: {"reason": "..."}
    The buyer (refund minus the cancellation fee) or the seller (full refund) cancels an
    instalment order. Staff can cancel too (full refund). Money is pulled back from the
    seller first; the buyer is refunded once that succeeds.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from .instalments import cancel_order, InstalmentError
        user = request.user
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().select_related('shop', 'listing'), pk=pk)
            if order.buyer_id == user.id:
                by = 'buyer'
            elif order.shop.owner_id == user.id:
                by = 'seller'
            elif user.is_staff:
                by = 'admin'
            else:
                raise Http404
            try:
                cancel_order(order, by, user=user if by != 'admin' else None, reason=request.data.get('reason', ''))
            except InstalmentError as exc:
                return Response({'detail': exc.detail, 'code': exc.code}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        return Response(OrderSerializer(order, context={'request': request}).data, status=status.HTTP_200_OK)


class ConfirmCollectionView(APIView):
    """POST /api/shops/orders/<pk>/confirm-collection/ — buyer confirms they collected a fully paid item."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from .instalments import confirm_collection, InstalmentError
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().select_related('shop', 'listing'),
                                      pk=pk, buyer=request.user)
            try:
                confirm_collection(order, request.user)
            except InstalmentError as exc:
                return Response({'detail': exc.detail, 'code': exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={'request': request}).data, status=status.HTTP_200_OK)


class AdminMarkSellerRepaidView(APIView):
    """
    POST /api/shops/admin/orders/<pk>/seller-repaid/
    Admin confirms the seller repaid a refund outside Stripe (e.g. bank transfer):
    the buyer is refunded now and the shop's hold is lifted if nothing else is owed.
    """
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        from .instalments import mark_seller_repaid, InstalmentError
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update().select_related('shop', 'listing'), pk=pk)
            try:
                refunded = mark_seller_repaid(order)
            except InstalmentError as exc:
                return Response({'detail': exc.detail, 'code': exc.code}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        data = OrderSerializer(order, context={'request': request}).data
        data['buyer_refunded'] = refunded
        return Response(data, status=status.HTTP_200_OK)


class ShopStripeConnectOnboardingView(APIView):
    """
    POST /api/shops/stripe-connect/
    Creates a Stripe Express connected account for the current user's shop and returns an onboarding URL.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        shop = getattr(request.user, 'shop', None)
        if not shop:
            return Response({'detail': 'You do not own a shop.'}, status=status.HTTP_404_NOT_FOUND)

        from utils.payment_client import payment_client
        try:
            if not shop.stripe_account_id:
                acc_resp = payment_client.create_connected_account(
                    email=request.user.email,
                    country=shop.country_code or 'AU',
                    business_type='company' if getattr(getattr(shop, 'approval_request', None), 'business_name', '') else 'individual',
                    metadata={
                        'shop_id': str(shop.id),
                        'owner_id': str(request.user.id),
                    }
                )
                shop.stripe_account_id = acc_resp.get('account_id')
                shop.save(update_fields=['stripe_account_id'])

            from utils.payment_client import safe_frontend_redirect_url
            refresh_url = safe_frontend_redirect_url(request.data.get('refresh_url'), "/dashboard/payouts?connect=refresh")
            return_url = safe_frontend_redirect_url(request.data.get('return_url'), "/dashboard/payouts?connect=return")

            link_resp = payment_client.create_account_link(
                account_id=shop.stripe_account_id,
                refresh_url=refresh_url,
                return_url=return_url,
            )

            return Response({
                'account_id': shop.stripe_account_id,
                'onboarding_url': link_resp.get('onboarding_url') or link_resp.get('url'),
                'expires_at': link_resp.get('expires_at'),
            }, status=status.HTTP_200_OK)
        except Exception as exc:
            logger.error("Shop Stripe Connect onboarding error: %s", exc)
            return Response({'detail': "Payout setup is temporarily unavailable. Please try again later or contact support."}, status=status.HTTP_502_BAD_GATEWAY)


class ShopStripeConnectStatusView(APIView):
    """
    GET /api/shops/stripe-connect/status/
    Refreshes onboarding and payout status for the seller's Stripe Connect account.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        shop = getattr(request.user, 'shop', None)
        if not shop or not shop.stripe_account_id:
            return Response({
                'connected': False,
                'account_id': getattr(shop, 'stripe_account_id', None),
                'charges_enabled': False,
                'payouts_enabled': False,
                'onboarding_completed': False,
            }, status=status.HTTP_200_OK)

        from utils.payment_client import payment_client
        try:
            acc = payment_client.get_connected_account(shop.stripe_account_id)
            charges_enabled = acc.get('charges_enabled', False)
            payouts_enabled = acc.get('payouts_enabled', False)
            details_submitted = acc.get('details_submitted', False)

            shop.stripe_onboarding_completed = details_submitted
            shop.save(update_fields=['stripe_onboarding_completed'])

            return Response({
                'connected': True,
                'account_id': shop.stripe_account_id,
                'charges_enabled': charges_enabled,
                'payouts_enabled': payouts_enabled,
                'onboarding_completed': shop.stripe_onboarding_completed,
            }, status=status.HTTP_200_OK)
        except Exception as exc:
            logger.error("Failed to fetch shop Stripe account %s: %s", shop.stripe_account_id, exc)
            return Response({'detail': "We could not load your payout status right now. Please try again later."}, status=status.HTTP_502_BAD_GATEWAY)