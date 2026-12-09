"""Create one private database backup from cron."""
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
logging.basicConfig(level=logging.INFO, format='%(asctime)s [backup] %(levelname)s: %(message)s')
logger = logging.getLogger(__name__)


def main():
    from app.services.db_backup import create_backup

    try:
        create_backup()
    except Exception:
        logger.exception('Database backup failed.')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
