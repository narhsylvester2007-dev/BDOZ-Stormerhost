import os
import unittest
from unittest.mock import Mock, patch

import requests
from flask import Flask

from app.services.pmu_membership import MembershipVerificationError, verify_pmu_member


class PmuMembershipTests(unittest.TestCase):
    def setUp(self):
        self.context = Flask(__name__).app_context()
        self.context.push()
        self.env = patch.dict(os.environ, {'PMU_PARTNER_API_KEY': 'x' * 32})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.context.pop()

    @patch('app.services.pmu_membership.requests.post')
    def test_exact_request_and_eligibility(self, post):
        post.return_value = Mock(status_code=200)
        for eligible in (True, False):
            post.return_value.json.return_value = {'eligible': eligible}
            self.assertIs(verify_pmu_member(' PMU-2026-0001 '), eligible)
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs['json'], {'memberId': 'PMU-2026-0001'})
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer ' + 'x' * 32)
        self.assertFalse(kwargs['allow_redirects'])

    @patch('app.services.pmu_membership.requests.post')
    def test_errors_fail_closed(self, post):
        for status in (401, 422, 429, 503, 302):
            post.return_value = Mock(status_code=status)
            with self.subTest(status=status), self.assertRaises(MembershipVerificationError):
                verify_pmu_member('PMU-1')
        post.return_value = Mock(status_code=200)
        for value in ({}, {'eligible': 'true'}, {'eligible': 1}, []):
            post.return_value.json.return_value = value
            with self.subTest(value=value), self.assertRaises(MembershipVerificationError):
                verify_pmu_member('PMU-1')
        post.side_effect = requests.Timeout()
        with self.assertRaises(MembershipVerificationError):
            verify_pmu_member('PMU-1')
        with patch.dict(os.environ, {'PMU_PARTNER_API_KEY': ''}):
            with self.assertRaises(MembershipVerificationError):
                verify_pmu_member('PMU-1')
