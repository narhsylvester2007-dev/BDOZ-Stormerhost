"""
Wigal FROG SMS service — sends order confirmation SMS to recipients.
Docs: https://frogdocs.wigal.com.gh/send_general.html
"""
import requests
import os
import secrets

WIGAL_BASE_URL = 'https://frogapi.wigal.com.gh/api/v3/sms/send'


def _creds():
    return (
        os.environ.get('WIGAL_API_KEY', ''),
        os.environ.get('WIGAL_USERNAME', ''),
        os.environ.get('WIGAL_SENDER_ID', 'BestData'),
    )


def send_sms(phone: str, message: str) -> dict:
    """
    Send an SMS via Wigal FROG API.
    phone: recipient number e.g. '0241234567' or '233241234567'
    Returns {'status': 'success'} or {'status': 'error', 'message': '...'}
    """
    WIGAL_API_KEY, WIGAL_USERNAME, SENDER_ID = _creds()
    if not WIGAL_API_KEY or not WIGAL_USERNAME:
        return {'status': 'error', 'message': 'WIGAL_API_KEY or WIGAL_USERNAME not configured'}

    # Normalize to local format (Wigal accepts 0XXXXXXXXX)
    p = str(phone).strip()
    if p.startswith('233') and len(p) == 12:
        p = '0' + p[3:]

    try:
        r = requests.post(
            WIGAL_BASE_URL,
            json={
                'senderid': SENDER_ID,
                'destinations': [
                    {
                        'destination': p,
                        'msgid': secrets.token_hex(6).upper()
                    }
                ],
                'message': message,
                'smstype': 'text'
            },
            headers={
                'API-KEY': WIGAL_API_KEY,
                'USERNAME': WIGAL_USERNAME,
                'Content-Type': 'application/json',
            },
            timeout=15
        )
        data = r.json()
        if str(data.get('status', '')).upper() in ('ACCEPTD', 'ACCEPTED', 'SUCCESS'):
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
        f'Ref: {reference}. Processing now - BestDataOfferZone.'
    )
    return send_sms(phone, message)


def get_balance() -> dict:
    """
    Get SMS balance from Wigal FROG API.
    Returns {'status': 'success', 'sms_balance': 82, 'cash_balance': 677.56}
    """
    WIGAL_API_KEY, WIGAL_USERNAME, _ = _creds()
    if not WIGAL_API_KEY or not WIGAL_USERNAME:
        return {'status': 'error', 'message': 'WIGAL_API_KEY or WIGAL_USERNAME not configured'}
    try:
        r = requests.get(
            'https://frogapi.wigal.com.gh/api/v3/balance',
            headers={
                'API-KEY': WIGAL_API_KEY,
                'USERNAME': WIGAL_USERNAME,
                'Content-Type': 'application/json',
            },
            timeout=10
        )
        print(f'Wigal balance raw response: {r.status_code} {r.text[:500]}')
        data = r.json()
        if str(data.get('status', '')).upper() in ('SUCCESS', 'OK'):
            d = data.get('data', {})
            # Try active bundle invoices for remaining SMS first
            sms_remaining = None
            for invoice in d.get('activebundleinvoices', []):
                for detail in invoice.get('details', []):
                    if detail.get('service') == 'SMS':
                        qty  = detail.get('quantity', 0)
                        used = detail.get('used', 0)
                        sms_remaining = qty - used
                        break
                if sms_remaining is not None:
                    break
            # Fall back to bundles summary
            if sms_remaining is None:
                sms_remaining = d.get('bundles', {}).get('SMS', 'N/A')
            return {
                'status': 'success',
                'sms_balance': sms_remaining,
                'cash_balance': d.get('cashbalance', 'N/A'),
            }
        return {'status': 'error', 'message': data.get('message', str(data))}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}
