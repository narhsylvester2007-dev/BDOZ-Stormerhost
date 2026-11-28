import os
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import requests

from app import create_app, db
from app.models import BundlePrice, PmuPurchase, Transaction, User


class PmuCheckoutTests(unittest.TestCase):
    def setUp(self):
        original_init = db.init_app

        def init_sqlite(app):
            app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {}
            original_init(app)

        self.env = patch.dict(os.environ, {
            'DATABASE_URL': 'sqlite:///:memory:', 'RUN_MIGRATIONS': '0',
            'PMU_CHECKOUT_PARTNER_KEY': 'k' * 32, 'PAYSTACK_SECRET_KEY': 'paystack-test',
        })
        self.env.start()
        with patch.object(db, 'init_app', side_effect=init_sqlite):
            self.app = create_app()
        self.app.config['TESTING'] = True
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        admin = User(username='admin', email='admin@example.test', password_hash='x', role='admin')
        db.session.add(admin)
        db.session.flush()
        db.session.add_all([
            BundlePrice(owner_id=admin.id, network='MTN', volume='1GB', price_type='base',
                        price=Decimal('4.00'), is_active=True),
            BundlePrice(owner_id=admin.id, network='MTN', volume='1GB', price_type='api',
                        price=Decimal('5.00'), is_active=True),
        ])
        db.session.commit()
        self.client = self.app.test_client()
        self.headers = {'Authorization': 'Bearer ' + 'k' * 32}
        self.payload = {
            'memberId': 'PMU-2026-0001', 'requestId': str(uuid.uuid4()),
            'network': 'MTN', 'volume': '1GB', 'recipient': '0241234567',
            'method': 'card', 'payer': '', 'expectedTotal': '5.15',
        }

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()
        self.env.stop()

    def post(self, action, payload=None, headers=None):
        return self.client.post('/api/partners/pmu/' + action, json=payload or self.payload,
                                headers=self.headers if headers is None else headers)

    def test_auth_and_missing_schema_fail_closed(self):
        self.assertEqual(self.post('catalog', headers={}).status_code, 401)
        with patch.dict(os.environ, {'PMU_CHECKOUT_PARTNER_KEY': ''}):
            self.assertEqual(self.post('catalog').status_code, 503)
        PmuPurchase.__table__.drop(db.engine)
        self.assertEqual(self.post('catalog').status_code, 503)
        PmuPurchase.__table__.create(db.engine)

    def test_admin_repair_upgrades_earlier_pmu_table(self):
        PmuPurchase.__table__.drop(db.engine)
        db.session.execute(db.text(
            'CREATE TABLE pmu_purchases (id INTEGER PRIMARY KEY, transaction_id INTEGER NOT NULL, '
            'member_id VARCHAR(24) NOT NULL, charge_pesewas INTEGER NOT NULL, '
            'payment_state VARCHAR(24) NOT NULL, created_at DATETIME NOT NULL)'
        ))
        admin = User.query.filter_by(role='admin').first()
        admin.set_password('test-repair-password')
        db.session.commit()
        self.assertEqual(self.post('catalog').status_code, 503)
        with self.client.session_transaction() as session:
            session['_user_id'] = str(admin.id)
            session['_fresh'] = True
        from flask import g
        g.pop('_login_user', None)
        page = self.client.get('/admin/repair-order-retry-columns')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'PMU checkout schema: needs repair', page.data)
        self.assertIn(b'Repair PMU checkout and storefront commerce tables', page.data)
        with self.client.session_transaction() as session:
            token = session['order_retry_repair_token']
        response = self.client.post('/admin/repair-order-retry-columns', data={
            'form_token': token, 'password': 'test-repair-password',
            'confirm': 'yes', 'action': 'create_storefront_tables',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'PMU checkout schema: ready', response.data)
        self.assertEqual(self.post('catalog').status_code, 200)

    def test_admin_repair_creates_missing_pmu_table(self):
        PmuPurchase.__table__.drop(db.engine)
        admin = User.query.filter_by(role='admin').first()
        admin.set_password('test-repair-password')
        db.session.commit()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(admin.id)
            session['_fresh'] = True
        from flask import g
        g.pop('_login_user', None)
        page = self.client.get('/admin/repair-order-retry-columns')
        self.assertIn(b'PMU checkout schema: needs repair', page.data)
        self.assertIn(b'Repair PMU checkout and storefront commerce tables', page.data)
        with self.client.session_transaction() as session:
            token = session['order_retry_repair_token']
        response = self.client.post('/admin/repair-order-retry-columns', data={
            'form_token': token, 'password': 'test-repair-password',
            'confirm': 'yes', 'action': 'create_storefront_tables',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'PMU checkout schema: ready', response.data)
        self.assertEqual(self.post('catalog').status_code, 200)

    def test_catalog_exact_prices_and_reserved_slug(self):
        response = self.post('catalog')
        self.assertEqual(response.get_json()['bundles'], [
            {'network': 'MTN', 'volume': '1GB', 'price': '5.00', 'fee': '0.15', 'total': '5.15'}])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        db.session.add(User(username='PMU', email='pmu@example.test', password_hash='x', role='agent'))
        db.session.commit()
        self.assertEqual(self.client.get('/buy/pmu').status_code, 302)
        self.assertEqual(self.client.get('/buy/PMU').status_code, 404)
        self.assertEqual(self.client.post('/buy/pmu', data={}).status_code, 404)

    def test_catalog_orders_volumes_numerically_per_network(self):
        admin = User.query.filter_by(role='admin').first()
        for network, volume in [('MTN', '10GB'), ('MTN', '2GB'), ('MTN', '1.5GB'),
                                ('AT', '10GB'), ('AT', '2GB')]:
            for price_type, price in [('base', '4.00'), ('api', '5.00')]:
                db.session.add(BundlePrice(owner_id=admin.id, network=network, volume=volume,
                                           price_type=price_type, price=Decimal(price), is_active=True))
        db.session.commit()
        bundles = self.post('catalog').get_json()['bundles']
        self.assertEqual([(b['network'], b['volume']) for b in bundles], [
            ('AT', '2GB'), ('AT', '10GB'), ('MTN', '1GB'),
            ('MTN', '1.5GB'), ('MTN', '2GB'), ('MTN', '10GB'),
        ])

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card')
    def test_new_purchase_allowed_when_same_number_already_active(self, card, verify):
        admin = User.query.filter_by(role='admin').first()
        db.session.add(Transaction(user_id=admin.id, reference='existing-order', network='MTN',
                                   volume='1GB', recipient='0241234567', amount=Decimal('5.00'),
                                   status='processing'))
        db.session.commit()
        card.return_value = {'status': True, 'data': {'access_code': 'access-test'}}
        first = self.post('init')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.post('init').get_json()['reference'], first.get_json()['reference'])
        card.assert_called_once()

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card')
    def test_initialization_and_idempotency(self, card, verify):
        card.return_value = {'status': True, 'data': {'access_code': 'access-test'}}
        first = self.post('init')
        self.assertEqual(first.status_code, 200)
        data = first.get_json()
        self.assertEqual(data['total'], '5.15')
        self.assertEqual(data['accessCode'], 'access-test')
        self.assertEqual(card.call_args.args[1], 515)
        self.assertEqual(PmuPurchase.query.one().member_id, self.payload['memberId'])
        self.assertEqual(self.post('init').get_json()['reference'], data['reference'])
        card.assert_called_once()
        verify.assert_called_once()
        self.assertEqual(self.post('init', {**self.payload, 'memberId': 'PMU-OTHER'}).status_code, 404)
        self.assertEqual(self.post('status', {'memberId': 'PMU-OTHER', 'reference': data['reference']}).status_code, 404)
        self.assertEqual(len(self.post('orders').get_json()['orders']), 1)

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card')
    def test_validation_price_and_membership(self, card, verify):
        for change in (
            {'recipient': '0241234567garbage'}, {'network': 'AT'}, {'volume': 'missing'},
            {'expectedTotal': '0.01'}, {'requestId': 'bad'},
        ):
            self.assertGreaterEqual(self.post('init', {**self.payload, **change}).status_code, 400)
        verify.return_value = False
        self.assertEqual(self.post('init').status_code, 403)
        self.assertEqual(Transaction.query.count(), 0)
        card.assert_not_called()

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card', side_effect=requests.Timeout())
    def test_unknown_initialization_not_repeated(self, card, verify):
        result = self.post('init').get_json()
        self.assertEqual(result['gatewayStatus'], 'unknown')
        self.assertEqual(self.post('init').get_json()['reference'], result['reference'])
        self.assertEqual(Transaction.query.count(), 1)
        card.assert_called_once()

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.charge_mobile_money')
    def test_momo_status_verification_and_otp(self, charge, verify):
        charge.return_value = {'status': True, 'data': {'status': 'send_otp'}}
        payload = {**self.payload, 'method': 'mobile_money', 'payer': '0241234567'}
        order = self.post('init', payload).get_json()
        self.assertEqual(order['gatewayStatus'], 'send_otp')
        ref = order['reference']
        with patch('app.routes.pmu.requests.post') as otp:
            otp.return_value.status_code = 200
            otp.return_value.json.return_value = {'status': True, 'data': {'status': 'pending'}}
            result = self.post('otp', {'memberId': payload['memberId'], 'reference': ref, 'otp': '123456'})
            self.assertEqual(result.get_json()['gatewayStatus'], 'pending')
            self.assertFalse(otp.call_args.kwargs['allow_redirects'])
        with patch('app.services.paystack.verify_transaction') as check, \
             patch('app.services.provider.place_order', return_value={'status': 1, 'order_id': 'provider-1'}) as place, \
             patch('app.services.provider._duplicate_order_exists', return_value=None):
            check.return_value = {'status': True, 'data': {
                'reference': ref, 'status': 'success', 'amount': 500, 'currency': 'GHS'}}
            self.assertEqual(self.post('status', {'memberId': payload['memberId'], 'reference': ref}).status_code, 502)
            place.assert_not_called()
            check.return_value['data']['amount'] = 515
            response = self.post('status', {'memberId': payload['memberId'], 'reference': ref})
            self.assertEqual(response.get_json()['paymentStatus'], 'paid')
            self.assertEqual(response.get_json()['orderStatus'], 'pending')
            place.assert_called_once()

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card')
    def test_admin_reconciliation_and_recorded_refund(self, card, verify):
        card.return_value = {'status': True, 'data': {'access_code': 'access-test'}}
        self.post('init')
        purchase = PmuPurchase.query.one()
        purchase.payment_state = 'paid'
        purchase.transaction.status = 'on_hold'
        db.session.commit()
        self.assertIn(self.client.get('/admin/pmu-orders').status_code, (302, 401))
        with self.client.session_transaction() as session:
            session['_user_id'] = str(purchase.transaction.user_id)
            session['_fresh'] = True
        from flask import g
        g.pop('_login_user', None)
        self.assertEqual(self.client.get('/admin/pmu-orders').status_code, 200)
        with self.client.session_transaction() as session:
            token = session['pmu_admin_token']
        data = {'form_token': token, 'purchase_id': purchase.id, 'action': 'rejected', 'reference': 'case-123'}
        self.assertEqual(self.client.post('/admin/pmu-orders', data={**data, 'form_token': 'bad'}).status_code, 400)
        self.client.post('/admin/pmu-orders', data=data)
        self.assertEqual(purchase.transaction.status, 'on_hold')
        purchase.transaction.updated_at = datetime.utcnow() - timedelta(minutes=6)
        db.session.commit()
        self.client.post('/admin/pmu-orders', data=data)
        self.assertEqual(purchase.transaction.status, 'failed')
        self.assertEqual(purchase.payment_state, 'paid')
        self.client.post('/admin/pmu-orders', data={**data, 'action': 'refunded', 'reference': 'refund-123', 'confirmed': 'yes'})
        self.assertEqual(purchase.transaction.status, 'refunded')
        self.assertEqual(purchase.payment_state, 'refunded')
        self.assertEqual(purchase.refund_reference, 'refund-123')

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card')
    def test_admin_retry_and_manual_status_preserve_payment(self, card, verify):
        card.return_value = {'status': True, 'data': {'access_code': 'access-test'}}
        self.post('init')
        purchase = PmuPurchase.query.one()
        tx = purchase.transaction
        tx.status, purchase.payment_state = 'failed', 'paid'
        original_reference = tx.reference
        db.session.commit()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(tx.user_id)
            session['_fresh'] = True
            session['pmu_admin_token'] = 'token'
        from flask import g
        g.pop('_login_user', None)
        data = {'form_token': 'token', 'purchase_id': purchase.id, 'reference': 'provider-case',
                'action': 'retry', 'confirmed': 'yes'}
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'order_id': 'provider-retry', 'provider': 'elsbee'
        }) as place:
            self.client.post('/admin/pmu-orders', data=data)
            self.client.post('/admin/pmu-orders', data=data)
        place.assert_called_once()
        db.session.refresh(tx)
        self.assertEqual((tx.reference, tx.status, tx.datawax_order),
                         (original_reference, 'pending', 'provider-retry'))
        self.assertEqual(purchase.payment_state, 'paid')
        self.assertTrue(tx.provider_ref.startswith('PMUR_'))
        from app.routes.webhook import _find_transaction_by_reference
        self.assertIsNone(_find_transaction_by_reference(original_reference))
        self.assertEqual(_find_transaction_by_reference(tx.provider_ref).id, tx.id)
        response = self.post('status', {'memberId': purchase.member_id, 'reference': original_reference})
        self.assertEqual(response.get_json()['reference'], original_reference)
        self.client.post('/admin/pmu-orders', data={**data, 'action': 'set_status', 'status': 'completed'})
        self.assertEqual(tx.status, 'completed')
        self.assertEqual(purchase.payment_state, 'paid')

    @patch('app.routes.pmu.verify_pmu_member', return_value=True)
    @patch('app.services.paystack.initialize_card')
    def test_uncertain_pmu_retry_is_not_retryable_and_refunded_is_blocked(self, card, verify):
        card.return_value = {'status': True, 'data': {'access_code': 'access-test'}}
        self.post('init')
        purchase = PmuPurchase.query.one()
        tx = purchase.transaction
        tx.status, purchase.payment_state = 'failed', 'paid'
        db.session.commit()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(tx.user_id)
            session['_fresh'] = True
            session['pmu_admin_token'] = 'token'
        from flask import g
        g.pop('_login_user', None)
        data = {'form_token': 'token', 'purchase_id': purchase.id, 'reference': 'case',
                'action': 'retry', 'confirmed': 'yes'}
        with patch('app.services.provider.place_order', side_effect=RuntimeError('timeout')) as place:
            self.client.post('/admin/pmu-orders', data=data)
            self.client.post('/admin/pmu-orders', data=data)
            self.assertEqual(place.call_count, 1)
            self.assertEqual(tx.status, 'on_hold')
            self.client.post('/admin/pmu-orders', data={**data, 'action': 'set_status', 'status': 'failed'})
            self.assertEqual(tx.status, 'on_hold')
            tx.status, purchase.payment_state = 'failed', 'refunded'
            db.session.commit()
            self.client.post('/admin/pmu-orders', data=data)
            self.assertEqual(place.call_count, 1)
