import os
import hashlib
import hmac
import io
import json
import logging
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from PIL import Image

from app import create_app, db
from app.models import (
    BundlePrice, DeliveryStatusEvent, Storefront, StorefrontAdvertisement, StorefrontAgent, StorefrontAgentWallet,
    StorefrontAgentWalletEntry, StorefrontApplication, StorefrontAuditEvent, StorefrontBundle, StorefrontOrder, StorefrontOrderEmail,
    PmuPurchase,     StorefrontRefundRequest, Transaction, User, Wallet,
)


def flyer_image(width=8, height=12, image_format='PNG'):
    output = io.BytesIO()
    Image.new('RGB', (width, height), '#3971a8').save(output, format=image_format)
    return output.getvalue()


class StorefrontOwnerPurchaseTests(unittest.TestCase):
    def setUp(self):
        original_init_app = db.init_app

        def init_sqlite(app):
            app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {}
            original_init_app(app)

        with patch.dict(os.environ, {'DATABASE_URL': 'sqlite:///:memory:', 'RUN_MIGRATIONS': '0'}):
            with patch.object(db, 'init_app', side_effect=init_sqlite):
                self.app = create_app()
        self.app.config['TESTING'] = True
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        admin = User(username='admin', email='admin@example.test', password_hash='x', role='admin')
        owner = User(username='owner', email='owner@example.test', password_hash='x',
                     role='agent', is_active=True, is_approved=True)
        db.session.add_all([admin, owner])
        db.session.flush()
        self.admin_id, self.owner_id = admin.id, owner.id
        db.session.add(Wallet(user_id=owner.id, balance=Decimal('10.00')))
        application = StorefrontApplication(
            owner_id=owner.id, shop_name='Shop', requested_subdomain='shop',
            business_name='Shop', contact_name='Owner', contact_email='owner@example.test',
            contact_phone='0240000000', payment_mode='bdoz',
        )
        db.session.add(application)
        db.session.flush()
        shop = Storefront(
            application_id=application.id, owner_id=owner.id, name='Shop',
            subdomain='shop', payment_mode='bdoz', status='active',
        )
        db.session.add(shop)
        db.session.flush()
        self.shop_id = shop.id
        db.session.add_all([
            BundlePrice(owner_id=admin.id, network='MTN', volume='1GB',
                        price_type='base', price=Decimal('4.00'), is_active=True),
            BundlePrice(owner_id=admin.id, network='MTN', volume='1GB',
                        price_type='api', price=Decimal('4.00'), is_active=True),
            StorefrontBundle(storefront_id=shop.id, network='MTN', volume='1GB', is_active=True),
        ])
        db.session.commit()
        self.client = self.app.test_client()
        self.shop_url = 'https://shop.' + self.app.config['STOREFRONT_BASE_DOMAIN']
        with self.client.session_transaction(base_url=self.shop_url) as session:
            session['storefront_owner_id'] = self.owner_id
            session['storefront_owner_storefront_id'] = self.shop_id
            session[f'storefront_agent_csrf_{self.shop_id}'] = 'test-token'

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()

    def place_order(self, result):
        with patch('app.services.provider.place_order', return_value=result):
            return self.client.post(
                '/dashboard/orders/place', base_url=self.shop_url,
                data={'form_token': 'test-token', 'bundle': 'MTN|1GB',
                      'recipient': '0241234567', 'payment_method': 'wallet'},
                follow_redirects=True,
            )

    def admin_client(self):
        from flask import g
        g.pop('_login_user', None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(self.admin_id)
            session['_fresh'] = True
            session['storefront_commerce_admin_token'] = 'admin-token'
        return client

    def test_delivery_expectations_on_bdoz_checkouts(self):
        client = self.admin_client()
        for path, tracking in (('/', '/transactions'), ('/bulk-order', '/transactions'),
                               ('/buy/direct-purchase', '/track')):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'MTN: Delivery times vary.', response.data)
                self.assertIn(b'some can take several hours', response.data)
                self.assertIn(b'AT: Instant delivery is expected, but delays can occur.', response.data)
                self.assertIn(b'Telecel: Delivery times vary.', response.data)
                self.assertIn(f'href="{tracking}"'.encode(), response.data)
                self.assertIn(b'not live status updates', response.data)
                self.assertIn(b'aria-label="Delivery expectations" aria-live="polite" hidden', response.data)

    def test_delivery_expectations_on_storefront_checkouts(self):
        from app.models import StorefrontAgentPrice

        agent = StorefrontAgent(
            storefront_id=self.shop_id, display_name='Agent', email='agent@example.test',
            path_slug='agent', password_hash='x', status='active',
        )
        db.session.add(agent)
        db.session.flush()
        db.session.add(StorefrontAgentPrice(
            storefront_agent_id=agent.id, network='MTN', volume='1GB',
            price=Decimal('5'), is_active=True,
        ))
        db.session.commit()
        for path, tracking in (('/buy/owner', '/orders/lookup'),
                               ('/buy/agent', '/orders/lookup'),
                               ('/dashboard/all-orders', '/dashboard/order-status')):
            with self.subTest(path=path):
                response = self.client.get(path, base_url=self.shop_url)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'MTN: Delivery times vary.', response.data)
                self.assertIn(b'AT: Instant delivery is expected, but delays can occur.', response.data)
                self.assertIn(b'Telecel: Delivery times vary.', response.data)
                self.assertIn(f'href="{tracking}"'.encode(), response.data)
        with self.client.session_transaction(base_url=self.shop_url) as session:
            session.pop('storefront_owner_id', None)
            session.pop('storefront_owner_storefront_id', None)
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = self.shop_id
        response = self.client.get('/dashboard/bulk-order', base_url=self.shop_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'MTN: Delivery times vary.', response.data)
        self.assertIn(b'href="/dashboard/track-order"', response.data)

    def test_admin_selects_seasonal_dashboard_theme(self):
        from app.models import SiteConfig

        client = self.admin_client()
        page = client.get('/')
        self.assertNotIn(b'aria-label="Seasonal greeting"', page.data)
        with client.session_transaction() as session:
            token = session['seasonal_theme_token']
        self.assertEqual(client.post('/admin/seasonal-theme', data={
            'theme': 'christmas', 'form_token': 'wrong',
        }).status_code, 403)
        self.assertEqual(client.post('/admin/seasonal-theme', data={
            'theme': 'invalid', 'form_token': token,
        }).status_code, 400)
        self.assertEqual(client.post('/admin/seasonal-theme', data={
            'theme': 'christmas', 'form_token': token,
        }).status_code, 302)
        self.assertEqual(SiteConfig.get('dashboard_seasonal_theme'), 'christmas')
        self.assertIn(b'Merry Christmas!', client.get('/').data)
        for page in (self.client.get('/', base_url=self.shop_url),
                     self.client.get('/dashboard/all-orders', base_url=self.shop_url)):
            self.assertNotIn(b'aria-label="Seasonal greeting"', page.data)
        for page in (client.get('/landing'), client.get('/')):
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'Merry Christmas!', page.data)
            self.assertIn(b'Play Christmas music', page.data)
            self.assertIn(b'preload="none" loop src="/static/audio/christmas-original.wav"', page.data)
        for base_url in ('http://localhost', self.shop_url):
            audio = self.client.get('/static/audio/christmas-original.wav', base_url=base_url)
            self.assertEqual(audio.status_code, 200)
            self.assertTrue(audio.data.startswith(b'RIFF'))

        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data={
            'theme': 'christmas', 'form_token': 'wrong',
        }).status_code, 403)
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data={
            'theme': 'invalid', 'form_token': 'test-token',
        }).status_code, 400)
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data={
            'theme': 'christmas', 'form_token': 'test-token',
        }).status_code, 302)
        self.assertIn(b'Merry Christmas!', self.client.get('/', base_url=self.shop_url).data)
        self.assertIn(b'Merry Christmas!', self.client.get('/dashboard/all-orders', base_url=self.shop_url).data)
        self.assertIn(b'value="christmas" selected', self.client.get('/dashboard/settings', base_url=self.shop_url).data)

        agent = StorefrontAgent(
            storefront_id=self.shop_id, display_name='Agent', email='seasonal@example.test',
            path_slug='seasonal', password_hash='x', status='active',
        )
        db.session.add(agent)
        db.session.commit()
        with self.client.session_transaction(base_url=self.shop_url) as session:
            session.pop('storefront_owner_id', None)
            session.pop('storefront_owner_storefront_id', None)
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = self.shop_id
        self.assertIn(b'Merry Christmas!', self.client.get('/dashboard', base_url=self.shop_url).data)
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data={
            'theme': 'off', 'form_token': 'test-token',
        }).status_code, 403)

        self.assertEqual(client.post('/admin/seasonal-theme', data={
            'theme': 'new_month', 'form_token': token,
        }).status_code, 302)
        self.assertIn(b'Happy New Month!', client.get('/').data)
        self.assertIn(b'Merry Christmas!', self.client.get('/dashboard', base_url=self.shop_url).data)
        self.assertIn(b'Happy New Month!', client.get('/landing').data)
        self.assertIn(b'Merry Christmas!', self.client.get('/', base_url=self.shop_url).data)
        self.assertNotIn(b'Play Christmas music', client.get('/landing').data)
        self.assertEqual(client.post('/admin/seasonal-theme', data={
            'theme': 'off', 'form_token': token,
        }).status_code, 302)
        self.assertNotIn(b'aria-label="Seasonal greeting"', client.get('/').data)
        self.assertIn(b'Merry Christmas!', self.client.get('/dashboard', base_url=self.shop_url).data)
        self.assertNotIn(b'Play Christmas music', client.get('/landing').data)

        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        from flask import g
        g.pop('_login_user', None)
        self.assertEqual(client.post('/admin/seasonal-theme', data={
            'theme': 'christmas', 'form_token': token,
        }).status_code, 403)
        self.assertEqual(SiteConfig.get('dashboard_seasonal_theme'), 'off')

    def test_storefront_theme_isolated_between_owners(self):
        from app.models import SiteConfig

        owner = User(username='other', email='other@example.test', password_hash='x',
                     role='agent', is_active=True, is_approved=True)
        db.session.add(owner)
        db.session.flush()
        application = StorefrontApplication(
            owner_id=owner.id, shop_name='Other', requested_subdomain='other',
            business_name='Other', contact_name='Other', contact_email='other@example.test',
            contact_phone='0240000000', payment_mode='bdoz',
        )
        db.session.add(application)
        db.session.flush()
        shop = Storefront(application_id=application.id, owner_id=owner.id, name='Other',
                          subdomain='other', payment_mode='bdoz', status='active')
        db.session.add(shop)
        db.session.commit()
        other_url = 'https://other.' + self.app.config['STOREFRONT_BASE_DOMAIN']
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data={
            'theme': 'christmas', 'form_token': 'test-token',
            'seasonal_color': '#aa1122', 'seasonal_accent': '#0088aa', 'seasonal_design': 'framed',
        }).status_code, 302)
        self.assertNotIn(b'aria-label="Seasonal greeting"', self.client.get('/', base_url=other_url).data)
        with self.client.session_transaction(base_url=other_url) as session:
            session['storefront_owner_id'] = self.owner_id
            session['storefront_owner_storefront_id'] = shop.id
            session[f'storefront_agent_csrf_{shop.id}'] = 'other-token'
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=other_url, data={
            'theme': 'new_month', 'form_token': 'other-token',
        }).status_code, 403)
        with self.client.session_transaction(base_url=other_url) as session:
            session['storefront_owner_id'] = owner.id
            session['storefront_owner_storefront_id'] = shop.id
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=other_url, data={
            'theme': 'new_month', 'form_token': 'other-token',
            'seasonal_color': '#1122aa', 'seasonal_accent': '#aacc00', 'seasonal_design': 'centered',
        }).status_code, 302)
        other_page = self.client.get('/', base_url=other_url)
        first_page = self.client.get('/', base_url=self.shop_url)
        self.assertIn(b'Happy New Month!', other_page.data)
        self.assertIn(b'data-design="centered" style="--seasonal-color:#1122aa;--seasonal-accent:#aacc00"', other_page.data)
        self.assertIn(b'Merry Christmas!', first_page.data)
        self.assertIn(b'data-design="framed" style="--seasonal-color:#aa1122;--seasonal-accent:#0088aa"', first_page.data)
        self.assertEqual(SiteConfig.get(f'storefront_seasonal_theme_{shop.id}'), 'new_month')
        self.assertEqual(SiteConfig.get(f'storefront_seasonal_theme_{self.shop_id}'), 'christmas')
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=other_url, data={
            'theme': 'off', 'form_token': 'other-token',
        }).status_code, 302)
        self.assertNotIn(b'aria-label="Seasonal greeting"', self.client.get('/', base_url=other_url).data)
        self.assertIn(b'Merry Christmas!', self.client.get('/', base_url=self.shop_url).data)

    def test_scheduled_new_year_theme_and_custom_greeting(self):
        from app.services.seasonal import load_settings

        payload = {
            'theme': 'new_year', 'greeting': 'Cheers <everyone>!',
            'start_date': '2000-01-01', 'end_date': '2100-12-31',
            'form_token': 'test-token',
        }
        response = self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data=payload)
        self.assertEqual(response.status_code, 302)
        key = f'storefront_seasonal_theme_{self.shop_id}'
        self.assertEqual(load_settings(key, date(1999, 12, 31))['active_theme'], 'off')
        self.assertEqual(load_settings(key, date(2000, 1, 1))['active_theme'], 'new_year')
        self.assertEqual(load_settings(key, date(2100, 12, 31))['active_theme'], 'new_year')
        self.assertEqual(load_settings(key, date(2101, 1, 1))['active_theme'], 'off')
        for path in ('/', '/dashboard/settings'):
            page = self.client.get(path, base_url=self.shop_url)
            self.assertIn(b'Happy New Year!', page.data)
            self.assertIn(b'Cheers &lt;everyone&gt;!', page.data)
            self.assertIn(b'celebration-original.wav', page.data)
            self.assertIn(b'aria-label="Play celebration music"', page.data)
            self.assertNotIn(b'aria-label="Music volume"', page.data)
            self.assertIn(b'class="seasonal-confetti" aria-hidden="true"', page.data)
            self.assertIn(b'prefers-reduced-motion:reduce', page.data)
        settings = self.client.get('/dashboard/settings', base_url=self.shop_url)
        self.assertIn(b'aria-label="Theme preview"', settings.data)
        self.assertEqual(self.client.get('/static/audio/celebration-original.wav', base_url=self.shop_url).status_code, 200)

        for changed in (
            {'start_date': '', 'end_date': '2026-01-01'},
            {'start_date': '2026-02-30', 'end_date': '2026-03-01'},
            {'start_date': '2026-03-02', 'end_date': '2026-03-01'},
            {'greeting': 'x' * 161},
        ):
            with self.subTest(changed=changed):
                invalid = dict(payload, **changed)
                self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data=invalid).status_code, 400)
                self.assertEqual(load_settings(key, date(2026, 1, 1))['active_theme'], 'new_year')
        future = dict(payload, start_date='2999-01-01', end_date='2999-01-31')
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data=future).status_code, 302)
        settings = self.client.get('/dashboard/settings', base_url=self.shop_url)
        self.assertIn(b'value="new_year" selected', settings.data)
        self.assertNotIn(b'aria-label="Seasonal greeting"', settings.data)
        self.assertNotIn(b'aria-label="Play celebration music"', settings.data)

    def test_all_seasonal_themes_have_music_and_confetti(self):
        for theme, audio in (
            ('christmas', 'christmas-original.wav'),
            ('new_month', 'celebration-original.wav'),
            ('new_year', 'celebration-original.wav'),
        ):
            with self.subTest(theme=theme):
                self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data={
                    'theme': theme, 'form_token': 'test-token',
                }).status_code, 302)
                for path in ('/', '/dashboard'):
                    page = self.client.get(path, base_url=self.shop_url)
                    self.assertIn(audio.encode(), page.data)
                    music_name = 'Christmas music' if theme == 'christmas' else 'celebration music'
                    self.assertIn(f'aria-label="Play {music_name}"'.encode(), page.data)
                    self.assertNotIn(b'aria-label="Music volume"', page.data)
                    self.assertIn(b'class="seasonal-confetti" aria-hidden="true"', page.data)

    def test_storefront_owner_controls_seasonal_colours_and_design(self):
        from app.services.seasonal import load_storefront_style

        shop = db.session.get(Storefront, self.shop_id)
        shop.primary_color = '#123456'
        shop.accent_color = '#abcdef'
        db.session.commit()
        self.assertEqual(load_storefront_style(shop), {
            'color': '#123456', 'accent': '#abcdef', 'design': 'glow',
        })
        data = {
            'theme': 'christmas', 'form_token': 'test-token',
            'seasonal_color': '#ffcc00', 'seasonal_accent': '#0088ee',
            'seasonal_design': 'centered',
        }
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data=data).status_code, 302)
        self.assertEqual(load_storefront_style(shop), {
            'color': '#ffcc00', 'accent': '#0088ee', 'design': 'centered',
        })
        for path in ('/', '/dashboard', '/dashboard/settings'):
            page = self.client.get(path, base_url=self.shop_url)
            self.assertIn(b'A little celebration from Shop', page.data)
            self.assertNotIn(b'A little celebration from BDOZ', page.data)
            self.assertIn(b'data-design="centered" style="--seasonal-color:#ffcc00;--seasonal-accent:#0088ee"', page.data)
        settings = self.client.get('/dashboard/settings', base_url=self.shop_url)
        self.assertIn(b'name="seasonal_color" value="#ffcc00"', settings.data)
        self.assertIn(b'value="centered" selected', settings.data)

        for changed in (
            {'seasonal_color': 'red'},
            {'seasonal_accent': '#fff;}.evil{color:red'},
            {'seasonal_design': 'unknown'},
        ):
            with self.subTest(changed=changed):
                invalid = dict(data, theme='off', **changed)
                self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data=invalid).status_code, 400)
                self.assertEqual(load_storefront_style(shop)['design'], 'centered')
                self.assertIn(b'Merry Christmas!', self.client.get('/', base_url=self.shop_url).data)

        agent = StorefrontAgent(
            storefront_id=shop.id, display_name='Agent', email='design@example.test',
            path_slug='design', password_hash='x', status='active',
        )
        db.session.add(agent)
        db.session.commit()
        with self.client.session_transaction(base_url=self.shop_url) as session:
            session.pop('storefront_owner_id', None)
            session.pop('storefront_owner_storefront_id', None)
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = shop.id
        page = self.client.get('/dashboard', base_url=self.shop_url)
        self.assertIn(b'A little celebration from Shop', page.data)
        self.assertIn(b'--seasonal-color:#ffcc00;--seasonal-accent:#0088ee', page.data)
        self.assertEqual(self.client.post('/dashboard/seasonal-theme', base_url=self.shop_url, data=data).status_code, 403)

        client = self.admin_client()
        page = client.get('/')
        self.assertNotIn(b'type="color" name="seasonal_color"', page.data)

    def test_admin_can_schedule_and_preview_independently(self):
        from app.services.seasonal import load_settings

        client = self.admin_client()
        client.get('/')
        with client.session_transaction() as session:
            token = session['seasonal_theme_token']
        data = {
            'theme': 'new_year', 'greeting': 'A bright year!',
            'start_date': '2000-01-01', 'end_date': '2100-12-31', 'form_token': token,
        }
        self.assertEqual(client.post('/admin/seasonal-theme', data=data).status_code, 302)
        self.assertEqual(load_settings('dashboard_seasonal_theme', date(2101, 1, 1))['active_theme'], 'off')
        self.assertIn(b'Happy New Year!', client.get('/landing').data)
        self.assertIn(b'A bright year!', client.get('/').data)
        self.assertIn(b'aria-label="Theme preview"', client.get('/').data)
        self.assertNotIn(b'Happy New Year!', self.client.get('/', base_url=self.shop_url).data)
        data['end_date'] = ''
        self.assertEqual(client.post('/admin/seasonal-theme', data=data).status_code, 400)
        self.assertEqual(load_settings('dashboard_seasonal_theme', date(2026, 1, 1))['active_theme'], 'new_year')

    def test_bdoz_seasonal_dashboard_styling_is_scoped(self):
        from app.models import SiteConfig

        client = self.admin_client()
        for theme in ('christmas', 'new_month', 'new_year'):
            with self.subTest(theme=theme):
                SiteConfig.set('dashboard_seasonal_theme', theme)
                db.session.commit()
                page = client.get('/')
                self.assertEqual(page.status_code, 200)
                self.assertIn(f'data-seasonal-theme="{theme}"'.encode(), page.data)
                self.assertIn(b'--seasonal-sidebar:', page.data)
                self.assertIn(b'class="bdoz-seasonal-art" aria-hidden="true"', page.data)
                self.assertIn(b'bdoz-seasonal-stat', page.data)
                self.assertIn(b'id="buyBtn"', page.data)
                self.assertNotIn(b'class="bdoz-seasonal-art"', client.get('/landing').data)
                self.assertNotIn(b'--seasonal-sidebar:', self.client.get('/', base_url=self.shop_url).data)
        SiteConfig.set('dashboard_seasonal_theme', 'off')
        db.session.commit()
        page = client.get('/')
        self.assertNotIn(b'--seasonal-sidebar:', page.data)
        self.assertNotIn(b'class="bdoz-seasonal-art"', page.data)
        self.assertIn(b'id="buyBtn"', page.data)

    def test_customer_sms_preview_and_send_include_both_order_types_and_recorded_payers(self):
        from app.models import MomoReminderOrder, MomoReminderPayer, SmsBroadcast, SmsBroadcastRecipient
        from app.services.sms_broadcast import process_sms_broadcasts

        main_order = Transaction(
            user_id=self.owner_id, reference='SMSMAIN1', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), status='failed',
        )
        duplicate = Transaction(
            user_id=self.owner_id, reference='SMSMAIN2', network='MTN', volume='1GB',
            recipient='+233 24 123 4567', amount=Decimal('5'), status='awaiting_payment',
        )
        invalid = Transaction(
            user_id=self.owner_id, reference='SMSMAIN3', network='MTN', volume='1GB',
            recipient='invalid', amount=Decimal('5'), status='completed',
        )
        topup = Transaction(
            user_id=self.owner_id, reference='SMSTOPUP', network='TOPUP', volume='wallet',
            recipient='0245555555', amount=Decimal('5'), status='completed',
        )
        shop_order = StorefrontOrder(
            reference='SMSSHOP1', paystack_ref='SMSSHOP1', storefront_id=self.shop_id,
            network='TEL', volume='1GB', recipient='0201234567', amount=Decimal('5'),
            charge_amount=Decimal('5.15'), cost=Decimal('4'), shop_earning=Decimal('1'),
            status='failed', payment_status='awaiting_payment',
        )
        db.session.add_all([main_order, duplicate, invalid, topup, shop_order,
                            MomoReminderPayer(phone='0243333333')])
        db.session.flush()
        db.session.add(MomoReminderOrder(payer_phone='0243333333', storefront_order_id=shop_order.id))
        db.session.commit()
        client = self.admin_client()
        data = {
            'target': 'data_customers', 'provider': 'wigal', 'message': 'Test message',
            'extra_numbers': '233241234567, 0244444444',
        }
        with patch('app.services.sms_broadcast.send_sms_by_provider', return_value={'status': 'success'}) as send, \
             patch.dict(os.environ, {'SMS_BROADCAST_BATCH': '2'}):
            page = client.post('/admin/broadcast-sms', data={**data, 'dry_run': '1'})
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'4 recipient(s)', page.data)
            self.assertIn(b'1 invalid historical phone number(s)', page.data)
            self.assertIn(b'0243333333', page.data)
            self.assertNotIn(b'0245555555', page.data)
            self.assertIn(b'value="data_customers" checked', page.data)
            send.assert_not_called()
            response = client.post('/admin/broadcast-sms', data=data)
            self.assertEqual(response.status_code, 302)
            send.assert_not_called()
            job = SmsBroadcast.query.one()
            rows = SmsBroadcastRecipient.query.filter_by(broadcast_id=job.id).order_by(
                SmsBroadcastRecipient.phone
            ).all()
            self.assertEqual([row.phone for row in rows],
                             ['0201234567', '0241234567', '0243333333', '0244444444'])
            self.assertTrue(all(row.status == 'pending' for row in rows))
            process_sms_broadcasts()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(SmsBroadcastRecipient.query.filter_by(status='pending').count(), 2)
            process_sms_broadcasts()
            process_sms_broadcasts()
            self.assertEqual(send.call_count, 4)
        self.assertEqual(SmsBroadcastRecipient.query.filter_by(status='sent').count(), 4)
        page = client.get('/admin/broadcast-sms')
        self.assertIn(b'Accepted by provider:', page.data)
        from app.models import AuditLog
        self.assertEqual(AuditLog.query.filter_by(admin_id=self.admin_id, action='broadcast_sms').count(), 1)

    def test_customer_contacts_export_matches_sms_audience_and_sample_columns(self):
        from openpyxl import load_workbook
        from app.models import MomoReminderOrder, MomoReminderPayer

        main_order = Transaction(
            user_id=self.owner_id, reference='EXPORTMAIN', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), status='failed',
        )
        duplicate = Transaction(
            user_id=self.owner_id, reference='EXPORTDUP', network='AT', volume='1GB',
            recipient='+233 24 123 4567', amount=Decimal('5'), status='awaiting_payment',
        )
        invalid = Transaction(
            user_id=self.owner_id, reference='EXPORTBAD', network='MTN', volume='1GB',
            recipient='bad', amount=Decimal('5'), status='completed',
        )
        shop_order = StorefrontOrder(
            reference='EXPORTSHOP', paystack_ref='EXPORTSHOP', storefront_id=self.shop_id,
            network='TEL', volume='1GB', recipient='0201234567', customer_email='buyer@example.test',
            amount=Decimal('5'), charge_amount=Decimal('5.15'), cost=Decimal('4'),
            shop_earning=Decimal('1'), status='failed', payment_status='awaiting_payment',
        )
        db.session.add_all([main_order, duplicate, invalid, shop_order,
                            MomoReminderPayer(phone='0243333333')])
        db.session.flush()
        db.session.add(MomoReminderOrder(payer_phone='0243333333', storefront_order_id=shop_order.id))
        db.session.commit()

        client = self.admin_client()
        page = client.get('/admin/broadcast-sms')
        self.assertIn(b'Download data customer contacts', page.data)
        with patch('app.services.sms_broadcast.send_sms_by_provider') as send:
            response = client.get('/admin/export/data-customer-contacts')
        send.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertIn('data_customer_contacts.xlsx', response.headers['Content-Disposition'])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        workbook = load_workbook(io.BytesIO(response.data))
        self.assertEqual(workbook.sheetnames, ['SampleSheet'])
        sheet = workbook.active
        self.assertEqual(list(sheet.values), [
            ('Name', 'Email', 'Mobile', 'Date', 'Custom1', 'Custom2'),
            (None, None, '233201234567', None, None, None),
            (None, None, '233241234567', None, None, None),
            (None, None, '233243333333', None, None, None),
        ])
        self.assertEqual(sheet['C2'].number_format, '@')

    def test_customer_contacts_export_requires_admin_and_complete_audience(self):
        from app.models import MomoReminderOrder
        from flask import g

        g.pop('_login_user', None)
        client = self.app.test_client()
        self.assertEqual(client.get('/admin/export/data-customer-contacts').status_code, 302)
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
            session['_fresh'] = True
        g.pop('_login_user', None)
        response = client.get('/admin/export/data-customer-contacts')
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('/login', response.headers['Location'])
        MomoReminderOrder.__table__.drop(bind=db.engine)
        response = self.admin_client().get('/admin/export/data-customer-contacts', follow_redirects=True)
        self.assertIn(b'Could not load customer numbers', response.data)
        self.assertNotEqual(response.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def test_customer_sms_rejects_bad_extra_numbers_and_missing_payer_table(self):
        from app.models import MomoReminderOrder, SmsBroadcast

        client = self.admin_client()
        data = {'target': 'data_customers', 'provider': 'wigal', 'message': 'Test',
                'extra_numbers': 'not-a-number'}
        response = client.post('/admin/broadcast-sms', data=data, follow_redirects=True)
        self.assertIn(b'Enter valid Ghanaian phone numbers', response.data)
        MomoReminderOrder.__table__.drop(bind=db.engine)
        response = client.post('/admin/broadcast-sms', data={**data, 'extra_numbers': ''},
                               follow_redirects=True)
        self.assertIn(b'Could not load customer numbers', response.data)
        self.assertEqual(SmsBroadcast.query.count(), 0)

    def test_existing_agent_sms_audience_still_uses_profile_numbers(self):
        db.session.get(User, self.owner_id).phone = '0241234567'
        db.session.commit()
        client = self.admin_client()
        data = {'target': 'agent', 'provider': 'wigal', 'message': 'Test',
                'extra_numbers': '0271112222'}
        from app.models import SmsBroadcastRecipient
        response = client.post('/admin/broadcast-sms', data=data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual([r.phone for r in SmsBroadcastRecipient.query.order_by(
            SmsBroadcastRecipient.id
        ).all()], ['0241234567', '0271112222'])

    def test_sms_queue_does_not_retry_unconfirmed_or_interrupted_attempts(self):
        from app.models import SmsBroadcast, SmsBroadcastRecipient
        from app.services.sms_broadcast import process_sms_broadcasts

        job = SmsBroadcast(admin_id=self.admin_id, target='data_customers',
                           provider='wigal', message='Test')
        db.session.add(job)
        db.session.flush()
        db.session.add_all([
            SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000001', status='sending',
                                  started_at=datetime.utcnow() - timedelta(minutes=4)),
            SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000002', status='pending'),
            SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000003', status='pending'),
            SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000004', status='pending'),
        ])
        db.session.commit()
        with patch('app.services.sms_broadcast.send_sms_by_provider', side_effect=[
            {'status': 'error', 'message': 'timeout'}, {'status': 'success'},
            RuntimeError('provider error')
        ]) as send:
            process_sms_broadcasts()
            process_sms_broadcasts()
        self.assertEqual(send.call_count, 3)
        self.assertEqual([row.status for row in SmsBroadcastRecipient.query.order_by(
            SmsBroadcastRecipient.id
        ).all()], ['unknown', 'unknown', 'sent', 'unknown'])
        page = self.admin_client().get('/admin/broadcast-sms')
        self.assertIn(b'Unconfirmed:', page.data)
        self.assertIn(b'not retried automatically', page.data)
        self.assertIn(b'0240000001', page.data)
        self.assertIn(b'0240000002', page.data)
        self.assertIn(b'0240000004', page.data)
        self.assertNotIn(b'0240000003', page.data)

    def test_sms_queue_overlapping_poll_does_not_send_claimed_recipient_twice(self):
        from app.models import SmsBroadcast, SmsBroadcastRecipient
        from app.services.sms_broadcast import process_sms_broadcasts

        job = SmsBroadcast(admin_id=self.admin_id, target='agent', provider='wigal', message='Test')
        db.session.add(job)
        db.session.flush()
        db.session.add_all([
            SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000001'),
            SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000002'),
        ])
        db.session.commit()
        calls = []

        def send(phone, message, provider):
            calls.append(phone)
            if len(calls) == 1:
                process_sms_broadcasts()
            return {'status': 'success'}

        with patch('app.services.sms_broadcast.send_sms_by_provider', side_effect=send):
            process_sms_broadcasts()
        self.assertEqual(calls, ['0240000001', '0240000002'])
        self.assertEqual(SmsBroadcastRecipient.query.filter_by(status='sent').count(), 2)

    def test_sms_history_paginates_all_admin_broadcasts(self):
        from app.models import SmsBroadcast, SmsBroadcastRecipient

        other_admin = User(username='admin2', email='admin2@example.test', password_hash='x', role='admin')
        db.session.add(other_admin)
        db.session.flush()
        for index in range(21):
            job = SmsBroadcast(
                admin_id=other_admin.id if index == 0 else self.admin_id,
                target='agent', provider='wigal', message=f'Message {index}',
            )
            db.session.add(job)
            db.session.flush()
            db.session.add(SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000001'))
        db.session.commit()
        client = self.admin_client()
        page = client.get('/admin/broadcast-sms')
        self.assertIn(b'Message 20', page.data)
        self.assertNotIn(b'Message 0<', page.data)
        self.assertIn(b'Page 1 of 2', page.data)
        self.assertIn(b'Cancel pending messages', page.data)
        older = client.get('/admin/broadcast-sms?page=2')
        self.assertIn(b'Message 0', older.data)
        self.assertIn(b'Page 2 of 2', older.data)

    def test_sms_cancel_stops_only_pending_messages_in_selected_broadcast(self):
        from app.models import AuditLog, SmsBroadcast, SmsBroadcastRecipient
        from app.services.sms_broadcast import process_sms_broadcasts

        first = SmsBroadcast(admin_id=self.admin_id, target='agent', provider='wigal', message='First')
        second = SmsBroadcast(admin_id=self.admin_id, target='agent', provider='wigal', message='Second')
        db.session.add_all([first, second])
        db.session.flush()
        db.session.add_all([
            SmsBroadcastRecipient(broadcast_id=first.id, phone='0240000001', status='pending'),
            SmsBroadcastRecipient(broadcast_id=first.id, phone='0240000002', status='pending'),
            SmsBroadcastRecipient(broadcast_id=first.id, phone='0240000003', status='sent'),
            SmsBroadcastRecipient(broadcast_id=first.id, phone='0240000004', status='unknown'),
            SmsBroadcastRecipient(broadcast_id=second.id, phone='0240000005', status='pending'),
        ])
        db.session.commit()
        client = self.admin_client()
        client.get('/admin/broadcast-sms')
        with client.session_transaction() as session:
            token = session['sms_broadcast_cancel_token']
        cancel_url = f'/admin/broadcast-sms/{first.id}/cancel'
        denied = client.post(cancel_url, data={'cancel_token': 'wrong'}, follow_redirects=True)
        self.assertIn(b'form expired', denied.data)
        self.assertEqual(SmsBroadcastRecipient.query.filter_by(status='pending').count(), 3)

        def send(phone, message, provider):
            if phone == '0240000001':
                result = client.post(cancel_url, data={'cancel_token': token}, follow_redirects=True)
                self.assertIn(b'Cancelled 1 pending message', result.data)
            return {'status': 'success'}

        with patch('app.services.sms_broadcast.send_sms_by_provider', side_effect=send) as sender:
            process_sms_broadcasts()
        self.assertEqual([call.args[0] for call in sender.call_args_list], ['0240000001', '0240000005'])
        rows = SmsBroadcastRecipient.query.order_by(SmsBroadcastRecipient.id).all()
        self.assertEqual([row.status for row in rows], ['sent', 'cancelled', 'sent', 'unknown', 'sent'])
        self.assertIsNotNone(rows[1].finished_at)
        self.assertEqual(AuditLog.query.filter_by(action='cancel_broadcast_sms').count(), 1)
        page = client.get('/admin/broadcast-sms')
        self.assertIn(b'Cancelled: <strong>1</strong>', page.data)
        self.assertNotIn(b'Cancel pending messages', page.data)
        repeat = client.post(cancel_url, data={'cancel_token': token}, follow_redirects=True)
        self.assertIn(b'No pending messages remain', repeat.data)
        missing = client.post('/admin/broadcast-sms/99999/cancel',
                              data={'cancel_token': token}, follow_redirects=True)
        self.assertIn(b'SMS broadcast not found', missing.data)

    def test_sms_cancel_requires_admin(self):
        from flask import g
        from app.models import SmsBroadcast, SmsBroadcastRecipient

        job = SmsBroadcast(admin_id=self.admin_id, target='agent', provider='wigal', message='Test')
        db.session.add(job)
        db.session.flush()
        db.session.add(SmsBroadcastRecipient(broadcast_id=job.id, phone='0240000001'))
        db.session.commit()
        client = self.app.test_client()
        url = f'/admin/broadcast-sms/{job.id}/cancel'
        g.pop('_login_user', None)
        self.assertEqual(client.post(url).status_code, 302)
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
            session['_fresh'] = True
        g.pop('_login_user', None)
        self.assertEqual(client.post(url, data={'cancel_token': 'anything'}).status_code, 302)
        self.assertEqual(SmsBroadcastRecipient.query.one().status, 'pending')

    def test_sms_queue_creation_rolls_back_if_recipients_cannot_be_saved(self):
        from app.models import SmsBroadcast
        from sqlalchemy.exc import SQLAlchemyError

        db.session.get(User, self.owner_id).phone = '0241234567'
        db.session.commit()
        with patch('app.models.SmsBroadcastRecipient', side_effect=SQLAlchemyError('test failure')):
            response = self.admin_client().post('/admin/broadcast-sms', data={
                'target': 'agent', 'provider': 'wigal', 'message': 'Test'
            }, follow_redirects=True)
        self.assertIn(b'no messages were queued', response.data)
        self.assertEqual(SmsBroadcast.query.count(), 0)

    def test_sms_queue_missing_blocks_sending_and_browser_repair_creates_tables(self):
        from app.models import SmsBroadcast, SmsBroadcastRecipient

        SmsBroadcastRecipient.__table__.drop(bind=db.engine)
        SmsBroadcast.__table__.drop(bind=db.engine)
        admin = db.session.get(User, self.admin_id)
        admin.set_password('repair-test-password')
        db.session.get(User, self.owner_id).phone = '0241234567'
        db.session.commit()
        client = self.admin_client()
        response = client.post('/admin/broadcast-sms', data={
            'target': 'agent', 'provider': 'wigal', 'message': 'Test'
        }, follow_redirects=True)
        self.assertIn(b'queue tables are missing', response.data)
        self.assertFalse(db.inspect(db.engine).has_table('sms_broadcasts'))
        page = client.get('/admin/repair-order-retry-columns')
        self.assertIn(b'Create SMS broadcast queue tables', page.data)
        with client.session_transaction() as session:
            token = session['order_retry_repair_token']
        data = {'form_token': token, 'password': 'wrong-password', 'confirm': 'yes',
                'action': 'create_sms_broadcast_tables'}
        self.assertEqual(client.post('/admin/repair-order-retry-columns', data=data).status_code, 403)
        self.assertFalse(db.inspect(db.engine).has_table('sms_broadcasts'))
        client.get('/admin/repair-order-retry-columns')
        with client.session_transaction() as session:
            token = session['order_retry_repair_token']
        data.update(form_token=token, password='repair-test-password', confirm='')
        self.assertEqual(client.post('/admin/repair-order-retry-columns', data=data).status_code, 400)
        self.assertFalse(db.inspect(db.engine).has_table('sms_broadcasts'))
        client.get('/admin/repair-order-retry-columns')
        with client.session_transaction() as session:
            token = session['order_retry_repair_token']
        response = client.post('/admin/repair-order-retry-columns', data={
            'form_token': token, 'password': 'repair-test-password', 'confirm': 'yes',
            'action': 'create_sms_broadcast_tables',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'sms_broadcast_recipients</code>: present', response.data)
        self.assertTrue(db.inspect(db.engine).has_table('sms_broadcasts'))
        self.assertTrue(db.inspect(db.engine).has_table('sms_broadcast_recipients'))

    def test_momo_reminder_counts_public_and_storefront_orders_once(self):
        from app.models import MomoReminderOrder, MomoReminderPayer

        tx = Transaction(
            user_id=self.owner_id, reference='PUBLICREMINDER1', paystack_ref='PUBLICREMINDER1',
            network='MTN', volume='1GB', recipient='0249999999', amount=Decimal('5'),
            status='awaiting_payment', price_type='customer', payment_method='paystack',
        )
        order = StorefrontOrder(
            reference='SFOREMINDER1', paystack_ref='SFOREMINDER1', storefront_id=self.shop_id,
            network='MTN', volume='1GB', recipient='0248888888', amount=Decimal('5'),
            charge_amount=Decimal('5.15'), cost=Decimal('4'), shop_earning=Decimal('1'),
        )
        db.session.add_all([tx, order])
        db.session.commit()
        gateway = {'status': True, 'data': {'status': 'pending'}}
        with patch('app.services.paystack.charge_mobile_money', return_value=gateway), \
             patch('app.services.momo_reminders.send_sms', return_value={'status': 'success'}) as sms:
            response = self.client.post('/buy/owner/charge-momo', json={
                'reference': tx.reference, 'payer': '+233 24 123 4567',
            })
            self.assertEqual(response.status_code, 200)
            sms.assert_not_called()
            response = self.client.post('/orders/SFOREMINDER1/momo', base_url=self.shop_url,
                                        json={'payer': '0241234567'})
            self.assertEqual(response.status_code, 200)
            sms.assert_called_once()
            self.assertEqual(sms.call_args.args[0], '0241234567')
            self.assertIn('*170#', sms.call_args.args[1])
            self.client.post('/orders/SFOREMINDER1/momo', base_url=self.shop_url,
                             json={'payer': '0241234567'})
            self.assertEqual(sms.call_count, 1)
            self.assertEqual(MomoReminderOrder.query.count(), 2)

            next_tx = Transaction(
                user_id=self.owner_id, reference='PUBLICREMINDER2', paystack_ref='PUBLICREMINDER2',
                network='MTN', volume='1GB', recipient='0249999999', amount=Decimal('5'),
                status='awaiting_payment', price_type='customer', payment_method='paystack',
            )
            db.session.add(next_tx)
            db.session.commit()
            self.client.post('/buy/owner/charge-momo', json={
                'reference': next_tx.reference, 'payer': '0241234567',
            })
            self.assertEqual(sms.call_count, 1)
            MomoReminderPayer.query.one().last_reminder_at = datetime.utcnow() - timedelta(minutes=6)
            db.session.commit()
            another = Transaction(
                user_id=self.owner_id, reference='PUBLICREMINDER3', paystack_ref='PUBLICREMINDER3',
                network='MTN', volume='1GB', recipient='0249999999', amount=Decimal('5'),
                status='awaiting_payment', price_type='customer', payment_method='paystack',
            )
            db.session.add(another)
            db.session.commit()
            self.client.post('/buy/owner/charge-momo', json={
                'reference': another.reference, 'payer': '0241234567',
            })
            self.assertEqual(sms.call_count, 2)

    def test_storefront_momo_send_otp_shows_code_form_and_skips_poll_until_submitted(self):
        order = StorefrontOrder(
            reference='SFOOTPSTART123', paystack_ref='SFOOTPSTART123',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0249999999', amount=Decimal('5'), charge_amount=Decimal('5.15'),
            cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='awaiting_payment', status='awaiting_payment',
        )
        db.session.add(order)
        db.session.commit()

        with patch('app.services.paystack.charge_mobile_money', return_value={
            'status': True, 'data': {'status': 'send_otp', 'display_text': 'Enter code'},
        }), patch('app.services.momo_reminders.record_momo_order'):
            response = self.client.post(
                f'/orders/{order.reference}/momo', base_url=self.shop_url,
                json={'payer': '0241234567'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['gateway_status'], 'send_otp')
        status_page = self.client.get(
            f'/orders/{order.reference}?otp=1', base_url=self.shop_url,
        )
        self.assertEqual(status_page.status_code, 200)
        self.assertIn(b'Verify your phone number', status_page.data)
        self.assertIn(b'function submitStorefrontOtp()', status_page.data)

    def test_storefront_submits_paystack_momo_verification_code(self):
        order = StorefrontOrder(
            reference='SFOOTPSUBMIT123', paystack_ref='SFOOTPSUBMIT123',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0249999999', amount=Decimal('5'), charge_amount=Decimal('5.15'),
            cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='awaiting_payment', status='awaiting_payment',
        )
        db.session.add(order)
        db.session.commit()

        with patch('app.services.paystack.submit_mobile_money_otp', return_value={
            '_http': 200, 'status': True, 'data': {'status': 'pending'},
        }) as submit:
            response = self.client.post(
                f'/orders/{order.reference}/otp', base_url=self.shop_url,
                json={'otp': '123456'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['gateway_status'], 'pending')
        submit.assert_called_once_with(order.paystack_ref, '123456')

    def test_public_paystack_momo_otp_is_submitted_for_seller_order(self):
        tx = Transaction(
            user_id=self.owner_id, sold_by=self.owner_id, reference='PUBLICOTP1234',
            paystack_ref='PUBLICOTP1234', network='MTN', volume='1GB',
            recipient='0249999999', amount=Decimal('5'), status='awaiting_payment',
            payment_method='paystack', price_type='customer',
        )
        db.session.add(tx)
        db.session.commit()

        with patch('app.services.paystack.submit_mobile_money_otp', return_value={
            '_http': 200, 'status': True, 'data': {'status': 'pending'},
        }) as submit:
            response = self.client.post('/buy/owner/submit-otp', json={
                'reference': tx.reference, 'otp': '123456',
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['gateway_status'], 'pending')
        submit.assert_called_once_with(tx.paystack_ref, '123456')

    def test_public_paystack_momo_otp_rejects_bad_codes_and_other_sellers(self):
        tx = Transaction(
            user_id=self.owner_id, sold_by=self.owner_id, reference='PUBLICOTP5678',
            paystack_ref='PUBLICOTP5678', network='MTN', volume='1GB',
            recipient='0249999999', amount=Decimal('5'), status='awaiting_payment',
            payment_method='paystack', price_type='customer',
        )
        db.session.add(tx)
        db.session.commit()

        with patch('app.services.paystack.submit_mobile_money_otp') as submit:
            bad_code = self.client.post('/buy/owner/submit-otp', json={
                'reference': tx.reference, 'otp': 'abc',
            })
            other_seller = self.client.post('/buy/admin/submit-otp', json={
                'reference': tx.reference, 'otp': '123456',
            })

        self.assertEqual(bad_code.status_code, 400)
        self.assertEqual(other_seller.status_code, 404)
        submit.assert_not_called()

    def test_momo_reminder_excludes_old_paid_other_payers_and_non_mtn(self):
        from app.models import MomoReminderOrder
        from app.services.momo_reminders import record_momo_order

        def make_order(index, status='awaiting_payment', age=0):
            tx = Transaction(
                user_id=self.owner_id, reference=f'REMINDER{index}', network='MTN',
                volume='1GB', recipient='0240000000', amount=Decimal('5'),
                status=status, created_at=datetime.utcnow() - timedelta(minutes=age),
            )
            db.session.add(tx)
            db.session.commit()
            return tx

        with patch('app.services.momo_reminders.send_sms', return_value={'status': 'success'}) as sms:
            record_momo_order(make_order(1, age=31), '0241234567')
            record_momo_order(make_order(2, status='completed'), '0241234567')
            record_momo_order(make_order(3), '0247654321')
            record_momo_order(make_order(4), '0201234567')
            record_momo_order(make_order(5), '0241234567')
            sms.assert_not_called()
            self.assertEqual(MomoReminderOrder.query.count(), 2)
            record_momo_order(make_order(6), '0241234567')
            sms.assert_called_once()
            from app.models import MomoReminderPayer
            MomoReminderPayer.query.filter_by(phone='0241234567').one().last_reminder_at = (
                datetime.utcnow() - timedelta(minutes=6)
            )
            db.session.commit()
            record_momo_order(make_order(7, status='completed'), '0241234567')
            sms.assert_called_once()

    def test_failed_momo_charge_does_not_count_or_send_reminder(self):
        from app.models import MomoReminderOrder
        tx = Transaction(
            user_id=self.owner_id, reference='FAILEDCHARGE1', paystack_ref='FAILEDCHARGE1',
            network='MTN', volume='1GB', recipient='0241234567', amount=Decimal('5'),
            status='awaiting_payment', price_type='customer', payment_method='paystack',
        )
        db.session.add(tx)
        db.session.commit()
        with patch('app.services.paystack.charge_mobile_money', return_value={'status': False}), \
             patch('app.services.momo_reminders.send_sms') as sms:
            response = self.client.post('/buy/owner/charge-momo', json={
                'reference': tx.reference, 'payer': '0241234567',
            })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(MomoReminderOrder.query.count(), 0)
        sms.assert_not_called()

    def test_moolre_customer_orders_contribute_to_reminders(self):
        txs = [
            Transaction(
                user_id=self.owner_id, reference=f'MOOLREREMINDER{i}', network='MTN',
                volume='1GB', recipient='0240000000', amount=Decimal('5'),
                status='awaiting_payment', price_type='customer', payment_method='moolre',
            )
            for i in range(2)
        ]
        db.session.add_all(txs)
        db.session.commit()
        with patch('app.services.moolre.create_payment_link', return_value={
            'status': 1, 'payment_url': 'https://example.test/payment',
        }), patch('app.services.momo_reminders.send_sms', return_value={'status': 'success'}) as sms:
            for tx in txs:
                response = self.client.post('/buy/owner/moolre', json={
                    'reference': tx.reference, 'payer': '0241234567',
                })
                self.assertEqual(response.status_code, 200)
            sms.assert_called_once()

    def test_reminder_migration_creates_tables_idempotently(self):
        from app.models import MomoReminderOrder, MomoReminderPayer

        MomoReminderOrder.__table__.drop(bind=db.engine)
        MomoReminderPayer.__table__.drop(bind=db.engine)
        runner = self.app.test_cli_runner()
        for _ in range(2):
            result = runner.invoke(args=['migrate-momo-reminders'])
            self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(db.inspect(db.engine).has_table('momo_reminder_payers'))
        self.assertTrue(db.inspect(db.engine).has_table('momo_reminder_orders'))

    def test_browser_repair_creates_only_momo_reminder_tables_with_admin_confirmation(self):
        from app.models import AuditLog, MomoReminderOrder, MomoReminderPayer

        MomoReminderOrder.__table__.drop(bind=db.engine)
        MomoReminderPayer.__table__.drop(bind=db.engine)
        admin = db.session.get(User, self.admin_id)
        admin.set_password('repair-test-password')
        db.session.commit()
        client = self.admin_client()
        page = client.get('/admin/repair-order-retry-columns')
        self.assertIn(b'Create MoMo reminder tables', page.data)
        with client.session_transaction() as session:
            token = session['order_retry_repair_token']
        data = {
            'form_token': token, 'password': 'wrong-password', 'confirm': 'yes',
            'action': 'create_momo_reminder_tables',
        }
        self.assertEqual(client.post('/admin/repair-order-retry-columns', data=data).status_code, 403)
        self.assertFalse(db.inspect(db.engine).has_table('momo_reminder_payers'))
        client.get('/admin/repair-order-retry-columns')
        with client.session_transaction() as session:
            data['form_token'] = session['order_retry_repair_token']
        data['password'] = 'repair-test-password'
        response = client.post('/admin/repair-order-retry-columns', data=data)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'momo_reminder_orders</code>: present', response.data)
        self.assertNotIn(b'Create MoMo reminder tables', response.data)
        self.assertTrue(db.inspect(db.engine).has_table('momo_reminder_payers'))
        self.assertTrue(db.inspect(db.engine).has_table('momo_reminder_orders'))
        self.assertEqual(AuditLog.query.filter_by(action='momo_reminder_schema_repair').count(), 1)

    def test_admin_paid_storefront_retry_and_manual_completion(self):
        order = StorefrontOrder(
            reference='SF-ADMIN-RETRY', paystack_ref='SF-ADMIN-RETRY', storefront_id=self.shop_id,
            network='MTN', volume='1GB', recipient='0241234567', amount=Decimal('5'),
            charge_amount=Decimal('5.15'), cost=Decimal('4'), shop_earning=Decimal('1'),
            payment_mode='bdoz', payment_status='refund_required', status='failed')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'order_retry_paid',
                'confirmation': 'provider-case', 'confirmed': 'yes'}
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'order_id': 'provider-retry', 'provider': 'elsbee'
        }) as place:
            client.post('/admin/storefront-commerce', data=data)
            client.post('/admin/storefront-commerce', data=data)
        place.assert_called_once()
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'provider-retry'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))
        client.post('/admin/storefront-commerce', data={
            **data, 'action': 'order_set_status', 'status': 'completed'})
        self.assertEqual(order.status, 'completed')
        from app.models import StorefrontWallet
        self.assertEqual(StorefrontWallet.query.filter_by(storefront_id=self.shop_id).one().balance, Decimal('1'))

    def test_admin_uncertain_storefront_retry_requires_reconciliation(self):
        order = StorefrontOrder(
            reference='SF-ADMIN-UNKNOWN', paystack_ref='SF-ADMIN-UNKNOWN', storefront_id=self.shop_id,
            network='MTN', volume='1GB', recipient='0241234567', amount=Decimal('5'),
            charge_amount=Decimal('5.15'), cost=Decimal('4'), shop_earning=Decimal('1'),
            payment_mode='bdoz', payment_status='refund_required', status='failed')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'order_retry_paid',
                'confirmation': 'provider-case', 'confirmed': 'yes'}
        with patch('app.services.provider.place_order', return_value={'status': 0, 'outcome_unknown': True}) as place:
            client.post('/admin/storefront-commerce', data=data)
            client.post('/admin/storefront-commerce', data=data)
            place.assert_called_once()
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))
        client.post('/admin/storefront-commerce', data={
            **data, 'action': 'order_set_status', 'status': 'failed'})
        self.assertEqual(order.status, 'on_hold')
        client.post('/admin/storefront-commerce', data={
            **data, 'action': 'owner_order_confirm_rejected'})
        self.assertEqual(order.status, 'on_hold')
        event = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).order_by(
            DeliveryStatusEvent.id.desc()).first()
        event.created_at = datetime.utcnow() - timedelta(minutes=6)
        db.session.commit()
        client.post('/admin/storefront-commerce', data={
            **data, 'action': 'owner_order_confirm_rejected'})
        self.assertEqual((order.status, order.payment_status), ('failed', 'refund_required'))

    def test_admin_can_retry_failed_paid_paystack_storefront_without_new_charge(self):
        client = self.admin_client()
        for index, mode in enumerate(('bdoz', 'owner_paystack')):
            with self.subTest(mode=mode):
                order = StorefrontOrder(
                    reference=f'SF-PAID-RETRY-{index}', paystack_ref=f'SF-PAID-RETRY-{index}',
                    storefront_id=self.shop_id, network='MTN', volume='1GB',
                    recipient=f'02412345{index:02d}', amount=Decimal('5'),
                    charge_amount=Decimal('5.15'), cost=Decimal('4'), shop_earning=Decimal('1'),
                    payment_mode=mode, payment_status='paid', status='failed')
                db.session.add(order)
                db.session.commit()
                page = client.get('/admin/storefront-commerce', query_string={'order_id': order.id})
                self.assertIn(b'Retry paid order', page.data)
                data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'order_retry_paid',
                        'confirmation': 'provider-case', 'confirmed': 'yes'}
                with patch('app.services.provider.place_order', return_value={
                    'status': 1, 'order_id': f'provider-{index}', 'provider': 'elsbee'
                }) as provider:
                    client.post('/admin/storefront-commerce', data=data)
                    client.post('/admin/storefront-commerce', data=data)
                provider.assert_called_once()
                db.session.refresh(order)
                self.assertEqual((order.status, order.payment_status, order.provider_ref),
                                 ('pending', 'paid', f'provider-{index}'))
                self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))

    def test_admin_paid_retry_blocks_refunded_and_unconfirmed_orders(self):
        order = StorefrontOrder(
            reference='SF-REFUNDED-NO-RETRY', paystack_ref='SF-REFUNDED-NO-RETRY',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5.15'),
            cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='refunded', status='failed')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'order_retry_paid',
                'confirmation': 'provider-case', 'confirmed': 'yes'}
        with patch('app.services.provider.place_order') as provider:
            response = client.post('/admin/storefront-commerce', data=data, follow_redirects=True)
            self.assertIn(b'Retry requires a failed Paystack order', response.data)
            order.payment_status = 'paid'
            db.session.commit()
            client.post('/admin/storefront-commerce', data={**data, 'confirmed': ''})
            provider.assert_not_called()
        self.assertEqual((order.status, order.payment_status), ('failed', 'paid'))

    def test_api_admin_retry_requires_retained_payment_and_handles_unknown(self):
        order = Transaction(
            user_id=self.owner_id, reference='API_ADMIN_TEST', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), status='failed',
            payment_method='api', wallet_refunded=True)
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'tx_id': order.id, 'provider_confirmed': True}
        with patch('app.routes.dashboard.place_order', return_value={
            'status': 0, 'outcome_unknown': True
        }) as place:
            self.assertEqual(client.post('/admin/orders/retry', json=data).status_code, 409)
            place.assert_not_called()
            order.wallet_refunded = False
            db.session.commit()
            self.assertEqual(client.post('/admin/orders/retry', json={'tx_id': order.id}).status_code, 400)
            response = client.post('/admin/orders/retry', json=data)
            self.assertEqual(response.status_code, 502)
            self.assertEqual(order.status, 'pending')
            self.assertEqual(client.post('/admin/orders/retry', json=data).status_code, 400)
            self.assertEqual(client.post('/admin/orders/set-status', json={
                'tx_id': order.id, 'status': 'failed'}).status_code, 409)
            place.assert_called_once()
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))
        from app.routes.webhook import _find_transaction_by_reference
        self.assertIsNone(_find_transaction_by_reference('API_ADMIN_TEST'))
        order.updated_at = datetime.utcnow() - timedelta(minutes=6)
        db.session.commit()
        response = client.post('/admin/orders/set-status', json={
            'tx_id': order.id, 'status': 'pending', 'provider_confirmation': 'provider-123'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.datawax_order, 'provider-123')

    def test_wallet_retry_checks_balance_before_provider_on_both_routes(self):
        order = Transaction(
            user_id=self.owner_id, reference='BDOZ_WALLET_RETRY', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('4'), status='failed',
            payment_method='wallet', price_type='direct', wallet_refunded=True)
        db.session.add(order)
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        wallet.balance = Decimal('3.99')
        db.session.commit()
        admin = self.admin_client()
        from flask import g
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard.place_order') as place:
            response = admin.post('/admin/orders/retry', json={'tx_id': order.id})
            self.assertEqual(response.status_code, 402)
            g.pop('_login_user', None)
            with admin.session_transaction() as session:
                session['_user_id'] = str(self.owner_id)
            response = admin.post('/ai/replace-order', json={'tx_id': order.id})
            self.assertEqual(response.status_code, 402)
            place.assert_not_called()
        db.session.refresh(order)
        db.session.refresh(wallet)
        self.assertEqual((order.status, order.reference, wallet.balance),
                         ('failed', 'BDOZ_WALLET_RETRY', Decimal('3.99')))

    def test_wallet_retry_blocks_ambiguous_prior_payment(self):
        order = Transaction(
            user_id=self.owner_id, reference='BDOZ_AMBIGUOUS', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('4'), status='failed',
            payment_method='wallet', price_type='direct', wallet_refunded=False)
        db.session.add(order)
        db.session.commit()
        admin = self.admin_client()
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard.place_order') as place:
            response = admin.post('/admin/orders/retry', json={'tx_id': order.id})
            self.assertEqual(response.status_code, 409)
            self.assertIn('payment needs review', response.get_json()['error'])
            place.assert_not_called()
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))

    def test_low_wallet_blocks_new_dashboard_api_and_storefront_orders(self):
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        wallet.balance = Decimal('3.99')
        user = db.session.get(User, self.owner_id)
        db.session.commit()
        client = self.admin_client()
        from flask import g
        g.pop('_login_user', None)
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard._is_network_disabled', return_value=False), \
                patch('app.routes.dashboard._network_mismatch_error', return_value=None), \
                patch('app.routes.dashboard.place_order') as dashboard_place, \
                patch('app.services.provider.place_order') as provider_place, \
                patch('app.services.commission.get_price', return_value=Decimal('4')):
            response = client.post('/buy', data={'network': 'MTN', 'volume': '1GB', 'recipient': '0241234567'})
            self.assertEqual(response.status_code, 302)
            with client.session_transaction() as session:
                self.assertIn('Insufficient', session['_flashes'][-1][1])
            response = client.post('/bulk-order', data={'network': 'MTN', 'volume': '1GB', 'numbers': '0241234567'})
            self.assertEqual(response.status_code, 302)
            with client.session_transaction() as session:
                self.assertIn('Insufficient', session['_flashes'][-1][1])
            response = client.post('/api/v1/buy', headers={'X-API-KEY': user.api_key},
                                   json={'network': 'MTN', 'volume': '1GB', 'customer_number': '0241234567'})
            self.assertEqual(response.status_code, 402)
            g.pop('_login_user', None)
            response = self.client.post('/dashboard/orders/place', base_url=self.shop_url,
                                        data={'form_token': 'test-token', 'bundle': 'MTN|1GB',
                                              'recipient': '0241234567', 'payment_method': 'wallet'})
            self.assertEqual(response.status_code, 302)
            with self.client.session_transaction(base_url=self.shop_url) as session:
                self.assertIn('Insufficient', session['_flashes'][-1][1])
            dashboard_place.assert_not_called()
            provider_place.assert_not_called()
        db.session.refresh(wallet)
        self.assertEqual(wallet.balance, Decimal('3.99'))

    def test_new_wallet_failures_record_whether_retry_is_safe(self):
        client = self.admin_client()
        from flask import g
        g.pop('_login_user', None)
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard._is_network_disabled', return_value=False), \
                patch('app.routes.dashboard._network_mismatch_error', return_value=None), \
                patch('app.routes.dashboard._send_order_confirmation'), \
                patch('app.routes.notifications.send_single_failure_email'), \
                patch('app.routes.notifications.check_order_failure_alert'):
            for path, number_key in [('/buy', 'recipient'), ('/bulk-order', 'numbers')]:
                for uncertain in (False, True):
                    with self.subTest(path=path, uncertain=uncertain), \
                            patch('app.routes.dashboard.place_order', return_value={
                                'status': 0, 'outcome_unknown': uncertain, 'message': 'failed'
                            }):
                        client.post(path, data={'network': 'MTN', 'volume': '1GB',
                                                number_key: '0241234567'})
                    order = Transaction.query.order_by(Transaction.id.desc()).first()
                    self.assertEqual(order.status, 'failed')
                    self.assertEqual(order.wallet_refunded, not uncertain)
                    db.session.refresh(wallet)
                    self.assertEqual(wallet.balance, Decimal('10'))

    def test_wallet_retry_reserves_and_handles_rejected_or_unknown(self):
        order = Transaction(
            user_id=self.owner_id, reference='BDOZ_RESERVE', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('3'), status='failed',
            payment_method='wallet', price_type='direct', wallet_refunded=True)
        db.session.add(order)
        db.session.commit()
        admin = self.admin_client()
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        def verify_reservation(*args):
            db.session.expire_all()
            self.assertEqual(wallet.balance, Decimal('6'))
            self.assertEqual(order.status, 'on_hold')
            self.assertEqual(order.amount, Decimal('4'))
            return {'status': 0, 'outcome_unknown': False, 'message': 'rejected'}
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard.place_order', side_effect=verify_reservation):
            response = admin.post('/admin/orders/retry', json={'tx_id': order.id})
        self.assertEqual(response.status_code, 400)
        db.session.refresh(wallet)
        db.session.refresh(order)
        self.assertEqual(wallet.balance, Decimal('10'))
        self.assertEqual((order.status, order.wallet_refunded), ('failed', True))
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard.place_order', return_value={'status': 0, 'outcome_unknown': True}) as place:
            response = admin.post('/admin/orders/retry', json={'tx_id': order.id})
            self.assertEqual(response.status_code, 502)
            self.assertEqual(admin.post('/admin/orders/retry', json={'tx_id': order.id}).status_code, 400)
            place.assert_called_once()
        db.session.refresh(wallet)
        db.session.refresh(order)
        self.assertEqual((wallet.balance, order.status, order.wallet_refunded), (Decimal('6'), 'on_hold', False))
        self.assertEqual(admin.post('/admin/orders/set-status', json={'tx_id': order.id, 'status': 'failed'}).status_code, 409)

    def test_wallet_retry_accepts_exact_balance_and_missing_wallet_fails(self):
        order = Transaction(
            user_id=self.owner_id, reference='BDOZ_EXACT', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('4'), status='failed',
            payment_method='wallet', price_type='direct', wallet_refunded=True)
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        wallet.balance = Decimal('4')
        db.session.add(order)
        db.session.commit()
        admin = self.admin_client()
        with patch('app.routes.dashboard.get_cost_for_user', return_value=Decimal('4')), \
                patch('app.routes.dashboard.place_order', return_value={
                    'status': 1, 'order_id': 'provider-123', 'provider': 'elsbee'
                }) as place, patch('app.routes.dashboard._send_order_confirmation'):
            response = admin.post('/admin/orders/retry', json={'tx_id': order.id})
            self.assertEqual(response.status_code, 200)
            place.assert_called_once()
            db.session.refresh(wallet)
            self.assertEqual(wallet.balance, Decimal('0'))
            order.status = 'failed'
            order.wallet_refunded = True
            db.session.delete(wallet)
            db.session.commit()
            response = admin.post('/admin/orders/retry', json={'tx_id': order.id})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(place.call_count, 1)

    def publish_flyer(self, note='Our business', url='https://example.com/business',
                      image=None, token='test-token'):
        if image is None:
            image = flyer_image()
        return self.client.post('/dashboard/advertisements', base_url=self.shop_url, data={
            'form_token': token, 'action': 'create', 'note': note, 'social_url': url,
            'flyer': (io.BytesIO(image), 'flyer.png'),
        }, follow_redirects=True)

    def test_flyer_publication_landing_and_agent_link(self):
        response = self.publish_flyer()
        self.assertIn(b'Flyer published.', response.data)
        advertisement = StorefrontAdvertisement.query.one()
        agent = StorefrontAgent(
            storefront_id=self.shop_id, display_name='Agent', email='shopagent@example.test',
            path_slug='agent', password_hash='x', status='active',
        )
        db.session.add(agent)
        db.session.commit()
        landing = self.client.get('/', base_url=self.shop_url)
        self.assertIn(b'Our business', landing.data)
        self.assertNotIn(b'Shop agents', landing.data)
        self.assertIn(b'href="/login"', landing.data)
        self.assertIn(b'href="/signup"', landing.data)
        flyer = self.client.get(f'/storefront-assets/flyers/{advertisement.id}', base_url=self.shop_url)
        self.assertEqual(flyer.data, flyer_image())
        self.assertEqual(flyer.mimetype, 'image/png')
        self.assertEqual(flyer.headers['X-Content-Type-Options'], 'nosniff')
        agent_page = self.client.get('/buy/agent', base_url=self.shop_url)
        self.assertEqual(agent_page.status_code, 200)
        self.assertNotIn(b'Our business', agent_page.data)
        with self.client.session_transaction(base_url=self.shop_url) as session:
            token = session[f'storefront_agent_csrf_{self.shop_id}']
        response = self.client.post('/dashboard/advertisements', base_url=self.shop_url, data={
            'form_token': token, 'action': 'delete', 'advertisement_id': advertisement.id,
        }, follow_redirects=True)
        self.assertIn(b'Flyer removed.', response.data)
        self.assertEqual(StorefrontAdvertisement.query.count(), 0)

    def test_storefront_header_shows_business_logo_and_fallback(self):
        import base64
        shop = db.session.get(Storefront, self.shop_id)
        shop.logo_data = base64.b64encode(b'\x89PNG\r\n\x1a\nlogo').decode('ascii')
        shop.logo_mime = 'image/png'
        db.session.commit()
        landing = self.client.get('/', base_url=self.shop_url)
        header = landing.data.split(b'<header class="nav">', 1)[1].split(b'</header>', 1)[0]
        self.assertIn(b'src="/storefront-assets/logo"', header)
        self.assertIn(b'Login', header)
        self.assertIn(b'Sign up', header)
        self.assertEqual(self.client.get('/storefront-assets/logo', base_url=self.shop_url).data,
                         b'\x89PNG\r\n\x1a\nlogo')
        shop.logo_data = None
        db.session.commit()
        header = self.client.get('/', base_url=self.shop_url).data.split(
            b'<header class="nav">', 1)[1].split(b'</header>', 1)[0]
        self.assertNotIn(b'src="/storefront-assets/logo"', header)
        self.assertIn(b'>S</span>', header)

    def test_bdoz_loader_uses_available_logo(self):
        client = self.app.test_client()
        response = client.get('/login')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'class="loading-logo" src="/static/logo.png"', response.data)
        self.assertIn(b'id="loadingFallback"', response.data)
        self.assertIn(b"document.addEventListener('DOMContentLoaded', finish", response.data)
        self.assertIn(b'setTimeout(finish, 10000)', response.data)
        self.assertLess(response.data.index(b"window.showLoading = start"),
                        response.data.index(b'<div class="relative z-10">'))
        logo = client.get('/static/logo.png')
        self.assertEqual(logo.status_code, 200)
        self.assertEqual(logo.mimetype, 'image/png')
        self.assertTrue(logo.data.startswith(b'\x89PNG\r\n\x1a\n'))

    def test_price_update_records_unicode_audit_details(self):
        response = self.client.post('/catalog', base_url=self.shop_url, data={
            'form_token': 'test-token', 'action': 'set_prices', 'network': 'MTN',
            'volume': '1GB', 'agent_price': '4.60', 'customer_price': '4.60',
        }, follow_redirects=True)
        self.assertIn(b'Prices saved', response.data)
        event = StorefrontAuditEvent.query.filter_by(action='bundle_prices_updated').one()
        self.assertIn('GH₵4.60', event.details)
        self.assertEqual(StorefrontBundle.query.one().agent_price, Decimal('4.60'))

    def test_storefront_uses_api_price_not_agent_or_base_and_blocks_missing_api(self):
        from app.routes.storefront import _bdoz_bundle_costs
        from app.models import SiteConfig

        db.session.add(BundlePrice(owner_id=self.admin_id, network='MTN', volume='1GB',
                                   price_type='agent', price=Decimal('7'), is_active=True))
        api_price = BundlePrice.query.filter_by(owner_id=self.admin_id, price_type='api').one()
        api_price.price = Decimal('5')
        db.session.commit()
        self.assertEqual(_bdoz_bundle_costs()[('MTN', '1GB')], Decimal('5'))
        response = self.client.get('/dashboard/all-orders', base_url=self.shop_url)
        self.assertIn(b'GH\xe2\x82\xb55.00', response.data)
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'order_id': 'provider-123', 'provider': 'elsbee'
        }):
            with self.client.session_transaction(base_url=self.shop_url) as session:
                token = session[f'storefront_agent_csrf_{self.shop_id}']
            self.client.post('/dashboard/orders/place', base_url=self.shop_url, data={
                'form_token': token, 'bundle': 'MTN|1GB',
                'recipient': '0241234567', 'payment_method': 'wallet',
            })
        order = StorefrontOrder.query.one()
        self.assertEqual((order.amount, order.cost), (Decimal('5'), Decimal('5')))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('5'))
        api_price.is_active = False
        db.session.commit()
        self.assertNotIn(('MTN', '1GB'), _bdoz_bundle_costs())
        api_price.is_active = True
        db.session.commit()
        SiteConfig.set('network_disabled_MTN', '1')
        db.session.commit()
        self.assertNotIn(('MTN', '1GB'), _bdoz_bundle_costs())

    def test_storefront_saved_prices_below_api_require_owner_update(self):
        api_price = BundlePrice.query.filter_by(owner_id=self.admin_id, price_type='api').one()
        api_price.price = Decimal('6')
        bundle = StorefrontBundle.query.one()
        bundle.agent_price = Decimal('5')
        bundle.customer_price = Decimal('7')
        db.session.commit()
        page = self.client.get('/buy/owner', base_url=self.shop_url)
        self.assertIn(b'Price update needed', page.data)
        with self.client.session_transaction(base_url=self.shop_url) as session:
            token = session[f'storefront_agent_csrf_{self.shop_id}']
        data = {'form_token': token, 'network': 'MTN', 'volume': '1GB',
                'recipient': '0241234567', 'agent': 'owner'}
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-key'}):
            response = self.client.post('/orders/create', base_url=self.shop_url, json=data)
            self.assertEqual(response.status_code, 400)
            self.assertIn('price update', response.get_json()['error'])
            self.assertEqual(StorefrontOrder.query.count(), 0)
            self.client.post('/catalog', base_url=self.shop_url, data={
                'form_token': token, 'action': 'set_prices', 'network': 'MTN',
                'volume': '1GB', 'agent_price': '6.50', 'customer_price': '7',
            })
            response = self.client.post('/orders/create', base_url=self.shop_url, json=data)
        self.assertEqual(response.status_code, 200)
        order = StorefrontOrder.query.one()
        self.assertEqual((order.amount, order.cost, order.owner_earning),
                         (Decimal('7'), Decimal('6'), Decimal('1')))

    def test_agent_sale_and_prepaid_bulk_use_api_cost(self):
        from app.models import StorefrontAgentPrice

        BundlePrice.query.filter_by(owner_id=self.admin_id, price_type='api').one().price = Decimal('6')
        bundle = StorefrontBundle.query.one()
        bundle.agent_price, bundle.customer_price = Decimal('7'), Decimal('8')
        agent = StorefrontAgent(storefront_id=self.shop_id, display_name='Agent',
                                email='agent@example.test', path_slug='agent',
                                password_hash='x', status='active')
        db.session.add(agent)
        db.session.flush()
        wallet = StorefrontAgentWallet(storefront_agent_id=agent.id,
                                       prepaid_balance=Decimal('10'), earnings_balance=Decimal('0'))
        db.session.add_all([wallet, StorefrontAgentPrice(
            storefront_agent_id=agent.id, network='MTN', volume='1GB',
            price=Decimal('9'), is_active=True)])
        db.session.commit()
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-key'}):
            response = self.client.post('/orders/create', base_url=self.shop_url, json={
                'form_token': 'test-token', 'network': 'MTN', 'volume': '1GB',
                'recipient': '0241234567', 'agent': 'agent',
            })
        self.assertEqual(response.status_code, 200)
        sale = StorefrontOrder.query.one()
        self.assertEqual((sale.amount, sale.cost, sale.owner_earning, sale.agent_earning),
                         (Decimal('9'), Decimal('6'), Decimal('1'), Decimal('2')))
        with self.client.session_transaction(base_url=self.shop_url) as session:
            session.pop('storefront_owner_id', None)
            session.pop('storefront_owner_storefront_id', None)
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = self.shop_id
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'order_id': 'bulk-provider', 'provider': 'elsbee'
        }) as provider:
            self.client.post('/dashboard/bulk-order', base_url=self.shop_url, data={
                'form_token': 'test-token', 'bundle': 'MTN|1GB', 'numbers': '0249876543',
            })
        provider.assert_called_once()
        bulk = StorefrontOrder.query.filter_by(payment_mode='agent_wallet').one()
        self.assertEqual((bulk.amount, bulk.cost, wallet.prepaid_balance),
                         (Decimal('6'), Decimal('6'), Decimal('4')))

    def test_mysql_audit_details_has_utf8mb4_column(self):
        from sqlalchemy.dialects import mysql
        from sqlalchemy.schema import CreateTable
        ddl = str(CreateTable(StorefrontAuditEvent.__table__).compile(dialect=mysql.dialect()))
        self.assertIn('CHARACTER SET utf8mb4', ddl)
        self.assertIn('utf8mb4_unicode_ci', ddl)

    def test_audit_unicode_inspection_refuses_nonstandard_definitions(self):
        from app.routes.dashboard import _storefront_audit_unicode_status
        dialect = db.engine.dialect
        result = Mock()
        row = {'COLUMN_TYPE': 'varchar(500)', 'IS_NULLABLE': 'YES', 'COLUMN_DEFAULT': None,
               'EXTRA': '', 'COLUMN_COMMENT': '', 'CHARACTER_SET_NAME': 'latin1'}
        result.mappings.return_value.first.return_value = row
        with patch.object(dialect, 'name', 'mysql'), patch.object(db.session, 'execute', return_value=result):
            self.assertEqual(_storefront_audit_unicode_status(), 'needs_repair')
            for changes in ({'COLUMN_TYPE': 'text'}, {'IS_NULLABLE': 'NO'},
                            {'COLUMN_DEFAULT': 'NULL'}, {'COLUMN_DEFAULT': 'value'},
                            {'EXTRA': 'DEFAULT_GENERATED'}, {'COLUMN_COMMENT': 'custom'}):
                result.mappings.return_value.first.return_value = {**row, **changes}
                self.assertEqual(_storefront_audit_unicode_status(), 'unsupported')
            result.mappings.return_value.first.return_value = {**row, 'CHARACTER_SET_NAME': 'utf8mb4'}
            self.assertEqual(_storefront_audit_unicode_status(), 'ready')
            result.mappings.return_value.first.return_value = None
            self.assertEqual(_storefront_audit_unicode_status(), 'missing')

    def test_audit_unicode_repair_requires_admin_and_backup(self):
        admin = db.session.get(User, self.admin_id)
        admin.set_password('repair-test-password')
        db.session.commit()
        client = self.admin_client()
        from app.routes import dashboard
        with patch.object(dashboard, '_storefront_audit_unicode_status', return_value='needs_repair'):
            page = client.get('/admin/repair-order-retry-columns')
            self.assertIn(b'Repair storefront audit text encoding', page.data)
            with client.session_transaction() as session:
                token = session['order_retry_repair_token']
            data = {'form_token': token, 'password': 'wrong-password', 'confirm': 'yes',
                    'action': 'upgrade_storefront_audit_unicode'}
            with patch.object(db.session, 'execute', wraps=db.session.execute) as execute:
                self.assertEqual(client.post('/admin/repair-order-retry-columns', data=data).status_code, 403)
                self.assertFalse(any('ALTER TABLE storefront_audit_events' in str(call.args[0])
                                     for call in execute.call_args_list))
            page = client.get('/admin/repair-order-retry-columns')
            with client.session_transaction() as session:
                token = session['order_retry_repair_token']
            data.update(form_token=token, password='repair-test-password', confirm='')
            self.assertEqual(client.post('/admin/repair-order-retry-columns', data=data).status_code, 400)

    def test_audit_unicode_repair_runs_and_verifies(self):
        admin = db.session.get(User, self.admin_id)
        admin.set_password('repair-test-password')
        db.session.commit()
        client = self.admin_client()
        from app.routes import dashboard
        original_execute = db.session.execute
        statements = []

        def execute(statement, *args, **kwargs):
            if str(statement).startswith('ALTER TABLE storefront_audit_events'):
                statements.append(str(statement))
                return None
            return original_execute(statement, *args, **kwargs)

        with patch.object(dashboard, '_storefront_audit_unicode_status',
                          side_effect=['needs_repair', 'needs_repair', 'needs_repair', 'ready']), \
                patch.object(db.session, 'execute', side_effect=execute):
            client.get('/admin/repair-order-retry-columns')
            with client.session_transaction() as session:
                token = session['order_retry_repair_token']
            response = client.post('/admin/repair-order-retry-columns', data={
                'form_token': token, 'password': 'repair-test-password', 'confirm': 'yes',
                'action': 'upgrade_storefront_audit_unicode',
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Audit text encoding: ready', response.data)
        self.assertEqual(len(statements), 1)
        self.assertIn('CHARACTER SET utf8mb4', statements[0])

    def test_pymysql_connection_uses_utf8mb4_and_hides_parameters(self):
        config = {}

        def capture(app):
            config.update(app.config['SQLALCHEMY_ENGINE_OPTIONS'])
            raise RuntimeError('configuration captured')

        with patch.dict(os.environ, {'DATABASE_URL': 'mysql+pymysql://user:pass@localhost/test'}):
            with patch.object(db, 'init_app', side_effect=capture):
                with self.assertRaisesRegex(RuntimeError, 'configuration captured'):
                    create_app()
        self.assertEqual(config['connect_args']['charset'], 'utf8mb4')
        self.assertTrue(config['hide_parameters'])

    def test_error_page_handles_unicode_with_ascii_log_stream(self):
        @self.app.route('/test-error')
        def unicode_error():
            raise ValueError('currency GH₵')

        self.app.config['PROPAGATE_EXCEPTIONS'] = False
        data = io.BytesIO()
        stream = io.TextIOWrapper(data, encoding='ascii', write_through=True)
        handler = logging.StreamHandler(stream)
        previous = self.app.logger.handlers[:]
        self.app.logger.handlers = [handler]
        try:
            with patch('app.render_template', side_effect=ValueError('bad GH₵ template')):
                response = self.client.get('/test-error')
            self.assertEqual(response.status_code, 500)
            self.assertNotIn(b'currency', response.data)
            self.assertIn(b'GH\\u20b5', data.getvalue())
        finally:
            self.app.logger.handlers = previous
            handler.close()
            stream.close()

    def test_flyer_validation_authorization_and_limit(self):
        for url in ('javascript:alert(1)', 'https://user@example.com', 'https://example.com\\@evil.test',
                    'https://example.com/\x7f'):
            with self.subTest(url=url):
                self.assertIn(b'valid HTTP(S)', self.publish_flyer(url=url).data)
        self.assertIn(b'Choose a valid PNG', self.publish_flyer(image=b'not an image').data)
        self.assertIn(b'Choose a valid PNG', self.publish_flyer(image=b'\x89PNG\r\n\x1a\nsample').data)
        self.assertIn(b'20 million pixels', self.publish_flyer(image=flyer_image(4500, 4500)).data)
        self.assertIn(b'up to 2 MB', self.publish_flyer(image=b'\x89PNG\r\n\x1a\n' + b'x' * (2 * 1024 * 1024)).data)
        self.assertIn(b'form expired', self.publish_flyer(token='wrong').data)
        self.assertEqual(StorefrontAdvertisement.query.count(), 0)
        for index in range(10):
            db.session.add(StorefrontAdvertisement(storefront_id=self.shop_id, note=str(index),
                           social_url='https://example.com', image_data='AA==', image_mime='image/png'))
        db.session.commit()
        self.assertIn(b'up to 10 flyers', self.publish_flyer().data)
        self.assertEqual(StorefrontAdvertisement.query.count(), 10)
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get('/dashboard/advertisements', base_url=self.shop_url).status_code, 302)
        anonymous.post('/dashboard/advertisements', base_url=self.shop_url, data={
            'form_token': 'test-token', 'action': 'delete', 'advertisement_id': 1,
        })
        self.assertEqual(StorefrontAdvertisement.query.count(), 10)

    def test_flyer_gallery_two_columns_and_expand(self):
        for count, image_format in enumerate(('PNG', 'JPEG', 'WEBP'), 1):
            image = flyer_image(width=count * 10, height=20, image_format=image_format)
            self.assertIn(b'Flyer published.', self.publish_flyer(note=f'Business {count}', image=image).data)
            response = self.client.get('/', base_url=self.shop_url)
            self.assertEqual(response.data.count(b'class="flyer-card"'), count)
            if count <= 2:
                self.assertNotIn(b'class="flyer-more"', response.data)
            else:
                first, more = response.data.split(b'<details class="flyer-more">', 1)
                self.assertEqual(first.count(b'class="flyer-card"'), 2)
                self.assertEqual(more.count(b'class="flyer-card"'), 1)
                self.assertIn(b'View more flyers (1)', more)
                self.assertIn(b'View fewer flyers', more)
            ad = StorefrontAdvertisement.query.order_by(StorefrontAdvertisement.id.desc()).first()
            served = self.client.get(f'/storefront-assets/flyers/{ad.id}', base_url=self.shop_url)
            self.assertEqual(served.data, image)
            self.assertEqual(served.mimetype, {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}[image_format])
        self.assertIn(b'grid-template-columns:repeat(2,minmax(0,1fr))', response.data)
        self.assertIn(b'width:100%; height:auto;', response.data)
        self.assertIn(b'Flyer image unavailable', response.data)
        management = self.client.get('/dashboard/advertisements', base_url=self.shop_url)
        self.assertIn(b'Selected business flyer preview', management.data)

    def test_flyers_are_isolated_by_storefront(self):
        self.publish_flyer()
        advertisement = StorefrontAdvertisement.query.one()
        owner = User(username='other-owner', email='other-owner@example.test', password_hash='x', role='agent')
        db.session.add(owner)
        db.session.flush()
        application = StorefrontApplication(owner_id=owner.id, shop_name='Other',
            requested_subdomain='other', business_name='Other', contact_name='Other',
            contact_email='other@example.test', contact_phone='0240000000', payment_mode='bdoz')
        db.session.add(application)
        db.session.flush()
        other = Storefront(application_id=application.id, owner_id=owner.id, name='Other',
                           subdomain='other', payment_mode='bdoz', status='active')
        db.session.add(other)
        db.session.commit()
        other_url = 'https://other.' + self.app.config['STOREFRONT_BASE_DOMAIN']
        with self.client.session_transaction(base_url=other_url) as session:
            session['storefront_owner_id'] = owner.id
            session['storefront_owner_storefront_id'] = other.id
            session[f'storefront_agent_csrf_{other.id}'] = 'other-token'
        self.assertEqual(self.client.get(f'/storefront-assets/flyers/{advertisement.id}',
                                         base_url=other_url).status_code, 404)
        self.assertNotIn(b'Our business', self.client.get('/', base_url=other_url).data)
        self.client.post('/dashboard/advertisements', base_url=other_url, data={
            'form_token': 'other-token', 'action': 'delete', 'advertisement_id': advertisement.id,
        })
        self.assertEqual(StorefrontAdvertisement.query.count(), 1)

    def test_missing_flyer_table_and_repair(self):
        StorefrontAdvertisement.__table__.drop(db.engine)
        self.assertEqual(self.client.get('/', base_url=self.shop_url).status_code, 200)
        response = self.client.get('/dashboard/advertisements', base_url=self.shop_url, follow_redirects=True)
        self.assertIn(b'needs a database update', response.data)
        admin = db.session.get(User, self.admin_id)
        admin.set_password('repair-test-password')
        db.session.commit()
        client = self.admin_client()
        client.get('/admin/repair-order-retry-columns')
        with client.session_transaction() as session:
            token = session['order_retry_repair_token']
        response = client.post('/admin/repair-order-retry-columns', data={
            'form_token': token, 'password': 'repair-test-password',
            'confirm': 'yes', 'action': 'create_storefront_tables',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(db.inspect(db.session.connection()).has_table('storefront_advertisements'))
        self.assertIn(b'Flyer published.', self.publish_flyer().data)

    def test_delivery_progress_for_states_and_payment_attention(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        for status, payment, reached, attention in (
            ('awaiting_payment', 'awaiting_payment', 1, False),
            ('pending', 'paid', 2, False),
            ('processing', 'paid', 3, False),
            ('completed', 'paid', 4, False),
            ('on_hold', 'paid', 0, True),
            ('failed', 'refund_required', 0, True),
            ('pending', 'refunded', 0, True),
        ):
            with self.subTest(status=status, payment=payment):
                order.status, order.payment_status = status, payment
                db.session.commit()
                response = self.client.get(f'/orders/{order.reference}', base_url=self.shop_url)
                self.assertEqual(response.status_code, 200)
                progress = response.data.split(b'id="deliveryProgress"', 1)[1].split(b'</section>', 1)[0]
                self.assertEqual(progress.count(b'class="is-reached"'), reached)
                self.assertEqual(b'<ol class="delivery-steps" hidden' in progress, attention)
                self.assertNotIn(b'Payment confirmed', progress)
                self.assertIn(b"classList.toggle('is-reached'", response.data)
                lookup = self.client.get(f'/orders/lookup?ref={order.reference}', base_url=self.shop_url)
                self.assertIn(b'id="deliveryProgress"', lookup.data)

    def test_dashboard_delivery_tracker_summary_and_refresh(self):
        response = self.client.get('/dashboard', base_url=self.shop_url)
        self.assertIn(b'No active order.', response.data)
        self.assertIn(b'No completed delivery recorded.', response.data)
        self.assertNotIn(b'Recent order alerts', response.data)
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get('/dashboard/delivery-summary', base_url=self.shop_url).status_code, 401)
        agent = StorefrontAgent(storefront_id=self.shop_id, display_name='Tracker Agent',
                                email='tracker@example.test', path_slug='tracker',
                                password_hash='x', status='active')
        db.session.add(agent)
        db.session.flush()
        for i in range(6):
            db.session.add(StorefrontOrder(
                reference=f'SFOTRACK{i}', paystack_ref=f'SFOTRACK{i}',
                storefront_id=self.shop_id, storefront_agent_id=agent.id if i % 2 else None,
                network='MTN', volume='1GB', recipient='0241234567',
                amount=Decimal('5'), charge_amount=Decimal('5'), cost=Decimal('4'),
                shop_earning=Decimal('1'), payment_mode='bdoz', payment_status='paid',
                status='pending' if i < 4 else 'completed',
                created_at=datetime(2026, 1, 1) + timedelta(minutes=i),
                updated_at=datetime(2026, 1, 1) + timedelta(minutes=i+10),
            ))
        db.session.commit()
        order = StorefrontOrder.query.filter_by(reference='SFOTRACK5').one()
        db.session.add(DeliveryStatusEvent(storefront_order_id=order.id, status='completed',
                       message='Delivered', source='provider',
                       created_at=order.created_at + timedelta(minutes=3, seconds=8)))
        db.session.commit()
        response = self.client.get('/dashboard', base_url=self.shop_url)
        tracker = response.data.split(b'aria-label="Delivery tracker"', 1)[1].split(
            b'<section class="stats"', 1)[0]
        self.assertIn(b'SFOTRACK0', tracker)
        self.assertIn(b'SFOTRACK5', tracker)
        self.assertIn(b'3m 8s', tracker)
        self.assertIn(b'Last checked:', tracker)
        self.assertIn(b'Historical time, not an estimate', tracker)
        self.assertIn(b"setInterval(refreshDashboardTracker, 60000)", tracker)
        result = self.client.get('/dashboard/delivery-summary', base_url=self.shop_url)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        self.assertEqual(result.json['checking_reference'], 'SFOTRACK0')
        self.assertEqual(result.json['last_duration'], '3m 8s')
        order = StorefrontOrder.query.filter_by(reference='SFOTRACK0').one()
        order.status = 'on_hold'
        db.session.commit()
        result = self.client.get('/dashboard/delivery-summary', base_url=self.shop_url)
        self.assertEqual(result.json['label'], 'On hold')
        self.assertIn('on hold', result.json['message'])
        client = self.app.test_client()
        with client.session_transaction(base_url=self.shop_url) as session:
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = self.shop_id
        response = client.get('/dashboard', base_url=self.shop_url)
        tracker = response.data.split(b'aria-label="Delivery tracker"', 1)[1].split(
            b'<section class="stats"', 1)[0]
        self.assertIn(b'SFOTRACK5', tracker)
        self.assertIn(b'SFOTRACK1', tracker)
        self.assertNotIn(b'SFOTRACK4', tracker)
        self.assertNotIn(b'Recent order alerts', response.data)
        result = client.get('/dashboard/delivery-summary', base_url=self.shop_url)
        self.assertEqual(result.json['checking_reference'], 'SFOTRACK1')
        self.assertEqual(result.json['last_duration'], '3m 8s')
        order = StorefrontOrder.query.filter_by(reference='SFOTRACK5').one()
        db.session.query(DeliveryStatusEvent).filter_by(storefront_order_id=order.id).delete()
        db.session.commit()
        result = client.get('/dashboard/delivery-summary', base_url=self.shop_url)
        self.assertEqual(result.json['last_duration'], 'Unavailable')
        self.assertIn('delivery recorded Unavailable', result.json['last_delivered'])

    def test_bdoz_tracker_keeps_status_fields_and_refresh(self):
        from flask import render_template
        card = {'status': 'pending', 'label': 'In Progress', 'checking_ref': 'ORDER123',
                'last_delivered_ref': 'ORDER122', 'current_wait': 'last batch delivered in 2m 8s',
                'last_checked': '10:00 UTC'}
        with self.app.test_request_context():
            html = render_template('dashboard/_delivery_tracker.html', delivery_card=card)
        for field in ('deliveryBadge', 'deliveryMessage', 'deliveryChecking',
                      'deliveryLast', 'deliveryWait', 'deliveryUpdated'):
            self.assertIn(f'id="{field}"', html)
        self.assertIn('ORDER123', html)
        self.assertIn('ORDER122', html)
        self.assertIn('setInterval(refreshDelivery, 60000)', html)
        self.assertNotIn('all orders WILL be delivered', html)

    def test_confirmed_provider_rejection_explains_and_refunds(self):
        response = self.place_order({'status': 0, 'message': 'Insufficient provider balance', 'outcome_unknown': False})
        self.assertIn(b'provider reported insufficient funds', response.data)
        self.assertIn(b'wallet was refunded', response.data)
        self.assertIn(b'Wallet Purchase', response.data)
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10.00'))

    def test_owner_retry_after_confirmed_rejection_charges_once(self):
        self.place_order({'status': 0, 'message': 'unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        page = self.client.get('/dashboard/all-orders', base_url=self.shop_url)
        self.assertIn(b'Retry failed order', page.data)
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'provider': 'elsbee', 'order_id': 'retry-accepted'
        }) as place:
            response = self.client.post(f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
                                        data={'form_token': 'test-token'}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.client.post(f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
                             data={'form_token': 'test-token'})
            place.assert_called_once()
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'retry-accepted'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))

    def test_admin_retries_refunded_owner_wallet_once_after_confirmation(self):
        from app.models import AuditLog

        self.place_order({'status': 0, 'message': 'unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        admin = self.admin_client()
        page = admin.get('/admin/storefront-commerce', query_string={'order_id': order.id})
        self.assertIn(b'Retry owner order', page.data)
        data = {'form_token': 'admin-token', 'action': 'admin_retry_owner_order',
                'order_id': order.id, 'confirmation': 'provider-case'}
        with patch('app.services.provider.place_order', return_value={
            'status': 1, 'provider': 'elsbee', 'order_id': 'retry-accepted'
        }) as place:
            admin.post('/admin/storefront-commerce', data=data)
            place.assert_not_called()
            admin.post('/admin/storefront-commerce', data={**data, 'confirmed': 'yes'})
            admin.post('/admin/storefront-commerce', data={**data, 'confirmed': 'yes'})
            place.assert_called_once()
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'retry-accepted'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6'))
        self.assertIsNotNone(AuditLog.query.filter_by(action='storefront_owner_admin_retry').first())

    def test_admin_retry_refunded_owner_wallet_requires_balance(self):
        self.place_order({'status': 0, 'message': 'unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        wallet.balance = Decimal('3.99')
        db.session.commit()
        admin = self.admin_client()
        with patch('app.services.provider.place_order') as place:
            response = admin.post('/admin/storefront-commerce', data={
                'form_token': 'admin-token', 'action': 'admin_retry_owner_order',
                'order_id': order.id, 'confirmation': 'provider-case', 'confirmed': 'yes',
            }, follow_redirects=True)
            self.assertIn(b'Insufficient BDOZ wallet balance', response.data)
            place.assert_not_called()
        db.session.refresh(wallet)
        self.assertEqual(wallet.balance, Decimal('3.99'))

    def test_admin_retries_retained_owner_wallet_without_another_charge(self):
        self.place_order({'status': 0, 'message': 'unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        wallet.balance = Decimal('0')
        order.payment_status = 'refund_required'
        db.session.commit()
        admin = self.admin_client()
        with patch('app.services.provider.place_order', return_value={
            'status': 0, 'message': 'timeout', 'outcome_unknown': True
        }) as place:
            admin.post('/admin/storefront-commerce', data={
                'form_token': 'admin-token', 'action': 'admin_retry_owner_order',
                'order_id': order.id, 'confirmation': 'provider-case', 'confirmed': 'yes',
            })
            place.assert_called_once()
        db.session.refresh(order)
        db.session.refresh(wallet)
        self.assertEqual((order.status, order.payment_status, wallet.balance), ('on_hold', 'paid', Decimal('0')))

    def test_admin_retry_rejection_restores_refunded_wallet_charge(self):
        self.place_order({'status': 0, 'message': 'unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        admin = self.admin_client()
        with patch('app.services.provider.place_order', return_value={
            'status': 0, 'message': 'rejected', 'outcome_unknown': False
        }):
            admin.post('/admin/storefront-commerce', data={
                'form_token': 'admin-token', 'action': 'admin_retry_owner_order',
                'order_id': order.id, 'confirmation': 'provider-case', 'confirmed': 'yes',
            })
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))

    def test_unclassified_owner_response_is_on_hold_and_not_refunded_or_retried(self):
        self.place_order({'status': 0, 'message': 'unrecognized response'})
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))
        page = self.client.get('/dashboard/all-orders', base_url=self.shop_url)
        self.assertIn(b'Provider response unconfirmed', page.data)
        self.assertNotIn(b'Retry failed order', page.data)
        with patch('app.services.provider.place_order') as provider:
            self.client.post(f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
                             data={'form_token': 'test-token'})
            provider.assert_not_called()

    def test_interrupted_owner_submission_keeps_payment_and_blocks_retry(self):
        with patch('app.services.provider.place_order', side_effect=SystemExit('interrupted')):
            with self.assertRaises(SystemExit):
                self.client.post('/dashboard/orders/place', base_url=self.shop_url,
                                 data={'form_token': 'test-token', 'bundle': 'MTN|1GB',
                                       'recipient': '0241234567', 'payment_method': 'wallet'})
        db.session.remove()
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))
        admin = self.admin_client()
        response = admin.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_rejected',
            'order_id': order.id,
        }, follow_redirects=True)
        self.assertIn(b'Wait at least five minutes', response.data)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))

    def test_accepted_while_provider_request_in_flight_is_not_overwritten(self):
        def accepted_during_request(network, volume, recipient, reference):
            order = StorefrontOrder.query.one()
            order.provider_ref = 'confirmed-provider'
            order.status = 'pending'
            db.session.commit()
            return {'status': 0, 'outcome_unknown': False, 'message': 'rejected'}
        with patch('app.services.provider.place_order', side_effect=accepted_during_request):
            self.client.post('/dashboard/orders/place', base_url=self.shop_url,
                             data={'form_token': 'test-token', 'bundle': 'MTN|1GB',
                                   'recipient': '0241234567', 'payment_method': 'wallet'})
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'confirmed-provider'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))

    def test_legacy_failed_order_requires_admin_provider_confirmation(self):
        self.place_order({'status': 0, 'message': 'unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        event = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).order_by(
            DeliveryStatusEvent.id.desc()).first()
        event.source = 'provider'
        db.session.commit()
        page = self.client.get('/dashboard/all-orders', base_url=self.shop_url)
        self.assertNotIn(b'Retry failed order', page.data)
        self.assertIn(b'Provider outcome must be confirmed', page.data)
        admin = self.admin_client()
        page = admin.get('/admin/storefront-commerce', query_string={'order_id': order.id})
        self.assertIn(b'Allow owner retry', page.data)
        data = {'form_token': 'admin-token', 'order_id': order.id,
                'action': 'owner_confirm_failed_for_retry', 'confirmation': 'provider-case'}
        admin.post('/admin/storefront-commerce', data=data)
        self.assertEqual(DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).count(), 3)
        admin.post('/admin/storefront-commerce', data={**data, 'confirmed': 'yes'})
        from flask import g
        g.pop('_login_user', None)
        page = self.client.get('/dashboard/all-orders', base_url=self.shop_url)
        self.assertIn(b'Retry failed order', page.data)

    def test_uncertain_provider_response_holds_funds_and_reconciles(self):
        response = self.place_order({'status': 0, 'message': 'timeout', 'outcome_unknown': True})
        self.assertIn(b'payment is held', response.data)
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))
        response = self.client.post(
            f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
            data={'form_token': 'test-token'}, follow_redirects=True,
        )
        self.assertIn(b'not eligible for retry', response.data)
        client = self.admin_client()
        response = client.get('/admin/storefront-commerce')
        self.assertIn(order.reference.encode(), response.data)
        response = client.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_rejected',
            'order_id': order.id,
        })
        self.assertEqual(response.status_code, 302)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10.00'))
        client.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_rejected',
            'order_id': order.id,
        })
        db.session.expire_all()
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10.00'))

    def test_uncertain_accepted_order_keeps_charge_and_can_be_polled(self):
        self.place_order({'status': 0, 'message': 'timeout', 'outcome_unknown': True})
        order = StorefrontOrder.query.one()
        client = self.admin_client()
        response = client.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_accepted',
            'order_id': order.id, 'provider_ref': 'provider-123',
        })
        self.assertEqual(response.status_code, 302)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'provider-123'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))

    def test_successful_purchase_and_existing_page(self):
        response = self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Wallet Purchase', response.data)
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('pending', 'paid'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6.00'))
        self.assertEqual(
            [event.status for event in DeliveryStatusEvent.query.filter_by(
                storefront_order_id=order.id).order_by(DeliveryStatusEvent.id)],
            ['processing', 'on_hold', 'pending'],
        )

    def test_admin_all_orders_includes_storefront_as_api_with_owner(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        db.session.add(Transaction(
            user_id=self.admin_id, reference='TX-API-123', network='MTN', volume='1GB',
            recipient='0249876543', amount=Decimal('5'), cost=Decimal('4'),
            status='pending', payment_method='api',
            created_at=order.created_at - timedelta(seconds=1),
        ))
        db.session.commit()
        client = self.admin_client()
        for url in ('/admin/orders', '/admin/orders?source=api', '/admin/orders?source=storefront',
                    '/admin/orders?q=owner', '/admin/orders?q=Shop'):
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn(order.reference.encode(), response.data)
            self.assertIn(b'owner', response.data)
            self.assertIn(b'Shop', response.data)
        response = client.get('/admin/orders?source=api')
        self.assertIn(b'TX-API-123', response.data)
        self.assertLess(response.data.index(order.reference.encode()), response.data.index(b'TX-API-123'))
        row = response.data.split(order.reference.encode(), 1)[1].split(b'</tr>', 1)[0]
        self.assertIn(b'owner', row)
        self.assertIn(b'Shop', row)
        self.assertIn(b'>API</span>', row)
        self.assertIn(b'elsbee', row)
        self.assertNotIn(order.reference.encode(), client.get('/admin/orders?source=wallet').data)
        self.assertNotIn(order.reference.encode(), client.get('/admin/orders?status=failed').data)
        self.assertNotIn(order.reference.encode(), client.get('/admin/orders?network=TEL').data)
        self.assertNotIn(order.reference.encode(), client.get('/admin/orders?volume=2GB').data)
        self.assertNotIn(b'TX-API-123', client.get('/admin/orders?source=storefront').data)
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        from flask import g
        g.pop('_login_user', None)
        self.assertNotIn(order.reference.encode(), client.get('/admin/orders?source=api').data)

    def test_admin_status_actions_stay_on_all_orders(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        owner_order = StorefrontOrder.query.one()
        customer_order = StorefrontOrder(
            reference='SF-STATUS-CUSTOMER', paystack_ref='SF-STATUS-CUSTOMER',
            storefront_id=self.shop_id, network='MTN', volume='1GB', recipient='0249876543',
            amount=Decimal('5'), charge_amount=Decimal('5'), cost=Decimal('4'),
            shop_earning=Decimal('1'), payment_mode='bdoz', payment_status='paid',
            status='processing', provider_ref='customer-provider')
        agent_order = StorefrontOrder(
            reference='SF-STATUS-AGENT', paystack_ref='SF-STATUS-AGENT',
            storefront_id=self.shop_id, network='MTN', volume='1GB', recipient='0243333333',
            amount=Decimal('4'), charge_amount=Decimal('4'), cost=Decimal('4'),
            shop_earning=Decimal('0'), payment_mode='agent_wallet', payment_status='paid',
            status='pending', provider_ref='agent-provider')
        api_order = Transaction(
            user_id=self.owner_id, reference='API-STATUS-TEST', network='MTN', volume='1GB',
            recipient='0241111111', amount=Decimal('4'), status='pending', payment_method='api')
        pmu_order = Transaction(
            user_id=self.admin_id, reference='PMU-STATUS-TEST', network='MTN', volume='1GB',
            recipient='0242222222', amount=Decimal('4'), status='on_hold', payment_method='paystack',
            price_type='pmu', datawax_order='pmu-provider')
        db.session.add_all([customer_order, agent_order, api_order, pmu_order])
        db.session.flush()
        purchase = PmuPurchase(transaction_id=pmu_order.id, member_id='PMU-1',
                               charge_pesewas=400, payment_state='paid',
                               request_id='status-test', method='card')
        db.session.add(purchase)
        db.session.commit()
        client = self.admin_client()
        page = client.get('/admin/orders').get_data(as_text=True)
        with client.session_transaction() as session:
            pmu_token = session['pmu_admin_token']
            storefront_token = session['storefront_commerce_admin_token']
        for order in (owner_order, customer_order, agent_order):
            row = page.split(order.reference, 1)[1].split('</tr>', 1)[0]
            self.assertIn("openStatusModal(this, 'storefront')", row)
            self.assertIn('Change status', row)
            destination = client.get(f'/admin/storefront-commerce?order_id={order.id}').get_data(as_text=True)
            self.assertIn(f'id="storefront-order-{order.id}"', destination)
            self.assertIn('value="order_set_status"', destination)
        pmu_row = page.split(pmu_order.reference, 1)[1].split('</tr>', 1)[0]
        self.assertIn("openStatusModal(this, 'pmu')", pmu_row)
        self.assertIn(f'data-purchase-id="{purchase.id}"', pmu_row)
        self.assertIn('Change status', pmu_row)
        pmu_page = client.get(f'/admin/pmu-orders?transaction_id={pmu_order.id}').get_data(as_text=True)
        self.assertIn('value="set_status"', pmu_page)
        api_row = page.split(api_order.reference, 1)[1].split('</tr>', 1)[0]
        self.assertIn("openStatusModal(this, 'transaction')", api_row)
        self.assertEqual(client.post('/admin/orders/set-status', json={
            'tx_id': api_order.id, 'status': 'processing'}).status_code, 200)
        response = client.post('/admin/storefront-commerce', headers={'Accept': 'application/json'}, data={
            'form_token': storefront_token, 'order_id': owner_order.id, 'action': 'order_set_status',
            'status': 'processing'})
        self.assertEqual(response.get_json(), {'success': True, 'status': 'processing'})
        db.session.refresh(owner_order)
        self.assertEqual(owner_order.status, 'processing')
        for order in (customer_order, agent_order):
            response = client.post('/admin/storefront-commerce', headers={'Accept': 'application/json'}, data={
                'form_token': storefront_token, 'order_id': order.id, 'action': 'order_set_status',
                'status': 'on_hold'})
            self.assertEqual(response.get_json(), {'success': True, 'status': 'on_hold'})
            db.session.refresh(order)
            self.assertEqual(order.status, 'on_hold')
        response = client.post('/admin/pmu-orders', headers={'Accept': 'application/json'}, data={
            'form_token': pmu_token, 'purchase_id': purchase.id, 'action': 'set_status',
            'status': 'processing'})
        self.assertEqual(response.get_json(), {'success': True, 'status': 'processing'})
        db.session.refresh(pmu_order)
        self.assertEqual(pmu_order.status, 'processing')
        pmu_order.status, pmu_order.datawax_order = 'on_hold', None
        db.session.commit()
        response = client.post('/admin/pmu-orders', headers={'Accept': 'application/json'}, data={
            'form_token': pmu_token, 'purchase_id': purchase.id, 'action': 'set_status',
            'status': 'completed', 'reference': 'provider-case'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('reconcile', response.get_json()['error'])
        response = client.post('/admin/storefront-commerce', headers={'Accept': 'application/json'}, data={
            'form_token': 'invalid', 'order_id': owner_order.id, 'action': 'order_set_status',
            'status': 'completed', 'confirmation': 'provider-case'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('expired', response.get_json()['error'])
        from flask import g
        g.pop('_login_user', None)
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        own_page = client.get('/admin/orders').get_data(as_text=True)
        own_row = own_page.split(api_order.reference, 1)[1].split('</tr>', 1)[0]
        self.assertNotIn('openStatusModal', own_row)
        self.assertEqual(client.post('/admin/orders/set-status', json={
            'tx_id': api_order.id, 'status': 'completed'}).status_code, 403)

    def test_modal_refunds_owner_wallet_once_and_blocks_uncertain(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_wallet',
                'confirmed': 'yes'}
        order.provider_ref = None
        db.session.commit()
        response = client.post('/admin/storefront-commerce', data=data, headers={'Accept': 'application/json'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6'))
        order.provider_ref = 'provider-123'
        db.session.commit()
        response = client.post('/admin/storefront-commerce', data=data, headers={'Accept': 'application/json'})
        self.assertEqual(response.json['status'], 'failed')
        self.assertIn('Wallet refunded', response.json['message'])
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))

    def test_modal_wallet_refund_reports_missing_wallet(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        db.session.delete(Wallet.query.filter_by(user_id=self.owner_id).one())
        db.session.commit()
        response = self.admin_client().post('/admin/storefront-commerce', headers={'Accept': 'application/json'}, data={
            'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_wallet',
            'confirmation': 'provider-case', 'confirmed': 'yes',
        })
        self.assertIn('refund needs support review', response.json['message'])
        self.assertEqual((order.status, order.payment_status), ('failed', 'refund_required'))

    def test_modal_refunds_agent_prepaid_wallet_once(self):
        from app.routes.storefront import _apply_agent_wallet_change
        agent = StorefrontAgent(storefront_id=self.shop_id, display_name='Agent',
                                email='agent-refund@example.test', path_slug='agent-refund',
                                password_hash='x', status='active')
        db.session.add(agent)
        db.session.flush()
        self.assertTrue(_apply_agent_wallet_change(agent, 'topup-test', 'prepaid', Decimal('10'), 'test_topup'))
        self.assertTrue(_apply_agent_wallet_change(agent, 'AGENT-REFUND', 'prepaid', Decimal('-4'), 'bulk_order_debit'))
        order = StorefrontOrder(reference='AGENT-REFUND', paystack_ref='AGENT-REFUND',
                                storefront_id=self.shop_id, storefront_agent_id=agent.id,
                                network='MTN', volume='1GB', recipient='0241234567',
                                amount=Decimal('4'), charge_amount=Decimal('4'), cost=Decimal('4'),
                                shop_earning=Decimal('0'), payment_mode='agent_wallet',
                                payment_status='paid', status='processing', provider_ref='provider-123')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_wallet',
                'confirmed': 'yes'}
        response = client.post('/admin/storefront-commerce', data=data, headers={'Accept': 'application/json'})
        self.assertTrue(response.json['success'])
        self.assertEqual(StorefrontAgentWallet.query.filter_by(storefront_agent_id=agent.id).one().prepaid_balance, Decimal('10'))
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        self.assertEqual(StorefrontAgentWalletEntry.query.filter_by(source_reference=order.reference,
                                                                     entry_type='bulk_order_refund').count(), 1)

    def test_modal_records_external_storefront_refund_only_for_failed_orders(self):
        order = StorefrontOrder(reference='EXTERNAL-REFUND', paystack_ref='EXTERNAL-REFUND',
                                storefront_id=self.shop_id, network='MTN', volume='1GB',
                                recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5.15'),
                                cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
                                payment_status='refund_requested', status='failed')
        db.session.add(order)
        db.session.flush()
        request = StorefrontRefundRequest(order_id=order.id, storefront_id=self.shop_id,
                                          momo_number='0241234567', momo_network='MTN')
        db.session.add(request)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_paid',
                'confirmed': 'yes'}
        response = client.post('/admin/storefront-commerce', data={**data, 'confirmed': ''},
                               headers={'Accept': 'application/json'})
        self.assertEqual(response.status_code, 409)
        response = client.post('/admin/storefront-commerce', data=data, headers={'Accept': 'application/json'})
        self.assertEqual((response.json['status'], response.json['payment_status']), ('failed', 'refunded'))
        self.assertEqual((request.status, request.refund_reference), ('refunded', None))
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))

    def test_external_refund_for_failed_paid_paystack_order_is_recorded_once(self):
        from app.models import AuditLog
        order = StorefrontOrder(reference='PAID-FAILED-REFUND', paystack_ref='PAID-FAILED-REFUND',
                                storefront_id=self.shop_id, network='MTN', volume='1GB',
                                recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5.15'),
                                cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
                                payment_status='paid', status='failed')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        page = client.get('/admin/storefront-commerce', query_string={'order_id': order.id}).get_data(as_text=True)
        row = page.split(f'id="storefront-order-{order.id}"', 1)[1].split('</tr>', 1)[0]
        self.assertIn('Record full refund', row)
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_paid', 'confirmed': 'yes'}
        self.assertEqual(client.post('/admin/storefront-commerce', data={**data, 'confirmed': ''},
                                     headers={'Accept': 'application/json'}).status_code, 409)
        response = client.post('/admin/storefront-commerce', data=data, headers={'Accept': 'application/json'})
        self.assertEqual(response.get_json()['payment_status'], 'refunded')
        self.assertEqual(order.status, 'failed')
        self.assertEqual(order.payment_status, 'refunded')
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        self.assertEqual(AuditLog.query.filter_by(action='storefront_order_refunded').count(), 1)
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))
        with patch('app.services.provider.place_order') as place:
            client.post('/admin/storefront-commerce', data={
                'form_token': 'admin-token', 'order_id': order.id, 'action': 'order_retry_paid',
                'confirmation': 'case', 'confirmed': 'yes'})
            place.assert_not_called()

    def test_failed_paid_wallet_cannot_use_external_refund_recording(self):
        order = StorefrontOrder(reference='WALLET-PAID-FAILED', paystack_ref='WALLET-PAID-FAILED',
                                storefront_id=self.shop_id, network='MTN', volume='1GB',
                                recipient='0241234567', amount=Decimal('4'), charge_amount=Decimal('4'),
                                cost=Decimal('4'), shop_earning=Decimal('0'), payment_mode='owner_wallet',
                                payment_status='paid', status='failed')
        db.session.add(order)
        db.session.commit()
        response = self.admin_client().post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_paid', 'confirmed': 'yes'},
            headers={'Accept': 'application/json'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('owner wallet', response.get_json()['error'])
        self.assertEqual(order.payment_status, 'paid')

    def test_external_refund_errors_identify_current_order_state(self):
        order = StorefrontOrder(reference='REFUND-DIAGNOSTIC', paystack_ref='REFUND-DIAGNOSTIC',
                                storefront_id=self.shop_id, network='MTN', volume='1GB',
                                recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5'),
                                cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
                                payment_status='paid', status='processing')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_paid', 'confirmed': 'yes'}
        headers = {'Accept': 'application/json'}
        response = client.post('/admin/storefront-commerce', data=data, headers=headers)
        self.assertIn('delivery status is processing', response.json['error'])
        order.status, order.payment_status = 'failed', 'refunded'
        db.session.commit()
        response = client.post('/admin/storefront-commerce', data=data, headers=headers)
        self.assertIn('payment status is refunded', response.json['error'])
        order.payment_status = 'paid'
        db.session.commit()
        response = client.post('/admin/storefront-commerce', data={**data, 'confirmed': ''}, headers=headers)
        self.assertIn('Confirm that the external refund', response.json['error'])
        self.assertEqual(order.payment_status, 'paid')
        page = client.get('/admin/storefront-commerce', query_string={'order_id': order.id}).get_data(as_text=True)
        self.assertIn('Payment method: Bdoz', page)

    def test_modal_pmu_external_refund_requires_failed_paid_order(self):
        order = Transaction(user_id=self.admin_id, reference='PMU-REFUND-TEST', network='MTN',
                            volume='1GB', recipient='0241234567', amount=Decimal('4'),
                            status='on_hold', payment_method='paystack', price_type='pmu')
        db.session.add(order)
        db.session.flush()
        purchase = PmuPurchase(transaction_id=order.id, member_id='PMU-1', charge_pesewas=400,
                               payment_state='paid', request_id='refund-test', method='card')
        db.session.add(purchase)
        db.session.commit()
        client = self.admin_client()
        client.get('/admin/orders')
        with client.session_transaction() as session:
            token = session['pmu_admin_token']
        data = {'form_token': token, 'purchase_id': purchase.id, 'action': 'refunded',
                'confirmed': 'yes'}
        self.assertEqual(client.post('/admin/pmu-orders', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        order.status = 'failed'
        db.session.commit()
        self.assertEqual(client.post('/admin/pmu-orders', data={**data, 'confirmed': ''},
                                     headers={'Accept': 'application/json'}).status_code, 409)
        response = client.post('/admin/pmu-orders', data=data, headers={'Accept': 'application/json'})
        self.assertEqual(response.json['status'], 'refunded')
        self.assertEqual((purchase.payment_state, purchase.refund_reference), ('refunded', None))
        self.assertEqual(client.post('/admin/pmu-orders', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)

    def test_modal_external_owner_paystack_refund_blocks_active_and_wrong_mode(self):
        order = StorefrontOrder(reference='OWNER-PAYSTACK-REFUND', paystack_ref='OWNER-PAYSTACK-REFUND',
                                storefront_id=self.shop_id, network='MTN', volume='1GB',
                                recipient='0241234567', amount=Decimal('4'), charge_amount=Decimal('4.12'),
                                cost=Decimal('4'), shop_earning=Decimal('0'), payment_mode='owner_paystack',
                                payment_status='refund_required', status='pending')
        db.session.add(order)
        db.session.commit()
        client = self.admin_client()
        data = {'form_token': 'admin-token', 'order_id': order.id, 'action': 'refund_paid',
                'refund_reference': 'refund-case', 'confirmed': 'yes'}
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        order.status = 'failed'
        order.payment_mode = 'owner_wallet'
        db.session.commit()
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).status_code, 409)
        order.payment_mode = 'owner_paystack'
        db.session.commit()
        self.assertEqual(client.post('/admin/storefront-commerce', data=data,
                                     headers={'Accept': 'application/json'}).json['payment_status'], 'refunded')

    def test_storefront_and_transaction_orders_share_pagination(self):
        for i in range(51):
            db.session.add(StorefrontOrder(
                reference=f'SFO-PAGE-{i:02}', paystack_ref=f'SFO-PAGE-{i:02}',
                storefront_id=self.shop_id, network='MTN', volume='2GB',
                recipient='0241234567', amount=Decimal('4'), charge_amount=Decimal('4'),
                cost=Decimal('4'), shop_earning=Decimal('0'), payment_mode='owner_wallet',
                payment_status='paid', status='pending',
                created_at=datetime(2026, 1, 1) + timedelta(minutes=i),
            ))
        db.session.add(Transaction(
            user_id=self.admin_id, reference='TX-PAGE', network='MTN', volume='2GB',
            recipient='0249876543', amount=Decimal('5'), cost=Decimal('4'),
            status='pending', payment_method='api', created_at=datetime(2026, 1, 1, 0, 0, 30),
        ))
        db.session.commit()
        client = self.admin_client()
        first = client.get('/admin/orders?source=api&from=2026-01-01&to=2026-01-02')
        second = client.get('/admin/orders?source=api&from=2026-01-01&to=2026-01-02&page=2')
        self.assertIn(b'SFO-PAGE-50', first.data)
        self.assertNotIn(b'SFO-PAGE-00', first.data)
        self.assertIn(b'SFO-PAGE-00', second.data)
        self.assertIn(b'TX-PAGE', second.data)
        self.assertIn(b'from=2026-01-01', first.data)
        self.assertIn(b'to=2026-01-02', first.data)

    def test_customer_and_agent_storefront_purchases_are_listed(self):
        for i, mode in enumerate(('bdoz', 'prepaid', 'owner_paystack')):
            db.session.add(StorefrontOrder(
                reference=f'SFO-MODE-{i}', paystack_ref=f'SFO-MODE-{i}',
                storefront_id=self.shop_id, network='MTN', volume='1GB',
                recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5'),
                cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode=mode,
                payment_status='paid', status='completed', provider='datamart',
            ))
        db.session.commit()
        response = self.admin_client().get('/admin/orders?source=api&status=completed')
        self.assertEqual(response.status_code, 200)
        for i in range(3):
            row = response.data.split(f'SFO-MODE-{i}'.encode(), 1)[1].split(b'</tr>', 1)[0]
            self.assertIn(b'owner', row)
            self.assertIn(b'>API</span>', row)

    def test_delivery_webhooks_sync_storefront_using_provider_api(self):
        cases = (
            ('elsbee', '/webhook', lambda ref: {'event': 'order.status_changed', 'order': {
                'external_reference': ref, 'id': 'provider-123', 'status': 'failed'}}),
            ('datamart', '/webhook/datamart', lambda ref: {'data': {
                'ref': ref, 'orderReference': 'provider-123', 'status': 'failed'}}),
            ('datamart', '/webhook', lambda ref: {'event': 'order.completed', 'data': {
                'ref': ref, 'orderReference': 'provider-123'}}),
            ('browndatahub', '/webhook/browndatahub', lambda ref: {'data': {
                'reference': ref, 'order_id': 'provider-123', 'status': 'failed'}}),
        )
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        for provider, url, payload in cases:
            with self.subTest(provider=provider, url=url):
                order.provider = provider
                order.status = 'pending'
                db.session.commit()
                with patch('app.services.provider.get_order_status', return_value={
                    'status': 'success', 'data': {'status': 'delivered'}
                }) as get_status:
                    response = self.client.post(url, json=payload(order.reference))
                self.assertEqual(response.status_code, 200)
                get_status.assert_called_once_with('provider-123', provider)
                db.session.refresh(order)
                self.assertEqual(order.status, 'completed')

    def test_webhook_failure_refund_is_verified_and_idempotent(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        payload = {'order': {'id': 'provider-123', 'status': 'failed'}}
        with patch('app.services.provider.get_order_status', return_value={
            'status': 'success', 'data': {'status': 'failed'}
        }) as get_status:
            self.client.post('/webhook', json=payload)
            self.client.post('/webhook', json=payload)
        self.assertEqual(get_status.call_count, 1)
        db.session.expire_all()
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))
        self.assertEqual(DeliveryStatusEvent.query.filter_by(
            storefront_order_id=order.id, status='failed').count(), 1)

    def test_webhook_provider_failure_and_wrong_provider_do_not_update_order(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        with patch('app.services.provider.get_order_status', return_value={
            'status': 'error', 'message': 'unavailable'
        }) as get_status:
            self.client.post('/webhook', json={'order': {
                'external_reference': order.reference, 'status': 'completed'}})
            self.client.post('/webhook/datamart', json={'data': {
                'ref': order.reference, 'orderReference': 'provider-123', 'status': 'failed'}})
        self.assertEqual(get_status.call_count, 1)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('pending', 'paid'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('6'))

    def test_scheduled_storefront_poll_updates_order(self):
        from app.routes.webhook import _poll_storefront_orders

        self.place_order({'status': 1, 'provider': 'databosshub', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        with patch('app.services.provider.get_order_status', return_value={
            'status': 'success', 'data': {'status': 'completed'}
        }) as get_status:
            _poll_storefront_orders(0)
        get_status.assert_called_once_with('provider-123', 'databosshub')
        db.session.refresh(order)
        self.assertEqual(order.status, 'completed')

    def test_shared_poll_runs_smm_without_provider_orders_and_skips_unidentified_retry(self):
        from app.models import SmsBroadcast, SmsBroadcastRecipient, SubscriptionOrder
        from app.routes.webhook import _run_provider_poll_inner

        order = Transaction(
            user_id=self.owner_id, reference='RETRY_UNKNOWN', network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('4'), status='on_hold',
            payment_method='wallet', retry_count=1, datawax_order=None)
        smm = SubscriptionOrder(reference='SMM-POLL', service_id='1', service_name='Test',
                                amount=Decimal('1'), status='processing', yoyomedia_order='smm-123')
        broadcast = SmsBroadcast(admin_id=self.admin_id, target='agent', provider='wigal', message='Test')
        db.session.add_all([order, smm, broadcast])
        db.session.flush()
        db.session.add(SmsBroadcastRecipient(broadcast_id=broadcast.id, phone='0240000001'))
        db.session.commit()

        def send_after_order_poll(*args):
            db.session.refresh(smm)
            self.assertEqual(smm.status, 'completed')
            return {'status': 'success'}

        with patch('app.services.provider.get_order_status') as provider_status, \
                patch('app.services.yoyomedia.get_order_status', return_value={
                    'status': 'success', 'data': {'status': 'completed'}
                }) as smm_status, \
                patch('app.services.sms_broadcast.send_sms_by_provider', side_effect=send_after_order_poll) as send:
            _run_provider_poll_inner(8, 0)
        provider_status.assert_not_called()
        smm_status.assert_called_once_with('smm-123')
        send.assert_called_once_with('0240000001', 'Test', 'wigal')
        self.assertEqual(SmsBroadcastRecipient.query.one().status, 'sent')
        db.session.refresh(order)
        db.session.refresh(smm)
        self.assertEqual(order.status, 'on_hold')
        self.assertEqual(smm.status, 'completed')

    def test_agent_prepaid_bulk_failure_refunds_once(self):
        from app.routes.webhook import _poll_storefront_orders

        agent = StorefrontAgent(
            storefront_id=self.shop_id, display_name='Agent',
            email='agent@example.test', path_slug='agent', password_hash='x', status='active',
        )
        db.session.add(agent)
        db.session.flush()
        wallet = StorefrontAgentWallet(storefront_agent_id=agent.id,
                                       prepaid_balance=Decimal('6'), earnings_balance=Decimal('0'))
        order = StorefrontOrder(
            reference='SFB-REFUND', paystack_ref='SFB-REFUND',
            storefront_id=self.shop_id, storefront_agent_id=agent.id,
            network='MTN', volume='1GB', recipient='0241234567',
            amount=Decimal('4'), charge_amount=Decimal('4'), cost=Decimal('4'),
            shop_earning=Decimal('0'), payment_mode='agent_wallet',
            payment_status='paid', status='pending', provider='elsbee', provider_ref='bulk-123',
        )
        db.session.add_all([wallet, order, StorefrontAgentWalletEntry(
            storefront_agent_id=agent.id, source_reference='SFB-REFUND',
            balance_type='prepaid', amount=Decimal('-4'), balance_after=Decimal('6'),
            entry_type='bulk_order_debit',
        )])
        db.session.commit()
        with patch('app.services.provider.get_order_status', return_value={
            'status': 'success', 'data': {'status': 'failed'}
        }):
            _poll_storefront_orders(0)
            _poll_storefront_orders(0)
        db.session.refresh(order)
        db.session.refresh(wallet)
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))
        self.assertEqual(wallet.prepaid_balance, Decimal('10'))
        self.assertEqual(StorefrontAgentWalletEntry.query.filter_by(
            source_reference=order.reference, entry_type='bulk_order_refund').count(), 1)

    def test_order_health_lookup_and_provider_check(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': 'provider-123'})
        order = StorefrontOrder.query.one()
        client = self.admin_client()
        response = client.get('/admin/order-health', query_string={'q': order.reference})
        self.assertEqual(response.status_code, 200)
        self.assertIn(order.reference.encode(), response.data)
        self.assertIn(b'Owner: owner', response.data)
        self.assertIn(b'Order timeline', response.data)
        self.assertIn(b'Age:', response.data)
        with client.session_transaction() as session:
            token = session['order_health_token']
        with patch('app.services.provider.get_order_status', return_value={
            'status': 'success', 'data': {'status': 'completed'}
        }) as provider:
            client.post('/admin/order-health', data={
                'q': order.reference, 'form_token': 'bad', 'kind': 'storefront', 'order_id': order.id,
            })
            provider.assert_not_called()
            client.post('/admin/order-health', data={
                'q': order.reference, 'form_token': token, 'kind': 'storefront', 'order_id': order.id,
            })
            provider.assert_called_once()
        db.session.refresh(order)
        self.assertEqual(order.status, 'completed')
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        from flask import g
        g.pop('_login_user', None)
        self.assertEqual(client.get('/admin/order-health').status_code, 302)

    def test_status_email_queue_retries_and_alerts_are_scoped(self):
        from app.services.storefront_order_email import send_pending_storefront_order_emails
        from app.routes.storefront import _record_storefront_delivery_event

        agent = StorefrontAgent(storefront_id=self.shop_id, display_name='Agent',
                                email='agent@example.test', path_slug='agent',
                                password_hash='x', status='active')
        db.session.add(agent)
        db.session.flush()
        order = StorefrontOrder(
            reference='SFO-ALERT', paystack_ref='SFO-ALERT',
            storefront_id=self.shop_id, storefront_agent_id=agent.id,
            network='MTN', volume='1GB', recipient='0241234567',
            amount=Decimal('5'), charge_amount=Decimal('5'), cost=Decimal('4'),
            shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='paid', status='completed',
        )
        db.session.add(order)
        db.session.flush()
        _record_storefront_delivery_event(order, 'completed', 'provider')
        db.session.commit()
        queued = StorefrontOrderEmail.query.order_by(StorefrontOrderEmail.id).all()
        self.assertEqual({q.recipient for q in queued}, {'owner@example.test', 'agent@example.test'})
        response = self.client.get('/dashboard', base_url=self.shop_url)
        self.assertIn(b'SFO-ALERT', response.data)
        agent_client = self.app.test_client()
        with agent_client.session_transaction(base_url=self.shop_url) as session:
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = self.shop_id
        response = agent_client.get('/dashboard', base_url=self.shop_url)
        self.assertIn(b'SFO-ALERT', response.data)
        other = StorefrontAgent(storefront_id=self.shop_id, display_name='Other agent',
                                email='other@example.test', path_slug='other',
                                password_hash='x', status='active')
        db.session.add(other)
        db.session.commit()
        with agent_client.session_transaction(base_url=self.shop_url) as session:
            session['storefront_agent_id'] = other.id
        response = agent_client.get('/dashboard', base_url=self.shop_url)
        self.assertNotIn(b'SFO-ALERT', response.data)
        with patch('app.services.storefront_order_email.send_email', return_value=(False, 'mail unavailable')):
            send_pending_storefront_order_emails()
        self.assertTrue(all(q.status == 'pending' and q.attempts == 1 for q in queued))
        for q in queued:
            q.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        with patch('app.services.storefront_order_email.send_email', return_value=(True, 'sent')) as send:
            send_pending_storefront_order_emails()
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all(q.status == 'sent' for q in queued))
        self.assertEqual(order.status, 'completed')

    def test_missing_email_table_keeps_order_updates_working(self):
        StorefrontOrderEmail.__table__.drop(db.engine)
        self.place_order({'status': 0, 'message': 'Insufficient provider balance', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10'))
        response = self.admin_client().get('/admin/order-health')
        self.assertIn(b'email', response.data)
        self.assertIn(b'table is missing', response.data)
        admin = db.session.get(User, self.admin_id)
        admin.set_password('repair-test-password')
        db.session.commit()
        client = self.admin_client()
        self.assertEqual(client.get('/admin/repair-order-retry-columns').status_code, 200)
        with client.session_transaction() as session:
            token = session['order_retry_repair_token']
        response = client.post('/admin/repair-order-retry-columns', data={
            'form_token': token, 'password': 'repair-test-password',
            'confirm': 'yes', 'action': 'create_storefront_tables',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(db.inspect(db.session.connection()).has_table('storefront_order_emails'))

    def test_health_failure_warning_threshold(self):
        for i in range(2):
            db.session.add(Transaction(
                user_id=self.admin_id, reference=f'HEALTH-FAIL-{i}', network='MTN',
                volume='1GB', recipient='0241234567', amount=Decimal('5'), cost=Decimal('4'),
                status='failed', payment_method='api', provider='datamart',
                updated_at=datetime.utcnow(),
            ))
        db.session.add(Transaction(
            user_id=self.admin_id, reference='HEALTH-OLD-FAIL', network='MTN',
            volume='1GB', recipient='0241234567', amount=Decimal('5'), cost=Decimal('4'),
            status='failed', payment_method='api', provider='datamart',
            updated_at=datetime.utcnow() - timedelta(hours=2),
        ))
        db.session.commit()
        client = self.admin_client()
        response = client.get('/admin/order-health')
        self.assertNotIn(b'datamart: 2 failed orders', response.data)
        db.session.add(Transaction(
            user_id=self.admin_id, reference='HEALTH-FAIL-2', network='MTN',
            volume='1GB', recipient='0241234567', amount=Decimal('5'), cost=Decimal('4'),
            status='failed', payment_method='api', provider='datamart', updated_at=datetime.utcnow(),
        ))
        db.session.commit()
        response = client.get('/admin/order-health')
        self.assertIn(b'datamart: 3 failed orders', response.data)

    def test_storefront_analytics_popular_bundles_and_agent_performance(self):
        agent = StorefrontAgent(storefront_id=self.shop_id, display_name='Test Seller',
                                email='seller@example.test', path_slug='seller',
                                password_hash='x', status='active')
        db.session.add(agent)
        db.session.flush()
        db.session.add(StorefrontOrder(
            reference='SFO-ANALYTIC', paystack_ref='SFO-ANALYTIC',
            storefront_id=self.shop_id, storefront_agent_id=agent.id,
            network='MTN', volume='2GB', recipient='0241234567',
            amount=Decimal('5'), charge_amount=Decimal('5'), cost=Decimal('4'),
            shop_earning=Decimal('1'), agent_earning=Decimal('0.50'),
            payment_mode='bdoz', payment_status='paid', status='completed',
        ))
        db.session.commit()
        response = self.client.get('/dashboard/analytics', base_url=self.shop_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Popular bundles', response.data)
        self.assertIn(b'Test Seller', response.data)
        self.assertIn(b'0.50', response.data)

    def test_rejected_retry_refunds_once_and_insufficient_balance_is_not_charged(self):
        self.place_order({'status': 0, 'message': 'bundle unavailable', 'outcome_unknown': False})
        order = StorefrontOrder.query.one()
        with patch('app.services.provider.place_order', return_value={'status': 0, 'message': 'bundle unavailable', 'outcome_unknown': False}):
            self.client.post(f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
                             data={'form_token': 'test-token'})
        db.session.expire_all()
        self.assertEqual(Wallet.query.filter_by(user_id=self.owner_id).one().balance, Decimal('10.00'))
        wallet = Wallet.query.filter_by(user_id=self.owner_id).one()
        wallet.balance = Decimal('1.00')
        db.session.commit()
        with patch('app.services.provider.place_order') as provider:
            response = self.client.post(
                f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
                data={'form_token': 'test-token'}, follow_redirects=True,
            )
        self.assertIn(b'Insufficient BDOZ wallet balance', response.data)
        provider.assert_not_called()
        self.assertEqual(wallet.balance, Decimal('1.00'))

    def test_missing_wallet_and_invalid_csrf_cannot_reconcile(self):
        self.place_order({'status': 0, 'message': 'timeout', 'outcome_unknown': True})
        order = StorefrontOrder.query.one()
        client = self.admin_client()
        data = {'form_token': 'bad', 'action': 'owner_order_confirm_rejected', 'order_id': order.id}
        client.post('/admin/storefront-commerce', data=data)
        db.session.refresh(order)
        self.assertEqual(order.status, 'on_hold')
        db.session.delete(Wallet.query.filter_by(user_id=self.owner_id).one())
        db.session.commit()
        data['form_token'] = 'admin-token'
        response = client.post('/admin/storefront-commerce', data=data, follow_redirects=True)
        self.assertIn(b'wallet is missing', response.data)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))

    def test_owner_paystack_uncertainty_is_idempotent_and_can_be_reconciled(self):
        from app.routes.storefront import _settle_storefront_order

        order = StorefrontOrder(
            reference='SFO-PAYSTACK', paystack_ref='SFO-PAYSTACK',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', customer_email='owner@example.test',
            amount=Decimal('4.00'), cost=Decimal('4.00'), charge_amount=Decimal('4.20'),
            shop_earning=Decimal('0.00'), owner_earning=Decimal('0.00'),
            agent_earning=Decimal('0.00'), payment_mode='owner_paystack',
            payment_status='awaiting_payment', status='awaiting_payment',
        )
        db.session.add(order)
        db.session.commit()
        with patch('app.services.provider.place_order',
                   return_value={'status': 0, 'message': 'timeout', 'outcome_unknown': True}) as provider:
            _settle_storefront_order(order.paystack_ref, 420)
            _settle_storefront_order(order.paystack_ref, 420)
        provider.assert_called_once()
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))
        client = self.admin_client()
        client.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_rejected',
            'order_id': order.id,
        })
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('failed', 'refund_required'))
        from flask import g
        g.pop('_login_user', None)
        with patch('app.services.provider.place_order',
                   return_value={'status': 1, 'provider': 'elsbee', 'order_id': 'paid-retry'}) as provider:
            response = self.client.post(
                f'/dashboard/orders/{order.id}/retry', base_url=self.shop_url,
                data={'form_token': 'test-token'},
            )
        self.assertEqual(response.status_code, 302)
        provider.assert_called_once()
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'paid-retry'))

    def test_customer_paystack_provider_submission_outcomes(self):
        from app.routes.storefront import _settle_storefront_order

        cases = [
            ({'status': 1, 'order_id': 'provider-123', 'provider': 'elsbee'}, 'pending', 'paid'),
            ({'status': 0, 'message': 'rejected', 'outcome_unknown': False}, 'failed', 'refund_required'),
            ({'status': 0, 'message': 'timeout', 'outcome_unknown': True}, 'on_hold', 'paid'),
            ({'status': 1, 'order_id': ''}, 'on_hold', 'paid'),
            (None, 'on_hold', 'paid'),
            (RuntimeError('timeout'), 'on_hold', 'paid'),
        ]
        for index, (result, expected_status, expected_payment) in enumerate(cases):
            with self.subTest(result=result):
                order = StorefrontOrder(
                    reference=f'SFO-CUSTOMER-{index}', paystack_ref=f'SFO-CUSTOMER-{index}',
                    storefront_id=self.shop_id, network='MTN', volume='1GB',
                    recipient=f'02412345{index:02d}', amount=Decimal('5'),
                    charge_amount=Decimal('5.15'), cost=Decimal('4'), shop_earning=Decimal('1'),
                    payment_mode='bdoz', payment_status='awaiting_payment', status='awaiting_payment')
                db.session.add(order)
                db.session.commit()

                def submit(*args):
                    db.session.refresh(order)
                    self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))
                    if isinstance(result, Exception):
                        raise result
                    return result

                with patch('app.services.provider.place_order', side_effect=submit) as provider:
                    _settle_storefront_order(order.paystack_ref, 515)
                    _settle_storefront_order(order.paystack_ref, 515)
                provider.assert_called_once()
                db.session.refresh(order)
                self.assertEqual((order.status, order.payment_status), (expected_status, expected_payment))
                if expected_status == 'on_hold':
                    self.assertFalse(order.provider_ref)
                    event = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).order_by(
                        DeliveryStatusEvent.id.desc()).first()
                    self.assertEqual(event.source, 'provider_unknown')

    def test_customer_paystack_duplicate_is_not_submitted(self):
        from app.routes.storefront import _settle_storefront_order

        order = StorefrontOrder(
            reference='SFO-CUSTOMER-DUP', paystack_ref='SFO-CUSTOMER-DUP',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5.15'),
            cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='awaiting_payment', status='awaiting_payment')
        db.session.add(order)
        db.session.add(Transaction(
            user_id=self.owner_id, reference='DUPLICATE', network='MTN', volume='1GB',
            recipient=order.recipient, amount=Decimal('5'), status='pending'))
        db.session.commit()
        with patch('app.services.provider.place_order') as provider:
            _settle_storefront_order(order.paystack_ref, 515)
        provider.assert_not_called()
        self.assertEqual((order.status, order.payment_status), ('failed', 'refund_required'))
        event = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).one()
        self.assertIn('still processing', event.message)

    def test_customer_paystack_uncertainty_can_be_reconciled(self):
        from app.routes.storefront import _settle_storefront_order

        order = StorefrontOrder(
            reference='SFO-CUSTOMER-UNKNOWN', paystack_ref='SFO-CUSTOMER-UNKNOWN',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5.15'),
            cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='awaiting_payment', status='awaiting_payment')
        db.session.add(order)
        db.session.commit()
        with patch('app.services.provider.place_order', side_effect=RuntimeError('timeout')):
            _settle_storefront_order(order.paystack_ref, 515)
        event = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).one()
        event.created_at = datetime.utcnow() - timedelta(minutes=6)
        db.session.commit()
        client = self.admin_client()
        client.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_accepted',
            'order_id': order.id, 'provider_ref': 'provider-123',
        })
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'provider-123'))

    def test_customer_paystack_response_does_not_overwrite_reconciliation(self):
        from app.routes.storefront import _settle_storefront_order

        order = StorefrontOrder(
            reference='SFO-CUSTOMER-RACE', paystack_ref='SFO-CUSTOMER-RACE',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', amount=Decimal('5'), charge_amount=Decimal('5.15'),
            cost=Decimal('4'), shop_earning=Decimal('1'), payment_mode='bdoz',
            payment_status='awaiting_payment', status='awaiting_payment')
        db.session.add(order)
        db.session.commit()

        def reconcile_during_submission(*args):
            order.status = 'pending'
            order.provider_ref = 'confirmed-provider'
            db.session.commit()
            return {'status': 0, 'outcome_unknown': False, 'message': 'late rejection'}

        with patch('app.services.provider.place_order', side_effect=reconcile_during_submission):
            _settle_storefront_order(order.paystack_ref, 515)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'confirmed-provider'))

    def test_paystack_retry_failure_webhook_marks_payment_failed(self):
        order = StorefrontOrder(
            reference='SFO-FAILED', paystack_ref='SFP-FAILED',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', customer_email='owner@example.test',
            amount=Decimal('4.00'), cost=Decimal('4.00'), charge_amount=Decimal('4.20'),
            shop_earning=Decimal('0.00'), owner_earning=Decimal('0.00'),
            agent_earning=Decimal('0.00'), payment_mode='owner_paystack',
            payment_status='awaiting_payment', status='awaiting_payment',
        )
        db.session.add(order)
        db.session.commit()
        body = json.dumps({'event': 'charge.failed', 'data': {'reference': 'SFP-FAILED'}}).encode()
        signature = hmac.new(b'test-secret', body, hashlib.sha512).hexdigest()
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-secret'}):
            response = self.client.post(
                '/webhook/paystack', data=body, content_type='application/json',
                headers={'x-paystack-signature': signature},
            )
        self.assertEqual(response.status_code, 200)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('failed', 'failed'))

    def test_non_admin_cannot_reconcile(self):
        self.place_order({'status': 0, 'message': 'timeout', 'outcome_unknown': True})
        order = StorefrontOrder.query.one()
        client = self.admin_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(self.owner_id)
        response = client.post('/admin/storefront-commerce', data={
            'form_token': 'admin-token', 'action': 'owner_order_confirm_rejected',
            'order_id': order.id,
        })
        self.assertEqual(response.status_code, 302)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))

    def test_provider_success_without_reference_requires_reconciliation(self):
        self.place_order({'status': 1, 'provider': 'elsbee', 'order_id': ''})
        order = StorefrontOrder.query.one()
        self.assertEqual((order.status, order.payment_status), ('on_hold', 'paid'))

    def test_paystack_retry_webhook_settles_order(self):
        order = StorefrontOrder(
            reference='SFO-RETRY', paystack_ref='SFP-RETRY',
            storefront_id=self.shop_id, network='MTN', volume='1GB',
            recipient='0241234567', customer_email='owner@example.test',
            amount=Decimal('4.00'), cost=Decimal('4.00'), charge_amount=Decimal('4.20'),
            shop_earning=Decimal('0.00'), owner_earning=Decimal('0.00'),
            agent_earning=Decimal('0.00'), payment_mode='owner_paystack',
            payment_status='awaiting_payment', status='awaiting_payment',
        )
        db.session.add(order)
        db.session.commit()
        body = json.dumps({
            'event': 'charge.success',
            'data': {'reference': 'SFP-RETRY', 'amount': 420, 'currency': 'GHS'},
        }).encode()
        signature = hmac.new(b'test-secret', body, hashlib.sha512).hexdigest()
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'test-secret'}):
            with patch('app.services.provider.place_order',
                       return_value={'status': 1, 'provider': 'elsbee', 'order_id': 'paid-retry'}):
                response = self.client.post(
                    '/webhook/paystack', data=body, content_type='application/json',
                    headers={'x-paystack-signature': signature},
                )
        self.assertEqual(response.status_code, 200)
        db.session.refresh(order)
        self.assertEqual((order.status, order.payment_status, order.provider_ref),
                         ('pending', 'paid', 'paid-retry'))


