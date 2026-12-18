import datetime
import io
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone
from model_bakery import baker
import openpyxl
from openpyxl.utils import coordinate_to_tuple

from core.tests.utils import make_test_users, FLAKY_TEST_WARNING
from credit.constants import CreditResolution
from credit.models import Credit
from disbursement.models import Disbursement
from disbursement.tests.utils import generate_disbursements
from notification.constants import EmailFrequency
from notification.management.commands.send_notification_emails import (
    EMAILS_STARTED_FLAG,
    get_events, group_events, summarise_group,
)
from notification.models import Event, EmailNotificationPreferences
from notification.rules import RULES
from notification.tests.utils import make_sender, make_prisoner, make_csfreq_credits
from payment.constants import PaymentStatus
from payment.models import Payment
from payment.tests.utils import generate_payments
from prison.models import PrisonerLocation
from prison.tests.utils import load_random_prisoner_locations
from security.models import PrisonerProfile, SenderProfile, DebitCardSenderDetails


def make_local_datetime(year, month, day, hour=0, minute=0):
    return timezone.make_aware(datetime.datetime(year, month, day, hour, minute))


def send_notification_emails_on_a_later_day(days_later=1):
    """
    The daily email reports the notifications recorded on the day before it runs,
    so tests that have just recorded some need to run it as if on the next day
    """
    # NB: go by the UK date; adding 24 hours to the clock lands on the wrong day when the clocks change
    later_day = timezone.localdate() + datetime.timedelta(days=days_later)
    later = make_local_datetime(later_day.year, later_day.month, later_day.day, hour=5, minute=15)
    with mock.patch('django.utils.timezone.now', return_value=later):
        call_command('send_notification_emails')


class NotificationBaseTestCase(TestCase):
    fixtures = ['initial_types.json', 'test_prisons.json', 'initial_groups.json']

    def create_profiles_but_unlink_objects(self):
        call_command('update_security_profiles')
        Credit.objects.update(
            is_counted_in_sender_profile_total=False,
            is_counted_in_prisoner_profile_total=False
        )
        Disbursement.objects.update(recipient_profile=None, prisoner_profile=None)
        # NB: profiles will have incorrect counts and totals


