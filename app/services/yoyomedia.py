"""
YoyoMedia SMM Panel API service.
API URL: https://yoyomedia.in/api/v2
Used for SMM services: Instagram followers/likes, YouTube views, TikTok likes, etc.

All requests are POST to the same endpoint with different 'action' values.
"""
import requests
import os

YOYOMEDIA_API_KEY = os.environ.get('YOYOMEDIA_API_KEY', '')
YOYOMEDIA_API_URL = 'https://yoyomedia.in/api/v2'


def _post(payload: dict) -> dict:
    """Send a POST request to the YoyoMedia API."""
    try:
        payload['key'] = YOYOMEDIA_API_KEY
        r = requests.post(YOYOMEDIA_API_URL, data=payload, timeout=30)
        return r.json()
    except requests.RequestException as e:
        return {'error': str(e)}


def get_services() -> dict:
    """
    Fetch all available services from YoyoMedia.
    Returns {'status': 'success', 'data': [...]} or {'status': 'error', 'message': '...'}
    Each service: {id, name, category, rate, min, max, type}
    """
    try:
        data = _post({'action': 'services'})
        if isinstance(data, list):
            return {'status': 'success', 'data': data}
        if 'error' in data:
            return {'status': 'error', 'message': data['error']}
        return {'status': 'error', 'message': 'Unexpected response'}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def place_order(service_id: str, quantity: int, link: str = '') -> dict:
    """
    Place a subscription order on YoyoMedia.
    service_id: YoyoMedia service ID
    quantity:   number of units (usually 1 for subscriptions)
    link:       target URL/account (required by some services)

    Returns {'status': 'success', 'order_id': '...'} or {'status': 'error', 'message': '...'}
    """
    payload = {
        'action':   'add',
        'service':  str(service_id),
        'quantity': str(quantity),
    }
    if link:
        payload['link'] = link

    data = _post(payload)

    if 'order' in data:
        return {'status': 'success', 'order_id': str(data['order'])}
    if 'error' in data:
        return {'status': 'error', 'message': data['error']}
    return {'status': 'error', 'message': 'Unexpected response from provider'}


def get_order_status(order_id: str) -> dict:
    """
    Check the status of a YoyoMedia order.
    Returns {'status': 'success', 'data': {status, charge, start_count, remains, currency}}
    """
    data = _post({'action': 'status', 'order': str(order_id)})

    if 'error' in data:
        return {'status': 'error', 'message': data['error']}

    # Normalize status to internal values
    raw = (data.get('status') or '').lower()
    status_map = {
        'pending':    'pending',
        'in progress': 'processing',
        'processing': 'processing',
        'completed':  'completed',
        'partial':    'completed',
        'canceled':   'failed',
        'cancelled':  'failed',
        'fail':       'failed',
        'failed':     'failed',
    }
    normalized = status_map.get(raw, 'pending')

    return {
        'status': 'success',
        'data': {
            'status':      normalized,
            'raw_status':  raw,
            'charge':      data.get('charge', '0'),
            'start_count': data.get('start_count', '0'),
            'remains':     data.get('remains', '0'),
            'currency':    data.get('currency', 'USD'),
        }
    }


def get_multiple_order_status(order_ids: list) -> dict:
    """
    Check status of multiple orders at once (comma-separated IDs).
    Returns {'status': 'success', 'data': {order_id: {...}, ...}}
    """
    data = _post({'action': 'status', 'orders': ','.join(str(i) for i in order_ids)})
    if 'error' in data:
        return {'status': 'error', 'message': data['error']}
    return {'status': 'success', 'data': data}


def get_balance() -> dict:
    """
    Get YoyoMedia account balance.
    Returns {'status': 'success', 'balance': float, 'currency': str}
    """
    data = _post({'action': 'balance'})
    if 'error' in data:
        return {'status': 'error', 'message': data['error']}
    if 'balance' in data:
        return {
            'status':   'success',
            'balance':  float(data['balance']),
            'currency': data.get('currency', 'USD'),
        }
    return {'status': 'error', 'message': 'Unexpected response'}
