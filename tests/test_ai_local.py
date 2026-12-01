import os
import unittest
from decimal import Decimal
from unittest.mock import patch

from app import create_app, db
from app.models import KnowledgeBase, Transaction, User, Wallet
from app.routes.ai import _ai_rate_cache
from app.services.knowledge_base import invalidate_cache


class LocalAiTests(unittest.TestCase):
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
        invalidate_cache()
        alice = User(username='alice', email='alice@example.test', password_hash='x', role='agent')
        bob = User(username='bob', email='bob@example.test', password_hash='x', role='agent')
        admin = User(username='admin', email='admin@example.test', password_hash='x', role='admin')
        db.session.add_all([alice, bob, admin])
        db.session.flush()
        self.alice, self.bob, self.admin = alice.id, bob.id, admin.id
        db.session.add_all([
            Wallet(user_id=alice.id, balance=Decimal('12.34'), commission_balance=Decimal('5.67')),
            Wallet(user_id=bob.id, balance=Decimal('987.65'), commission_balance=Decimal('0')),
            Transaction(user_id=alice.id, reference='BDOZ_AAAA', network='MTN', volume='1GB',
                        recipient='0240000001', amount=Decimal('4.00'), status='pending', price_type='direct'),
            Transaction(user_id=bob.id, reference='BDOZ_BBBB', network='AT', volume='2GB',
                        recipient='0270000002', amount=Decimal('9.00'), status='completed', price_type='direct'),
            Transaction(user_id=alice.id, sold_by=alice.id, reference='PB12345678', network='MTN',
                        volume='5GB', recipient='0240000003', amount=Decimal('20.00'),
                        status='completed', price_type='customer'),
            Transaction(user_id=alice.id, reference='PMUB_AAAAAAAAAAAAAAAAAAAAAAAA', network='MTN',
                        volume='1GB', recipient='0240000004', amount=Decimal('4.00'),
                        status='pending', price_type='pmu'),
            Transaction(user_id=alice.id, reference='BDOZ_LEGACY', network='MTN', volume='1GB',
                        recipient='0240000005', amount=Decimal('4.00'), status='pending', price_type=None),
        ])
        db.session.commit()
        self.client = self.app.test_client()
        _ai_rate_cache.clear()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()
        _ai_rate_cache.clear()
        invalidate_cache()

    def login(self, user_id):
        from flask import g
        g.pop('_login_user', None)
        with self.client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True

    def ask(self, message):
        return self.client.post('/ai-chat/api', json={'message': message})

    def test_wallet_and_profile_are_current_user_only(self):
        self.login(self.alice)
        page = self.client.get('/ai-chat')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'read-only', page.data)
        self.assertNotIn(b'showActionButtons', page.data)
        response = self.ask('What is my wallet balance?')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertIn('12.34', response.json['reply'])
        self.assertIn('5.67', response.json['reply'])
        self.assertNotIn('987.65', response.json['reply'])
        self.assertIn('alice@example.test', self.ask('What is my profile?').json['reply'])

    def test_reference_and_recent_orders_do_not_expose_other_customers(self):
        self.login(self.alice)
        own = self.ask('Check BDOZ_AAAA').json['reply']
        self.assertIn('BDOZ_AAAA', own)
        self.assertIn('stored status', own)
        for ref in ('BDOZ_BBBB', 'PB12345678', 'PMUB_AAAAAAAAAAAAAAAAAAAAAAAA', 'BDOZ_LEGACY'):
            reply = self.ask('Check ' + ref).json['reply']
            self.assertIn('not found', reply)
            self.assertNotIn('024000000', reply)
        recent = self.ask('Show my recent orders').json['reply']
        self.assertIn('BDOZ_AAAA', recent)
        for ref in ('BDOZ_BBBB', 'PB12345678', 'PMUB_AAAAAAAAAAAAAAAAAAAAAAAA', 'BDOZ_LEGACY'):
            self.assertNotIn(ref, recent)

    def test_admin_shared_orders_are_not_shown(self):
        self.login(self.admin)
        self.assertIn('shared account', self.ask('Show my orders').json['reply'])
        self.assertIn('shared account', self.ask('BDOZ_BBBB').json['reply'])

    def test_order_filters_and_five_order_limit(self):
        for i in range(7):
            db.session.add(Transaction(
                user_id=self.alice, reference=f'BDOZ_EXTRA{i}', network='MTN', volume='1GB',
                recipient='0240000010', amount=Decimal('1'), status='failed' if i == 0 else 'completed',
                price_type='direct'))
        db.session.commit()
        self.login(self.alice)
        recent = self.ask('show my orders').json['reply']
        self.assertEqual(recent.count('BDOZ_EXTRA'), 5)
        failed = self.ask('show my failed orders').json['reply']
        self.assertIn('BDOZ_EXTRA0', failed)
        self.assertNotIn('BDOZ_EXTRA1', failed)
        active = self.ask('active orders').json['reply']
        self.assertIn('BDOZ_AAAA', active)
        self.assertNotIn('BDOZ_EXTRA0', active)
        completed = self.ask('completed orders').json['reply']
        self.assertEqual(completed.count('BDOZ_EXTRA'), 5)
        self.assertNotIn('BDOZ_EXTRA0', completed)

    def test_general_guides_are_local_and_actions_are_read_only(self):
        self.login(self.alice)
        original_count = Transaction.query.count()
        original_wallet = Wallet.query.filter_by(user_id=self.alice).first().balance
        with patch('app.services.openai_service.chat', side_effect=AssertionError('external call')), \
                patch('app.services.provider.place_order', side_effect=AssertionError('order placed')):
            reply = self.ask('How do I top up a wallet?')
            self.assertEqual(reply.status_code, 200)
            self.assertIn('Related BDOZ guide:', reply.json['reply'])
            self.assertEqual(self.client.post('/ai-chat/api', json={'action': 'retry_order'}).status_code, 400)
            self.assertEqual(self.client.post('/ai-chat/verify-number', json={}).status_code, 403)
        db.session.expire_all()
        self.assertEqual(Transaction.query.count(), original_count)
        self.assertEqual(Wallet.query.filter_by(user_id=self.alice).first().balance, original_wallet)

    def test_expanded_guides_and_account_intent(self):
        self.login(self.alice)
        cases = (
            ('How do I reset my password?', '/forgot-password'),
            ('How do I withdraw my commission?', '/withdraw'),
            ('What does pending order mean?', 'Awaiting payment'),
            ('How do I buy a WAEC checker?', '/checker'),
            ('How do I contact support?', '/support'),
            ('How do I use the API?', '/api-docs'),
            ('How do storefront agents buy bulk orders?', 'storefront agent prepaid wallet'),
            ('How do I change my email?', '/profile'),
            ('My wallet topup was not credited', 'payment reference'),
            ('My data order was not delivered', 'recipient'),
            ('How can I invite subagents?', '/my-subagents'),
            ('How do I see my earnings history?', '/earnings'),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                _ai_rate_cache.clear()
                reply = self.ask(question)
                self.assertEqual(reply.status_code, 200)
                self.assertIn(expected.lower(), reply.json['reply'].lower())

    def test_unknown_general_questions_do_not_get_unrelated_buy_guide(self):
        self.login(self.alice)
        for question in ('How do I buy a house?', 'What is the capital of Ghana?'):
            with self.subTest(question=question):
                self.assertIn('could not find an answer', self.ask(question).json['reply'])

    def test_admin_guides_are_searchable(self):
        db.session.add(KnowledgeBase(
            category='faq', title='Mascot details', content='Our mascot is a friendly bird.',
            keywords='mascot, bird', is_active=True))
        db.session.commit()
        invalidate_cache()
        self.login(self.alice)
        self.assertIn('friendly bird', self.ask('Tell me about the mascot').json['reply'])

    def test_missing_wallet_and_bad_input(self):
        self.login(self.admin)
        self.assertIn('No personal', self.ask('my wallet balance').json['reply'])
        self.assertEqual(self.client.post('/ai-chat/api', json={'message': []}).status_code, 400)
        self.assertEqual(self.client.post('/ai-chat/api', json={'message': 'x' * 2001}).status_code, 400)

    def test_unauthenticated_user_cannot_query(self):
        self.assertNotEqual(self.ask('my wallet balance').status_code, 200)

    def test_rate_limit_and_database_failure_are_explicit(self):
        self.login(self.alice)
        with patch('app.routes.ai._account_answer', side_effect=RuntimeError('test failure')):
            with self.assertLogs('app.routes.ai', level='ERROR'):
                failed = self.ask('my balance')
        self.assertEqual(failed.status_code, 503)
        self.assertIn('temporarily unavailable', failed.json['error'])
        for _ in range(9):
            self.assertEqual(self.ask('my balance').status_code, 200)
        self.assertEqual(self.ask('my balance').status_code, 429)


if __name__ == '__main__':
    unittest.main()
