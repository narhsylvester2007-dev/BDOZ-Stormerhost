import os
import unittest
from decimal import Decimal
from unittest.mock import patch

from app import create_app, db
from app.models import BundlePrice, User
from app.services.pmu_catalog import get_pmu_bundle, list_pmu_bundles


class PmuCatalogTests(unittest.TestCase):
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
        admin = User(username='admin', email='admin@example.test', password_hash='x', role='admin')
        db.session.add(admin)
        db.session.flush()
        self.base = BundlePrice(owner_id=admin.id, network='MTN', volume='1GB',
                                price_type='base', price=Decimal('4.00'), is_active=True)
        self.api = BundlePrice(owner_id=admin.id, network='MTN', volume='1GB',
                               price_type='api', price=Decimal('5.00'), is_active=True)
        db.session.add_all([self.base, self.api])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()

    def test_api_price_and_fee_are_exact(self):
        bundle = get_pmu_bundle('MTN', '1GB')
        self.assertEqual(bundle['price'], Decimal('5.00'))
        self.assertEqual(bundle['fee'], Decimal('0.15'))
        self.assertEqual(bundle['charge'], Decimal('5.15'))
        self.assertEqual(list_pmu_bundles(), [bundle])

    def test_no_fallback_for_missing_inactive_or_below_cost(self):
        for field, value in (('is_active', False), ('price', Decimal('3.99')), ('price', Decimal('0'))):
            previous = getattr(self.api, field)
            setattr(self.api, field, value)
            db.session.commit()
            self.assertIsNone(get_pmu_bundle('MTN', '1GB'))
            self.assertEqual(list_pmu_bundles(), [])
            setattr(self.api, field, previous)
            db.session.commit()
        self.base.is_active = False
        db.session.commit()
        self.assertIsNone(get_pmu_bundle('MTN', '1GB'))

    def test_disabled_network_is_not_available(self):
        with patch('app.routes.dashboard._is_network_disabled', return_value=True):
            self.assertIsNone(get_pmu_bundle('MTN', '1GB'))
            self.assertEqual(list_pmu_bundles(), [])
