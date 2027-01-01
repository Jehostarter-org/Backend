from ulid import ULID
from django.db import models
from django.conf import settings
from django.utils import timezone
from django.contrib.gis.db import models as gis_models


def generate_ulid():
    return str(ULID())


class Category(models.Model):
    id   = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    name = models.CharField(max_length=100)
    slug = models.SlugField(unique=True)
    icon = models.CharField(max_length=50, blank=True)

    class Meta:
        db_table = 'shop_categories'
        verbose_name_plural = 'Categories'

    def __str__(self):
        return self.name


class Shop(models.Model):
    """
    A shop belongs to one user (Silver or Gold member).
    Location stored as PostGIS Point — enables fast ST_DWithin radius queries.
    """
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)

    owner          = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='shop')
    name           = models.CharField(max_length=200)
    description    = models.TextField(blank=True)
    country_code   = models.CharField(max_length=2)
    city           = models.CharField(max_length=100, blank=True)
    state_province = models.CharField(max_length=100, blank=True)
    currency       = models.CharField(max_length=3, editable=False)

    # PostGIS Point — geography=True means ST_DWithin radius is in metres
    location = gis_models.PointField(
        geography=True,
        srid=4326,
        null=True,
        blank=True,
    )

    logo      = models.ImageField(upload_to='shop_logos/', null=True, blank=True)
    banner    = models.ImageField(upload_to='shop_banners/', null=True, blank=True)
    is_active = models.BooleanField(default=True)  # active immediately on creation
    whatsapp  = models.CharField(max_length=20, blank=True)
    website   = models.URLField(blank=True)

    # ── Stripe Connect Account ────────────────────────────────────────────────
    stripe_account_id = models.CharField(max_length=100, blank=True, help_text="Stripe Connect account ID")
    stripe_onboarding_completed = models.BooleanField(default=False)

    # Set when the seller owes money back for a refund and hasn't repaid it in time.
    # A shop on hold has its listings hidden and can't take new instalment orders.
    on_hold = models.BooleanField(default=False)
    hold_reason = models.CharField(max_length=255, blank=True)
    held_at = models.DateTimeField(null=True, blank=True)

    # ── Identity verification (KYC), see verification/ ──────────────────────
    # unverified → pending (submitted) → verified / rejected. Only a reviewer
    # sets verified or rejected. kyc_deadline is the grace period given to
    # accounts that were live before KYC existed.
    kyc_status = models.CharField(max_length=10, default='unverified', choices=[
        ('unverified', 'Not verified'), ('pending', 'Waiting for review'),
        ('verified', 'Verified'), ('rejected', 'Rejected')])
    kyc_reason = models.TextField(blank=True)
    kyc_submitted_at = models.DateTimeField(null=True, blank=True)
    kyc_reviewed_at = models.DateTimeField(null=True, blank=True)
    kyc_reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name='+')
    kyc_deadline = models.DateTimeField(null=True, blank=True)
    kyc_reminded = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'shops'

    def save(self, *args, **kwargs):
        self.currency = settings.COUNTRY_CURRENCY_MAP.get(self.country_code, 'USD')
        super().save(*args, **kwargs)

    @property
    def latitude(self):
        return self.location.y if self.location else None

    @property
    def longitude(self):
        return self.location.x if self.location else None

    def __str__(self):
        return f"{self.name} ({self.city}, {self.country_code})"


class ShopListing(models.Model):
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)

    LISTING_TYPE = [
        ('sale',    'For Sale'),
        ('rent',    'For Rent'),
        ('service', 'Service'),
    ]
    CONDITION = [
        ('new',         'New'),
        ('used',        'Used'),
        ('refurbished', 'Refurbished'),
    ]

    shop         = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='listings')
    category     = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, related_name='listings')
    subcategory  = models.CharField(max_length=100, blank=True, default='')
    title        = models.CharField(max_length=300)
    description  = models.TextField()
    price        = models.DecimalField(max_digits=12, decimal_places=2)
    listing_type = models.CharField(max_length=10, choices=LISTING_TYPE, default='sale')
    condition    = models.CharField(max_length=15, choices=CONDITION, blank=True)
    is_available = models.BooleanField(default=True)

    is_boosted       = models.BooleanField(default=False)
    boost_expires_at = models.DateTimeField(null=True, blank=True)

    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'shop_listings'
        ordering = ['-is_boosted', '-created_at']

    def __str__(self):
        return f"{self.title} [{self.shop.currency}]"

    @property
    def currency(self):
        return self.shop.currency


