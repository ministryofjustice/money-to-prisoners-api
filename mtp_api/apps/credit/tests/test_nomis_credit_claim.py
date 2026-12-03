from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.db import connections
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITransactionTestCase

from core.tests.utils import make_applications
from credit.constants import CreditResolution
from credit.models import Credit, NomisCreditAttempt
from mtp_auth.tests.mommy_recipes import create_prison_clerk
from mtp_auth.tests.utils import AuthTestCaseMixin
from prison.models import Prison


class NomisCreditClaimTestCase(AuthTestCaseMixin, APITransactionTestCase):
    fixtures = ['initial_groups.json', 'initial_types.json', 'test_prisons.json']

    def setUp(self):
        super().setUp()
        self.prison = Prison.objects.first()
        self.clerks = [create_prison_clerk(prisons=[self.prison]) for _ in range(2)]
        make_applications()
        self.authorizations = [self.get_http_authorization_for_user(clerk) for clerk in self.clerks]
        self.credit = Credit.objects.create(
            prison=self.prison, prisoner_number='A1234BC', amount=5200,
            received_at=timezone.now() - timedelta(days=1),
        )
        self.claim_url = reverse('credit-claim-nomis', args=[self.credit.id])

    def test_two_workers_can_only_claim_the_credit_once(self):
        ready = Barrier(2)

        def claim(authorization):
            try:
                ready.wait(timeout=10)
                return APIClient().post(self.claim_url, HTTP_AUTHORIZATION=authorization)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.map(claim, self.authorizations)

        self.assertCountEqual([first.status_code, second.status_code], [status.HTTP_201_CREATED, status.HTTP_200_OK])
        self.assertEqual(NomisCreditAttempt.objects.filter(credit=self.credit).count(), 1)
        for response in (first, second):
            self.assertEqual(response.json(), {
                'prison': self.prison.pk, 'prisoner_number': 'A1234BC', 'amount': 5200,
            })

        claimant = 0 if first.status_code == status.HTTP_201_CREATED else 1
        # The other worker can recover the transaction without taking ownership of the credit.
        completed = self.client.post(
            reverse('credit-credit'),
            data=[{'id': self.credit.id, 'credited': True, 'nomis_transaction_id': '6179604-1'}],
            format='json', HTTP_AUTHORIZATION=self.authorizations[1 - claimant],
        )
        self.assertEqual(completed.status_code, status.HTTP_204_NO_CONTENT)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.owner, self.clerks[claimant])
        self.assertEqual(self.credit.nomis_transaction_id, '6179604-1')
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)

    def test_credit_with_transaction_id_is_unavailable(self):
        Credit.objects.filter(pk=self.credit.pk).update(nomis_transaction_id='6179604-1')
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())

    def test_manual_credit_is_unavailable(self):
        Credit.objects.filter(pk=self.credit.pk).update(resolution=CreditResolution.manual)
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())

    def test_credit_outside_the_clerks_prison_is_unavailable(self):
        other_prison = Prison.objects.exclude(pk=self.prison.pk).first()
        Credit.objects.filter(pk=self.credit.pk).update(prison=other_prison)
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())

    def test_ambiguous_attempt_cannot_be_retargeted(self):
        self.assertEqual(self.post_claim().status_code, status.HTTP_201_CREATED)
        Credit.objects.filter(pk=self.credit.pk).update(prisoner_number='A5678BC')

        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(NomisCreditAttempt.objects.get(credit=self.credit).prisoner_number, 'A1234BC')

    def test_clerk_cannot_complete_a_claim_for_another_prison(self):
        self.assertEqual(self.post_claim().status_code, status.HTTP_201_CREATED)
        other_prison = Prison.objects.exclude(pk=self.prison.pk).first()
        other_clerk = create_prison_clerk(prisons=[other_prison])

        response = self.client.post(
            reverse('credit-credit'),
            data=[{'id': self.credit.id, 'credited': True, 'nomis_transaction_id': '6179604-1'}],
            format='json', HTTP_AUTHORIZATION=self.get_http_authorization_for_user(other_clerk),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['errors'][0]['ids'], [self.credit.id])
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.pending)

    def post_claim(self):
        return self.client.post(self.claim_url, HTTP_AUTHORIZATION=self.authorizations[0])
