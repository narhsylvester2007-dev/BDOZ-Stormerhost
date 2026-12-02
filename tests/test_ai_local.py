import os
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from app import create_app, db
from app.models import (
    AssistantFeedback, BundlePrice, KnowledgeBase, SiteConfig, Storefront, StorefrontAgent,
    StorefrontApplication,
    StorefrontOrder, StorefrontWallet, SupportTicket, Transaction, User, Wallet, WithdrawalRequest,
)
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
        alice = User(username='alice', email='alice@example.test', password_hash='x', role='agent', is_approved=True)
        bob = User(username='bob', email='bob@example.test', password_hash='x', role='agent', is_approved=True)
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
        self.provider_patch = patch('app.services.openai_service.ai_fallback_enabled', return_value=False)
        self.provider_patch.start()
        self.addCleanup(self.provider_patch.stop)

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
        self.assertEqual(page.data.count(b"form: 'chatForm'"), 1)
        self.assertNotIn(b'Suggested questions', page.data)
        self.assertNotIn(b'Chat stays in this browser session', page.data)
        self.assertNotIn(b'When enabled, built-in guides and some unanswered questions may be sent to Google.', page.data)
        response = self.ask('What is my wallet balance?')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertIn('12.34', response.json['reply'])
        self.assertIn('5.67', response.json['reply'])
        self.assertNotIn('987.65', response.json['reply'])
        self.assertNotIn('Storefront prepaid funds and earnings are separate.', response.json['reply'])
        self.assertIn('alice@example.test', self.ask('What is my profile?').json['reply'])
        self.assertIn('approved', self.ask('What is my account?').json['reply'])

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
        self.assertEqual('Please use the orders dashboard.', self.ask('Show my orders').json['reply'])
        self.assertEqual('Please use the orders dashboard.', self.ask('BDOZ_BBBB').json['reply'])
        self.assertIn('failed', self.ask('order failed').json['reply'].lower())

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
            self.assertIn('Top up your BDOZ account wallet', reply.json['reply'])
            self.assertNotIn('Related BDOZ guide:', reply.json['reply'])
            self.assertEqual(self.client.post('/ai-chat/api', json={'action': 'retry_order'}).status_code, 400)
            self.assertEqual(self.client.post('/ai-chat/verify-number', json={}).status_code, 403)
        db.session.expire_all()
        self.assertEqual(Transaction.query.count(), original_count)
        self.assertEqual(Wallet.query.filter_by(user_id=self.alice).first().balance, original_wallet)

    def test_greetings_do_not_override_account_questions(self):
        self.login(self.alice)
        for greeting in ('hey', 'Hello!', 'GOOD MORNING'):
            with self.subTest(greeting=greeting):
                reply = self.ask(greeting).json['reply']
                self.assertIn('Hello', reply)
                self.assertNotIn('could not find', reply)
        self.assertIn('12.34', self.ask('Hey, what is my wallet balance?').json['reply'])

    def test_new_user_welcome_does_not_override_account_questions(self):
        self.login(self.alice)
        for message in ('I just joined', 'Just joined!', "I'm new here", 'I am new to BDOZ'):
            with self.subTest(message=message):
                reply = self.ask(message).json['reply']
                self.assertIn('Welcome to BDOZ', reply)
                self.assertIn('dashboard', reply)
        self.assertIn('12.34', self.ask('I just joined, what is my wallet balance?').json['reply'])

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

    def test_casual_questions_are_not_matched_to_unrelated_guides(self):
        self.login(self.alice)
        with patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_fallback_answer', return_value='I do not eat.') as generate, \
                patch('app.services.openai_service.ai_polish_guide') as polish:
            response = self.ask('have you eaten')
            self.assertEqual(response.json['reply'], 'I do not eat.')
            generate.assert_called_once_with('have you eaten')
            polish.assert_not_called()

    def test_groq_general_questions_use_question_and_public_guide(self):
        self.login(self.alice)
        with patch('app.services.openai_service.AI_PROVIDER', 'groq'), \
                patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_answer_with_guide', return_value='Contact support.') as answer, \
                patch('app.services.openai_service.ai_fallback_answer', return_value='Hello!') as general:
            response = self.ask('How do I contact support?')
            self.assertEqual(response.json['reply'], 'Contact support.')
            question, title, content = answer.call_args.args
            self.assertEqual(question, 'How do I contact support?')
            self.assertIn('support', title.lower())
            self.assertIn('/support', content)
            self.assertEqual(self.ask('Hello!').json['reply'], 'Hello!')
            general.assert_called_once_with('Hello!')
            self.assertIn('12.34', self.ask('What is my wallet balance?').json['reply'])
            self.assertEqual(answer.call_count, 1)
            self.assertEqual(general.call_count, 1)

    def test_generic_failed_order_uses_public_guide_not_private_question(self):
        self.login(self.admin)
        with patch('app.services.openai_service.AI_PROVIDER', 'groq'), \
                patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_polish_guide', return_value='Check the order dashboard.') as polish, \
                patch('app.services.openai_service.ai_answer_with_guide') as answer:
            self.assertEqual(self.ask('order failed').json['reply'], 'Check the order dashboard.')
            title, content = polish.call_args.args
            self.assertIn('order', title.lower())
            self.assertIn('failed', content.lower())
            answer.assert_not_called()
            self.assertEqual(self.ask('show my failed orders').json['reply'], 'Please use the orders dashboard.')
            self.assertEqual(polish.call_count, 1)

    def test_ai_fallback_only_for_unanswered_nonprivate_questions(self):
        self.login(self.alice)
        with patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_fallback_answer', return_value='Accra.') as generate, \
                patch('app.services.openai_service.ai_polish_guide', return_value='Polished guide.'):
            self.assertIn('12.34', self.ask('What is my wallet balance?').json['reply'])
            self.assertIn('Polished guide', self.ask('How do I top up a wallet?').json['reply'])
            generate.assert_not_called()
            generated = self.ask('What is the capital of Ghana?')
            self.assertEqual(generated.json['reply'], 'Accra.')
            generate.assert_called_once_with('What is the capital of Ghana?')
            self.assertEqual(self.client.post('/ai-chat/feedback', json={
                'token': generated.json['feedback_token'], 'rating': 'helpful', 'share_question': False,
            }).status_code, 200)
            self.assertTrue(AssistantFeedback.query.one().unanswered)
            for message in ('My private situation is complicated', 'Contact me at user@example.test',
                            'Tell me about 0240000000', 'Explain this code: print(1)',
                            'What is sk-abcdefghijklmnop?'):
                with self.subTest(message=message):
                    with patch('app.routes.ai.search', return_value=[]):
                        self.assertIn('privacy', self.ask(message).json['reply'])
            self.assertEqual(generate.call_count, 1)

    def test_ai_fallback_failure_is_explicit(self):
        from app.services.openai_service import AIFallbackError
        self.login(self.alice)
        with patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_fallback_answer',
                      side_effect=AIFallbackError('not configured')):
            response = self.ask('What is the capital of Ghana?')
        self.assertEqual(response.status_code, 503)
        self.assertIn('temporarily unavailable', response.json['error'])

    def test_ai_rewrites_only_builtin_guides_without_the_question(self):
        self.login(self.alice)
        question = 'My data order was not delivered to 0240000000'
        with patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_polish_guide', return_value='Reworded guide.') as polish:
            response = self.ask(question)
            self.assertEqual(response.status_code, 200)
            self.assertEqual('Reworded guide.', response.json['reply'])
            original = response.json['source_guide']
            self.assertIn('order', original['content'].lower())
            polish.assert_called_once_with(original['title'], original['content'])
            self.assertNotIn('0240000000', str(polish.call_args))

            db.session.add(KnowledgeBase(
                category='faq', title='Mascot details', content='Our mascot is a friendly bird.',
                keywords='mascot, bird', is_active=True))
            db.session.commit()
            invalidate_cache()
            response = self.ask('Tell me about the mascot')
            self.assertIn('friendly bird', response.json['reply'])
            self.assertIsNone(response.json['source_guide'])
            self.assertEqual(polish.call_count, 1)

    def test_original_guide_is_shown_when_rewriting_fails(self):
        from app.services.openai_service import AIFallbackError
        self.login(self.alice)
        with patch('app.services.openai_service.ai_fallback_enabled', return_value=True), \
                patch('app.services.openai_service.ai_polish_guide',
                      side_effect=AIFallbackError('unavailable')):
            response = self.ask('How do I top up a wallet?')
        self.assertEqual(response.status_code, 200)
        self.assertIn('rewriting is unavailable', response.json['reply'])
        self.assertIn('Top up your BDOZ account wallet', response.json['reply'])
        self.assertNotIn('Related BDOZ guide:', response.json['reply'])
        self.assertIsNone(response.json['source_guide'])

    def test_google_fallback_sends_only_question_and_requires_google_endpoint(self):
        from types import SimpleNamespace
        from app.services import openai_service
        self.provider_patch.stop()
        fake = MagicMock()
        fake.with_options.return_value = fake
        fake.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Accra.'))])
        with patch.multiple(openai_service, AI_PROVIDER='google', GOOGLE_API_KEY='test-key',
                            GOOGLE_MODEL='test-model',
                            GOOGLE_BASE_URL='https://generativelanguage.googleapis.com/v1beta/openai',
                            client=fake):
            self.assertEqual(openai_service.ai_fallback_answer('Capital of Ghana?'), 'Accra.')
            arguments = fake.chat.completions.create.call_args.kwargs
            self.assertEqual(arguments['messages'][1], {'role': 'user', 'content': 'Capital of Ghana?'})
            self.assertEqual(len(arguments['messages']), 2)
            self.assertEqual(openai_service.ai_polish_guide('Guide title', 'Public guide.'), 'Accra.')
            arguments = fake.chat.completions.create.call_args.kwargs
            self.assertEqual(arguments['messages'][1]['content'], 'Guide: Guide title\nPublic guide.')
            with patch.object(openai_service, 'GOOGLE_BASE_URL', 'https://other.example'):
                with self.assertRaises(openai_service.AIFallbackError):
                    openai_service.ai_fallback_answer('Capital of Ghana?')
            self.assertEqual(fake.chat.completions.create.call_count, 2)
        with patch.multiple(openai_service, AI_PROVIDER='openai', OPENAI_API_KEY='test-key',
                            OPENAI_MODEL='test-model',
                            OPENAI_BASE_URL='https://generativelanguage.googleapis.com/v1beta/openai/',
                            client=fake):
            self.assertTrue(openai_service.ai_fallback_enabled())
            self.assertEqual(openai_service.ai_fallback_answer('Capital of Ghana?'), 'Accra.')

    def test_groq_fallback_uses_groq_only_and_keeps_private_questions_local(self):
        from types import SimpleNamespace
        from app.services import openai_service
        self.provider_patch.stop()
        self.login(self.alice)
        fake = MagicMock()
        fake.with_options.return_value = fake
        fake.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='Accra.'))])
        with patch.multiple(openai_service, AI_PROVIDER='groq', GROQ_API_KEY='test-key',
                            GROQ_MODEL='test-model', GROQ_BASE_URL='https://api.groq.com/openai/v1',
                            client=fake):
            self.assertEqual(self.ask('What is the capital of Ghana?').json['reply'], 'Accra.')
            arguments = fake.chat.completions.create.call_args.kwargs
            self.assertEqual(arguments['model'], 'test-model')
            self.assertEqual(arguments['messages'][1], {'role': 'user', 'content': 'What is the capital of Ghana?'})
            self.assertEqual(len(arguments['messages']), 2)
            self.assertIn('12.34', self.ask('What is my wallet balance?').json['reply'])
            with patch('app.routes.ai.search', return_value=[]):
                self.assertIn('privacy', self.ask('My private situation is complicated').json['reply'])
            self.assertEqual(fake.chat.completions.create.call_count, 1)
            self.assertEqual(self.ask('How do I contact support?').json['reply'], 'Accra.')
            guide_request = fake.chat.completions.create.call_args.kwargs['messages'][1]['content']
            self.assertIn('Question: How do I contact support?', guide_request)
            self.assertIn('Guide:', guide_request)
            self.assertNotIn('12.34', guide_request)
            self.assertNotIn('alice@example.test', guide_request)
            self.assertEqual(self.ask('How do I top up a wallet?').json['reply'], 'Accra.')
            guide_request = fake.chat.completions.create.call_args.kwargs['messages'][1]['content']
            self.assertIn('Top up your BDOZ account wallet', guide_request)
            self.assertNotIn('How do I top up a wallet?', guide_request)
            self.assertEqual(fake.chat.completions.create.call_count, 3)
            with patch.object(openai_service, 'GROQ_BASE_URL', 'https://other.example'):
                self.assertEqual(self.ask('What is the capital of Ghana?').status_code, 503)
            with patch.object(openai_service, 'GROQ_API_KEY', ''):
                self.assertEqual(self.ask('What is the capital of Ghana?').status_code, 503)
            self.assertEqual(fake.chat.completions.create.call_count, 3)

    def test_admin_guides_are_searchable(self):
        db.session.add(KnowledgeBase(
            category='faq', title='Mascot details', content='Our mascot is a friendly bird.',
            keywords='mascot, bird', is_active=True))
        db.session.commit()
        invalidate_cache()
        self.login(self.alice)
        self.assertIn('friendly bird', self.ask('Tell me about the mascot').json['reply'])

    def test_wallet_prices_use_account_tier_and_disabled_networks(self):
        db.session.add_all([
            BundlePrice(owner_id=self.admin, network='MTN', volume='1GB',
                        price_type='agent', price=Decimal('7.50'), is_active=True),
            BundlePrice(owner_id=self.admin, network='MTN', volume='1GB',
                        price_type='base', price=Decimal('5.00'), is_active=True),
            BundlePrice(owner_id=self.admin, network='MTN', volume='2GB',
                        price_type='agent', price=Decimal('9.00'), is_active=False),
        ])
        db.session.commit()
        self.login(self.alice)
        reply = self.ask('How much is MTN 1 GB?').json['reply']
        self.assertIn('7.50', reply)
        self.assertNotIn('5.00', reply)
        self.assertIn('7.50', self.ask('price of MTN 1.0GB').json['reply'])
        self.assertIn('No active', self.ask('price of MTN 2GB').json['reply'])
        self.assertIn('bundle size', self.ask('MTN data prices').json['reply'])
        subagent = User(username='subagent', email='subagent@example.test', password_hash='x',
                        role='subagent', parent_id=self.alice)
        db.session.add_all([
            subagent,
            BundlePrice(owner_id=self.alice, network='MTN', volume='1GB',
                        price_type='subagent', price=Decimal('8.50'), is_active=True),
        ])
        db.session.commit()
        self.login(subagent.id)
        self.assertIn('8.50', self.ask('price of MTN 1GB').json['reply'])
        self.login(self.alice)
        SiteConfig.set('network_disabled_MTN', '1')
        db.session.commit()
        self.assertIn('disabled', self.ask('price of MTN 1GB').json['reply'])

    def test_reference_status_and_followup_price(self):
        db.session.add_all([
            Transaction(user_id=self.alice, reference='TOPUP_ALICE123', network='TOPUP', volume='0',
                        recipient='private', amount=Decimal('12'), status='pending', price_type='topup'),
            Transaction(user_id=self.bob, reference='TOPUP_BOB12345', network='TOPUP', volume='0',
                        recipient='private', amount=Decimal('99'), status='completed', price_type='topup'),
            BundlePrice(owner_id=self.admin, network='MTN', volume='1GB',
                        price_type='agent', price=Decimal('7'), is_active=True),
            BundlePrice(owner_id=self.admin, network='MTN', volume='2GB',
                        price_type='agent', price=Decimal('13'), is_active=True),
        ])
        db.session.commit()
        self.login(self.alice)
        reply = self.ask('check TOPUP_ALICE123').json['reply']
        self.assertIn('12.00', reply)
        self.assertIn('stored status', reply)
        self.assertIn('not found', self.ask('check TOPUP_BOB12345').json['reply'])
        self.assertIn('pending', self.ask('check BDOZ_AAAA').json['reply'])
        self.assertIn('7.00', self.ask('price of MTN 1GB').json['reply'])
        self.assertIn('13.00', self.ask('what about 2GB?').json['reply'])
        self.login(self.bob)
        self.assertNotIn('13.00', self.ask('what about 2GB?').json['reply'])
        self.login(self.alice)
        self.ask('price of MTN 1GB')
        self.client.post('/ai-chat/reset')
        self.assertNotIn('13.00', self.ask('what about 2GB?').json['reply'])

    def test_spelling_and_live_withdrawal_limits(self):
        SiteConfig.set('withdrawal_min', '35')
        SiteConfig.set('withdrawal_limit', '250')
        db.session.commit()
        self.login(self.alice)
        reply = self.ask('What is the withdrawl fee and limit?').json['reply']
        self.assertIn('35.00', reply)
        self.assertIn('250.00', reply)
        self.assertIn('2.5%', reply)
        self.assertIn('12.34', self.ask('my wallet balnce').json['reply'])
        SiteConfig.set('withdrawal_min', '40')
        SiteConfig.set('withdrawal_limit', '0')
        db.session.commit()
        reply = self.ask('withdrawal minimum and maximum').json['reply']
        self.assertIn('40.00', reply)
        self.assertIn('no configured maximum', reply)

    def test_storefront_agents_do_not_have_a_separate_assistant(self):
        application = StorefrontApplication(
            owner_id=self.alice, shop_name='Shop', requested_subdomain='shop',
            business_name='Shop', contact_name='Owner', contact_email='owner@example.test',
            contact_phone='0240000000', payment_mode='bdoz')
        db.session.add(application)
        db.session.flush()
        shop = Storefront(application_id=application.id, owner_id=self.alice, name='Shop',
                          subdomain='shop', payment_mode='bdoz', status='active')
        db.session.add(shop)
        db.session.flush()
        agent = StorefrontAgent(storefront_id=shop.id, display_name='Agent',
                                email='shopagent@example.test', path_slug='agent',
                                password_hash='x', status='active')
        db.session.add(agent)
        db.session.commit()
        url = 'https://shop.' + self.app.config['STOREFRONT_BASE_DOMAIN']
        client = self.app.test_client()
        with client.session_transaction(base_url=url) as state:
            state['storefront_agent_id'] = agent.id
            state['storefront_agent_storefront_id'] = shop.id
        page = client.get('/dashboard', base_url=url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b'/dashboard/assistant', page.data)
        self.assertEqual(client.get('/dashboard/assistant', base_url=url).status_code, 404)
        for path in ('/dashboard/assistant/chat', '/dashboard/assistant/feedback', '/ai-chat/api'):
            self.assertEqual(client.post(path, base_url=url, json={'message': 'balance'}).status_code, 404)

    def test_support_link_requires_user_to_submit_ticket(self):
        self.login(self.alice)
        page = self.client.get('/ai-chat')
        self.assertIn(b'/support', page.data)
        self.ask('I need help creating a support ticket')
        self.assertEqual(SupportTicket.query.count(), 0)
        self.assertEqual(self.client.get('/support').status_code, 200)
        self.assertEqual(SupportTicket.query.count(), 0)

    def test_feedback_requires_consent_for_question_and_is_account_scoped(self):
        self.login(self.alice)
        question = 'What is the capital of Ghana?'
        response = self.ask(question)
        token = response.json['feedback_token']
        self.assertEqual(AssistantFeedback.query.count(), 0)
        self.login(self.bob)
        self.assertEqual(self.client.post('/ai-chat/feedback', json={
            'token': token, 'rating': 'unhelpful', 'share_question': True,
        }).status_code, 400)
        self.login(self.alice)
        feedback = {'token': token, 'rating': 'unhelpful', 'share_question': False}
        self.assertEqual(self.client.post('/ai-chat/feedback', json=feedback).status_code, 200)
        entry = AssistantFeedback.query.one()
        self.assertIsNone(entry.question)
        self.assertTrue(entry.unanswered)
        self.assertEqual(self.client.post('/ai-chat/feedback', json=feedback).status_code, 400)
        second = self.ask(question).json['feedback_token']
        self.assertEqual(self.client.post('/ai-chat/feedback', json={
            'token': second, 'rating': 'unhelpful', 'share_question': 'false',
        }).status_code, 400)
        self.assertEqual(self.client.post('/ai-chat/feedback', json={
            'token': second, 'rating': 'unhelpful', 'share_question': True,
        }).status_code, 200)
        self.assertEqual(AssistantFeedback.query.filter_by(question=question).count(), 1)
        self.login(self.bob)
        self.assertNotEqual(self.client.get('/admin/ai-knowledge').status_code, 200)
        self.login(self.admin)
        dashboard = self.client.get('/admin/ai-knowledge')
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(question.encode(), dashboard.data)
        self.assertIn(b'2', dashboard.data)

    def test_shared_feedback_is_escaped_in_admin_dashboard(self):
        self.login(self.alice)
        question = '<script>alert(1)</script>'
        token = self.ask(question).json['feedback_token']
        self.assertEqual(self.client.post('/ai-chat/feedback', json={
            'token': token, 'rating': 'unhelpful', 'share_question': True,
        }).status_code, 200)
        self.login(self.admin)
        dashboard = self.client.get('/admin/ai-knowledge')
        self.assertIn(b'&lt;script&gt;alert(1)&lt;/script&gt;', dashboard.data)
        self.assertNotIn(question.encode(), dashboard.data)

    def test_feedback_retention_cleanup(self):
        db.session.add_all([
            AssistantFeedback(token_hash='old', rating='helpful', question='old question',
                              created_at=datetime.utcnow() - timedelta(days=31)),
            AssistantFeedback(token_hash='new', rating='unhelpful', question='recent question',
                              created_at=datetime.utcnow() - timedelta(days=1)),
        ])
        db.session.commit()
        result = self.app.test_cli_runner().invoke(args=['cleanup-ai-feedback'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual([x.question for x in AssistantFeedback.query.all()], ['recent question'])
        db.session.remove()
        AssistantFeedback.__table__.drop(db.engine)
        self.assertEqual(self.app.test_cli_runner().invoke(args=['migrate-ai-feedback']).exit_code, 0)
        self.assertEqual(AssistantFeedback.query.count(), 0)

    def test_order_troubleshooting_uses_stored_order_status(self):
        self.login(self.alice)
        order = Transaction.query.filter_by(reference='BDOZ_AAAA').one()
        order.status = 'completed'
        db.session.commit()
        reply = self.ask('My data was not delivered BDOZ_AAAA').json['reply']
        self.assertIn('check the recipient', reply)
        self.assertIn('stored status', reply)
        self.assertIn('not a live provider check', reply)
        order.status = 'failed'
        db.session.commit()
        self.assertIn('before trying again', self.ask('BDOZ_AAAA').json['reply'])

    def test_topups_withdrawals_and_tickets_are_user_scoped(self):
        for user_id, suffix in ((self.alice, 'ALICE'), (self.bob, 'BOB')):
            db.session.add(Transaction(
                user_id=user_id, reference=f'TP{suffix}', network='TOPUP', volume='0',
                recipient='private', amount=Decimal('12'), status='completed', price_type='topup'))
            db.session.add(WithdrawalRequest(
                user_id=user_id, amount=Decimal('25' if suffix == 'ALICE' else '999'), momo_number='0240000000',
                momo_network='MTN', status='pending', note=f'private {suffix}'))
            db.session.add(SupportTicket(user_id=user_id, subject=f'Ticket {suffix}', status='open'))
        db.session.commit()
        self.login(self.alice)
        topups = self.ask('show my recent topups').json['reply']
        self.assertIn('TPALICE', topups)
        self.assertNotIn('TPBOB', topups)
        withdrawals = self.ask('show my withdrawals').json['reply']
        self.assertIn('25.00', withdrawals)
        self.assertNotIn('999.00', withdrawals)
        self.assertNotIn('0240000000', withdrawals)
        self.assertNotIn('private', withdrawals)
        tickets = self.ask('show my support tickets').json['reply']
        self.assertIn('Ticket ALICE', tickets)
        self.assertNotIn('Ticket BOB', tickets)
        self.login(self.admin)
        self.assertIn('shared wallet', self.ask('show my recent topups').json['reply'])

    def test_storefront_data_is_scoped_to_its_owner(self):
        for user_id, suffix in ((self.alice, 'ALICE'), (self.bob, 'BOB')):
            application = StorefrontApplication(
                owner_id=user_id, shop_name=suffix, requested_subdomain=suffix.lower(),
                business_name=suffix, contact_name=suffix, contact_email=f'{suffix}@example.test',
                contact_phone='0240000000', payment_mode='bdoz')
            db.session.add(application)
            db.session.flush()
            shop = Storefront(application_id=application.id, owner_id=user_id, name=suffix,
                              subdomain=suffix.lower(), payment_mode='bdoz', status='active')
            db.session.add(shop)
            db.session.flush()
            db.session.add(StorefrontWallet(storefront_id=shop.id, balance=Decimal('20' if suffix == 'ALICE' else '99')))
            db.session.add(StorefrontOrder(
                storefront_id=shop.id, reference=f'SFO{suffix}123456', paystack_ref=f'PAY{suffix}',
                network='MTN', volume='1GB', recipient='0240000000', amount=Decimal('7'),
                charge_amount=Decimal('7'), cost=Decimal('6'), shop_earning=Decimal('1'),
                status='pending'))
        db.session.commit()
        self.login(self.alice)
        self.assertIn('20.00', self.ask('my storefront balance').json['reply'])
        orders = self.ask('show my storefront orders').json['reply']
        self.assertIn('SFOALICE123456', orders)
        self.assertNotIn('SFOBOB123456', orders)
        self.assertNotIn('0240000000', orders)
        self.assertIn('No orders', self.ask('check SFOBOB123456').json['reply'])
        self.assertIn('SFOALICE123456', self.ask('check SFOALICE123456').json['reply'])
        alice = db.session.get(User, self.alice)
        alice.is_approved = False
        db.session.commit()
        self.assertIn('No storefront', self.ask('my storefront balance').json['reply'])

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
