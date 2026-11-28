"""Run the provider status poll once from cron."""
import errno
import math
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent


def main():
    os.chdir(ROOT)
    load_dotenv(ROOT / '.env')
    if not os.environ.get('DATABASE_URL', '').strip():
        raise RuntimeError('DATABASE_URL is required for the cron poll; configure the application .env file.')

    batch_size = int(os.environ.get('POLL_BATCH', '8'))
    pause = float(os.environ.get('POLL_PAUSE_SECONDS', '0.5'))
    if batch_size < 1 or not math.isfinite(pause) or pause < 0:
        raise ValueError('POLL_BATCH must be positive and POLL_PAUSE_SECONDS must not be negative.')

    lock_dir = ROOT / 'instance'
    lock_dir.mkdir(exist_ok=True)
    with (lock_dir / 'poll_orders.lock').open('a+b') as lock:
        lock.seek(0)
        if os.name == 'nt':
            import msvcrt
            if not lock.read(1):
                lock.write(b'\0')
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                print('Poll skipped: another cron poll is running.')
                return
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('Poll skipped: another cron poll is running.')
                return

        from app import create_app
        from app.routes.webhook import _run_provider_poll_inner

        app = create_app()
        with app.app_context():
            _run_provider_poll_inner(batch_size, pause)


if __name__ == '__main__':
    main()
