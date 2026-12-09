import importlib.util
import sys
import types
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from flask_login import LoginManager, UserMixin


class User(UserMixin):
    def __init__(self, user_id, role):
        self.id = user_id
        self.role = role


class BackupRoutesTests(unittest.TestCase):
    def setUp(self):
        service = types.ModuleType('app.services.db_backup')
        service.list_backups = lambda: [{'filename': 'test'}]
        service.open_backup = lambda filename: BytesIO(b'private backup')
        modules = {
            'app': types.ModuleType('app'),
            'app.services': types.ModuleType('app.services'),
            'app.services.db_backup': service,
        }
        spec = importlib.util.spec_from_file_location(
            'backup_routes_under_test', Path(__file__).resolve().parents[1] / 'app' / 'routes' / 'backup.py'
        )
        self.routes = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(self.routes)
        self.app = Flask(__name__)
        self.app.secret_key = 'test-secret'
        login = LoginManager(self.app)
        self.users = {'admin': User('admin', 'admin'), 'agent': User('agent', 'agent')}
        login.user_loader(lambda user_id: self.users.get(user_id))
        self.app.register_blueprint(self.routes.backup_bp)
        self.client = self.app.test_client()

    def sign_in(self, user_id):
        with self.client.session_transaction() as session:
            session['_user_id'] = user_id
            session['_fresh'] = True

    def test_only_admin_can_list_or_download(self):
        self.assertEqual(self.client.get('/admin/backups/').status_code, 401)
        self.assertEqual(self.client.get('/admin/backups/download/file.sql.gz').status_code, 401)
        self.sign_in('agent')
        self.assertEqual(self.client.get('/admin/backups/').status_code, 403)
        self.assertEqual(self.client.get('/admin/backups/download/file.sql.gz').status_code, 403)

    def test_admin_download_is_private_and_not_cached(self):
        self.sign_in('admin')
        response = self.client.get('/admin/backups/download/file.sql.gz')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'private backup')
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertIn('attachment', response.headers['Content-Disposition'])
        response.close()

    def test_storage_failure_is_not_reported_as_empty_success(self):
        self.sign_in('admin')
        with patch.object(self.routes, 'list_backups', side_effect=ValueError('bad config')), \
                patch.object(self.routes, 'render_template', return_value='storage unavailable'):
            response = self.client.get('/admin/backups/')
        self.assertEqual(response.status_code, 503)
        self.assertIn(b'storage unavailable', response.data)


if __name__ == '__main__':
    unittest.main()