class ProviderOutcomeTests(unittest.TestCase):
    def test_provider_timeouts_are_reported_as_uncertain(self):
        from app.services import browndatahub, databosshub, datamart, elsbee

        for module in (browndatahub, databosshub, datamart, elsbee):
            with self.subTest(provider=module.__name__):
                with patch.object(module.requests, 'post', side_effect=requests.Timeout('timeout')):
                    if module in (browndatahub, elsbee):
                        with patch.object(module, 'resolve_plan_id', return_value='1'):
                            result = module.place_order('MTN', '1GB', '0241234567', 'TEST')
                    else:
                        result = module.place_order('MTN', '1GB', '0241234567', 'TEST')
                self.assertEqual(result['status'], 0)
                self.assertTrue(result['outcome_unknown'])

    def test_provider_response_classification(self):
        from app.services.provider import placement_response_uncertain

        self.assertTrue(placement_response_uncertain(200, {'message': 'unexpected'}))
        self.assertTrue(placement_response_uncertain(408, {'status': 'error'}))
        self.assertTrue(placement_response_uncertain(503, {'status': 'error'}))
        self.assertFalse(placement_response_uncertain(200, {'status': 'error'}))
        self.assertFalse(placement_response_uncertain(200, {'success': False}))
        self.assertFalse(placement_response_uncertain(400, {'message': 'bad request'}))

    def test_each_provider_classifies_responses(self):
        from app.services import browndatahub, databosshub, datamart, elsbee

        modules = (browndatahub, databosshub, datamart, elsbee)
        cases = (
            (503, {'status': 'error'}, True),
            (200, ['invalid'], True),
            (200, {'message': 'unrecognized'}, True),
            (200, {'status': 'error', 'message': 'insufficient balance'}, False),
        )
        for module in modules:
            for http_status, body, uncertain in cases:
                with self.subTest(provider=module.__name__, http_status=http_status, body=body):
                    response = Mock(status_code=http_status)
                    response.json.return_value = body
                    with patch.object(module.requests, 'post', return_value=response):
                        if module in (browndatahub, elsbee):
                            with patch.object(module, 'resolve_plan_id', return_value='1'):
                                result = module.place_order('MTN', '1GB', '0241234567', 'TEST')
                        else:
                            result = module.place_order('MTN', '1GB', '0241234567', 'TEST')
                    self.assertEqual(result['status'], 0)
                    self.assertEqual(bool(result.get('outcome_unknown')), uncertain)

    def test_databosshub_preserves_top_level_rejection_message(self):
        from app.services import databosshub

        response = Mock(status_code=400)
        response.json.return_value = {'status': 'error', 'message': 'Insufficient balance'}
        with patch.object(databosshub.requests, 'post', return_value=response):
            result = databosshub.place_order('MTN', '1GB', '0241234567')
        self.assertEqual(result['message'], 'Insufficient balance')


if __name__ == '__main__':
    unittest.main()
