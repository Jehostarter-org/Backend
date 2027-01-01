"""
Every kind of notification the app sends, grouped by area.

Each activity has its own type, so the web app can show the right icon,
label and filter: a chat message, a chaperone job and a marketplace order
are never the same type. Add new types here; the model's choices and the
admin filter come from this list.
"""

MESSAGES = 'messages'
COMMUNITY = 'community'
CHAPERONE = 'chaperone'
AIRPORT_PICKUP = 'airport_pickup'
MARKETPLACE = 'marketplace'
MEMBERSHIP = 'membership'
ACCOUNT = 'account'

# (type, label, category)
TYPES = [
    # Messages
    ('direct_message',         'Direct message',              MESSAGES),
    ('support_message',        'Support message',             MESSAGES),
    ('shop_inquiry',           'Enquiry about a listing',     MESSAGES),

    # Community
    ('community_message',      'Group message',               COMMUNITY),
    ('community_post',         'New community post',          COMMUNITY),
    ('community_join_request', 'Group join request',          COMMUNITY),
    ('community_join_result',  'Group join result',           COMMUNITY),
    ('community_invite',       'Group invite',                COMMUNITY),
    ('comment',                'Comment on your post',        COMMUNITY),
    ('like',                   'Like on your post',           COMMUNITY),
    ('mention',                'You were mentioned',          COMMUNITY),

    # Chaperone
    ('chaperone_request',      'New chaperone job',           CHAPERONE),
    ('chaperone_booked',       'Chaperone booking received',  CHAPERONE),
    ('chaperone_accepted',     'Chaperone accepted',          CHAPERONE),
    ('chaperone_update',       'Chaperone job update',        CHAPERONE),
    ('chaperone_completed',    'Chaperone job finished',      CHAPERONE),
    ('chaperone_cancelled',    'Chaperone job cancelled',     CHAPERONE),

    # Airport pickup
    ('pickup_request',         'New airport pickup',          AIRPORT_PICKUP),
    ('pickup_accepted',        'Driver assigned',             AIRPORT_PICKUP),
    ('pickup_update',          'Pickup update',               AIRPORT_PICKUP),
    ('pickup_completed',       'Pickup completed',            AIRPORT_PICKUP),
    ('pickup_cancelled',       'Pickup cancelled',            AIRPORT_PICKUP),
    ('pickup_reminder',        'Pickup reminder',             AIRPORT_PICKUP),

    # Marketplace
    ('order_placed',           'New instalment order',        MARKETPLACE),
    ('order_approved',         'Order approved',              MARKETPLACE),
    ('order_rejected',         'Order declined',              MARKETPLACE),
    ('order_update',           'Order update',                MARKETPLACE),
    ('order_cancelled',        'Order cancelled',             MARKETPLACE),
    ('payment_failed',         'Payment failed',              MARKETPLACE),
    ('refund_update',          'Refund update',               MARKETPLACE),
    ('shop_status',            'Shop status',                 MARKETPLACE),
    ('boost_approved',         'Boost started',               MARKETPLACE),
    ('boost_expired',          'Boost ended',                 MARKETPLACE),

    # Membership
    ('membership_activated',   'Membership activated',        MEMBERSHIP),
    ('membership_expiry',      'Membership ending soon',      MEMBERSHIP),
    ('membership_expired',     'Membership ended',            MEMBERSHIP),

    # Account and verification
    ('eligibility_result',     'Eligibility check result',    ACCOUNT),
    ('verification_result',    'Identity verification result', ACCOUNT),
    ('verification_reminder',  'Identity verification needed', ACCOUNT),
    ('system_alert',           'System alert for staff',      ACCOUNT),
    ('provider_approval',      'Service provider application', ACCOUNT),
    ('review_received',        'New review',                  ACCOUNT),
    ('system',                 'System notification',         ACCOUNT),

    # Older types still stored on existing rows (no longer sent).
    ('service_accepted',       'Service accepted (old)',      ACCOUNT),
    ('service_updated',        'Service updated (old)',       ACCOUNT),
    ('service_completed',      'Service completed (old)',     ACCOUNT),
    ('service_cancelled',      'Service cancelled (old)',     ACCOUNT),
]

CHOICES = [(t, label) for t, label, _ in TYPES]
CATEGORY = {t: cat for t, _, cat in TYPES}
ALL = set(CATEGORY)


def service_type_for(service_request, chaperone, pickup):
    """Pick the chaperone or airport-pickup variant of a service notification."""
    return chaperone if service_request.service_type == 'chaperone' else pickup