@mock.patch('notification.management.commands.send_notification_emails.send_email')
class SendNotificationEmailsTestCase(NotificationBaseTestCase):
    def setUp(self):
        super().setUp()
        test_users = make_test_users()
        self.security_staff = test_users['security_staff']
        load_random_prisoner_locations()
        generate_payments(
            payment_batch=20, days_of_history=2,
            overrides={'status': PaymentStatus.taken.value, 'credited': True}
        )
        generate_disbursements(disbursement_batch=20, days_of_history=1)

    def test_does_not_send_email_notifications_for_no_events(self, mock_send_email):
        user = self.security_staff[0]
        user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        call_command('send_notification_emails')

        self.assertFalse(Event.objects.exists())
        mock_send_email.assert_not_called()
        self.assertIsNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_does_not_send_email_notifications_for_no_monitoring(self, mock_send_email):
        user = self.security_staff[0]
        user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        call_command('update_security_profiles')
        call_command('send_notification_emails')

        self.assertFalse(Event.objects.exists())
        mock_send_email.assert_not_called()
        self.assertIsNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_sends_first_email_not_monitoring(self, mock_send_email):
        user = self.security_staff[0]
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        call_command('update_security_profiles')
        call_command('send_notification_emails')

        self.assertEqual(len(mock_send_email.call_args_list), 1)
        send_email_kwargs = mock_send_email.call_args_list[0].kwargs
        self.assertEqual(send_email_kwargs['template_name'], 'api-intel-notification-not-monitoring')
        self.assertTrue(user.flags.filter(name=EMAILS_STARTED_FLAG).exists())
        self.assertIsNotNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_sends_first_email_with_events(self, mock_send_email):
        user = self.security_staff[0]
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        self.create_profiles_but_unlink_objects()
        for profile in PrisonerProfile.objects.all():
            profile.monitoring_users.add(user)
        call_command('update_security_profiles')

        # nothing is reported on the day it is recorded
        call_command('send_notification_emails')
        mock_send_email.assert_not_called()

        send_notification_emails_on_a_later_day()

        self.assertEqual(len(mock_send_email.call_args_list), 1)
        send_email_kwargs = mock_send_email.call_args_list[0].kwargs
        self.assertEqual(send_email_kwargs['template_name'], 'api-intel-notification-first')
        self.assertTrue(user.flags.filter(name=EMAILS_STARTED_FLAG).exists())
        transaction_count = Event.objects.filter(user=user).count()
        self.assertTrue(transaction_count)
        self.assertEqual(send_email_kwargs['personalisation']['count'], transaction_count)
        self.assertIsNotNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_sends_subsequent_email_with_events(self, mock_send_email):
        user = self.security_staff[0]
        user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        self.create_profiles_but_unlink_objects()
        for profile in DebitCardSenderDetails.objects.all():
            profile.monitoring_users.add(user)
        call_command('update_security_profiles')
        send_notification_emails_on_a_later_day()

        self.assertEqual(len(mock_send_email.call_args_list), 1)
        send_email_kwargs = mock_send_email.call_args_list[0].kwargs
        self.assertEqual(send_email_kwargs['template_name'], 'api-intel-notification-daily')
        self.assertTrue(user.flags.filter(name=EMAILS_STARTED_FLAG).exists())
        transaction_count = Event.objects.filter(user=user).count()
        self.assertTrue(transaction_count)
        self.assertEqual(send_email_kwargs['personalisation']['count'], transaction_count)
        self.assertIsNotNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_does_not_send_email_with_events_to_disabled_user(self, mock_send_email):
        user = self.security_staff[0]
        user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        self.create_profiles_but_unlink_objects()
        for profile in DebitCardSenderDetails.objects.all():
            profile.monitoring_users.add(user)
        user.is_active = False
        user.save()
        call_command('update_security_profiles')
        send_notification_emails_on_a_later_day()

        # events are still created for disabled users who monitor profiles; only the email is withheld
        self.assertTrue(Event.objects.filter(user=user).exists())
        mock_send_email.assert_not_called()
        self.assertIsNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_does_not_send_first_email_to_disabled_user(self, mock_send_email):
        user = self.security_staff[0]
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        user.is_active = False
        user.save()
        call_command('update_security_profiles')
        call_command('send_notification_emails')

        mock_send_email.assert_not_called()
        self.assertFalse(user.flags.filter(name=EMAILS_STARTED_FLAG).exists())
        self.assertIsNone(EmailNotificationPreferences.objects.get(user=user).last_sent_at)

    def test_profile_grouping(self, mock_send_email):
        user = self.security_staff[0]
        call_command('update_security_profiles')
        for profile in PrisonerProfile.objects.all():
            profile.monitoring_users.add(user)
        for profile in DebitCardSenderDetails.objects.all():
            profile.monitoring_users.add(user)

        # notifications are found by when they are recorded (today), not by when the money was received (last week)
        period_start = timezone.make_aware(datetime.datetime.combine(timezone.localdate(), datetime.time.min))
        period_end = period_start + datetime.timedelta(days=1)
        received_at = period_start - datetime.timedelta(days=7)
        events = get_events(period_start, period_end)
        self.assertFalse(events.exists())

        prisoner_profile_1, prisoner_profile_2 = PrisonerProfile.objects.all()[:2]
        sender_profile_1, sender_profile_2 = SenderProfile.objects.filter(debit_card_details__isnull=False)[:2]
        debit_card_1 = sender_profile_1.debit_card_details.first()
        debit_card_2 = sender_profile_2.debit_card_details.first()
        credit = baker.make(
            Credit,
            received_at=received_at, amount=100,
            prisoner_number=prisoner_profile_1.prisoner_number, prisoner_name=prisoner_profile_1.prisoner_name,
            prison=PrisonerLocation.objects.get(prisoner_number=prisoner_profile_1.prisoner_number).prison,
            resolution=CreditResolution.credited, reconciled=True, private_estate_batch=None,
            prisoner_profile=prisoner_profile_1, sender_profile=sender_profile_1,
            is_counted_in_prisoner_profile_total=False,
            is_counted_in_sender_profile_total=False
        )
        baker.make(
            Payment,
            credit=credit,
            card_number_last_digits=debit_card_1.card_number_last_digits,
            card_expiry_date=debit_card_1.card_expiry_date,
            billing_address=debit_card_1.billing_addresses.first(),
        )
        credit = baker.make(
            Credit,
            received_at=received_at, amount=200,
            prisoner_number=prisoner_profile_2.prisoner_number, prisoner_name=prisoner_profile_2.prisoner_name,
            prison=PrisonerLocation.objects.get(prisoner_number=prisoner_profile_2.prisoner_number).prison,
            resolution=CreditResolution.credited, reconciled=True, private_estate_batch=None,
            prisoner_profile=prisoner_profile_2, sender_profile=sender_profile_2,
            is_counted_in_prisoner_profile_total=False,
            is_counted_in_sender_profile_total=False
        )
        baker.make(
            Payment,
            credit=credit,
            card_number_last_digits=debit_card_2.card_number_last_digits,
            card_expiry_date=debit_card_2.card_expiry_date,
            billing_address=debit_card_2.billing_addresses.first(),
        )

        call_command('update_security_profiles')

        events = get_events(period_start, period_end)
        event_group = summarise_group(group_events(events, user))
        self.assertEqual(event_group['transaction_count'], 4)
        self.assertEqual(len(event_group['senders']), 2)
        self.assertEqual(len(event_group['prisoners']), 2)

        mock_send_email.assert_not_called()

    def test_does_not_send_email_if_already_sent_today(self, mock_send_email):
        today_date = timezone.localdate()
        tomorrow_date = today_date + datetime.timedelta(days=1)

        user = self.security_staff[0]
        user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        self.create_profiles_but_unlink_objects()
        for profile in DebitCardSenderDetails.objects.all():
            profile.monitoring_users.add(user)
        call_command('update_security_profiles')
        self.assertTrue(Event.objects.filter(user=user).exists())

        send_notification_emails_on_a_later_day()
        self.assertEqual(len(mock_send_email.call_args_list), 1)
        self.assertEqual(EmailNotificationPreferences.objects.get(user=user).last_sent_at, tomorrow_date)

        send_notification_emails_on_a_later_day()
        self.assertEqual(len(mock_send_email.call_args_list), 1)

    def test_does_not_report_notifications_twice(self, mock_send_email):
        user = self.security_staff[0]
        user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences(user=user, frequency=EmailFrequency.daily).save()
        self.create_profiles_but_unlink_objects()
        for profile in DebitCardSenderDetails.objects.all():
            profile.monitoring_users.add(user)
        call_command('update_security_profiles')

        send_notification_emails_on_a_later_day(days_later=1)
        self.assertEqual(len(mock_send_email.call_args_list), 1)

        # nothing new has been recorded since
        send_notification_emails_on_a_later_day(days_later=2)
        self.assertEqual(len(mock_send_email.call_args_list), 1)


