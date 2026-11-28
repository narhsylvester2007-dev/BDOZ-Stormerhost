"""HTTPS email (Brevo / Resend). StormerHost blocks outbound SMTP (Errno 111 / 101)."""
import os
import json
import urllib.request
import urllib.error

_HTTPS_MAIL_INSTALLED = False
_ORIG_MAIL_SEND = None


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
    Tries Brevo, then Resend. SMTP only if HTTPS mail is not installed
    (StormerHost refuses outbound SMTP).
    """
    if isinstance(to, str):
        recipients = [to]
    else:
        recipients = list(to)
    recipients = [r for r in recipients if r]
    if not recipients:
        return False, 'No recipient'

    err = None
    brevo = (os.environ.get('BREVO_API_KEY') or os.environ.get('MAIL_API_KEY') or '').strip()
    if brevo:
        ok, err = _brevo(brevo, recipients, subject, html)
        if ok:
            return True, 'sent via Brevo'
    resend = (os.environ.get('RESEND_API_KEY') or '').strip()
    if resend:
        ok, err = _resend(resend, recipients, subject, html)
        if ok:
            return True, 'sent via Resend'
    if not _HTTPS_MAIL_INSTALLED:
        ok, smtp_err = _smtp(recipients, subject, html)
        if ok:
            return True, 'sent via SMTP'
        err = err or smtp_err
    return False, err or 'No mail API key set. Add BREVO_API_KEY to .env'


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
    """Route every flask_mail.Mail.send() call through HTTPS (Brevo/Resend)."""
    global _HTTPS_MAIL_INSTALLED, _ORIG_MAIL_SEND
    from flask_mail import Mail
    if _HTTPS_MAIL_INSTALLED:
        return
    _ORIG_MAIL_SEND = Mail.send

    def _send(self, message, *args, **kwargs):
        html = getattr(message, 'html', None) or getattr(message, 'body', None) or ''
        ok, err = send_email(getattr(message, 'recipients', []) or [], message.subject or '', html)
        if not ok:
            print('HTTPS mail failed: %s' % err)
            raise RuntimeError(err)

    Mail.send = _send
    _HTTPS_MAIL_INSTALLED = True
