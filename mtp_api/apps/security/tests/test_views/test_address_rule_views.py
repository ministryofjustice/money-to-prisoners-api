import random

from django.contrib.admin.models import LogEntry
from django.urls import reverse
from rest_framework import status as http_status
from rest_framework.test import APITestCase

from core.tests.utils import make_test_users
from mtp_auth.tests.utils import AuthTestCaseMixin
from prison.models import Prison
from security.models import AddressRule


class AddressRuleViewTestCase(APITestCase, AuthTestCaseMixin):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def setUp(self):
        super().setUp()
        test_users = make_test_users(clerks_per_prison=0)
        # authorised
        self.fiu_user = random.choice(test_users['security_fiu_users'])
        # not authorised
        self.security_user = random.choice([
            user
            for user in test_users['security_staff']
            if 'fiu' not in user.username
        ])
        self.prison = Prison.objects.first()
        self.rule = AddressRule.objects.create(
            name='PO boxes', prison=self.prison, pattern='^po box', active=True,
        )

    def request(self, method, url, user, data=None):
        return getattr(self.client, method)(
            url, data=data, format='json',
            HTTP_AUTHORIZATION=self.get_http_authorization_for_user(user),
        )

    @property
    def list_url(self):
        return reverse('security-address-rule-list')

    @property
    def detail_url(self):
        return reverse('security-address-rule-detail', args=(self.rule.pk,))

    def test_fiu_can_list(self):
        response = self.request('get', self.list_url, self.fiu_user)
        self.assertEqual(response.status_code, http_status.HTTP_200_OK)
        self.assertEqual(response.json()['results'], [{
            'id': self.rule.pk,
            'name': 'PO boxes',
            'prison': self.prison.pk,
            'prison_name': self.prison.name,
            'active': True,
        }])

    def test_fiu_can_turn_off_and_on(self):
        for active, message in ((False, 'Turned off address rule'), (True, 'Turned on address rule')):
            with self.subTest(active=active):
                LogEntry.objects.all().delete()
                response = self.request('patch', self.detail_url, self.fiu_user, {'active': active})
                self.assertEqual(response.status_code, http_status.HTTP_200_OK)
                self.assertEqual(response.json()['active'], active)
                self.rule.refresh_from_db()
                self.assertEqual(self.rule.active, active)
                log_entry = LogEntry.objects.get()
                self.assertEqual(log_entry.user, self.fiu_user)
                self.assertEqual(log_entry.get_edited_object(), self.rule)
                self.assertEqual(log_entry.change_message, message)

    def test_nothing_is_logged_if_already_in_that_state(self):
        for data in ({'active': True}, {}):
            with self.subTest(data=data):
                response = self.request('patch', self.detail_url, self.fiu_user, data)
                self.assertEqual(response.status_code, http_status.HTTP_200_OK)
                self.assertTrue(response.json()['active'])
        self.assertFalse(LogEntry.objects.exists())

    def test_fiu_cannot_change_other_details(self):
        response = self.request('patch', self.detail_url, self.fiu_user, {'name': 'Changed', 'pattern': '.'})
        self.assertEqual(response.status_code, http_status.HTTP_200_OK)
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.name, 'PO boxes')
        self.assertEqual(self.rule.pattern, '^po box')

    def test_fiu_cannot_create_or_delete(self):
        for method, url in (('post', self.list_url), ('delete', self.detail_url)):
            with self.subTest(method=method):
                response = self.request(method, url, self.fiu_user, {'name': 'New'})
                self.assertEqual(response.status_code, http_status.HTTP_403_FORBIDDEN)
        self.assertEqual(AddressRule.objects.count(), 1)

    def test_other_security_staff_have_no_access(self):
        response = self.request('get', self.list_url, self.security_user)
        self.assertEqual(response.status_code, http_status.HTTP_403_FORBIDDEN)
        response = self.request('patch', self.detail_url, self.security_user, {'active': False})
        self.assertEqual(response.status_code, http_status.HTTP_403_FORBIDDEN)
        self.rule.refresh_from_db()
        self.assertTrue(self.rule.active)
