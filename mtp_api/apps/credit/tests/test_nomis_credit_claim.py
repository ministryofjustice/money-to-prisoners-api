from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from io import StringIO
from threading import Barrier
from uuid import uuid4

from django.core.management import call_command, CommandError
from django.db import connections
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker
from rest_framework import status
from rest_framework.test import APIClient, APITransactionTestCase

from core.tests.utils import make_applications
from credit.constants import CreditResolution
from credit.models import Credit, NomisCreditAttempt
from mtp_auth.tests.mommy_recipes import create_prison_clerk
from mtp_auth.tests.utils import AuthTestCaseMixin
from prison.models import Prison, PrisonerLocation
from transaction.models import Transaction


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
        self.details = {'prison': self.prison.pk, 'prisoner_number': self.credit.prisoner_number, 'amount': 5200}
        self.claim_url = reverse('credit-claim-nomis', args=[self.credit.id])
        self.rejection_url = reverse('credit-record-nomis-rejection', args=[self.credit.id])
        self.release_url = reverse('credit-release-nomis-claim', args=[self.credit.id])

    def test_two_workers_can_only_claim_the_credit_once(self):
        ready = Barrier(2)

        def claim(authorization):
            try:
                ready.wait(timeout=10)
                return APIClient().post(
                    self.claim_url, data={**self.details, 'claim_token': str(uuid4())},
                    format='json', HTTP_AUTHORIZATION=authorization,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.map(claim, self.authorizations)

        self.assertCountEqual([first.status_code, second.status_code], [status.HTTP_201_CREATED, status.HTTP_200_OK])
        self.assertEqual(NomisCreditAttempt.objects.filter(credit=self.credit).count(), 1)
        for response in (first, second):
            payload = response.json()
            token = payload.pop('claim_token', None)
            if response.status_code == status.HTTP_201_CREATED:
                self.credit.refresh_from_db()
                self.assertEqual(token, str(self.credit.nomis_claim_token))
            else:
                self.assertIsNone(token)
            self.assertEqual(payload, self.details)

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

    def test_retry_of_the_same_claim_can_recover_its_response(self):
        token = str(uuid4())
        first = self.post_claim(token=token)
        retried = self.post_claim(token=token)
        for response in (first, retried):
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(response.json(), {**self.details, 'claim_token': token})
        self.assertEqual(NomisCreditAttempt.objects.filter(credit=self.credit).count(), 1)

        for response in (self.post_claim(token=str(uuid4())), self.post_claim(token=token, clerk=1)):
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json(), self.details)

    def test_credit_with_transaction_id_is_unavailable(self):
        Credit.objects.filter(pk=self.credit.pk).update(nomis_transaction_id='6179604-1')
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())

    def test_manual_credit_is_unavailable(self):
        Credit.objects.filter(pk=self.credit.pk).update(resolution=CreditResolution.manual)
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())

    def test_pending_claim_cannot_be_completed_without_a_nomis_transaction_id(self):
        self.assertEqual(self.post_claim().status_code, status.HTTP_201_CREATED)
        response = self.client.post(
            reverse('credit-credit'), data=[{'id': self.credit.id, 'credited': True}],
            format='json', HTTP_AUTHORIZATION=self.authorizations[0],
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['errors'][0]['ids'], [self.credit.id])
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.pending)

    def test_unclaimed_credit_can_still_be_completed_without_a_nomis_transaction_id(self):
        response = self.client.post(
            reverse('credit-credit'), data=[{'id': self.credit.id, 'credited': True}],
            format='json', HTTP_AUTHORIZATION=self.authorizations[0],
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.credited)

    def test_only_the_current_claimant_can_move_a_claimed_credit_to_manual(self):
        token = self.post_claim().json()['claim_token']
        url = reverse('setmanual-credit')
        payload = {'credit_ids': [self.credit.id]}
        response = self.client.post(
            url, data={**payload, 'claim_token': token}, format='json', HTTP_AUTHORIZATION=self.authorizations[0],
        )
        self.assertEqual(response.json()['errors'][0]['ids'], [self.credit.id])

        self.record_rejection(token)
        rejected_requests = [(0, {}), (0, {'claim_token': str(uuid4())}), (1, {'claim_token': token})]
        for clerk, details in rejected_requests:
            with self.subTest(clerk=clerk, details=details):
                response = self.client.post(
                    url, data={**payload, **details}, format='json', HTTP_AUTHORIZATION=self.authorizations[clerk],
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['errors'][0]['ids'], [self.credit.id])

        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.pending)
        response = self.client.post(
            url, data={**payload, 'claim_token': token}, format='json', HTTP_AUTHORIZATION=self.authorizations[0],
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.manual)
        self.assertEqual(self.credit.owner, self.clerks[0])

    def test_rejected_claim_gives_the_claimant_lookup_only_access_even_with_the_original_token(self):
        token = self.post_claim().json()['claim_token']
        self.record_rejection(token, clerk=1)
        self.record_rejection(str(uuid4()))
        self.assertFalse(NomisCreditAttempt.objects.get(credit=self.credit).rejected)

        self.record_rejection(token)
        self.record_rejection(token)
        self.release_claim(token, abandon=True)
        for requested_token in (token, str(uuid4())):
            response = self.post_claim(token=requested_token)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json(), {**self.details, 'rejected_claim_token': token})

        other_clerk = self.post_claim(token=str(uuid4()), clerk=1)
        self.assertEqual(other_clerk.status_code, status.HTTP_200_OK)
        self.assertEqual(other_clerk.json(), self.details)

    def test_credit_outside_the_clerks_prison_is_unavailable(self):
        other_prison = Prison.objects.exclude(pk=self.prison.pk).first()
        Credit.objects.filter(pk=self.credit.pk).update(prison=other_prison)
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())

    def test_ambiguous_attempt_cannot_be_retargeted(self):
        self.assertEqual(self.post_claim().status_code, status.HTTP_201_CREATED)
        Credit.objects.filter(pk=self.credit.pk).update(prisoner_number='A5678BC')

        self.assertEqual(
            self.post_claim(dict(self.details, prisoner_number='A5678BC')).status_code,
            status.HTTP_204_NO_CONTENT,
        )
        self.assertEqual(NomisCreditAttempt.objects.get(credit=self.credit).prisoner_number, 'A1234BC')

    def test_stale_selection_cannot_claim_an_unclaimed_credit(self):
        Credit.objects.filter(pk=self.credit.pk).update(amount=6000)
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.exists())
        self.assertEqual(self.post_claim(dict(self.details, amount=6000)).status_code, status.HTTP_201_CREATED)

    def test_attaching_profiles_from_an_older_snapshot_preserves_the_claim(self):
        Credit.objects.filter(pk=self.credit.pk).update(prisoner_name='Example Prisoner')
        baker.make(
            Transaction, credit=self.credit, sender_name='Example Sender',
            sender_sort_code='123456', sender_account_number='12345678',
        )
        snapshot = Credit.objects.get(pk=self.credit.pk)
        self.assertIsNone(snapshot.nomis_claim_token)
        claim = self.post_claim()
        self.assertEqual(claim.status_code, status.HTTP_201_CREATED)

        snapshot.attach_profiles()

        self.credit.refresh_from_db()
        self.assertIsNotNone(self.credit.prisoner_profile_id)
        self.assertIsNotNone(self.credit.sender_profile_id)
        self.assertEqual(str(self.credit.nomis_claim_token), claim.json()['claim_token'])

    def test_release_requires_the_claimant_and_the_current_token(self):
        token = self.post_claim().json()['claim_token']
        self.release_claim(token, clerk=1)
        self.assertTrue(NomisCreditAttempt.objects.filter(credit=self.credit).exists())

        self.release_claim(token)
        self.assertFalse(NomisCreditAttempt.objects.filter(credit=self.credit).exists())
        self.credit.refresh_from_db()
        self.assertIsNone(self.credit.nomis_claim_token)

        new_token = self.post_claim().json()['claim_token']
        self.assertNotEqual(token, new_token)
        self.release_claim(token)
        self.credit.refresh_from_db()
        self.assertEqual(str(self.credit.nomis_claim_token), new_token)
        self.assertTrue(NomisCreditAttempt.objects.filter(credit=self.credit).exists())

    def test_delayed_requests_cannot_recreate_released_claims(self):
        released_tokens = [str(uuid4()), str(uuid4())]
        for token in released_tokens:
            self.assertEqual(self.post_claim(token=token).status_code, status.HTTP_201_CREATED)
            self.release_claim(token)

        for token in released_tokens:
            self.assertEqual(self.post_claim(token=token).status_code, status.HTTP_204_NO_CONTENT)
        self.credit.refresh_from_db()
        self.assertIsNone(self.credit.nomis_claim_token)
        self.assertFalse(NomisCreditAttempt.objects.filter(credit=self.credit).exists())

        new_token = str(uuid4())
        self.assertEqual(self.post_claim(token=new_token).status_code, status.HTTP_201_CREATED)

    def test_abandoning_a_request_retires_its_token_before_the_claim_arrives(self):
        token = str(uuid4())
        self.release_claim(token, abandon=True)

        self.assertEqual(self.post_claim(token=token).status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(NomisCreditAttempt.objects.filter(credit=self.credit).exists())
        self.assertEqual(self.post_claim(token=str(uuid4())).status_code, status.HTTP_201_CREATED)

    def test_abandoning_another_token_preserves_an_existing_claim(self):
        token = str(uuid4())
        self.assertEqual(self.post_claim(token=token).status_code, status.HTTP_201_CREATED)
        unrelated_token = str(uuid4())

        self.release_claim(unrelated_token, clerk=1, abandon=True)
        self.release_claim(token, clerk=1, abandon=True)

        self.assertEqual(self.post_claim(token=token).status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.post_claim(token=unrelated_token, clerk=1).status_code, status.HTTP_204_NO_CONTENT)
        self.credit.refresh_from_db()
        self.assertEqual(str(self.credit.nomis_claim_token), token)

    def test_prison_rematch_updates_only_unclaimed_credits(self):
        other_prison = Prison.objects.exclude(pk=self.prison.pk).first()
        prisoner_dob = date(1986, 4, 7)
        Credit.objects.filter(pk=self.credit.pk).update(prisoner_dob=prisoner_dob)
        unclaimed = Credit.objects.create(
            prison=self.prison, prisoner_number=self.credit.prisoner_number, prisoner_dob=prisoner_dob,
            received_at=self.credit.received_at, amount=self.credit.amount,
        )
        self.assertEqual(self.post_claim().status_code, status.HTTP_201_CREATED)
        PrisonerLocation.objects.create(
            prison=other_prison, prisoner_number=self.credit.prisoner_number, prisoner_dob=prisoner_dob, active=True,
        )

        Credit.objects.update_prisons()

        self.credit.refresh_from_db()
        unclaimed.refresh_from_db()
        self.assertEqual(self.credit.prison, self.prison)
        self.assertEqual(unclaimed.prison, other_prison)

    def test_support_can_move_a_confirmed_unposted_attempt_to_manual(self):
        self.assertEqual(self.post_claim().status_code, status.HTTP_201_CREATED)
        command = 'mark_unposted_nomis_credit_manual'
        other_prison = Prison.objects.exclude(pk=self.prison.pk).first()
        other_clerk = create_prison_clerk(prisons=[other_prison])
        with self.assertRaises(CommandError):
            call_command(command, self.credit.pk, self.clerks[0].username)
        with self.assertRaises(CommandError):
            call_command(command, self.credit.pk, other_clerk.username, confirmed_unposted=True)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.pending)

        call_command(command, self.credit.pk, self.clerks[1].username, confirmed_unposted=True, stdout=StringIO())
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.manual)
        self.assertEqual(self.credit.owner, self.clerks[1])
        self.assertTrue(NomisCreditAttempt.objects.filter(credit=self.credit).exists())
        self.assertEqual(self.post_claim().status_code, status.HTTP_204_NO_CONTENT)

        completed = self.client.post(
            reverse('credit-credit'), data=[{'id': self.credit.id, 'credited': True}],
            format='json', HTTP_AUTHORIZATION=self.authorizations[1],
        )
        self.assertEqual(completed.status_code, status.HTTP_204_NO_CONTENT)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.resolution, CreditResolution.credited)
        self.assertEqual(self.credit.owner, self.clerks[1])
        self.assertFalse(self.credit.nomis_transaction_id)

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

    def post_claim(self, details=None, *, token=None, clerk=0):
        payload = dict(self.details if details is None else details)
        if token is not None:
            payload['claim_token'] = token
        return self.client.post(
            self.claim_url, data=payload, format='json', HTTP_AUTHORIZATION=self.authorizations[clerk],
        )

    def release_claim(self, token, clerk=0, *, abandon=False):
        data = {'claim_token': token}
        if abandon:
            data['abandon'] = True
        response = self.client.post(
            self.release_url, data=data, format='json', HTTP_AUTHORIZATION=self.authorizations[clerk],
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def record_rejection(self, token, clerk=0):
        response = self.client.post(
            self.rejection_url, data={'claim_token': token}, format='json',
            HTTP_AUTHORIZATION=self.authorizations[clerk],
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
