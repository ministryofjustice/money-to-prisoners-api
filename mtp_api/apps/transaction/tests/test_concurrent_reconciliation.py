from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.urls import reverse
from model_bakery import baker
from rest_framework import status
from rest_framework.test import APIClient, APITransactionTestCase

from core.tests.utils import make_applications
from credit.constants import LogAction
from credit.models import Credit, Log, PrivateEstateBatch
from mtp_auth.tests.mommy_recipes import create_bank_admin
from mtp_auth.tests.utils import AuthTestCaseMixin
from payment.constants import PaymentStatus
from payment.models import Batch, Payment
from prison.models import Prison
from transaction.constants import TransactionCategory, TransactionSource
from transaction.models import Transaction


class ConcurrentReconciliationTestCase(AuthTestCaseMixin, APITransactionTestCase):
    fixtures = ['initial_groups.json', 'initial_types.json']

    def test_same_day_requests_wait_for_batch_creation_and_both_succeed(self):
        bank_admin = create_bank_admin()
        make_applications()
        authorization = self.get_http_authorization_for_user(bank_admin)
        start = datetime(2026, 12, 4, tzinfo=timezone.utc)
        received_at = start + timedelta(hours=12)
        payload = {
            'received_at__gte': start.isoformat(),
            'received_at__lt': (start + timedelta(days=1)).isoformat(),
        }
        prison = baker.make(Prison, private_estate=True)
        transactions = [
            Transaction.objects.create(
                category=TransactionCategory.credit, source=TransactionSource.bank_transfer,
                amount=amount, received_at=received_at,
                credit=Credit.objects.create(amount=amount, received_at=received_at, prison=prison),
            )
            for amount in (1000, 2000)
        ]
        payment = Payment.objects.create(
            status=PaymentStatus.taken, amount=3000,
            credit=Credit.objects.create(amount=3000, received_at=received_at, prison=prison),
        )
        credit_ids = [transaction.credit_id for transaction in transactions] + [payment.credit_id]

        first_creating_batches = Event()
        resume_first_request = Event()
        second_backend_pid = Queue()
        create_batches = PrivateEstateBatch.objects.create_batches

        def pause_first_batch_creation(start_date, end_date):
            if not first_creating_batches.is_set():
                first_creating_batches.set()
                if not resume_first_request.wait(timeout=30):
                    raise TimeoutError('Timed out waiting to finish the first reconciliation')
            return create_batches(start_date, end_date)

        def reconcile(report_pid=False):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '30s'")
                    if report_pid:
                        cursor.execute('SELECT pg_backend_pid()')
                        second_backend_pid.put(cursor.fetchone()[0])
                return APIClient().post(
                    reverse('reconcile-transactions'), payload, format='json', HTTP_AUTHORIZATION=authorization,
                )
            finally:
                connection.close()

        with (
            patch.object(PrivateEstateBatch.objects, 'create_batches', side_effect=pause_first_batch_creation),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(reconcile)
            try:
                self.assertTrue(first_creating_batches.wait(timeout=10), 'First request did not start creating batches')
                second = executor.submit(reconcile, report_pid=True)
                pid = second_backend_pid.get(timeout=10)
                deadline = monotonic() + 10
                with connection.cursor() as cursor:
                    while not second.done() and monotonic() < deadline:
                        cursor.execute('SELECT pg_blocking_pids(%s)', [pid])
                        if cursor.fetchone()[0]:
                            break
                        sleep(0.01)
                    else:
                        self.fail('Second reconciliation did not wait while the first was creating batches')
            finally:
                resume_first_request.set()
            self.assertEqual(first.result(timeout=10).status_code, status.HTTP_204_NO_CONTENT)
            self.assertEqual(second.result(timeout=10).status_code, status.HTTP_204_NO_CONTENT)

        for offset, transaction in enumerate(transactions):
            transaction.refresh_from_db()
            self.assertEqual(transaction.ref_code, str(settings.REF_CODE_BASE + offset))
        payment.refresh_from_db()
        self.assertEqual(payment.batch, Batch.objects.get(date=start.date(), ref_code=settings.CARD_REF_CODE_BASE))
        private_batch = PrivateEstateBatch.objects.get(prison=prison, date=start.date())
        self.assertCountEqual(private_batch.credit_set.filter(reconciled=True).values_list('pk', flat=True), credit_ids)
        self.assertCountEqual(Log.objects.filter(action=LogAction.reconciled).values_list('credit_id', flat=True),
                              credit_ids)
