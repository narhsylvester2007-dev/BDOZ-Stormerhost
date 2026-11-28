"""
Arkesel SMS service — sends order confirmation SMS to recipients.
Docs: https://sms.arkesel.com/
"""
import requests
import os

ARKESEL_API_KEY  = os.environ.get('ARKESEL_API_KEY', '')
ARKESEL_BASE_URL = 'https://sms.arkesel.com/api/v2/sms/send'
SENDER_ID        = os.environ.get('ARKESEL_SENDER_ID', 'BestData')  # max 11 chars


def send_sms(phone: str, message: str) -> dict:
    """
    Send an SMS via Arkesel.
    phone: recipient number e.g. '0241234567' or '233241234567'
    Returns {'status': 'success'} or {'status': 'error', 'message': '...'}
    """
    if not ARKESEL_API_KEY:
        return {'status': 'error', 'message': 'ARKESEL_API_KEY not configured'}

    # Normalize to international format
    p = str(phone).strip()
    if p.startswith('0') and len(p) == 10:
        p = '233' + p[1:]

    try:
        r = requests.post(
            ARKESEL_BASE_URL,
            json={
                'sender': SENDER_ID,
                'message': message,
                'recipients': [p],
            },
            headers={
                'api-key': ARKESEL_API_KEY,
                'Content-Type': 'application/json',
            },
            timeout=15
        )
        data = r.json()
        if data.get('status') == 'success':
            return {'status': 'success'}
        return {'status': 'error', 'message': data.get('message', 'Failed')}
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
    """Send order placed SMS (before delivery)."""
    message = (
        f'Order placed: {network} {volume} to {recipient}. '
        f'Ref: {reference}. Processing now - Best Data Offer Zone.'
    )
    return send_sms(phone, message)


def get_balance() -> dict:
    """
    Get SMS balance from Arkesel.
    Returns {'status': 'success', 'sms_balance': '1185', 'main_balance': 'GHS 20.99'}
    """
    if not ARKESEL_API_KEY:
        return {'status': 'error', 'message': 'ARKESEL_API_KEY not configured'}
    try:
        r = requests.get(
            'https://sms.arkesel.com/api/v2/clients/balance-details',
            headers={'api-key': ARKESEL_API_KEY, 'Content-Type': 'application/json'},
            timeout=10
        )
        data = r.json()
        if data.get('status') == 'success':
            return {
                'status': 'success',
                'sms_balance': data.get('data', {}).get('sms_balance', 'N/A'),
                'main_balance': data.get('data', {}).get('main_balance', 'N/A'),
            }
        return {'status': 'error', 'message': data.get('message', 'Failed')}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}