class ListingImage(models.Model):
    id         = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    listing    = models.ForeignKey(ShopListing, on_delete=models.CASCADE, related_name='images')
    image      = models.ImageField(upload_to='listing_images/')
    is_primary = models.BooleanField(default=False)
    order      = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = 'listing_images'
        ordering = ['order']


class BoostRequest(models.Model):
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)

    listing           = models.ForeignKey(ShopListing, on_delete=models.CASCADE, related_name='boost_requests')
    user              = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    payment_reference = models.CharField(max_length=200)
    amount_paid       = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    duration_days     = models.PositiveIntegerField(default=7)
    approved          = models.BooleanField(default=False)
    approved_by       = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='approved_boosts'
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'boost_requests'

    def __str__(self):
        return f"Boost – {self.listing.title} ({'approved' if self.approved else 'pending'})"


class SavedListing(models.Model):
    id       = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    user     = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='saved_listings')
    listing  = models.ForeignKey(ShopListing, on_delete=models.CASCADE, related_name='saved_by')
    saved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'saved_listings'
        unique_together = ('user', 'listing')


class ShopDocument(models.Model):
    """Documents required for shop verification and approval."""
    DOCUMENT_TYPES = [
        ('business_registration', 'Business Registration Certificate'),
        ('tax_id',               'Tax Identification Number'),
        ('id_proof',             'Government ID Proof'),
        ('bank_statement',       'Bank Account Statement'),
        ('trade_license',        'Trade License'),
        ('vat_certificate',      'VAT Certificate'),
    ]
    STATUS_CHOICES = [
        ('pending',  'Pending Review'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    id            = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    shop          = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='documents')
    document_type = models.CharField(max_length=50, choices=DOCUMENT_TYPES)
    document_file = models.FileField(upload_to='shop_documents/%Y/%m/')
    document_name = models.CharField(max_length=255, help_text="Original filename or description")
    status        = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    rejection_reason = models.TextField(blank=True, null=True)

    uploaded_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='reviewed_documents',
    )

    class Meta:
        db_table = 'shop_documents'
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"{self.get_document_type_display()} - {self.shop.name}"


class ShopApprovalRequest(models.Model):
    """Tracks the shop approval workflow."""
    STATUS_CHOICES = [
        ('draft',             'Draft - Not Submitted'),
        ('pending',           'Pending Approval'),
        ('in_review',         'Under Review'),
        ('approved',          'Approved'),
        ('rejected',          'Rejected'),
        ('changes_requested', 'Changes Requested'),
    ]

    id   = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    shop = models.OneToOneField(Shop, on_delete=models.CASCADE, related_name='approval_request')

    # Business details
    business_name       = models.CharField(max_length=200)
    registration_number = models.CharField(max_length=100, blank=True)
    tax_number          = models.CharField(max_length=100, blank=True)
    business_address    = models.TextField()
    business_phone      = models.CharField(max_length=20)
    business_email      = models.EmailField()

    # Additional info
    business_description = models.TextField(blank=True)
    years_in_business    = models.PositiveSmallIntegerField(default=0)
    employee_count       = models.PositiveSmallIntegerField(default=1)

    # Status tracking
    status                  = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    admin_notes             = models.TextField(blank=True, null=True)
    changes_requested_notes = models.TextField(blank=True, null=True)

    # Timestamps
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at  = models.DateTimeField(null=True, blank=True)
    reviewed_by  = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='approved_shops',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'shop_approval_requests'
        ordering = ['-submitted_at']

    def __str__(self):
        return f"{self.business_name} - {self.status}"

    def submit_for_approval(self):
        self.status       = 'pending'
        self.submitted_at = timezone.now()
        self.save()

    def approve(self, admin_user, notes=None):
        self.status      = 'approved'
        self.reviewed_at = timezone.now()
        self.reviewed_by = admin_user
        self.admin_notes = notes
        self.save()
        # The shop goes live once the owner's identity is also verified.
        from verification.services import shop_can_go_live
        if shop_can_go_live(self.shop):
            self.shop.is_active = True
            self.shop.save()

    def reject(self, admin_user, reason):
        self.status      = 'rejected'
        self.reviewed_at = timezone.now()
        self.reviewed_by = admin_user
        self.admin_notes = reason
        self.save()

    def request_changes(self, admin_user, notes):
        self.status                  = 'changes_requested'
        self.changes_requested_notes = notes
        self.admin_notes             = notes
        self.reviewed_by             = admin_user
        self.save()


