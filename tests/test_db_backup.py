import gzip
import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    'db_backup_under_test', Path(__file__).resolve().parents[1] / 'app' / 'services' / 'db_backup.py'
)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class DatabaseBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / 'private'
        environment = patch.dict(os.environ, {
            'DB_BACKUP_DIR': str(self.directory),
            'DATABASE_URL': 'mysql+pymysql://user:p%40ss%3Aword@localhost:3307/test_db',
            'HOME': self.tmp.name,
            'USERPROFILE': self.tmp.name,
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        if os.name == 'nt':
            fake = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda fd, operation: None)
            modules = patch.dict(sys.modules, {'fcntl': fake})
            modules.start()
            self.addCleanup(modules.stop)

    def test_backup_compresses_dump_and_uses_private_option_file(self):
        content = b'CREATE TABLE example (name TEXT);\nINSERT INTO example VALUES ("test");\n'

        def dump(command, stdout, stderr, timeout, check):
            self.assertEqual(command[0], 'mysqldump')
            self.assertNotIn('p@ss:word', ' '.join(command))
            self.assertEqual(command[-1], 'test_db')
            options = Path(command[1].split('=', 1)[1])
            self.assertIn('password="p@ss:word"', options.read_text(encoding='utf-8'))
            if os.name != 'nt':
                self.assertEqual(options.stat().st_mode & 0o777, 0o600)
            stdout.write(content)
            return types.SimpleNamespace(returncode=0, stderr=b'')

        with patch.object(backup.subprocess, 'run', side_effect=dump):
            name = backup.create_backup()
        with gzip.open(self.directory / name, 'rb') as saved:
            self.assertEqual(saved.read(), content)
        self.assertEqual([item['filename'] for item in backup.list_backups()], [name])
        self.assertFalse(any(path.name.startswith(('.dump-', '.mysql-', '.backup-')) for path in self.directory.iterdir()))
        with backup.open_backup(name) as saved:
            self.assertEqual(gzip.decompress(saved.read()), content)

    def test_failed_dump_retains_old_backups_and_removes_temporary_files(self):
        self.directory.mkdir()
        old = self.directory / 'backup_20200101T000000Z_123456789abc.sql.gz'
        old.write_bytes(b'old')
        os.utime(old, (time.time() - 31 * 86400,) * 2)
        result = types.SimpleNamespace(returncode=1, stderr=b'error p@ss:word')
        with patch.object(backup.subprocess, 'run', return_value=result):
            with self.assertRaises(RuntimeError) as raised:
                backup.create_backup()
        self.assertNotIn('p@ss:word', str(raised.exception))
        self.assertTrue(old.exists())
        self.assertFalse(any(path.name.startswith(('.dump-', '.mysql-', '.backup-')) for path in self.directory.iterdir()))

    def test_retention_only_removes_expired_matching_files_after_success(self):
        self.directory.mkdir()
        old = self.directory / 'backup_20200101T000000Z_123456789abc.sql.gz'
        unrelated = self.directory / 'other.sql.gz'
        for path in (old, unrelated):
            path.write_bytes(b'old')
            os.utime(path, (time.time() - 31 * 86400,) * 2)

        def dump(command, stdout, **kwargs):
            stdout.write(b'-- test dump\n')
            return types.SimpleNamespace(returncode=0, stderr=b'')

        with patch.object(backup.subprocess, 'run', side_effect=dump):
            backup.create_backup()
        self.assertFalse(old.exists())
        self.assertTrue(unrelated.exists())

    def test_private_directory_and_filename_validation(self):
        with patch.dict(os.environ, {'DB_BACKUP_DIR': str(backup.APP_ROOT / 'backups')}):
            with self.assertRaises(ValueError):
                backup.backup_directory()
        with patch.dict(os.environ, {'DB_BACKUP_DIR': 'relative'}):
            with self.assertRaises(ValueError):
                backup.backup_directory()
        with self.assertRaises(FileNotFoundError):
            backup.open_backup('../secret.sql.gz')

    def test_unsupported_database_options_are_rejected(self):
        with self.assertRaises(ValueError):
            backup.parse_database_url('mysql://user:password@localhost/db?ssl=true')

    def test_overlapping_run_is_rejected_without_dump(self):
        def busy(fd, operation):
            raise BlockingIOError()

        fake = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=busy)
        with patch.dict(sys.modules, {'fcntl': fake}), patch.object(backup.subprocess, 'run') as dump:
            with self.assertRaisesRegex(RuntimeError, 'already running'):
                backup.create_backup()
        dump.assert_not_called()


if __name__ == '__main__':
    unittest.main()
