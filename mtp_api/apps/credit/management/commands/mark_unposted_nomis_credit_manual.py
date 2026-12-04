from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from credit.constants import CreditResolution
from credit.models import Credit
from mtp_auth.models import PrisonUserMapping


class Command(BaseCommand):
    help = 'Move a claimed credit to manual processing after confirming the original write ended without posting.'

    def add_arguments(self, parser):
        parser.add_argument('credit_id', type=int)
        parser.add_argument('clerk', help='Username of a Cashbook clerk assigned to the prison.')
        parser.add_argument(
            '--confirmed-unposted', action='store_true',
            help='Confirm that the original worker has finished and that NOMIS did not apply the credit.',
        )

    @transaction.atomic
    def handle(self, credit_id, clerk, confirmed_unposted, **options):
        if not confirmed_unposted:
            raise CommandError('Confirm the original worker finished without posting before moving a credit to manual.')

        pending = Credit.objects.credit_pending().filter(
            resolution=CreditResolution.pending, nomis_claim_token__isnull=False,
        )
        credit = pending.select_for_update().filter(pk=credit_id).first()
        attempt = getattr(credit, 'nomis_attempt', None)
        if not attempt or not attempt.matches_credit(credit) or credit.nomis_transaction_id:
            raise CommandError('Expected a pending, claimed credit with matching details and no NOMIS transaction ID.')

        user = get_user_model().objects.filter(username=clerk).first()
        if user is None or not user.has_perm('credit.credit_credit') or not (
            PrisonUserMapping.objects.get_prison_set_for_user(user).filter(pk=credit.prison_id).exists()
        ):
            raise CommandError('The clerk must have crediting permission at this prison.')

        Credit.objects.set_manual(pending, [credit_id], user)
        self.stdout.write(self.style.SUCCESS(f'Credit {credit_id} is ready for manual processing.'))
