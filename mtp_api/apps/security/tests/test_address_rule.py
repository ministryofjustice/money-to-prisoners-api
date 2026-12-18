from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from prison.models import Prison
from security.models import AddressRule

User = get_user_model()


class AddressRuleTestCase(TestCase):
    fixtures = ['initial_types.json', 'test_prisons.json']

    def setUp(self):
        super().setUp()
        self.prison, self.other_prison = Prison.objects.order_by('pk')[:2]
        self.rule = AddressRule.objects.create(
            name='PO boxes', prison=self.prison, active=True,
            pattern=r'^po box\M', excluded_pattern=r'\mlondon\M',
        )

    def assertMatches(self, address_line, expected, prison=None):  # noqa: N802
        matches = AddressRule.objects.get_active_matches((prison or self.prison).pk, address_line)
        self.assertEqual([rule.name for rule in matches], expected)

    def test_matches_ignoring_case_and_extra_spaces(self):
        self.assertMatches('PO Box 12', ['PO boxes'])
        self.assertMatches('  po  box\t12 ', ['PO boxes'])

    def test_does_not_match_other_addresses(self):
        self.assertMatches('PO Box 12', ['PO boxes'])
        for address_line in ('12 Post Street', 'The PO Box 12', '', '   ', None):
            with self.subTest(address_line=address_line):
                self.assertMatches(address_line, [])

    def test_leaves_out_excluded_addresses(self):
        self.assertMatches('PO Box 12 London', [])

    def test_excluded_pattern_is_optional(self):
        self.rule.excluded_pattern = ''
        self.rule.save()
        self.assertMatches('PO Box 12 London', ['PO boxes'])

    def test_only_applies_to_chosen_prison(self):
        self.assertMatches('PO Box 12', [], prison=self.other_prison)

    def test_does_not_apply_when_turned_off(self):
        self.rule.active = False
        self.rule.save()
        self.assertMatches('PO Box 12', [])

    def test_turned_off_by_default(self):
        self.assertFalse(AddressRule().active)

    def test_patterns_must_be_valid(self):
        for field in ('pattern', 'excluded_pattern'):
            for value in ('(', 'a\x00', 'po box|', '.*'):
                with self.subTest(field=field, value=value):
                    rule = AddressRule(**{'name': 'Invalid', 'prison': self.prison, 'pattern': 'a', field: value})
                    with self.assertRaises(ValidationError) as e:
                        rule.full_clean()
                    self.assertEqual(list(e.exception.message_dict), [field])
                    with self.assertRaises(ValidationError):
                        rule.save()
        self.rule.full_clean()

    def test_only_superusers_can_use_admin_site(self):
        user = User.objects.create_user('fiu', is_staff=True)
        user.user_permissions.set(Permission.objects.filter(content_type__model='addressrule'))
        change_url = reverse('admin:security_addressrule_change', args=(self.rule.pk,))
        add_url = reverse('admin:security_addressrule_add')
        delete_url = reverse('admin:security_addressrule_delete', args=(self.rule.pk,))
        new_rule = {'name': 'New', 'prison': self.prison.pk, 'pattern': '^a'}

        self.client.force_login(user)
        for url in (change_url, add_url, delete_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(add_url, data=new_rule).status_code, 403)
        self.assertEqual(self.client.post(delete_url, data={'post': 'yes'}).status_code, 403)
        self.assertEqual([rule.name for rule in AddressRule.objects.all()], ['PO boxes'])

        user.is_superuser = True
        user.save()
        for url in (change_url, add_url, delete_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(add_url, data=new_rule).status_code, 302)
        self.assertEqual(self.client.post(delete_url, data={'post': 'yes'}).status_code, 302)
        self.assertEqual([rule.name for rule in AddressRule.objects.all()], ['New'])
