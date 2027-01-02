from django.core.management.base import BaseCommand

from shops.instalments import process_instalments


class Command(BaseCommand):
    help = ("Charge due marketplace instalments, cancel orders after missed payments, retry refunds "
            "waiting on sellers and put overdue sellers' shops on hold. Run once a day.")

    def handle(self, *args, **options):
        from shops.views import _charge_installment
        stats = process_instalments(charge=_charge_installment)
        self.stdout.write(self.style.SUCCESS(
            "Instalments: {charged} charged, {failed} failed, {cancelled} orders cancelled, "
            "{payouts_sent} seller payouts sent, {refunded} refunds sent, {held} shops put on hold".format(**stats)
        ))
