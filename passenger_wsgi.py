import os
import sys

APP_ROOT = os.path.dirname(os.path.abspath(__file__))

if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

os.chdir(APP_ROOT)

from dotenv import load_dotenv

load_dotenv(os.path.join(APP_ROOT, ".env"), override=False)

from run import app as application