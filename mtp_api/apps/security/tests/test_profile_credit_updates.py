from django.test import TestCase
from model_bakery import baker

from credit.models import Credit
from prison.models import Prison
from transaction.models import Transaction


class CreditProfileUpdateTestCase(TestCase):
    fixtures = ['initial_types.json', 'test_prisons.json']

    def test_attaching_profiles_preserves_concurrent_updates_to_the_credit(self):
        credit = Credit.objects.create(
            prison=Prison.objects.first(), prisoner_number='A1234BC', prisoner_name='Example Prisoner', amount=5200,
        )
        baker.make(
            Transaction, credit=credit, sender_name='Example Sender',
            sender_sort_code='123456', sender_account_number='12345678',
        )
        snapshot = Credit.objects.get(pk=credit.pk)
        Credit.objects.filter(pk=credit.pk).update(reviewed=True)

        snapshot.attach_profiles()

        credit.refresh_from_db()
        self.assertIsNotNone(credit.prisoner_profile_id)
        self.assertIsNotNone(credit.sender_profile_id)
        self.assertTrue(credit.reviewed)
