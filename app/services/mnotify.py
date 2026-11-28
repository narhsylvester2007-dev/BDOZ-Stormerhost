"""
MNotify SMS service integration (quick API)
Docs: https://developer.mnotify.com/sms/quick
"""
import requests
import os

MNOTIFY_BASE_URL = 'https://api.mnotify.com/api/sms/quick'
MNOTIFY_API_KEY = os.environ.get('MNOTIFY_API_KEY', '')
SENDER_ID = os.environ.get('MNOTIFY_SENDER_ID', 'BestData')


def _normalize(phone: str) -> str:
    # MNotify quick API accepts local numbers (e.g. 0241234567) or international.
    return str(phone).strip()


def send_sms(phone: str, message: str) -> dict:
    """
    Send an SMS via MNotify quick API.
    Returns {'status': 'success'} or {'status': 'error', 'message': '...'}
    """
    if not MNOTIFY_API_KEY:
        return {'status': 'error', 'message': 'MNOTIFY_API_KEY not configured'}

    # Build recipient list (API supports multiple recipients)
    if isinstance(phone, (list, tuple)):
        recipients = [_normalize(x) for x in phone]
    else:
        recipients = [_normalize(phone)]

    payload = {
        'recipient': recipients,
        'sender': SENDER_ID,
        'message': message,
        'is_schedule': False,
        'schedule_date': '',
    }

    try:
        r = requests.post(
            MNOTIFY_BASE_URL,
            params={'key': MNOTIFY_API_KEY},
            json=payload,
            headers={'Content-Type': 'application/json'},
            timeout=15,
        )
        # Try to parse JSON, but many quick endpoints return plain text
        # If the endpoint rejects the HTTP method, try POST as a fallback
        data = r.json()

        # Success response per MNotify docs
        if data.get('status') == 'success' or str(data.get('code', '')).startswith('200'):
            return {'status': 'success', 'raw_response': {'status_code': r.status_code, 'json': data}}

        return {'status': 'error', 'message': data.get('message', str(data)), 'raw_response': {'status_code': r.status_code, 'json': data}}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def send_order_confirmation(phone: str, network: str, volume: str,
                            recipient: str, reference: str, agent_slug: str = '') -> dict:
    """Send data delivery confirmation SMS."""
    v = str(volume).strip()
    if v.replace('.', '').isdigit():
        v = v + 'GB'
    msg = (
        f'{network} {v} has been sent to {recipient}. '
        f'Ref: {reference}. Thank you for choosing BestDataOfferZone.'
    )
    if agent_slug:
        msg = (
            f'{network} {v} has been sent to {recipient}. '
            f'Ref: {reference}. Visit: https://bestdataofferzone.shop/{agent_slug} for more. '
            f'Thank you for choosing BestDataOfferZone.'
        )
    else:
        msg = (
            f'{network} {v} has been sent to {recipient}. '
            f'Ref: {reference}. Visit: https://bestdataofferzone.shop for more. '
            f'Thank you for choosing BestDataOfferZone.'
        )
    return send_sms(phone, msg)


def send_order_placed(phone: str, network: str, volume: str,
                      recipient: str, reference: str) -> dict:
    message = (
        f'Order placed: {network} {volume} to {recipient}. '
        f'Ref: {reference}. Processing now - BestDataOfferZone.'
    )
    return send_sms(phone, message)
