from decimal import Decimal

from django.db import migrations, models


def to_three_and_a_half(apps, schema_editor):
    # Only rows still on the old 5% default change; a rate set by hand in admin is kept.
    MarketplaceSettings = apps.get_model('shops', 'MarketplaceSettings')
    MarketplaceSettings.objects.filter(monthly_fee_percent=Decimal('5')).update(monthly_fee_percent=Decimal('3.5'))


def back_to_five(apps, schema_editor):
    MarketplaceSettings = apps.get_model('shops', 'MarketplaceSettings')
    MarketplaceSettings.objects.filter(monthly_fee_percent=Decimal('3.5')).update(monthly_fee_percent=Decimal('5'))


class Migration(migrations.Migration):

    dependencies = [
        ('shops', '0012_order_proposal_expires_at_order_seller_responded_at_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='marketplacesettings',
            name='monthly_fee_percent',
            field=models.DecimalField(decimal_places=2, default=3.5, help_text="Fee on each monthly instalment, taken from the seller's share", max_digits=5),
        ),
        migrations.RunPython(to_three_and_a_half, back_to_five),
    ]
