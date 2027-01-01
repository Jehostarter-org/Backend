"""
- Accounts that were already live before identity checks existed keep working
  for 14 days; they are asked to verify and paused after that if they haven't.
- Eligibility checks that were "conditionally approved" automatically go back
  to "pending" so a reviewer looks at them.
- Creates the "KYC reviewer" staff group.
"""
from datetime import timedelta

from django.db import migrations
from django.utils import timezone

GRACE_DAYS = 14


def forwards(apps, schema_editor):
    deadline = timezone.now() + timedelta(days=GRACE_DAYS)
    Profile = apps.get_model('services', 'ServiceProviderProfile')
    Shop = apps.get_model('shops', 'Shop')
    Eligibility = apps.get_model('memberships', 'EligibilityCheck')
    Group = apps.get_model('auth', 'Group')

    Profile.objects.filter(approval_status='approved', kyc_status='unverified').update(kyc_deadline=deadline)
    Shop.objects.filter(is_active=True, kyc_status='unverified').update(kyc_deadline=deadline)
    Eligibility.objects.filter(status__in=('conditionally_approved', 'processing')).update(status='pending')
    Group.objects.get_or_create(name='KYC reviewer')


class Migration(migrations.Migration):
    dependencies = [
        ('verification', '0001_initial'),
        ('services', '0023_serviceproviderprofile_kyc_deadline_and_more'),
        ('shops', '0012_order_proposal_expires_at_order_seller_responded_at_and_more'),
        ('memberships', '0006_alter_eligibilitycheck_status'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
