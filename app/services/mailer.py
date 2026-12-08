"""Email delivery through the configured SMTP server or HTTPS providers."""
import os
import json
import logging
import smtplib
import ssl
import urllib.request
import urllib.error
from email.message import EmailMessage
from email.utils import formataddr

_HTTPS_MAIL_INSTALLED = False
_ORIG_MAIL_SEND = None
logger = logging.getLogger(__name__)


def _sender():
    email = (os.environ.get('MAIL_DEFAULT_SENDER')
             or os.environ.get('MAIL_USERNAME')
             or os.environ.get('BREVO_SENDER')
             or 'noreply@bestdataofferzone.shop')
    if isinstance(email, tuple):
        name, email = email[0], email[1]
    else:
        name = os.environ.get('MAIL_SENDER_NAME', 'Best Data Offer Zone')
    return name, email


def send_email(to, subject, html):
    """
    Send HTML email. Returns (ok: bool, message: str).
    """
    if isinstance(to, str):
        recipients = [to]
    else:
        recipients = list(to)
    recipients = [r for r in recipients if r]
    if not recipients:
        return False, 'No recipient'

    transport = os.environ.get('MAIL_TRANSPORT', 'https').strip().lower()
    if transport not in ('https', 'smtp'):
        return False, 'MAIL_TRANSPORT must be https or smtp.'
    err = None
    if transport == 'smtp':
        ok, err, safe_to_retry = _primary_smtp(recipients, subject, html)
        if ok:
            return True, 'sent via SMTP'
        if not safe_to_retry:
            logger.error('SMTP delivery outcome uncertain or partially accepted: %s', err)
            return False, err
        logger.warning('SMTP delivery failed before acceptance; trying HTTPS mail: %s', err)

    brevo = (os.environ.get('BREVO_API_KEY') or os.environ.get('MAIL_API_KEY') or '').strip()
    if brevo:
        ok, provider_error = _brevo(brevo, recipients, subject, html)
        if ok:
            return True, 'sent via Brevo'
        err = f'{err}; Brevo: {provider_error}' if err else provider_error
    resend = (os.environ.get('RESEND_API_KEY') or '').strip()
    if resend:
        ok, provider_error = _resend(resend, recipients, subject, html)
        if ok:
            return True, 'sent via Resend'
        err = f'{err}; Resend: {provider_error}' if err else provider_error
    if transport == 'https' and not _HTTPS_MAIL_INSTALLED:
        ok, smtp_err = _smtp(recipients, subject, html)
        if ok:
            return True, 'sent via SMTP'
        err = err or smtp_err
    return False, err or 'No mail API key set. Add BREVO_API_KEY to .env'


def _primary_smtp(recipients, subject, html):
    server = os.environ.get('MAIL_SERVER', '').strip()
    username = os.environ.get('MAIL_USERNAME', '').strip()
    password = os.environ.get('MAIL_PASSWORD', '')
    if not server or not username or not password:
        return False, 'SMTP server, username, and password are required.', True
    try:
        port = int(os.environ.get('MAIL_PORT', '465'))
    except ValueError:
        return False, 'MAIL_PORT must be a valid port number.', True
    if not 1 <= port <= 65535:
        return False, 'MAIL_PORT must be a valid port number.', True

    name, sender = _sender()
    message = EmailMessage()
    message['From'] = formataddr((name, sender))
    message['To'] = ', '.join(recipients)
    message['Subject'] = subject
    message.set_content(html, subtype='html')

    client = None
    try:
        client = smtplib.SMTP_SSL(server, port, timeout=20, context=ssl.create_default_context())
        client.login(username, password)
    except (OSError, smtplib.SMTPException) as exc:
        if client is not None:
            client.close()
        return False, f'SMTP connection or authentication failed: {exc}', True
    try:
        refused = client.send_message(message, from_addr=sender, to_addrs=recipients)
        if refused:
            return False, 'SMTP accepted only some recipients; review delivery before retrying.', False
        return True, 'sent via SMTP', True
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
        return False, f'SMTP rejected the message: {exc}', True
    except (OSError, smtplib.SMTPException) as exc:
        return False, f'SMTP delivery outcome is unknown: {exc}', False
    finally:
        client.close()


def _brevo(api_key, recipients, subject, html):
    name, sender = _sender()
    payload = {
        'sender': {'name': name, 'email': sender},
        'to': [{'email': r} for r in recipients],
        'subject': subject,
        'htmlContent': html,
    }
    return _post_json(
        'https://api.brevo.com/v3/smtp/email',
        payload,
        {'api-key': api_key, 'Content-Type': 'application/json', 'Accept': 'application/json'},
    )


def _resend(api_key, recipients, subject, html):
    name, sender = _sender()
    payload = {
        'from': '%s <%s>' % (name, sender),
        'to': recipients,
        'subject': subject,
        'html': html,
    }
    return _post_json(
        'https://api.resend.com/emails',
        payload,
        {'Authorization': 'Bearer ' + api_key, 'Content-Type': 'application/json'},
    )


def _post_json(url, payload, headers):
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if 200 <= resp.status < 300:
                return True, 'ok'
            return False, 'HTTP %s' % resp.status
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode('utf-8', 'replace')[:300]
        except Exception:
            detail = str(e)
        return False, 'HTTP %s: %s' % (e.code, detail)
    except Exception as e:
        return False, str(e)


def _smtp(recipients, subject, html):
    try:
        from flask_mail import Message
        from app import mail
        mail.send(Message(subject=subject, recipients=recipients, html=html))
        return True, 'ok'
    except Exception as e:
        return False, str(e)


def install_https_mail():
    """Route Flask-Mail messages through the configured delivery service."""
    global _HTTPS_MAIL_INSTALLED, _ORIG_MAIL_SEND
    from flask_mail import Mail
    if _HTTPS_MAIL_INSTALLED:
        return
    _ORIG_MAIL_SEND = Mail.send

    def _send(self, message, *args, **kwargs):
        html = getattr(message, 'html', None) or getattr(message, 'body', None) or ''
        ok, err = send_email(getattr(message, 'recipients', []) or [], message.subject or '', html)
        if not ok:
            print('Mail delivery failed: %s' % err)
            raise RuntimeError(err)

    Mail.send = _send
    _HTTPS_MAIL_INSTALLED = True
