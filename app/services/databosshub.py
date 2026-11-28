"""
DataBossHub Data API service.
"""
import requests
import os

DATABOSSHUB_API_KEY  = os.environ.get('DATABOSSHUB_API_KEY', '')
DATABOSSHUB_BASE_URL = 'https://databosshub.org/api/v1'

NETWORK_MAP = {
    'MTN': 'MTN',
    'AT':  'AT',
    'TEL': 'TEL',
}


def get_headers():
    return {
        'X-API-KEY': DATABOSSHUB_API_KEY,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'BestDataOfferZone/1.0',
    }


def get_bundles(network=None):
    """Fetch full bundle catalog from DataBossHub."""
    try:
        params = {}
        if network:
            mapped = NETWORK_MAP.get(network.upper(), network.upper())
            params['network'] = mapped

        r = requests.get(
            f'{DATABOSSHUB_BASE_URL}/bundles',
            headers=get_headers(),
            params=params,
            timeout=15
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') != 'success':
            msg = data.get('data', {})
            if isinstance(msg, dict):
                msg = msg.get('message', 'Failed')
            elif isinstance(msg, str):
                pass
            else:
                msg = 'Failed'
            return {'status': 'error', 'message': msg}

        plans = data.get('data', {})
        if isinstance(plans, dict):
            plans = plans.get('bundles', [])
        if not isinstance(plans, list):
            import json as _json
            print(f'[DataBossHub] get_bundles raw plans type={type(plans).__name__}: {_json.dumps(data)[:500]}')
            return {'status': 'error', 'message': 'Invalid data format'}
        bundles = []
        for p in plans:
            if not isinstance(p, dict):
                continue
            raw_name = str(p.get('plan_name', '')).strip()
            normalized_name = raw_name.replace(' ', '')
            bundles.append({
                'plan_id':   str(p.get('id', '')),
                'plan_name': normalized_name,
                'raw_plan_name': raw_name,
                'price':     float(p.get('price', 0)),
                'network':   str(p.get('network', '')),
            })
        return {'status': 'success', 'data': {'bundles': bundles}}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def place_order(network, volume, customer_number, externalref=''):
    """Place a data order via DataBossHub API."""
    payload = {
        'network': NETWORK_MAP.get(network.upper(), network.upper()),
        'data_plan': volume,
        'beneficiary': customer_number,
    }

    try:
        r = requests.post(
            f'{DATABOSSHUB_BASE_URL}/order',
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
        if data.get('status') == 'success':
            data_field = data.get('data', {})
            order_id = str(data_field.get('reference', '')) if isinstance(data_field, dict) else ''
            return {
                'status':   1,
                'message':  'Order created',
                'order_id': order_id,
                'network':  network,
                'volume':   volume,
                'number':   customer_number,
            }
        else:
            from app.services.provider import placement_response_uncertain
            msg = data.get('data', {})
            if isinstance(msg, dict):
                msg = msg.get('message') or data.get('message') or 'Order failed'
            elif isinstance(msg, str):
                pass
            else:
                msg = data.get('message') or 'Order failed'
            return {'status': 0, 'message': msg,
                    'outcome_unknown': placement_response_uncertain(r.status_code, data)}
    except requests.RequestException as e:
        return {'status': 0, 'message': str(e), 'outcome_unknown': True}


def get_balance():
    """Check DataBossHub wallet balance."""
    try:
        r = requests.get(
            f'{DATABOSSHUB_BASE_URL}/balance',
            headers=get_headers(),
            timeout=10
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') == 'success':
            balance = data.get('data', {}).get('balance', 0) if isinstance(data.get('data'), dict) else 0
            return {'status': 'success', 'data': {'balance': float(balance)}}
        msg = data.get('data', {})
        if isinstance(msg, dict):
            msg = msg.get('message', 'Failed')
        elif isinstance(msg, str):
            pass
        else:
            msg = 'Failed'
        return {'status': 'error', 'message': msg}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def get_order_status(order_id):
    """Check status of an order by reference."""
    try:
        params = {'reference': str(order_id).strip()}
        r = requests.get(
            f'{DATABOSSHUB_BASE_URL}/order-status',
            headers=get_headers(),
            params=params,
            timeout=15
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') == 'success':
            data_field = data.get('data', {})
            order_status = data_field.get('status', '') if isinstance(data_field, dict) else ''
            return {
                'status': 'success',
                'data': {
                    'status':   order_status,
                    'order_id': order_id,
                    'message':  data_field.get('message', '') if isinstance(data_field, dict) else '',
                    '_raw':     data,
                }
            }
        msg = data.get('data', {})
        if isinstance(msg, dict):
            msg = msg.get('message', 'Failed')
        elif isinstance(msg, str):
            pass
        else:
            msg = 'Failed'
        return {'status': 'error', 'message': msg, '_raw': data}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}