class Order(models.Model):
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)

    PAYMENT_TYPE = [
        ('full', 'Full Payment'),
        ('installment', 'Installment Payment'),
    ]
    STATUS = [
        ('proposed', 'Waiting for the seller'),
        ('declined', 'Declined by the seller'),
        ('expired', 'Expired: the seller did not answer'),
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('in_fulfillment', 'In Fulfillment'),
        ('ready_for_collection', 'Ready for collection'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
        ('refund_pending', 'Refund waiting for seller'),
        ('refunded', 'Refunded'),
    ]

    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='shop_orders')
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name='orders')
    listing = models.ForeignKey(ShopListing, on_delete=models.CASCADE, related_name='orders')
    total_price = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default='USD')
    payment_type = models.CharField(max_length=15, choices=PAYMENT_TYPE, default='installment')
    status = models.CharField(max_length=20, choices=STATUS, default='pending')

    # Installment & Off-session payment details
    stripe_customer_id = models.CharField(max_length=100, blank=True)
    stripe_payment_method_id = models.CharField(max_length=100, blank=True)
    transfer_group = models.CharField(max_length=100, blank=True)
    rejection_reason = models.TextField(blank=True)

    # Instalment plan and Jehostarter's fee (percent of each instalment, taken from the seller's share)
    PLAN = [('weekly', 'Weekly'), ('monthly', 'Monthly')]
    plan = models.CharField(max_length=10, choices=PLAN, blank=True)
    fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    # Collection and cancellation
    collected_at = models.DateTimeField(null=True, blank=True)
    # Instalment proposal: the seller has until proposal_expires_at to accept or decline.
    proposal_expires_at = models.DateTimeField(null=True, blank=True)
    seller_responded_at = models.DateTimeField(null=True, blank=True)
    CANCELLED_BY = [('buyer', 'Buyer'), ('seller', 'Seller'), ('missed_payment', 'Missed payment'), ('admin', 'Admin')]
    cancelled_by = models.CharField(max_length=20, choices=CANCELLED_BY, blank=True)
    cancel_reason = models.TextField(blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    refund_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    refunded_at = models.DateTimeField(null=True, blank=True)
    # Money the seller still has to give back before the buyer can be refunded
    seller_owed_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    seller_owed_since = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'shop_orders'
        ordering = ['-created_at']

    def __str__(self):
        return f"Order {self.id} – {self.listing.title} ({self.status})"


class InstallmentSchedule(models.Model):
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)

    STATUS = [
        ('pending', 'Pending'),
        ('authorized', 'Authorized'),
        ('paid', 'Paid'),
        ('failed', 'Failed'),
        ('refunded', 'Refunded'),
    ]

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='installments')
    installment_number = models.PositiveSmallIntegerField(default=1)  # 1, 2, 3, 4
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    platform_fee_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    seller_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    # Stripe's processing fee for this instalment; taken off before the seller/Jehostarter split
    card_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    due_date = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS, default='pending')

    payment_id = models.CharField(max_length=26, blank=True)  # Payment ULID in microservice
    paid_at = models.DateTimeField(null=True, blank=True)
    # Stripe transfer of the seller's share, and how much of it has been pulled back for a refund
    transfer_id = models.CharField(max_length=100, blank=True)
    reversed_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    refunded_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Charge attempts for this instalment (retried daily until the retry window runs out)
    attempts = models.PositiveSmallIntegerField(default=0)
    first_failed_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'installment_schedules'
        ordering = ['installment_number']

    def __str__(self):
        return f"Installment #{self.installment_number} for Order {self.order_id} ({self.status})"

class MarketplaceSettings(models.Model):
    """Instalment fees and refund rules, editable in Django admin. Only one row is used."""
    weekly_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=2,
                                             help_text="Fee on each weekly instalment, taken from the seller's share")
    monthly_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=3.5,
                                              help_text="Fee on each monthly instalment, taken from the seller's share")
    weekly_installments = models.PositiveSmallIntegerField(default=4)
    monthly_installments = models.PositiveSmallIntegerField(default=3)
    cancellation_fee_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Kept from the amount paid when the buyer cancels or stops paying")
    missed_payment_retry_days = models.PositiveSmallIntegerField(
        default=3, help_text="Days to keep retrying a failed instalment before the order is cancelled")
    seller_repay_days = models.PositiveSmallIntegerField(
        default=7, help_text="Days a seller has to repay a refund before their shop goes on hold")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'marketplace_settings'
        verbose_name = 'Marketplace settings'
        verbose_name_plural = 'Marketplace settings'

    def __str__(self):
        return 'Marketplace settings'

    @classmethod
    def load(cls):
        obj = cls.objects.order_by('id').first()
        return obj or cls.objects.create()
