"""Private MySQL backups for the BDOZ cron job."""
import datetime
import gzip
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)
APP_ROOT = Path(__file__).resolve().parents[2]
BACKUP_NAME = re.compile(r'^backup_\d{8}T\d{6}Z_[0-9a-f]{12}\.sql\.gz$')
RETENTION_DAYS = 30


def backup_directory():
    configured = os.environ.get('DB_BACKUP_DIR', '').strip()
    if not configured or not Path(configured).is_absolute():
        raise ValueError('DB_BACKUP_DIR must be an absolute private directory outside the application and public_html.')
    directory = Path(configured).resolve()
    public_root = (Path.home() / 'public_html').resolve()
    if directory == Path(directory.anchor) or directory == Path.home().resolve():
        raise ValueError('DB_BACKUP_DIR must be a dedicated private directory.')
    if (directory == APP_ROOT or APP_ROOT in directory.parents or directory in APP_ROOT.parents
            or directory == public_root or public_root in directory.parents or directory in public_root.parents):
        raise ValueError('DB_BACKUP_DIR must be outside the application and public_html.')
    return directory


def parse_database_url(database_url):
    parsed = urlsplit(database_url)
    if parsed.scheme not in ('mysql', 'mysql+pymysql') or not parsed.hostname or not parsed.username:
        raise ValueError('DATABASE_URL must be a MySQL URL with a host and username.')
    if not parsed.password or not parsed.path.startswith('/') or not parsed.path[1:] or '/' in parsed.path[1:]:
        raise ValueError('DATABASE_URL must include a password and a single database name.')
    if parsed.query or parsed.fragment:
        raise ValueError('DATABASE_URL query options are not supported by the backup job; configure a plain MySQL URL.')
    return {
        'user': unquote(parsed.username),
        'password': unquote(parsed.password),
        'host': parsed.hostname,
        'port': parsed.port or 3306,
        'database': unquote(parsed.path[1:]),
    }


def _option_value(value):
    if any(char in value for char in '\r\n\0'):
        raise ValueError('MySQL connection values must not contain newlines or NUL characters.')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def create_backup():
    import fcntl

    directory = backup_directory()
    config = parse_database_url(os.environ.get('DATABASE_URL', ''))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.is_dir():
        raise ValueError('DB_BACKUP_DIR is not a directory.')
    os.chmod(directory, 0o700)

    lock_path = directory / '.backup.lock'
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(lock_fd, 'a+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('Another database backup is already running.') from exc

        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        name = f'backup_{stamp}_{uuid.uuid4().hex[:12]}.sql.gz'
        config_path = dump_path = compressed_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, prefix='.mysql-', delete=False) as config_file:
                config_path = Path(config_file.name)
                config_file.write('[client]\n')
                for key in ('user', 'password', 'host'):
                    config_file.write(f'{key}={_option_value(config[key])}\n')
                config_file.write(f'port={config["port"]}\n')
            with tempfile.NamedTemporaryFile(mode='w+b', dir=directory, prefix='.dump-', delete=False) as dump_file:
                dump_path = Path(dump_file.name)
                command = [
                    'mysqldump', f'--defaults-extra-file={config_path}', '--single-transaction',
                    '--quick', '--default-character-set=utf8mb4', '--routines', '--triggers', '--events', '--',
                    config['database'],
                ]
                result = subprocess.run(command, stdout=dump_file, stderr=subprocess.PIPE, timeout=3600, check=False)
            if result.returncode:
                raise RuntimeError(f'mysqldump failed (exit {result.returncode}): '
                                   + result.stderr.decode('utf-8', errors='replace').strip().replace(config['password'], '[redacted]'))
            if dump_path.stat().st_size == 0:
                raise RuntimeError('mysqldump produced an empty backup.')
            with tempfile.NamedTemporaryFile(mode='w+b', dir=directory, prefix='.backup-', delete=False) as compressed:
                compressed_path = Path(compressed.name)
                with dump_path.open('rb') as source, gzip.GzipFile(fileobj=compressed, mode='wb') as output:
                    shutil.copyfileobj(source, output)
            os.replace(compressed_path, directory / name)
            compressed_path = None
        finally:
            for path in (config_path, dump_path, compressed_path):
                if path is not None:
                    path.unlink(missing_ok=True)

        cutoff = datetime.datetime.now(datetime.timezone.utc).timestamp() - RETENTION_DAYS * 86400
        for path in directory.iterdir():
            if BACKUP_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                logger.info('Deleted expired backup %s', path.name)
        logger.info('Database backup created: %s', name)
        return name


def list_backups():
    directory = backup_directory()
    if not directory.exists():
        return []
    backups = []
    for path in directory.iterdir():
        if not BACKUP_NAME.fullmatch(path.name) or path.is_symlink():
            continue
        info = path.stat()
        if stat.S_ISREG(info.st_mode):
            backups.append({
                'filename': path.name,
                'size_mb': round(info.st_size / 1048576, 2),
                'created_at': datetime.datetime.fromtimestamp(info.st_mtime, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
                'timestamp': info.st_mtime,
            })
    return sorted(backups, key=lambda backup: backup['timestamp'], reverse=True)


def open_backup(filename):
    if not BACKUP_NAME.fullmatch(filename):
        raise FileNotFoundError('Invalid backup filename.')
    path = backup_directory() / filename
    if path.is_symlink():
        raise FileNotFoundError('Backup is not a regular file.')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    descriptor = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise FileNotFoundError('Backup is not a regular file.')
    return os.fdopen(descriptor, 'rb')
