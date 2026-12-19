from django.test import TestCase

from security.models import BankAccount, SenderProfile


class AnonymousSenderTestCase(TestCase):
    def make_bank_transfer_sender(self):
        sender_profile = SenderProfile.objects.create()
        sender_profile.bank_transfer_details.create(
            sender_name='Mary Smith',
            sender_bank_account=BankAccount.objects.create(sort_code='112233', account_number='12345678'),
        )
        return sender_profile

    def make_debit_card_sender(self, card_number_last_digits='1234'):
        sender_profile = SenderProfile.objects.create()
        sender_profile.debit_card_details.create(
            card_number_last_digits=card_number_last_digits, card_expiry_date='10/30', postcode='SW1H9AJ',
        )
        return sender_profile

    def test_ignores_senders_with_details(self):
        self.make_bank_transfer_sender()
        self.make_debit_card_sender()
        with self.assertRaises(SenderProfile.DoesNotExist):
            SenderProfile.objects.get_anonymous_sender()

        anonymous_sender = SenderProfile.objects.create()
        self.make_debit_card_sender(card_number_last_digits='5678')
        self.assertEqual(SenderProfile.objects.get_anonymous_sender(), anonymous_sender)

    def test_uses_oldest_when_several_match(self):
        """
        There should only be one, but finding out would mean reading every sender profile
        """
        anonymous_sender = SenderProfile.objects.create()
        SenderProfile.objects.create()
        self.assertEqual(SenderProfile.objects.get_anonymous_sender(), anonymous_sender)

    def test_created_only_when_missing(self):
        self.make_debit_card_sender()
        anonymous_sender = SenderProfile.objects.get_or_create_anonymous_sender()
        self.assertEqual(SenderProfile.objects.get_or_create_anonymous_sender(), anonymous_sender)
        self.assertEqual(SenderProfile.objects.count(), 2)