@mock.patch('notification.management.commands.send_notification_emails.send_email')
class SendNotificationEmailsTimingTestCase(NotificationBaseTestCase):
    """
    A prison usually credits a payment the day after it was received and its notification is only recorded then.
    The daily email therefore has to go by when notifications were recorded:
    going by the date of the payment, the email for that date has always been sent already.
    """

    def setUp(self):
        super().setUp()
        self.user = make_test_users()['security_staff'][0]
        self.user.flags.create(name=EMAILS_STARTED_FLAG)
        EmailNotificationPreferences.objects.create(user=self.user, frequency=EmailFrequency.daily)
        self.prisoner_profile = make_prisoner()
        self.prisoner_profile.monitoring_users.add(self.user)
        self.sender_profile = make_sender()

    def receive_credit(self, received_at):
        debit_card = self.sender_profile.debit_card_details.first()
        credit = baker.make(
            Credit,
            received_at=received_at, amount=2000,
            prisoner_number=self.prisoner_profile.prisoner_number,
            prisoner_name=self.prisoner_profile.prisoner_name,
            prison=self.prisoner_profile.current_prison,
            resolution=CreditResolution.pending, reconciled=False, private_estate_batch=None,
            prisoner_profile=self.prisoner_profile, sender_profile=self.sender_profile,
            is_counted_in_prisoner_profile_total=False,
            is_counted_in_sender_profile_total=False,
        )
        baker.make(
            Payment,
            credit=credit, amount=credit.amount,
            card_number_last_digits=debit_card.card_number_last_digits,
            card_expiry_date=debit_card.card_expiry_date,
        )
        return credit

    def credit_to_prisoner(self, *credits, at):
        """
        The prison credits the money; security profiles, and so notifications, are brought up to date soon after
        """
        with mock.patch('django.utils.timezone.now', return_value=at):
            Credit.objects.filter(pk__in=[credit.pk for credit in credits]).update(
                resolution=CreditResolution.credited,
            )
            call_command('update_security_profiles')

    def send_emails(self, at):
        with mock.patch('django.utils.timezone.now', return_value=at):
            call_command('send_notification_emails')

    def assertCreditReportedTheMorningAfterItIsCredited(self, mock_send_email, monday):  # noqa: N802
        def at(days_later, hour, minute=0):
            day = monday + datetime.timedelta(days=days_later)
            return make_local_datetime(day.year, day.month, day.day, hour, minute)

        tuesday = monday + datetime.timedelta(days=1)
        wednesday = monday + datetime.timedelta(days=2)

        # money is received on Monday afternoon
        credit = self.receive_credit(received_at=at(0, 14))

        # Tuesday's email: the prison has not credited it yet, so there is nothing to report
        call_command('update_security_profiles')
        self.send_emails(at=at(1, 5, 15))
        self.assertFalse(Event.objects.exists())
        mock_send_email.assert_not_called()

        # the prison credits it on Tuesday morning
        self.credit_to_prisoner(credit, at=at(1, 10, 30))
        event = Event.objects.get()
        self.assertEqual(event.user, self.user)
        self.assertEqual(event.triggered_at, at(0, 14))
        self.assertEqual(event.created, at(1, 10, 30))

        # Wednesday's email reports it
        self.send_emails(at=at(2, 5, 15))
        self.assertEqual(len(mock_send_email.call_args_list), 1)
        send_email_kwargs = mock_send_email.call_args_list[0].kwargs
        self.assertEqual(send_email_kwargs['template_name'], 'api-intel-notification-daily')
        self.assertEqual(send_email_kwargs['to'], self.user.email)
        personalisation = send_email_kwargs['personalisation']
        self.assertEqual(personalisation['count'], 1)
        self.assertEqual(personalisation['date'], tuesday.strftime('%d/%m/%Y'))
        self.assertIn(self.prisoner_profile.prisoner_number, personalisation['notifications_text'])
        # NOMS Ops lists it under the day the money was received
        self.assertTrue(
            personalisation['notifications_url'].endswith(f'/security/notifications/#date-{monday.isoformat()}'),
            personalisation['notifications_url'],
        )
        self.assertEqual(EmailNotificationPreferences.objects.get(user=self.user).last_sent_at, wednesday)

        # and it is not reported again, neither that morning nor the next
        self.send_emails(at=at(2, 5, 16))
        self.send_emails(at=at(3, 5, 15))
        self.assertEqual(len(mock_send_email.call_args_list), 1)

    def test_credit_is_reported_the_morning_after_it_is_credited_in_winter_time(self, mock_send_email):
        self.assertCreditReportedTheMorningAfterItIsCredited(mock_send_email, monday=datetime.date(2026, 12, 7))

    def test_credit_is_reported_the_morning_after_it_is_credited_in_summer_time(self, mock_send_email):
        self.assertCreditReportedTheMorningAfterItIsCredited(mock_send_email, monday=datetime.date(2026, 7, 13))

    def test_goes_by_the_uk_day_in_summer_time(self, mock_send_email):
        # in British Summer Time the UK day starts at 23:00 UTC
        credit_1 = self.receive_credit(received_at=make_local_datetime(2026, 7, 13, 9))
        credit_2 = self.receive_credit(received_at=make_local_datetime(2026, 7, 13, 10))
        # recorded late on Tuesday
        self.credit_to_prisoner(credit_1, at=make_local_datetime(2026, 7, 14, 23, 30))
        # recorded early on Wednesday in the UK, which is still Tuesday in UTC
        self.credit_to_prisoner(credit_2, at=make_local_datetime(2026, 7, 15, 0, 30))
        self.assertEqual(Event.objects.count(), 2)

        self.send_emails(at=make_local_datetime(2026, 7, 15, 5, 15))
        self.assertEqual(len(mock_send_email.call_args_list), 1)
        personalisation = mock_send_email.call_args_list[0].kwargs['personalisation']
        self.assertEqual(personalisation['count'], 1)
        self.assertEqual(personalisation['date'], '14/07/2026')

        self.send_emails(at=make_local_datetime(2026, 7, 16, 5, 15))
        self.assertEqual(len(mock_send_email.call_args_list), 2)
        personalisation = mock_send_email.call_args_list[1].kwargs['personalisation']
        self.assertEqual(personalisation['count'], 1)
        self.assertEqual(personalisation['date'], '15/07/2026')

    def test_reports_credits_received_on_different_days_in_one_email(self, mock_send_email):
        # money received from Friday evening to Sunday is all credited on Monday
        weekend_credits = [
            self.receive_credit(received_at=make_local_datetime(2026, 12, 4, 20)),
            self.receive_credit(received_at=make_local_datetime(2026, 12, 5, 11)),
            self.receive_credit(received_at=make_local_datetime(2026, 12, 6, 16)),
        ]
        self.credit_to_prisoner(*weekend_credits, at=make_local_datetime(2026, 12, 7, 9))

        self.send_emails(at=make_local_datetime(2026, 12, 8, 5, 15))
        self.assertEqual(len(mock_send_email.call_args_list), 1)
        personalisation = mock_send_email.call_args_list[0].kwargs['personalisation']
        self.assertEqual(personalisation['count'], 3)
        self.assertEqual(personalisation['date'], '07/12/2026')
        # the link opens NOMS Ops at the most recent of the days the money was received
        self.assertTrue(
            personalisation['notifications_url'].endswith('/security/notifications/#date-2026-12-06'),
            personalisation['notifications_url'],
        )

    def test_does_not_report_notifications_with_no_recorded_time(self, mock_send_email):
        # notifications from before recorded times were kept must not all be reported as new
        credit = self.receive_credit(received_at=make_local_datetime(2026, 12, 7, 14))
        self.credit_to_prisoner(credit, at=make_local_datetime(2026, 12, 8, 10, 30))
        self.assertEqual(Event.objects.update(created=None), 1)

        self.send_emails(at=make_local_datetime(2026, 12, 8, 5, 15))
        self.send_emails(at=make_local_datetime(2026, 12, 9, 5, 15))
        mock_send_email.assert_not_called()


