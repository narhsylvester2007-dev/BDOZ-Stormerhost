import importlib.util
import os
import smtplib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    'mailer_under_test', Path(__file__).resolve().parents[1] / 'app' / 'services' / 'mailer.py'
)
mailer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mailer)


class MailTransportTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.dict(os.environ, {
            'MAIL_TRANSPORT': 'smtp',
            'MAIL_SERVER': 'mail.example.test',
            'MAIL_PORT': '465',
            'MAIL_USERNAME': 'sender@example.test',
            'MAIL_PASSWORD': 'test-password',
            'BREVO_API_KEY': 'test-brevo-key',
        }, clear=True)
        self.settings.start()
        self.addCleanup(self.settings.stop)
        context_patch = patch.object(mailer.ssl, 'create_default_context', return_value=Mock())
        context_patch.start()
        self.addCleanup(context_patch.stop)

    def test_smtp_is_primary_and_uses_authenticated_tls(self):
        client = Mock()
        client.send_message.return_value = {}
        with patch.object(mailer.smtplib, 'SMTP_SSL', return_value=client) as connect, \
                patch.object(mailer, '_brevo') as brevo:
            result = mailer.send_email('recipient@example.test', 'Test', '<p>Hello</p>')
        self.assertEqual(result, (True, 'sent via SMTP'))
        self.assertEqual(connect.call_args.args, ('mail.example.test', 465))
        self.assertEqual(connect.call_args.kwargs['timeout'], 20)
        self.assertIsNotNone(connect.call_args.kwargs['context'])
        client.login.assert_called_once_with('sender@example.test', 'test-password')
        message = client.send_message.call_args.args[0]
        self.assertEqual(message['To'], 'recipient@example.test')
        self.assertEqual(message.get_content_type(), 'text/html')
        client.close.assert_called_once()
        brevo.assert_not_called()

    def test_connection_failure_falls_back_to_brevo(self):
        with patch.object(mailer.smtplib, 'SMTP_SSL', side_effect=OSError('unavailable')), \
                patch.object(mailer, '_brevo', return_value=(True, 'ok')) as brevo:
            self.assertEqual(mailer.send_email('r@example.test', 'Test', 'Body'), (True, 'sent via Brevo'))
        brevo.assert_called_once()

    def test_explicit_rejection_falls_back_to_brevo(self):
        client = Mock()
        client.send_message.side_effect = smtplib.SMTPDataError(554, b'rejected')
        with patch.object(mailer.smtplib, 'SMTP_SSL', return_value=client), \
                patch.object(mailer, '_brevo', return_value=(True, 'ok')) as brevo:
            self.assertEqual(mailer.send_email('r@example.test', 'Test', 'Body'), (True, 'sent via Brevo'))
        brevo.assert_called_once()

    def test_uncertain_or_partial_delivery_never_falls_back(self):
        for outcome in (smtplib.SMTPServerDisconnected('connection lost'), {'b@example.test': (550, b'no')}):
            with self.subTest(outcome=outcome):
                client = Mock()
                if isinstance(outcome, Exception):
                    client.send_message.side_effect = outcome
                else:
                    client.send_message.return_value = outcome
                with patch.object(mailer.smtplib, 'SMTP_SSL', return_value=client), \
                        patch.object(mailer, '_brevo') as brevo:
                    ok, error = mailer.send_email(['a@example.test', 'b@example.test'], 'Test', 'Body')
                self.assertFalse(ok)
                self.assertTrue('unknown' in error or 'some recipients' in error)
                brevo.assert_not_called()

    def test_https_default_preserves_existing_provider_order(self):
        with patch.dict(os.environ, {'MAIL_TRANSPORT': 'https'}), \
                patch.object(mailer.smtplib, 'SMTP_SSL') as connect, \
                patch.object(mailer, '_brevo', return_value=(True, 'ok')):
            self.assertEqual(mailer.send_email('r@example.test', 'Test', 'Body'), (True, 'sent via Brevo'))
        connect.assert_not_called()

    def test_invalid_transport_is_not_silently_ignored(self):
        with patch.dict(os.environ, {'MAIL_TRANSPORT': 'invalid'}), \
                patch.object(mailer, '_brevo') as brevo:
            self.assertFalse(mailer.send_email('r@example.test', 'Test', 'Body')[0])
        brevo.assert_not_called()


if __name__ == '__main__':
    unittest.main()
