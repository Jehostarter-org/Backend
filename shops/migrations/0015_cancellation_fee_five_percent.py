from decimal import Decimal

from django.db import migrations, models


def to_five(apps, schema_editor):
    # Only rows still on the old 0% default change; a rate set by hand in admin is kept.
    MarketplaceSettings = apps.get_model('shops', 'MarketplaceSettings')
    MarketplaceSettings.objects.filter(cancellation_fee_percent=Decimal('0')).update(
        cancellation_fee_percent=Decimal('5'))


def back_to_zero(apps, schema_editor):
    MarketplaceSettings = apps.get_model('shops', 'MarketplaceSettings')
    MarketplaceSettings.objects.filter(cancellation_fee_percent=Decimal('5')).update(
        cancellation_fee_percent=Decimal('0'))


class Migration(migrations.Migration):

    dependencies = [
        ('shops', '0014_card_fee'),
    ]

    operations = [
        migrations.AlterField(
            model_name='marketplacesettings',
            name='cancellation_fee_percent',
            field=models.DecimalField(decimal_places=2, default=5, help_text='Kept from the amount paid when the buyer cancels or stops paying', max_digits=5),
        ),
        migrations.RunPython(to_five, back_to_zero),
    ]