@mock.patch('notification.management.commands.send_notification_report.send_email')
class SendNotificationReportTestCase(NotificationBaseTestCase):
    def make_2days_of_random_models(self):
        test_users = make_test_users()
        load_random_prisoner_locations()
        generate_payments(payment_batch=20, days_of_history=2)
        while not Disbursement.objects.sent().exists():
            generate_disbursements(disbursement_batch=20, days_of_history=2)
        return test_users['security_staff']

    def test_invalid_parameters(self, mock_send_email):
        with self.assertRaises(CommandError, msg='Email address should be invalid'):
            call_command('send_notification_report', 'admin')
        with self.assertRaises(CommandError, msg='Email address should be invalid'):
            call_command('send_notification_report', 'admin@mtp.local', 'admin')
        with self.assertRaises(CommandError, msg='Date should be invalid'):
            call_command('send_notification_report', 'admin@mtp.local', since='yesterday')
        with self.assertRaises(CommandError, msg='Dates should be invalid'):
            call_command('send_notification_report', 'admin@mtp.local', since='2019-08-01', until='2019-08-01')
        with self.assertRaises(CommandError, msg='Dates should be invalid'):
            call_command('send_notification_report', 'admin@mtp.local', since='2019-08-02', until='2019-08-01')
        with self.assertRaises(CommandError, msg='Date span should be invalid'):
            call_command('send_notification_report', 'admin@mtp.local', since='2019-07-01', until='2019-08-01')
        with self.assertRaises((CommandError, KeyError), msg='Rules should be invalid'):
            call_command('send_notification_report', 'admin@mtp.local', rules=['abc'])
        mock_send_email.assert_not_called()

    @mock.patch('notification.management.commands.send_notification_report.generate_report')
    def test_date_ranges(self, mock_generate_report, _mock_send_email):
        call_command('send_notification_report', 'admin@mtp.local', since='2019-08-01', until='2019-08-02')
        _workbook, period_start, period_end, _rules = mock_generate_report.call_args[0]
        self.assertEqual(period_start.date(), datetime.date(2019, 8, 1))
        self.assertEqual(period_end.date(), datetime.date(2019, 8, 2))

        today = timezone.localtime(timezone.now()).date()
        yesterday = today - datetime.timedelta(days=1)

        call_command('send_notification_report', 'admin@mtp.local', since=yesterday.isoformat())
        _workbook, period_start, period_end, _rules = mock_generate_report.call_args[0]
        self.assertEqual(period_start.date(), yesterday)
        self.assertEqual(period_end.date(), today)

        call_command('send_notification_report', 'admin@mtp.local', until=yesterday.isoformat())
        _workbook, period_start, period_end, _rules = mock_generate_report.call_args[0]
        self.assertEqual(period_start.date(), yesterday - datetime.timedelta(days=1))
        self.assertEqual(period_end.date(), yesterday)

        call_command('send_notification_report', 'admin@mtp.local')
        _workbook, period_start, period_end, _rules = mock_generate_report.call_args[0]
        self.assertEqual(period_end.date() - datetime.timedelta(days=7), period_start.date())

    def assertHasExcelAttachment(self, mock_send_email):  # noqa: N802
        self.assertEqual(len(mock_send_email.call_args_list), 1)
        send_email_kwargs = mock_send_email.call_args_list[0].kwargs
        workbook = openpyxl.load_workbook(io.BytesIO(send_email_kwargs['personalisation']['attachment']))
        return send_email_kwargs, workbook

    def test_empty_report(self, mock_send_email):
        call_command('send_notification_report', 'admin@mtp.local', since='2019-08-01', until='2019-08-02')
        send_email_kwargs, workbook = self.assertHasExcelAttachment(mock_send_email)
        self.assertIn('01 Aug 2019', send_email_kwargs['personalisation']['period_description'])
        self.assertEqual(
            len(workbook.sheetnames),
            sum(
                len(rule.applies_to_models)
                for code, rule in RULES.items()
                if code != 'FIUADDR'  # only applies while payments are being made
            )
        )
        self.assertNotIn('cred-fiu address', workbook.sheetnames)
        for worksheet in workbook.sheetnames:
            worksheet = workbook[worksheet]
            self.assertEqual(worksheet['B2'].value, 'No notifications', FLAKY_TEST_WARNING)

    def test_reports_generated(self, mock_send_email):
        self.make_2days_of_random_models()

        # move 1 credit and 1 disbursement to a past date and make them appear in HA and NWN sheets
        credit = Credit.objects.all().order_by('?').first()
        credit.received_at -= datetime.timedelta(days=7)
        credit.amount = 12501
        credit.save()
        disbursement = Disbursement.objects.sent().order_by('?').first()
        disbursement.created = credit.received_at
        disbursement.amount = 13602
        disbursement.save()

        call_command('update_security_profiles')

        # generate report
        report_date = credit.received_at.date()
        since = report_date.strftime('%Y-%m-%d')
        until = (report_date + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        call_command('send_notification_report', 'admin@mtp.local', since=since, until=until)

        send_email_kwargs, workbook = self.assertHasExcelAttachment(mock_send_email)
        self.assertIn(report_date.strftime('%d %b %Y'), send_email_kwargs['personalisation']['period_description'])

        credit_sheets = {'cred-high amount', 'cred-not whole'}
        disbursement_sheets = {'disb-high amount', 'disb-not whole'}
        expected_sheets = credit_sheets | disbursement_sheets
        self.assertTrue(expected_sheets.issubset(set(workbook.sheetnames)))

        for worksheet in credit_sheets:
            worksheet = workbook[worksheet]
            dimensions = worksheet.calculate_dimension()
            rows, _columns = coordinate_to_tuple(dimensions.split(':')[1])
            self.assertEqual(rows, 2)
            self.assertEqual(worksheet['F2'].value, '£125.01', FLAKY_TEST_WARNING)
            self.assertEqual(worksheet['H2'].value, credit.prisoner_name)
            self.assertIn(f'/credits/{credit.id}/', worksheet['B2'].hyperlink.target)
        for worksheet in disbursement_sheets:
            worksheet = workbook[worksheet]
            dimensions = worksheet.calculate_dimension()
            rows, _columns = coordinate_to_tuple(dimensions.split(':')[1])
            self.assertEqual(rows, 2)
            self.assertEqual(worksheet['F2'].value, '£136.02')
            self.assertEqual(worksheet['O2'].value, disbursement.recipient_address)
            self.assertIn(f'/disbursements/{disbursement.id}/', worksheet['B2'].hyperlink.target)

    def test_reports_generated_for_monitored_prisoners(self, mock_send_email):
        security_staff = self.make_2days_of_random_models()
        self.create_profiles_but_unlink_objects()

        # set up scenario such that every prisoner is monitored by 1 person
        # except for one prisoner that has 2 monitors
        for profile in PrisonerProfile.objects.all():
            profile.monitoring_users.add(security_staff[0])
        profile = PrisonerProfile.objects.order_by('?').first()
        profile.monitoring_users.add(security_staff[1])
        prisoner_number_with_2_monitors = profile.prisoner_number

        call_command('update_security_profiles')

        # generate reports for whole range
        report_date = Credit.objects.order_by('received_at').first().received_at.date()
        since = report_date.strftime('%Y-%m-%d')
        call_command('send_notification_report', 'admin@mtp.local', since=since)

        send_email_kwargs, workbook = self.assertHasExcelAttachment(mock_send_email)
        self.assertIn(report_date.strftime('%d %b %Y'), send_email_kwargs['personalisation']['period_description'])

        expected_sheets = {'cred-mon. prisoners', 'disb-mon. prisoners'}
        self.assertTrue(expected_sheets.issubset(set(workbook.sheetnames)))

        prisoner_number_cols = [
            ('cred-mon. prisoners', 7),
            ('disb-mon. prisoners', 7),
        ]
        for worksheet, prisoner_number_col in prisoner_number_cols:
            worksheet = workbook[worksheet]
            rows = iter(worksheet.rows)
            next(rows)
            for row in rows:
                prisoner_number = row[prisoner_number_col].value
                monitored_by = row[1].value
                if prisoner_number == prisoner_number_with_2_monitors:
                    self.assertEqual(monitored_by, 2, FLAKY_TEST_WARNING)
                else:
                    self.assertEqual(monitored_by, 1, FLAKY_TEST_WARNING)

    def test_reports_generated_for_counting_rules(self, mock_send_email):
        # make just enough credits to trigger CSFREQ rule with latest credit
        rule = RULES['CSFREQ']
        count = rule.kwargs['limit'] + 1
        sender = make_sender()
        prisoner = make_prisoner()
        credit_list = make_csfreq_credits(timezone.now(), sender, count)
        for credit in credit_list:
            credit.prisoner_profile = prisoner
            credit.save()

        # generate reports for whole range
        since = credit_list[-1].received_at.date()
        until = credit_list[0].received_at.date() + datetime.timedelta(days=1)
        call_command(
            'send_notification_report', 'admin@mtp.local',
            since=since.strftime('%Y-%m-%d'), until=until.strftime('%Y-%m-%d'),
            rules=['CSFREQ'],
        )
        _send_email_kwargs, workbook = self.assertHasExcelAttachment(mock_send_email)

        worksheet = workbook['cred-freq. source']
        dimensions = worksheet.calculate_dimension()
        rows, _columns = coordinate_to_tuple(dimensions.split(':')[1])
        self.assertEqual(rows, 2)
        self.assertEqual(worksheet['B2'].value, count)
