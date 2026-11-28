"""
ElsBee Data API service.
NOTE: ElsBee API returns status='success' for successful API calls.
      Our internal transaction status uses 'completed' for delivered orders.
      These are different — do not confuse them.
"""
import requests
import os
import re

ELSBEE_API_KEY  = os.environ.get('ELSBEE_API_KEY', '')
ELSBEE_BASE_URL = 'https://elsbeedata.site'

NETWORK_MAP = {
    'MTN': 'MTN',
    'AT':  'AT',
    'TEL': 'TEL',
}

NETWORK_ALIASES = {
    'MTN': {'MTN', 'YELLO'},
    'AT':  {'AT', 'AIRTELTIGO', 'AIRTEL TIGO', 'AIRTEL-TIGO', 'TIGO', 'ATL'},
    'TEL': {'TEL', 'TELECEL', 'VODAFONE', 'VOD', 'VDF'},
}


def _network_matches(plan_network, wanted):
    raw = (plan_network or '').upper().replace(' ', '').replace('_', '').replace('-', '')
    aliases = NETWORK_ALIASES.get((wanted or '').upper(), {(wanted or '').upper()})
    names = {a.upper().replace(' ', '').replace('_', '').replace('-', '') for a in aliases}
    return raw in names


def get_headers():
    return {
        'X-API-KEY': os.environ.get('ELSBEE_API_KEY', '') or ELSBEE_API_KEY,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }


def get_bundles(network=None):
    """Fetch full bundle catalog from ElsBee (/api/v1/plans)."""
    try:
        r = requests.get(
            f'{ELSBEE_BASE_URL}/api/v1/plans',
            headers=get_headers(),
            timeout=15
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') != 'success':
            return {'status': 'error', 'message': data.get('message', 'Failed')}

        plans = data.get('data', [])

        if network:
            plans = [p for p in plans if _network_matches(p.get('network', ''), network)]

        bundles = []
        for p in plans:
            if not isinstance(p, dict):
                continue
            if not p.get('active', True):
                continue
            bundles.append({
                'plan_id':   str(p.get('id', '')),
                'plan_name': str(p.get('size', '')),
                'price':     float(p.get('price', 0)),
                'network':   str(p.get('network', '')),
            })

        return {'status': 'success', 'data': {'bundles': bundles}}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def resolve_plan_id(network, volume):
    """Resolve the ElsBee numeric plan ID for a given network + volume."""
    result = get_bundles(network)
    bundles = result.get('data', {}).get('bundles', [])
    if not bundles:
        return str(volume)

    volume_str = str(volume).strip()

    for b in bundles:
        if b.get('plan_name', '').strip() == volume_str:
            return b['plan_id']

    for b in bundles:
        if str(b.get('plan_id', '')).strip() == volume_str:
            return b['plan_id']

    numeric = re.sub(r'[^0-9.]', '', volume_str)
    for b in bundles:
        candidate = re.sub(r'[^0-9.]', '', b.get('plan_name', ''))
        if numeric and candidate == numeric:
            return b['plan_id']

    return volume_str


def place_order(network, volume, customer_number, externalref=''):
    """Place a data order via ElsBee API."""
    plan_id = resolve_plan_id(network, volume)
    payload = {
        'recipient_phone': customer_number,
        'data_plan_id':    plan_id,
    }
    if externalref:
        payload['external_reference'] = externalref

    try:
        r = requests.post(
            f'{ELSBEE_BASE_URL}/api/orders',
            json=payload,
            headers=get_headers(),
            timeout=30
        )
        if r.status_code >= 500:
            return {'status': 0, 'message': f'Provider HTTP {r.status_code}', 'outcome_unknown': True}
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 0, 'message': 'Invalid provider response', 'outcome_unknown': True}

        if data.get('success') or data.get('status') == 'success':
            order_id = str(
                data.get('order_id') or
                data.get('data', {}).get('order_id', '')
            )
            return {
                'status':   1,
                'message':  'Order created',
                'order_id': order_id,
                'network':  network,
                'volume':   volume,
                'number':   customer_number,
            }
        else:
            details = data.get('data')
            msg = data.get('message') or (details.get('message') if isinstance(details, dict) else None) or 'Order failed'
            from app.services.provider import placement_response_uncertain
            return {'status': 0, 'message': msg,
                    'outcome_unknown': placement_response_uncertain(r.status_code, data)}

    except requests.RequestException as e:
        return {'status': 0, 'message': str(e), 'outcome_unknown': True}


def get_balance():
    """Check ElsBee wallet balance."""
    try:
        r = requests.get(
            f'{ELSBEE_BASE_URL}/api/balance',
            headers=get_headers(),
            timeout=10
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('success') or data.get('status') == 'success':
            balance = data.get('balance', data.get('data', {}).get('balance', 0)) if isinstance(data.get('data'), dict) else data.get('balance', 0)
            return {'status': 'success', 'data': {'balance': float(balance)}}
        msg = data.get('message', 'Failed') if isinstance(data, dict) else str(data)
        return {'status': 'error', 'message': msg}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def get_order_status(order_id):
    """Check status of an order by order_id or external_reference."""
    try:
        if order_id and str(order_id).strip().isdigit():
            params = {'order_id': str(order_id).strip()}
        else:
            params = {'external_reference': str(order_id).strip()}

        r = requests.get(
            f'{ELSBEE_BASE_URL}/api/orders/status',
            headers=get_headers(),
            params=params,
            timeout=15
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}', '_raw': data}

        if data.get('success') or data.get('status') == 'success':
            inner = data.get('data') or {}
            if isinstance(inner, dict):
                order_status = inner.get('status', '')
            else:
                order_status = ''

            if not order_status:
                order_status = data.get('order_status', data.get('order', {}).get('status', ''))

            return {
                'status': 'success',
                'data': {
                    'status':   order_status,
                    'order_id': inner.get('id', inner.get('order_id', order_id)) if isinstance(inner, dict) else order_id,
                    'message':  data.get('message', ''),
                    '_raw':     data,
                }
            }

        return {'status': 'error', 'message': data.get('message', 'Failed'), '_raw': data}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}