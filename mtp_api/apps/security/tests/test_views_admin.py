import datetime
import zoneinfo

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from credit.constants import CreditResolution
from credit.models import Credit
from security.constants import CheckStatus
from security.models import Check
from security.views_admin import CheckReportAdminView

User = get_user_model()

LONDON = zoneinfo.ZoneInfo('Europe/London')


class CheckReportAdminViewTestCase(TestCase):
    def make_credit(self, created, amount, status=None, rules=None):
        """
        Makes a credit and, if a status is given, its security check
        """
        # credits are held back until their check is accepted and fail if it is rejected
        resolution = {
            CheckStatus.pending: CreditResolution.initial,
            CheckStatus.rejected: CreditResolution.failed,
        }.get(status, CreditResolution.credited)
        credit = Credit.objects_all.create(amount=amount, resolution=resolution)
        # creation date is set automatically so has to be changed afterwards
        Credit.objects_all.filter(pk=credit.pk).update(created=created)
        if status:
            Check.objects.create(credit=credit, status=status, rules=rules)
        return credit

    def make_credits(self):
        may = datetime.datetime(2024, 5, 15, 12, tzinfo=LONDON)
        june = datetime.datetime(2024, 6, 15, 12, tzinfo=LONDON)
        december = datetime.datetime(2024, 12, 15, 12, tzinfo=LONDON)

        # May: every kind of check
        self.make_credit(may, 1000, CheckStatus.accepted, [])
        self.make_credit(may, 1100, CheckStatus.accepted, None)
        self.make_credit(may, 1200, CheckStatus.accepted, [])
        self.make_credit(may, 2000, CheckStatus.accepted, ['CSFREQ'])
        self.make_credit(may, 3000, CheckStatus.rejected, ['CSFREQ', 'CSNUM'])
        self.make_credit(may, 3500, CheckStatus.rejected, ['FIUMONS'])
        self.make_credit(may, 4000, CheckStatus.pending, ['FIUMONP'])
        # a credit without a check is not reported
        self.make_credit(may, 5000)

        # June
        self.make_credit(june, 6000, CheckStatus.accepted, [])
        self.make_credit(june, 7000, CheckStatus.accepted, ['CPNUM'])
        # just after midnight on 1 July in London, although still 30 June in UTC
        self.make_credit(
            datetime.datetime(2024, 6, 30, 23, 30, tzinfo=datetime.timezone.utc),
            8000, CheckStatus.accepted, ['CSNUM'],
        )

        # December
        self.make_credit(december, 500, CheckStatus.accepted, [])

        # credits from before checks went live are not reported
        self.make_credit(datetime.datetime(2019, 12, 15, 12, tzinfo=LONDON), 9000, CheckStatus.accepted, [])

    def test_monthly_rows(self):
        self.make_credits()

        rows = [dict(row) for row in CheckReportAdminView().get_monthly_rows()]

        self.assertEqual(rows, [
            {
                'date': datetime.datetime(2024, 5, 1, tzinfo=LONDON),
                'auto_accepted_count': 3, 'auto_accepted_amount': 3300,
                'accepted_count': 1, 'accepted_amount': 2000,
                'rejected_count': 2, 'rejected_amount': 6500,
                'pending_count': 1, 'pending_amount': 4000,
            },
            {
                'date': datetime.datetime(2024, 6, 1, tzinfo=LONDON),
                'auto_accepted_count': 1, 'auto_accepted_amount': 6000,
                'accepted_count': 1, 'accepted_amount': 7000,
            },
            {
                'date': datetime.datetime(2024, 7, 1, tzinfo=LONDON),
                'accepted_count': 1, 'accepted_amount': 8000,
            },
            {
                'date': datetime.datetime(2024, 12, 1, tzinfo=LONDON),
                'auto_accepted_count': 1, 'auto_accepted_amount': 500,
            },
        ])

    def test_monthly_rows_use_one_query_without_subqueries(self):
        self.make_credits()

        with CaptureQueriesContext(connection) as queries:
            CheckReportAdminView().get_monthly_rows()

        self.assertEqual(len(queries), 1)
        # a subquery in this report runs once for every credit, which makes it too slow to load
        self.assertEqual(queries[0]['sql'].upper().count('SELECT'), 1)

    def test_unexpected_checks_are_not_counted(self):
        may = datetime.datetime(2024, 5, 15, 12, tzinfo=LONDON)
        self.make_credit(may, 1000, CheckStatus.accepted, [])
        # rejected and pending checks are expected to have triggered rules
        self.make_credit(may, 2000, CheckStatus.rejected, [])
        self.make_credit(may, 3000, CheckStatus.pending, None)

        with self.assertLogs('mtp', level='WARNING') as logs:
            rows = [dict(row) for row in CheckReportAdminView().get_monthly_rows()]

        self.assertEqual(len(logs.records), 2)
        self.assertEqual(rows, [
            {
                'date': datetime.datetime(2024, 5, 1, tzinfo=LONDON),
                'auto_accepted_count': 1, 'auto_accepted_amount': 1000,
            },
        ])

    def test_report_page(self):
        self.make_credits()
        # a check from the current month is left out because the month is not yet complete
        self.make_credit(datetime.datetime.now(tz=LONDON), 10000, CheckStatus.accepted, [])

        User.objects.create_superuser(username='superuser', password='superuser')
        self.client.login(username='superuser', password='superuser')
        response = self.client.get(reverse('admin:check_report'))

        self.assertEqual(response.status_code, 200)
        rows = response.context['rows']
        self.assertEqual([row['date_label'] for row in rows], ['May 2024', 'Jun 2024', 'Jul 2024', 'Dec 2024'])
        self.assertEqual(rows[0]['rejected_count'], 2)
        self.assertEqual(rows[0]['rejected_amount'], 6500)
        self.assertContains(response, 'Rejected by FIU')

        response = self.client.get(reverse('admin:check_report'), {'period': 'yearly'})
        self.assertEqual(response.status_code, 200)
        rows = response.context['rows']
        self.assertEqual([row['date_label'] for row in rows], ['2024'])
        self.assertEqual(rows[0]['auto_accepted_count'], 5)
        self.assertEqual(rows[0]['accepted_amount'], 17000)
