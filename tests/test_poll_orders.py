import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import poll_orders


class PollOrdersTests(unittest.TestCase):
    def test_missing_database_url_fails_before_creating_app(self):
        with patch.dict(os.environ, {'DATABASE_URL': ''}), \
                patch('poll_orders.load_dotenv'), patch('poll_orders.os.chdir'), \
                patch('app.create_app') as create_app:
            with self.assertRaisesRegex(RuntimeError, 'DATABASE_URL is required'):
                poll_orders.main()
            create_app.assert_not_called()

    def test_script_runs_shared_poller_with_configured_batch(self):
        from flask import Flask, current_app

        app = Flask(__name__)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(poll_orders, 'ROOT', Path(directory)), \
                patch.dict(os.environ, {'DATABASE_URL': 'sqlite://', 'POLL_BATCH': '4',
                                        'POLL_PAUSE_SECONDS': '0'}), \
                patch('poll_orders.load_dotenv'), patch('poll_orders.os.chdir'), \
                patch('app.create_app', return_value=app), \
                patch('app.routes.webhook._run_provider_poll_inner') as poll:
            poll.side_effect = lambda batch, pause: self.assertEqual(current_app.name, app.name)
            poll_orders.main()
            poll.assert_called_once_with(4, 0)


if __name__ == '__main__':
    unittest.main()
