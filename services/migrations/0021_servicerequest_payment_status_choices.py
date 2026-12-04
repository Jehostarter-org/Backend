from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("services", "0020_payment_and_stripe_connect_fields"),
    ]

    operations = [
        migrations.AlterField(
            model_name="servicerequest",
            name="payment_status",
            field=models.CharField(
                choices=[
                    ("unpaid", "Unpaid"),
                    ("pending", "Pending Confirmation"),
                    ("authorized", "Authorized Hold"),
                    ("captured", "Captured / Paid"),
                    ("released", "Released / Canceled"),
                    ("failed", "Failed"),
                    ("refunded", "Refunded"),
                ],
                default="unpaid",
                max_length=20,
            ),
        ),
    ]
