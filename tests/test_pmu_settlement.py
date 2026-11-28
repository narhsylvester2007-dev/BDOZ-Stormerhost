import hashlib
import hmac
import json
import os
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from app import create_app, db
from app.models import DeliveryStatusEvent, PmuPurchase, Transaction, User
from app.services.pmu_settlement import settle_pmu_purchase


class PmuSettlementTests(unittest.TestCase):
    def setUp(self):
        original_init = db.init_app

        def init_sqlite(app):
            app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {}
            original_init(app)

        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///:memory:', 'RUN_MIGRATIONS': '0'}):
            with patch.object(db, 'init_app', side_effect=init_sqlite):
                self.app = create_app()
        self.app.config['TESTING'] = True
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        user = User(username='admin', email='admin@example.test', password_hash='x', role='admin')
        db.session.add(user)
        db.session.flush()
        tx = Transaction(
            user_id=user.id, reference='PMUB_TEST12345678', paystack_ref='PMUB_TEST12345678',
            network='MTN', volume='1GB', recipient='0241234567', amount=Decimal('10.00'),
            status='awaiting_payment', price_type='pmu', payment_method='paystack',
        )
        db.session.add(tx)
        db.session.flush()
        db.session.add(PmuPurchase(transaction_id=tx.id, member_id='PMU-2026-0001', charge_pesewas=1030,
                                   request_id='test-request', method='card'))
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()

    def test_strict_amount_currency_and_idempotency(self):
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'order_id': 'provider-1', 'provider': 'elsbee',
        }) as place, patch('app.services.provider._duplicate_order_exists', return_value=None):
            for amount, currency in [(1000, 'GHS'), (1030, 'USD'), ('1030', 'GHS'),
                                     (True, 'GHS'), (None, 'GHS')]:
                self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', amount, currency)['status'], 'error')
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'pending')
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'pending')
            place.assert_called_once()

    def test_uncertain_submission_does_not_retry(self):
        with patch('app.services.provider.place_order', side_effect=TimeoutError()) as place:
            with patch('app.services.provider._duplicate_order_exists', return_value=None):
                self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'on_hold')
                self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'on_hold')
                place.assert_called_once()

    def test_confirmed_provider_rejection_fails_paid_order_without_resubmission(self):
        with patch('app.services.provider.place_order', return_value={
            'status': 0, 'message': 'Insufficient balance', 'outcome_unknown': False, 'provider': 'elsbee',
        }) as place, patch('app.services.provider._duplicate_order_exists', return_value=None):
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'failed')
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'failed')
            place.assert_called_once()
        self.assertEqual(PmuPurchase.query.one().payment_state, 'paid')
        self.assertIsNone(Transaction.query.one().datawax_order)
        self.assertIn('refund', DeliveryStatusEvent.query.filter_by(status='failed').one().message)

    def test_elsbee_low_balance_rejection_fails_paid_order(self):
        response = Mock(status_code=400)
        response.json.return_value = {'success': False, 'message': 'Insufficient balance'}
        with patch('app.services.provider.get_provider_for_network', return_value='elsbee'), \
                patch('app.services.elsbee.resolve_plan_id', return_value='plan-1'), \
                patch('app.services.elsbee.requests.post', return_value=response) as post, \
                patch('app.services.provider._duplicate_order_exists', return_value=None):
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'failed')
            post.assert_called_once()
        self.assertEqual(PmuPurchase.query.one().payment_state, 'paid')

    def test_unclassified_or_ambiguous_provider_failure_stays_on_hold(self):
        for result in ({'status': 0, 'message': 'Insufficient balance'},
                       {'status': 0, 'outcome_unknown': True},
                       {'status': 1, 'order_id': ''}):
            with self.subTest(result=result):
                tx = Transaction.query.one()
                tx.status = 'awaiting_payment'
                PmuPurchase.query.one().payment_state = 'awaiting_payment'
                db.session.commit()
                with patch('app.services.provider.place_order', return_value=result) as place:
                    with patch('app.services.provider._duplicate_order_exists', return_value=None):
                        self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'on_hold')
                        place.assert_called_once()

    def test_worker_stopping_during_submission_leaves_order_on_hold(self):
        with patch('app.services.provider.place_order', side_effect=SystemExit()):
            with patch('app.services.provider._duplicate_order_exists', return_value=None):
                with self.assertRaises(SystemExit):
                    settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')
        db.session.remove()
        self.assertEqual(Transaction.query.one().status, 'on_hold')
        self.assertEqual(PmuPurchase.query.one().payment_state, 'paid')

    def test_active_order_does_not_block_pmu_submission(self):
        user = User.query.one()
        db.session.add(Transaction(user_id=user.id, reference='existing-order', network='MTN',
                                   volume='1GB', recipient='0241234567', amount=Decimal('10.00'),
                                   status='processing'))
        db.session.commit()
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'order_id': 'provider-1', 'provider': 'elsbee',
        }) as place:
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'pending')
            self.assertEqual(settle_pmu_purchase('PMUB_TEST12345678', 1030, 'GHS')['order_status'], 'pending')
            place.assert_called_once()

    def test_generic_checkout_cannot_charge_or_settle_pmu_purchase(self):
        from app.routes.webhook import settle_public_paystack_purchase
        self.assertEqual(settle_public_paystack_purchase('PMUB_TEST12345678', 10.30)['status'], 'error')
        for endpoint in ('charge-momo', 'init-card', 'moolre'):
            response = self.client.post('/buy/admin/' + endpoint, json={'reference': 'PMUB_TEST12345678'})
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get('/api/payments/check-status?reference=PMUB_TEST12345678').status_code, 404)

    def test_signed_webhook_validates_payment(self):
        payload = {'event': 'charge.success', 'data': {
            'reference': 'PMUB_TEST12345678', 'amount': 1000, 'currency': 'GHS', 'status': 'success',
        }}
        body = json.dumps(payload).encode()
        signature = hmac.new(b'test-secret', body, hashlib.sha512).hexdigest()
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-secret'}):
            with patch('app.services.provider.place_order') as place:
                response = self.client.post('/webhook/paystack', data=body, content_type='application/json',
                                            headers={'x-paystack-signature': signature})
                self.assertEqual(response.status_code, 503)
                place.assert_not_called()
        self.assertEqual(Transaction.query.one().status, 'awaiting_payment')

    def test_signed_success_event_submits_once(self):
        payload = {'event': 'charge.success', 'data': {
            'reference': 'PMUB_TEST12345678', 'amount': 1030, 'currency': 'GHS', 'status': 'success',
        }}
        body = json.dumps(payload).encode()
        signature = hmac.new(b'test-secret', body, hashlib.sha512).hexdigest()
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-secret'}):
            with patch('app.services.provider.place_order', return_value={
                'status': 1, 'order_id': 'provider-1',
            }) as place, patch('app.services.provider._duplicate_order_exists', return_value=None):
                for _ in range(2):
                    response = self.client.post('/webhook/paystack', data=body, content_type='application/json',
                                                headers={'x-paystack-signature': signature})
                    self.assertEqual(response.status_code, 200)
                place.assert_called_once()

    def test_signed_success_submits_to_configured_elsbee_once(self):
        payload = {'event': 'charge.success', 'data': {
            'reference': 'PMUB_TEST12345678', 'amount': 1030, 'currency': 'GHS', 'status': 'success',
        }}
        body = json.dumps(payload).encode()
        signature = hmac.new(b'test-secret', body, hashlib.sha512).hexdigest()
        response = Mock(status_code=200)
        response.json.return_value = {'success': True, 'data': {'order_id': '12345'}}
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-secret'}), \
                patch('app.services.provider.get_provider_for_network', return_value='elsbee'), \
                patch('app.services.elsbee.resolve_plan_id', return_value='plan-1'), \
                patch('app.services.elsbee.requests.post', return_value=response) as post, \
                patch('app.services.provider._duplicate_order_exists', return_value=None):
            for _ in range(2):
                result = self.client.post('/webhook/paystack', data=body, content_type='application/json',
                                          headers={'x-paystack-signature': signature})
                self.assertEqual(result.status_code, 200)
            post.assert_called_once()
            self.assertEqual(post.call_args.kwargs['json'], {
                'recipient_phone': '0241234567', 'data_plan_id': 'plan-1',
                'external_reference': 'PMUB_TEST12345678',
            })
        self.assertEqual(Transaction.query.one().status, 'pending')
        self.assertEqual(Transaction.query.one().datawax_order, '12345')
        self.assertEqual(PmuPurchase.query.one().payment_state, 'paid')

    def test_unconfigured_webhook_rejects_empty_secret_signature(self):
        body = b'{}'
        signature = hmac.new(b'', body, hashlib.sha512).hexdigest()
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': ''}):
            response = self.client.post('/webhook/paystack', data=body, content_type='application/json',
                                        headers={'x-paystack-signature': signature})
        self.assertEqual(response.status_code, 503)
