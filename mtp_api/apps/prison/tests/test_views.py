import datetime
import itertools
import random
from unittest import mock

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as format_date
from django.utils.dateparse import parse_date
from model_bakery import baker
from mtp_common.nomis import Connector
from mtp_common.test_utils import silence_logger
from parameterized import parameterized
import requests
import responses
from rest_framework import status
from rest_framework.test import APITestCase

from core.tests.utils import make_test_users, make_test_user_admins
from mtp_auth.tests.utils import AuthTestCaseMixin
from mtp_auth.constants import CASHBOOK_OAUTH_CLIENT_ID
from mtp_auth.models import PrisonUserMapping
from prison.models import (
    Prison, PrisonerLocation, Population, Category, PrisonerBalance, PrisonerCreditNoticeEmail,
    PrisonerValidityAttempt,
)
from prison.serializers import TOLERATED_NOMIS_ERROR_CODES
from prison.tests.utils import (
    random_prisoner_name, random_prisoner_number, random_prisoner_dob,
    load_random_prisoner_locations,
)


class PrisonerLocationViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        test_users = make_test_users(clerks_per_prison=2)
        self.prison_clerks = test_users['prison_clerks']
        self.prisoner_location_admins = test_users['prisoner_location_admins']
        self.bank_admins = test_users['bank_admins']
        self.refund_bank_admins = test_users['refund_bank_admins']
        self.send_money_users = test_users['send_money_users']
        self.prisons = Prison.objects.all()

    @property
    def list_url(self):
        return reverse('prisonerlocation-list')

    def retrieve_url(self, prisoner_number):
        return reverse('prisonerlocation-detail', kwargs={'prisoner_number': prisoner_number})

    @property
    def delete_old_url(self):
        return reverse('prisonerlocation-delete-old')

    @property
    def delete_inactive_url(self):
        return reverse('prisonerlocation-delete-inactive')

    @property
    def can_upload_url(self):
        return reverse('prisonerlocation-can_upload')

    def test_fails_without_application_permissions(self):
        """
        Tests that if the user logs in via a different application,
        they won't be able to access the API.
        """
        users_data = [
            (
                self.bank_admins[0],
                self.get_http_authorization_for_user(self.bank_admins[0])
            ),
            (
                self.refund_bank_admins[0],
                self.get_http_authorization_for_user(self.refund_bank_admins[0])
            ),
            (
                self.send_money_users[0],
                self.get_http_authorization_for_user(self.send_money_users[0])
            ),
        ]

        for user, http_auth_header in users_data:
            response = self.client.post(
                self.list_url, data={}, format='json',
                HTTP_AUTHORIZATION=http_auth_header
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN,
                             'for user %s' % user)

    def test_fails_without_action_permissions(self):
        """
        Tests that if the user does not have permissions to create
        transactions, they won't be able to access the API.
        """
        unauthorised_user = self.prisoner_location_admins[0]

        unauthorised_user.groups.first().permissions.all().delete()

        response = self.client.post(
            self.list_url, data={}, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(unauthorised_user)
        )
        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN
        )

    def test_cannot_create_if_not_logged_in(self):
        response = self.client.post(
            self.list_url, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_create(self):
        user = self.prisoner_location_admins[0]

        repeated_p_num_1 = random_prisoner_number()
        repeated_p_num_2 = random_prisoner_number()
        # create two pre-existing PrisonerLocations so that we test the overwrite
        baker.make(PrisonerLocation, prisoner_number=repeated_p_num_1,
                   prison=self.prisons[0], active=True)
        baker.make(PrisonerLocation, prisoner_number=repeated_p_num_2,
                   prison=self.prisons[0], active=True)
        self.assertEqual(PrisonerLocation.objects.filter(active=True).count(), 2)
        self.assertEqual(PrisonerLocation.objects.filter(active=False).count(), 0)

        data = [
            {
                'prisoner_name': random_prisoner_name(),
                'prisoner_number': random_prisoner_number(),
                'prisoner_dob': random_prisoner_dob(),
                'prison': self.prisons[0].pk
            },
            {
                'prisoner_name': random_prisoner_name(),
                'prisoner_number': repeated_p_num_1,
                'prisoner_dob': random_prisoner_dob(),
                'prison': self.prisons[1].pk
            },
            {
                'prisoner_name': random_prisoner_name(),
                'prisoner_number': repeated_p_num_2,
                'prisoner_dob': random_prisoner_dob(),
                'prison': self.prisons[1].pk
            },
        ]
        response = self.client.post(
            self.list_url, data=data, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(PrisonerLocation.objects.filter(active=True).count(), 2)
        # test that inactive prisoner location records is now 3
        latest_created = PrisonerLocation.objects.filter(active=False)
        self.assertEqual(latest_created.count(), 3)
        for item in data:
            self.assertEqual(latest_created.filter(**item).count(), 1)

        return data

    def test_create_and_delete_old(self):
        data = self.test_create()
        self.client.post(
            self.delete_old_url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prisoner_location_admins[0])
        )
        self.assertEqual(PrisonerLocation.objects.filter(active=True).count(), 3)
        self.assertEqual(PrisonerLocation.objects.filter(active=False).count(), 0)
        for item in data:
            self.assertEqual(
                PrisonerLocation.objects.filter(active=True).filter(**item).count(),
                1
            )

    def test_create_and_delete_inactive(self):
        data = self.test_create()
        self.client.post(
            self.delete_inactive_url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prisoner_location_admins[0])
        )
        self.assertEqual(PrisonerLocation.objects.filter(active=True).count(), 2)
        self.assertEqual(PrisonerLocation.objects.filter(active=False).count(), 0)
        for item in data:
            self.assertEqual(
                PrisonerLocation.objects.filter(active=True).filter(**item).count(),
                0
            )

    def _test_validation_error(self, data, assert_error_msg):
        response = self.client.post(
            self.list_url, data=data, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prisoner_location_admins[0])
        )
        self.assertEqual(
            response.status_code,
            status.HTTP_400_BAD_REQUEST,
            'Should fail because: {msg}'.format(msg=assert_error_msg)
        )

    def test_create_error_invalid_format(self):
        self._test_validation_error(
            data={},
            assert_error_msg='Should fail because invalid format (dict instead of list)'
        )

    def test_create_error_empty_list(self):
        self._test_validation_error(
            data=[{}],
            assert_error_msg='Should fail because empty data'
        )

    def test_create_error_invalid_dob(self):
        self._test_validation_error(
            data=[
                {
                    'prisoner_name': random_prisoner_name(),
                    'prisoner_number': random_prisoner_number(),
                    'prisoner_dob': '01//02//2015',
                    'prison': self.prisons[0].pk
                }
            ],
            assert_error_msg='Should fail because invalid dob'
        )

    def test_create_errors_are_listed_by_position(self):
        # noms-ops relies on this format to report which rows of an upload are wrong
        valid_location = {
            'prisoner_name': random_prisoner_name(),
            'prisoner_number': random_prisoner_number(),
            'prisoner_dob': '1990-01-02',
            'prison': self.prisons[0].pk,
        }
        response = self.client.post(
            self.list_url, data=[valid_location, {**valid_location, 'prisoner_dob': '01//02//2015'}], format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prisoner_location_admins[0])
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        errors = response.json()
        self.assertIsInstance(errors, list)
        self.assertEqual(len(errors), 2)
        self.assertEqual(errors[0], {})
        self.assertEqual(list(errors[1]), ['prisoner_dob'])

    def test_create_error_invalid_prison(self):
        self._test_validation_error(
            data=[
                {
                    'prisoner_name': random_prisoner_name(),
                    'prisoner_number': random_prisoner_number(),
                    'prisoner_dob': random_prisoner_dob(),
                    'prison': 'invalid'
                }
            ],
            assert_error_msg='Should fail because invalid prison'
        )

    def test_retrieve(self):
        load_random_prisoner_locations()
        user = self.prison_clerks[0]

        prisoner = PrisonerLocation.objects.filter(
            prison__in=PrisonUserMapping.objects.get_prison_set_for_user(user)
        ).first()

        response = self.client.get(
            self.retrieve_url(prisoner.prisoner_number), format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_retrieve_fails_for_prisoner_not_in_own_prison(self):
        load_random_prisoner_locations()
        user = self.prison_clerks[0]

        prisoner = PrisonerLocation.objects.exclude(
            prison__in=PrisonUserMapping.objects.get_prison_set_for_user(user)
        ).first()

        response = self.client.get(
            self.retrieve_url(prisoner.prisoner_number), format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_cannot_check_if_upload_allowed_without_permission(self):
        user = self.prison_clerks[0]
        response = self.client.get(
            self.can_upload_url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_can_upload_when_none_inactive(self):
        # recent active locations exist, but do not matter
        baker.make(PrisonerLocation,
                   prisoner_number=random_prisoner_number(), prison=self.prisons[0],
                   active=True,
                   created=timezone.now() - datetime.timedelta(minutes=1))

        user = self.prisoner_location_admins[0]
        response = self.client.get(
            self.can_upload_url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertDictEqual(response.json(), {'can_upload': True})

    def test_can_upload_when_old_inactive(self):
        # inactive locations exist, but are not recent so do not matter
        baker.make(PrisonerLocation,
                   prisoner_number=random_prisoner_number(), prison=self.prisons[0],
                   active=False,
                   created=timezone.now() - datetime.timedelta(minutes=17))

        user = self.prisoner_location_admins[0]
        response = self.client.get(
            self.can_upload_url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertDictEqual(response.json(), {'can_upload': True})

    def test_cannot_upload_when_recent_inactive(self):
        # recent inactive locations exist, so cannot upload now
        baker.make(PrisonerLocation,
                   prisoner_number=random_prisoner_number(), prison=self.prisons[0],
                   active=False,
                   created=timezone.now() - datetime.timedelta(minutes=1, seconds=4))

        user = self.prisoner_location_admins[0]
        response = self.client.get(
            self.can_upload_url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertDictEqual(response.json(), {'can_upload': False})


class DeleteOldPrisonerLocationsViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        test_users = make_test_users(clerks_per_prison=2)
        self.prison_clerks = test_users['prison_clerks']
        self.prisoner_location_admins = test_users['prisoner_location_admins']
        self.bank_admins = test_users['bank_admins']
        self.refund_bank_admins = test_users['refund_bank_admins']
        self.send_money_users = test_users['send_money_users']
        load_random_prisoner_locations(50)
        self.assertEqual(PrisonerLocation.objects.filter(active=True).count(), 50)

    @property
    def url(self):
        return reverse('prisonerlocation-delete-old')

    def test_cannot_delete_if_not_logged_in(self):
        response = self.client.post(
            self.url, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_fails_without_action_permissions(self):
        response = self.client.post(
            self.url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prison_clerks[0])
        )
        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN
        )

    def test_delete_old(self):
        response = self.client.post(
            self.url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prisoner_location_admins[0])
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.assertEqual(PrisonerLocation.objects.all().count(), 0)

    @mock.patch('prison.views.prisoner_profile_current_prisons_need_updating')
    @mock.patch('prison.views.credit_prisons_need_updating')
    def test_delete_old_sends_prisons_need_updating_signals(
        self, mocked_credit_prisons_need_updating, mocked_prisoner_profiles_need_updating
    ):
        response = self.client.post(
            self.url, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.prisoner_location_admins[0])
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        mocked_credit_prisons_need_updating.send.assert_called_with(sender=PrisonerLocation)
        mocked_prisoner_profiles_need_updating.send.assert_called_with(sender=PrisonerLocation)


class PrisonerValidityViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        test_users = make_test_users(clerks_per_prison=2)
        self.prison_clerks = test_users['prison_clerks']
        self.prisoner_location_admins = test_users['prisoner_location_admins']
        self.bank_admins = test_users['bank_admins']
        self.refund_bank_admins = test_users['refund_bank_admins']
        self.send_money_users = test_users['send_money_users']
        load_random_prisoner_locations()
        self.prisoner_locations = PrisonerLocation.objects.all()

    @property
    def url(self):
        return reverse('prisoner_validity-list')

    def get_valid_data(self):
        # theoretically, a valid query for GET
        prisoner_location_index = random.randrange(self.prisoner_locations.count())
        prisoner_location = self.prisoner_locations[prisoner_location_index]
        return {
            'prisoner_number': prisoner_location.prisoner_number,
            'prisoner_dob': format_date(prisoner_location.prisoner_dob, 'Y-m-d'),
        }

    def get_invalid_prisoner_number(self, cannot_equal):
        while True:
            prisoner_number = random_prisoner_number()
            if prisoner_number != cannot_equal:
                return prisoner_number

    def get_invalid_string_prisoner_dob(self, cannot_equal):
        while True:
            prisoner_dob = random_prisoner_dob()
            prisoner_dob = format_date(prisoner_dob, 'Y-m-d')
            if prisoner_dob != cannot_equal:
                return prisoner_dob

    def assertValidResponse(self, response, expected_data):  # noqa: N802
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data['count'], 1)
        self.assertSequenceEqual(response_data['results'], [expected_data])

    def assertEmptyResponse(self, response):  # noqa: N802
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertEqual(response_data['count'], 0)
        self.assertSequenceEqual(response_data['results'], [])

    def call_authorised_endpoint(self, get_params):
        http_auth_header = self.get_http_authorization_for_user(self.send_money_users[0])
        return self.client.get(
            self.url,
            data=get_params,
            format='json',
            HTTP_AUTHORIZATION=http_auth_header,
        )

    def test_fails_without_authentication(self):
        for method in [self.client.get, self.client.post]:
            response = method(
                self.url,
                data=self.get_valid_data(),
                format='json'
            )
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED,
                             'for no user')

    def test_fails_without_application_permissions(self):
        """
        Tests that if the user logs in via a different application,
        they won't be able to access the API.
        """
        users_data = [
            (self.prison_clerks[0],
             self.get_http_authorization_for_user(self.prison_clerks[0])),
            (self.bank_admins[0],
             self.get_http_authorization_for_user(self.bank_admins[0])),
            (self.refund_bank_admins[0],
             self.get_http_authorization_for_user(self.refund_bank_admins[0])),
            (self.prisoner_location_admins[0],
             self.get_http_authorization_for_user(self.prisoner_location_admins[0])),
            (self.send_money_users[0],
             self.get_http_authorization_for_user(self.send_money_users[0],
                                                  client_id=CASHBOOK_OAUTH_CLIENT_ID)),
        ]
        for method in [self.client.get, self.client.post]:
            for user, http_auth_header in users_data:
                response = method(
                    self.url,
                    data=self.get_valid_data(),
                    format='json',
                    HTTP_AUTHORIZATION=http_auth_header,
                )
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN,
                                 'for user %s' % user)

    def test_missing_query_fails(self):
        http_auth_header = self.get_http_authorization_for_user(self.send_money_users[0])
        response = self.client.get(
            self.url,
            format='json',
            HTTP_AUTHORIZATION=http_auth_header,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()['errors'], "'prisoner_number' and 'prisoner_dob' fields are required")

    def test_missing_prisoner_number_fails(self):
        valid_data = self.get_valid_data()
        del valid_data['prisoner_number']
        response = self.call_authorised_endpoint(valid_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()['errors'], "'prisoner_number' and 'prisoner_dob' fields are required")

    def test_missing_prisoner_dob_fails(self):
        valid_data = self.get_valid_data()
        del valid_data['prisoner_dob']
        http_auth_header = self.get_http_authorization_for_user(self.send_money_users[0])
        response = self.client.get(
            self.url,
            data=valid_data,
            format='json',
            HTTP_AUTHORIZATION=http_auth_header,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()['errors'], "'prisoner_number' and 'prisoner_dob' fields are required")

    def test_valid_prisoner_details_return_same_data(self):
        valid_data = self.get_valid_data()
        response = self.call_authorised_endpoint(valid_data)
        self.assertValidResponse(response, valid_data)

    def test_invalid_prisoner_details_return_nothing(self):
        invalid_data = []
        invalid_data_item = self.get_valid_data()
        invalid_data_item['prisoner_number'] = self.get_invalid_prisoner_number(
            invalid_data_item['prisoner_number']
        )
        invalid_data.append(invalid_data_item)
        invalid_data_item = self.get_valid_data()
        invalid_data_item['prisoner_dob'] = self.get_invalid_string_prisoner_dob(
            invalid_data_item['prisoner_dob']
        )
        invalid_data.append(invalid_data_item)
        for data in invalid_data:
            response = self.call_authorised_endpoint(data)
            self.assertEmptyResponse(response)


class PrisonerValidityRecordingTestCase(PrisonerValidityViewTestCase):
    """
    Every validity check is recorded against the sender IP forwarded by send-money,
    and repeated or broad lookups can be limited
    """
    sender_ip = '203.0.113.5'

    def call_authorised_endpoint(self, get_params, sender_ip=sender_ip):
        http_auth_header = self.get_http_authorization_for_user(self.send_money_users[0])
        extra = {'HTTP_X_SENDER_IP': sender_ip} if sender_ip else {}
        with silence_logger():
            return self.client.get(
                self.url,
                data=get_params,
                format='json',
                HTTP_AUTHORIZATION=http_auth_header,
                **extra,
            )

    def get_invalid_data(self):
        data = self.get_valid_data()
        data['prisoner_number'] = self.get_invalid_prisoner_number(data['prisoner_number'])
        return data

    def assertRateLimited(self, response):  # noqa: N802
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response.json()['errors'], 'too_many_attempts')
        retry_after = response.json()['retry_after']
        self.assertGreaterEqual(retry_after, 1)
        self.assertLessEqual(retry_after, settings.PRISONER_VALIDITY_WINDOW_SECONDS)
        self.assertEqual(response['Retry-After'], str(retry_after))

    def test_matched_check_is_recorded(self):
        valid_data = self.get_valid_data()
        response = self.call_authorised_endpoint(valid_data)
        self.assertValidResponse(response, valid_data)
        attempt = PrisonerValidityAttempt.objects.get()
        self.assertEqual(attempt.ip_address, self.sender_ip)
        self.assertTrue(attempt.matched)
        expected_hash = PrisonerValidityAttempt.objects.hash_prisoner_number(valid_data['prisoner_number'])
        self.assertEqual(attempt.prisoner_number_hash, expected_hash)

    def test_unmatched_check_is_recorded(self):
        invalid_data = self.get_invalid_data()
        response = self.call_authorised_endpoint(invalid_data)
        self.assertEmptyResponse(response)
        attempt = PrisonerValidityAttempt.objects.get()
        self.assertEqual(attempt.ip_address, self.sender_ip)
        self.assertFalse(attempt.matched)

    def test_prisoner_number_is_only_stored_hashed(self):
        valid_data = self.get_valid_data()
        self.call_authorised_endpoint(valid_data)
        attempt = PrisonerValidityAttempt.objects.get()
        self.assertNotIn(valid_data['prisoner_number'], attempt.prisoner_number_hash)
        self.assertEqual(len(attempt.prisoner_number_hash), 64)
        # hash is stable and case-insensitive so the same prisoner is counted once
        self.assertEqual(
            PrisonerValidityAttempt.objects.hash_prisoner_number(valid_data['prisoner_number'].lower()),
            attempt.prisoner_number_hash,
        )

    def test_invalid_request_is_not_recorded(self):
        response = self.call_authorised_endpoint({'prisoner_number': 'A1234AA'})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(PrisonerValidityAttempt.objects.exists())

    @parameterized.expand([
        ('missing', None),
        ('malformed', 'not-an-ip'),
    ])
    def test_check_without_usable_sender_ip_is_recorded_without_it(self, _name, sender_ip):
        valid_data = self.get_valid_data()
        response = self.call_authorised_endpoint(valid_data, sender_ip=sender_ip)
        self.assertValidResponse(response, valid_data)
        self.assertIsNone(PrisonerValidityAttempt.objects.get().ip_address)

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=False, PRISONER_VALIDITY_FAILURE_LIMIT=1)
    def test_no_limiting_when_disabled(self):
        invalid_data = self.get_invalid_data()
        for _ in range(3):
            self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data))
        self.assertEqual(PrisonerValidityAttempt.objects.count(), 3)

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=2)
    def test_repeated_failures_are_limited(self):
        invalid_data = self.get_invalid_data()
        self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data))
        self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data))
        response = self.call_authorised_endpoint(invalid_data)
        self.assertRateLimited(response)
        # a refused call is not itself an attempt
        self.assertEqual(PrisonerValidityAttempt.objects.count(), 2)
        # and a matched lookup from the same address is refused too
        self.assertRateLimited(self.call_authorised_endpoint(self.get_valid_data()))

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=2)
    def test_limit_applies_per_sender_ip(self):
        invalid_data = self.get_invalid_data()
        for _ in range(2):
            self.call_authorised_endpoint(invalid_data)
        self.assertRateLimited(self.call_authorised_endpoint(invalid_data))
        self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data, sender_ip='198.51.100.7'))
        self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data, sender_ip=None))

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=2)
    def test_matched_checks_do_not_count_as_failures(self):
        valid_data = self.get_valid_data()
        for _ in range(4):
            self.assertValidResponse(self.call_authorised_endpoint(valid_data), valid_data)

    def record_failure(self, prisoner_number, prisoner_dob, seconds_ago):
        attempt = PrisonerValidityAttempt.objects.record(self.sender_ip, prisoner_number, prisoner_dob, False)
        PrisonerValidityAttempt.objects.filter(pk=attempt.pk).update(
            created=timezone.now() - datetime.timedelta(seconds=seconds_ago)
        )
        return attempt

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=2,
                       PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=2)
    def test_looking_up_many_distinct_prisoners_correctly_is_not_limited(self):
        # organisations and shared connections send to many prisoners and get the details right
        for location in self.prisoner_locations[:4]:
            data = {
                'prisoner_number': location.prisoner_number,
                'prisoner_dob': format_date(location.prisoner_dob, 'Y-m-d'),
            }
            self.assertValidResponse(self.call_authorised_endpoint(data), data)

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=100,
                       PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=2, PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=100)
    def test_failing_on_many_distinct_prisoners_is_limited(self):
        self.assertEmptyResponse(self.call_authorised_endpoint(self.get_invalid_data()))
        self.assertEmptyResponse(self.call_authorised_endpoint(self.get_invalid_data()))
        self.assertEqual(PrisonerValidityAttempt.objects.values('prisoner_number_hash').distinct().count(), 2)
        self.assertRateLimited(self.call_authorised_endpoint(self.get_invalid_data()))

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=100,
                       PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=100, PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=3)
    def test_guessing_dates_of_birth_is_limited(self):
        # the F16 attack: one prisoner number tried with different dates of birth
        guessed = self.get_valid_data()
        for day in range(1, 4):
            self.assertEmptyResponse(self.call_authorised_endpoint(dict(guessed, prisoner_dob='1901-01-%02d' % day)))
        self.assertRateLimited(self.call_authorised_endpoint(dict(guessed, prisoner_dob='1901-01-04')))
        # the right details are refused too until the limit expires
        self.assertRateLimited(self.call_authorised_endpoint(guessed))

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=100,
                       PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=100, PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=2)
    def test_repeating_the_same_wrong_details_is_not_counted_as_guessing(self):
        invalid_data = self.get_invalid_data()
        for _ in range(4):
            self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data))

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=100,
                       PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=100, PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=2)
    def test_attempts_recorded_without_a_details_hash_do_not_count_as_guessing(self):
        # rows recorded before the details hash was added have an empty value, which is not a distinct combination
        prisoner_number = self.get_invalid_prisoner_number('')
        for day in range(1, 4):
            self.record_failure(prisoner_number, datetime.date(1901, 1, day), seconds_ago=10)
        PrisonerValidityAttempt.objects.update(prisoner_details_hash='')
        self.assertEmptyResponse(self.call_authorised_endpoint(self.get_invalid_data()))

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=100,
                       PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=2, PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=100,
                       PRISONER_VALIDITY_WINDOW_SECONDS=600)
    def test_retry_after_for_distinct_prisoners_counts_from_when_each_was_last_tried(self):
        prisoner_a, prisoner_b, prisoner_c = (self.get_invalid_prisoner_number('') for _ in range(3))
        dob = datetime.date(1901, 1, 1)
        self.record_failure(prisoner_a, dob, seconds_ago=500)
        self.record_failure(prisoner_b, dob, seconds_ago=300)
        self.record_failure(prisoner_a, dob, seconds_ago=100)
        self.record_failure(prisoner_c, dob, seconds_ago=1)
        # three distinct prisoners against a limit of 2: two must expire to get back under it; prisoner b expires
        # in 300s, but prisoner a was tried again 100s ago so only expires in 500s
        response = self.call_authorised_endpoint(self.get_invalid_data())
        self.assertRateLimited(response)
        self.assertAlmostEqual(response.json()['retry_after'], 500, delta=5)

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=3,
                       PRISONER_VALIDITY_DISTINCT_PRISONER_LIMIT=2, PRISONER_VALIDITY_DISTINCT_DETAILS_LIMIT=100,
                       PRISONER_VALIDITY_WINDOW_SECONDS=600)
    def test_retry_after_waits_for_every_limit_that_applies(self):
        prisoner_a, prisoner_b = (self.get_invalid_prisoner_number('') for _ in range(2))
        dob = datetime.date(1901, 1, 1)
        self.record_failure(prisoner_a, dob, seconds_ago=500)
        self.record_failure(prisoner_a, dob, seconds_ago=400)
        self.record_failure(prisoner_b, dob, seconds_ago=50)
        # the failure limit clears in 100s, but the distinct prisoner limit only when prisoner a expires in 200s
        response = self.call_authorised_endpoint(self.get_invalid_data())
        self.assertRateLimited(response)
        self.assertAlmostEqual(response.json()['retry_after'], 200, delta=5)

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=2,
                       PRISONER_VALIDITY_WINDOW_SECONDS=600)
    def test_retry_after_counts_from_the_attempt_that_unblocks(self):
        invalid_data = self.get_invalid_data()
        # three failures recorded while the limit was higher; the oldest expiring would still leave 2 in the
        # window, so retry-after must be measured from the second-oldest
        for seconds_ago in (500, 300, 1):
            attempt = PrisonerValidityAttempt.objects.record(
                self.sender_ip, invalid_data['prisoner_number'], datetime.date(1980, 1, 1), False
            )
            PrisonerValidityAttempt.objects.filter(pk=attempt.pk).update(
                created=timezone.now() - datetime.timedelta(seconds=seconds_ago)
            )
        response = self.call_authorised_endpoint(invalid_data)
        self.assertRateLimited(response)
        self.assertAlmostEqual(response.json()['retry_after'], 300, delta=5)

    @override_settings(PRISONER_VALIDITY_LIMITING_ENABLED=True, PRISONER_VALIDITY_FAILURE_LIMIT=2,
                       PRISONER_VALIDITY_WINDOW_SECONDS=600)
    def test_limit_expires_with_window(self):
        invalid_data = self.get_invalid_data()
        for _ in range(2):
            self.call_authorised_endpoint(invalid_data)
        self.assertRateLimited(self.call_authorised_endpoint(invalid_data))
        PrisonerValidityAttempt.objects.update(created=timezone.now() - datetime.timedelta(seconds=601))
        self.assertEmptyResponse(self.call_authorised_endpoint(invalid_data))

    @override_settings(PRISONER_VALIDITY_ATTEMPT_RETENTION_DAYS=30)
    def test_clean_up_removes_old_attempts(self):
        invalid_data = self.get_invalid_data()
        self.call_authorised_endpoint(invalid_data)
        self.call_authorised_endpoint(invalid_data)
        old_attempt = PrisonerValidityAttempt.objects.first()
        PrisonerValidityAttempt.objects.filter(pk=old_attempt.pk).update(
            created=timezone.now() - datetime.timedelta(days=31)
        )
        call_command('clean_up', verbosity=0)
        self.assertEqual(PrisonerValidityAttempt.objects.count(), 1)
        self.assertFalse(PrisonerValidityAttempt.objects.filter(pk=old_attempt.pk).exists())

    def test_records_a_hash_covering_the_date_of_birth(self):
        valid_data = self.get_valid_data()
        self.call_authorised_endpoint(valid_data)
        attempt = PrisonerValidityAttempt.objects.get()
        expected = PrisonerValidityAttempt.objects.hash_prisoner_details(
            valid_data['prisoner_number'], parse_date(valid_data['prisoner_dob'])
        )
        self.assertEqual(attempt.prisoner_details_hash, expected)
        self.assertEqual(len(attempt.prisoner_details_hash), 64)
        # neither input is recoverable from the stored value, and it differs from the number-only hash
        self.assertNotIn(valid_data['prisoner_number'], attempt.prisoner_details_hash)
        self.assertNotIn(valid_data['prisoner_dob'], attempt.prisoner_details_hash)
        self.assertNotEqual(attempt.prisoner_details_hash, attempt.prisoner_number_hash)

    def test_guessing_dates_of_birth_is_distinguishable_from_repeated_identical_submissions(self):
        # the same prisoner tried with several dates of birth: the F16 attack
        guessed = self.get_valid_data()
        for day in range(1, 6):
            self.call_authorised_endpoint(dict(guessed, prisoner_dob='1980-01-%02d' % day))
        guessing = PrisonerValidityAttempt.objects.filter(ip_address=self.sender_ip)
        self.assertEqual(guessing.count(), 5)
        self.assertEqual(guessing.values('prisoner_number_hash').distinct().count(), 1)
        self.assertEqual(guessing.values('prisoner_details_hash').distinct().count(), 5)

        # the same details submitted repeatedly, as a stuck client would: indistinguishable before this change
        repeating_ip = '198.51.100.7'
        repeated = self.get_valid_data()
        for _ in range(5):
            self.call_authorised_endpoint(repeated, sender_ip=repeating_ip)
        repeating = PrisonerValidityAttempt.objects.filter(ip_address=repeating_ip)
        self.assertEqual(repeating.count(), 5)
        self.assertEqual(repeating.values('prisoner_number_hash').distinct().count(), 1)
        self.assertEqual(repeating.values('prisoner_details_hash').distinct().count(), 1)

    def test_details_hash_is_stable_and_case_insensitive(self):
        objects = PrisonerValidityAttempt.objects
        dob = datetime.date(1980, 10, 4)
        self.assertEqual(
            objects.hash_prisoner_details('a1231de', dob),
            objects.hash_prisoner_details('A1231DE', dob),
        )
        self.assertNotEqual(
            objects.hash_prisoner_details('A1231DE', dob),
            objects.hash_prisoner_details('A1231DE', datetime.date(1980, 10, 5)),
        )

    def test_admin_action_clears_attempts_for_selected_ip_addresses(self):
        invalid_data = self.get_invalid_data()
        self.call_authorised_endpoint(invalid_data)
        self.call_authorised_endpoint(invalid_data)
        self.call_authorised_endpoint(invalid_data, sender_ip='198.51.100.7')
        selected = PrisonerValidityAttempt.objects.filter(ip_address=self.sender_ip).first()

        get_user_model().objects.create_superuser(username='admin', email='admin@mtp.local', password='adminadmin')
        self.client.login(username='admin', password='adminadmin')
        response = self.client.post(
            reverse('admin:prison_prisonervalidityattempt_changelist'),
            data={
                'action': 'clear_attempts_for_ip_addresses',
                '_selected_action': [selected.pk],
            },
            follow=True,
        )
        self.assertContains(response, 'Cleared 2 attempts from 203.0.113.5')
        self.assertFalse(PrisonerValidityAttempt.objects.filter(ip_address=self.sender_ip).exists())
        self.assertEqual(PrisonerValidityAttempt.objects.filter(ip_address='198.51.100.7').count(), 1)
        log_entry = LogEntry.objects.get()
        self.assertEqual(log_entry.change_message, self.sender_ip)


class PrisonerAccountBalanceTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()

        # make 1 prisoner in a public prison and in a private one
        public_prison = Prison.objects.get(nomis_id='INP')
        public_prison.private_estate = False
        public_prison.save()
        private_prison = Prison.objects.get(nomis_id='IXB')
        private_prison.private_estate = True
        private_prison.use_nomis_for_balances = False
        private_prison.save()
        load_random_prisoner_locations(number_of_prisoners=2)
        prisoner_locations = PrisonerLocation.objects.order_by('?')[0:2]
        prisoner_location_public, prisoner_location_private = prisoner_locations
        prisoner_location_public.prison = public_prison
        prisoner_location_public.save()
        prisoner_location_private.prison = private_prison
        prisoner_location_private.save()
        self.prisoner_location_public = prisoner_location_public
        self.prisoner_location_private = prisoner_location_private

        # make standard users
        test_users = make_test_users(clerks_per_prison=1, num_security_fiu_users=0)
        send_money_users = test_users.pop('send_money_users')
        self.send_money_user = send_money_users[0]
        self.other_users = itertools.chain.from_iterable(test_users.values())

    def tearDown(self):
        cache.clear()

    def make_api_call(self, prisoner_location, user=None):
        prisoner_number = prisoner_location.prisoner_number
        url = reverse('prisoner_account_balance-detail', kwargs={'prisoner_number': prisoner_number})
        kwargs = {'format': 'json'}
        if user:
            kwargs['HTTP_AUTHORIZATION'] = self.get_http_authorization_for_user(user)
        return self.client.get(url, **kwargs)

    def test_fails_without_authentication(self):
        response = self.make_api_call(self.prisoner_location_public)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, msg='access without auth')

    def test_fails_without_application_permissions(self):
        for another_user in self.other_users:
            response = self.make_api_call(self.prisoner_location_public, another_user)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, msg=f'accessed by {another_user}')

    @mock.patch('prison.serializers.nomis')
    def test_retrieving_combined_balance_in_public_estate(self, mocked_nomis):
        mocked_nomis.get_account_balances.return_value = {'cash': 3000, 'spends': 550, 'savings': 12000}

        response = self.make_api_call(self.prisoner_location_public, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertDictEqual(response_data, {'combined_account_balance': 3000 + 550 + 12000})

    @mock.patch('prison.serializers.nomis')
    def test_retrieving_combined_balance_from_prison_without_nomis_no_prisoner_balance(self, mocked_nomis):
        mocked_nomis.get_account_balances.return_value = {'cash': 1000, 'spends': 550, 'savings': 12000}

        response = self.make_api_call(self.prisoner_location_private, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertDictEqual(response_data, {'combined_account_balance': 0})
        mocked_nomis.get_account_balances.assert_not_called()

    @mock.patch('prison.serializers.nomis')
    def test_retrieving_combined_balance_from_prison_without_nomis_with_prisoner_balance(self, mocked_nomis):
        mocked_nomis.get_account_balances.return_value = {'cash': 1000, 'spends': 550, 'savings': 12000}
        PrisonerBalance.objects.create(
            prisoner_number=self.prisoner_location_private.prisoner_number,
            prison=self.prisoner_location_private.prison,
            amount=80000,
        )

        response = self.make_api_call(self.prisoner_location_private, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertDictEqual(response_data, {'combined_account_balance': 80000})
        mocked_nomis.get_account_balances.assert_not_called()

    @mock.patch('prison.serializers.nomis')
    def test_retrieving_combined_balance_from_prison_without_nomis_with_prisoner_balance_in_other_prison(
        self, mocked_nomis
    ):
        mocked_nomis.get_account_balances.return_value = {'cash': 1000, 'spends': 550, 'savings': 12000}
        PrisonerBalance.objects.create(
            prisoner_number=self.prisoner_location_private.prisoner_number,
            prison=self.prisoner_location_public.prison,
            amount=70000,
        )

        response = self.make_api_call(self.prisoner_location_private, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertDictEqual(response_data, {'combined_account_balance': 0})
        mocked_nomis.get_account_balances.assert_not_called()

    @mock.patch('prison.serializers.nomis')
    def test_nomis_error_propagates(self, mocked_nomis):
        mocked_nomis.get_account_balances.side_effect = requests.HTTPError('403 Client Error: FORBIDDEN')

        with silence_logger():
            response = self.make_api_call(self.prisoner_location_public, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(b'Cannot lookup NOMIS balances', response.content)

    @mock.patch('prison.serializers.nomis')
    def test_nomis_response_with_missing_accounts(self, mocked_nomis):
        mocked_nomis.get_account_balances.return_value = {'cash': 0}

        with silence_logger():
            response = self.make_api_call(self.prisoner_location_public, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(b'malformed', response.content)

    @mock.patch('prison.serializers.nomis')
    def test_nomis_response_with_unexpected_account_values(self, mocked_nomis):
        mocked_nomis.get_account_balances.return_value = {'cash': 1000, 'spends': 550, 'savings': None}

        with silence_logger():
            response = self.make_api_call(self.prisoner_location_public, self.send_money_user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(b'malformed', response.content)

    @override_settings(
        HMPPS_CLIENT_SECRET='EXAMPLE',
        HMPPS_AUTH_BASE_URL='https://sign-in-dev.hmpps.local/auth/',
        HMPPS_PRISON_API_BASE_URL='https://api-dev.prison.local/',
        HMPPS_OFFENDER_SEARCH_BASE_URL='https://prisoner-search-dev.prison.local/',
    )
    @mock.patch('mtp_api.apps.prison.serializers.nomis.connector', Connector())
    def test_prisoner_location_mismatch_prisoner_found(self, *args):
        # We need more than one public prison!
        Prison.objects.update(private_estate=False, use_nomis_for_balances=True)
        existing_prison = self.prisoner_location_public.prison
        new_prison = Prison.objects.filter(
            private_estate=False
        ).exclude(
            nomis_id=self.prisoner_location_public.prison.nomis_id,
        ).first()

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f'{settings.HMPPS_AUTH_BASE_URL}oauth/token',
                json={
                    'access_token': 'amanaccesstoken',
                    'expires_in': 3600
                }
            )
            rsps.add(
                responses.GET,
                f'{settings.HMPPS_PRISON_API_BASE_URL}api/v1/prison/{self.prisoner_location_public.prison.nomis_id}/offenders/{self.prisoner_location_public.prisoner_number}/accounts',  # noqa: E501
                status=400,
                json={'thisshouldnot': 'matter'}
            )
            rsps.add(
                responses.GET,
                f'{settings.HMPPS_OFFENDER_SEARCH_BASE_URL}prisoner/{self.prisoner_location_public.prisoner_number}',
                json={
                    'prisonerNumber': self.prisoner_location_public.prisoner_number,
                    'prisonId': new_prison.nomis_id,
                    'prisonName': new_prison.name,
                }
            )
            rsps.add(
                responses.GET,
                f'{settings.HMPPS_PRISON_API_BASE_URL}api/v1/prison/{new_prison.nomis_id}/offenders/{self.prisoner_location_public.prisoner_number}/accounts',  # noqa: E501
                status=200,
                json={
                    'cash': 1000, 'spends': 550, 'savings': 12000
                }
            )
            response = self.make_api_call(self.prisoner_location_public, self.send_money_user)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('combined_account_balance', response.json().keys())

        self.prisoner_location_public.refresh_from_db()
        self.assertEqual(self.prisoner_location_public.prison, existing_prison)

    @override_settings(
        HMPPS_CLIENT_SECRET='EXAMPLE',
        HMPPS_AUTH_BASE_URL='https://sign-in-dev.hmpps.local/auth/',
        HMPPS_PRISON_API_BASE_URL='https://api-dev.prison.local/',
        HMPPS_OFFENDER_SEARCH_BASE_URL='https://prisoner-search-dev.prison.local/',
    )
    @mock.patch('mtp_api.apps.prison.serializers.nomis.connector', Connector())
    def test_prisoner_location_mismatch_no_prisoner_found(self, *args):
        initial_prison = self.prisoner_location_public.prison

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f'{settings.HMPPS_AUTH_BASE_URL}oauth/token',
                json={
                    'access_token': 'amanaccesstoken',
                    'expires_in': 3600
                }
            )
            rsps.add(
                responses.GET,
                f'{settings.HMPPS_PRISON_API_BASE_URL}api/v1/prison/{self.prisoner_location_public.prison.nomis_id}/offenders/{self.prisoner_location_public.prisoner_number}/accounts',  # noqa: E501
                status=400,
                json={'thisshouldnot': 'matter'}
            )
            rsps.add(
                responses.GET,
                f'{settings.HMPPS_OFFENDER_SEARCH_BASE_URL}prisoner/{self.prisoner_location_public.prisoner_number}',
                status=404,
            )
            response = self.make_api_call(self.prisoner_location_public, self.send_money_user)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            f'Could not find location for prisoner_number {self.prisoner_location_public.prisoner_number} in NOMIS',
            response.json()
        )

        self.prisoner_location_public.refresh_from_db()
        self.assertEqual(self.prisoner_location_public.prison, initial_prison)

    @parameterized.expand(
        [(code,) for code in TOLERATED_NOMIS_ERROR_CODES]
    )
    @mock.patch('mtp_api.apps.prison.serializers.nomis.connector', Connector())
    @override_settings(
        HMPPS_CLIENT_SECRET='EXAMPLE',
        HMPPS_AUTH_BASE_URL='https://sign-in-dev.hmpps.local/auth/',
        HMPPS_PRISON_API_BASE_URL='https://api-dev.prison.local/',
    )
    def test_nomis_outage(self, status_code, *args):
        expected_response = {
            'combined_account_balance': 0
        }
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.POST,
                f'{settings.HMPPS_AUTH_BASE_URL}oauth/token',
                json={
                    'access_token': 'amanaccesstoken',
                    'expires_in': 3600
                }
            )
            rsps.add(
                responses.GET,
                f'{settings.HMPPS_PRISON_API_BASE_URL}api/v1/prison/{self.prisoner_location_public.prison.nomis_id}/offenders/{self.prisoner_location_public.prisoner_number}/accounts',  # noqa: E501
                status=status_code,
            )
            response = self.make_api_call(self.prisoner_location_public, self.send_money_user)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), expected_response)


class PrisonViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        test_users = make_test_users(clerks_per_prison=2)
        prison_clerks = test_users['prison_clerks']
        bank_admins = test_users['bank_admins']
        send_money_users = test_users['send_money_users']
        security_staff = test_users['security_staff']
        self.users = prison_clerks[0], bank_admins[0], send_money_users[0], security_staff[0]
        self.send_money_user = send_money_users[0]
        load_random_prisoner_locations(number_of_prisoners=2 * Prison.objects.count())

    def test_list_prisons(self):
        url = reverse('prison-list')
        prison_set = set(Prison.objects.values_list('name', flat=True))
        self.assertTrue(prison_set)
        for user in self.users:
            response = self.client.get(url, HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                                       format='json')
            self.assertSetEqual(set(prison['name'] for prison in response.data['results']), prison_set)

    def test_exclude_empty_prisons(self):
        url = reverse('prison-list')
        empty_prison = baker.make(Prison, name='Empty')
        response = self.client.get(url + '?exclude_empty_prisons=True',
                                   HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.send_money_user),
                                   format='json')
        self.assertEqual(response.data['count'], Prison.objects.count() - 1)
        self.assertNotIn(bytes(empty_prison.nomis_id, encoding='utf-8'), response.content)

    def test_exclude_prisons_with_only_inactive_locations(self):
        url = reverse('prison-list')
        PrisonerLocation.objects.filter(prison='INP').update(active=False)
        response = self.client.get(url + '?exclude_empty_prisons=True',
                                   HTTP_AUTHORIZATION=self.get_http_authorization_for_user(self.send_money_user),
                                   format='json')
        self.assertEqual(response.data['count'], 1)
        self.assertNotIn(bytes('INP', encoding='utf-8'), response.content)


class PrisonPopulationViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        self.prison_clerks = make_test_users()['prison_clerks']

    @property
    def url(self):
        return reverse('prison_population-list')

    def test_list_prison_categories(self):
        user = self.prison_clerks[0]
        response = self.client.get(
            self.url,
            format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
        )

        self.assertEqual(len(Population.objects.all()), response.data['count'])
        for prison_category in response.data['results']:
            self.assertTrue(prison_category['name'] in Population.objects.all().values_list('name', flat=True))


class PrisonCategoryViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        self.prison_clerks = make_test_users()['prison_clerks']

    @property
    def url(self):
        return reverse('prison_category-list')

    def test_list_prison_categories(self):
        user = self.prison_clerks[0]
        response = self.client.get(
            self.url,
            format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
        )

        self.assertEqual(len(Category.objects.all()), response.data['count'])
        for prison_category in response.data['results']:
            self.assertTrue(prison_category['name'] in Category.objects.all().values_list('name', flat=True))


class PrisonerCreditNoticeEmailViewTestCase(AuthTestCaseMixin, APITestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        test_users = make_test_users(clerks_per_prison=1, num_security_fiu_users=0)
        self.prison_clerks = test_users.pop('prison_clerks')

        test_admin_users = make_test_user_admins()
        self.cashbook_uas = test_admin_users.pop('prison_clerk_uas')

        self.other_users = (
            list(itertools.chain.from_iterable(test_users.values())) +
            list(itertools.chain.from_iterable(test_admin_users.values()))
        )

        self.prisons = Prison.objects.all()
        for prison in self.prisons:
            baker.make(PrisonerCreditNoticeEmail, prison=prison)

    @property
    def list_url(self):
        return reverse('prisoner_credit_notice_email-list')

    @classmethod
    def patch_url(cls, prison):
        return reverse('prisoner_credit_notice_email-detail', kwargs={'prison': prison})

    def test_cashbook_uas_can_list_emails_in_own_prison(self):
        for user in self.cashbook_uas:
            user_prison_ids = set(PrisonUserMapping.objects.get_prison_set_for_user(user).values_list(
                'nomis_id', flat=True
            ))
            response = self.client.get(
                self.list_url, format='json',
                HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertIsInstance(response.data, list)
            response_prison_ids = set(credit_notice_email['prison'] for credit_notice_email in response.data)
            self.assertSetEqual(response_prison_ids, user_prison_ids)

    def test_cashbook_uas_can_change_emails_in_own_prison(self):
        for user in self.cashbook_uas:
            user_prison_ids = set(PrisonUserMapping.objects.get_prison_set_for_user(user).values_list(
                'nomis_id', flat=True
            ))
            for prison_id in user_prison_ids:
                response = self.client.patch(
                    self.patch_url(prison_id), format='json',
                    data={'email': 'change-allowed@mtp.local'},
                    HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                )
                # able to change email for own prison
                self.assertEqual(response.status_code, status.HTTP_200_OK)

            other_prison_ids = set(Prison.objects.exclude(nomis_id__in=user_prison_ids).values_list(
                'nomis_id', flat=True
            ))
            for prison_id in other_prison_ids:
                with silence_logger('django.request'):
                    response = self.client.patch(
                        self.patch_url(prison_id), format='json',
                        data={'email': 'change-NOT-allowed@mtp.local'},
                        HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                    )
                # unable to change email for other prison
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        # ensure for no disallowed patches
        self.assertFalse(PrisonerCreditNoticeEmail.objects.filter(email='change-NOT-allowed@mtp.local').exists())

    def test_cashbook_uas_can_create_emails_in_own_prison(self):
        for user in self.cashbook_uas:
            PrisonerCreditNoticeEmail.objects.all().delete()

            user_prison_ids = set(PrisonUserMapping.objects.get_prison_set_for_user(user).values_list(
                'nomis_id', flat=True
            ))
            for prison_id in user_prison_ids:
                response = self.client.post(
                    self.list_url, format='json',
                    data={'email': 'create-allowed@mtp.local', 'prison': prison_id},
                    HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                )
                # able to create email for own prison
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)

            other_prison_ids = set(Prison.objects.exclude(nomis_id__in=user_prison_ids).values_list(
                'nomis_id', flat=True
            ))
            for prison_id in other_prison_ids:
                with silence_logger('django.request'):
                    response = self.client.post(
                        self.list_url, format='json',
                        data={'email': 'create-NOT-allowed@mtp.local', 'prison': prison_id},
                        HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                    )
                # unable to create email for other prison
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

            # ensure no disallowed posts
            self.assertFalse(PrisonerCreditNoticeEmail.objects.filter(email='create-NOT-allowed@mtp.local').exists())

    def assertListAndChangeFails(self, user):  # noqa: N802
        with silence_logger('django.request'):
            response = self.client.get(
                self.list_url, format='json',
                HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
            )
        # cannot list emails for any prisons
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertNotIsInstance(response.data, list)

        for prison in self.prisons:
            with silence_logger('django.request'):
                response = self.client.patch(
                    self.patch_url(prison.nomis_id), format='json',
                    data={'email': 'will-not-exist@mtp.local'},
                    HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                )
            # cannot patch emails for any prisons
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertNotIsInstance(response.data, list)
            self.assertIn(b'You do not have permission to perform this action', response.content)

        # ensure for no disallowed patches
        self.assertFalse(PrisonerCreditNoticeEmail.objects.filter(email='will-not-exist@mtp.local').exists())

        # clear all emails so creation is possible
        PrisonerCreditNoticeEmail.objects.all().delete()

        for prison in self.prisons:
            with silence_logger('django.request'):
                response = self.client.post(
                    self.list_url, format='json',
                    data={'email': 'will-not-exist@mtp.local', 'prison': prison.nomis_id},
                    HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
                )
            # cannot post emails for any prisons
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertNotIsInstance(response.data, list)
            self.assertIn(b'You do not have permission to perform this action', response.content)

        # ensure for no disallowed posts
        self.assertFalse(PrisonerCreditNoticeEmail.objects.filter(email='will-not-exist@mtp.local').exists())

    def test_prison_clerks_cannot_list_or_change_emails(self):
        # these users are not UserAdmins
        for user in self.prison_clerks:
            self.assertListAndChangeFails(user)

    def test_other_users_cannot_list_or_change_emails(self):
        # these users do not have cashbook application client permissions
        for user in self.other_users:
            self.assertListAndChangeFails(user)
