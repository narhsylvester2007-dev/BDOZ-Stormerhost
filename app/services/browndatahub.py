"""
BrownDataHub API service.
"""
import requests
import os
import re

BROWNDATAHUB_API_KEY  = os.environ.get('BROWNDATAHUB_API_KEY', '')
BROWNDATAHUB_BASE_URL = os.environ.get('BROWNDATAHUB_BASE_URL', 'https://browndatahub.com/api/v1').strip().rstrip('/')

if BROWNDATAHUB_BASE_URL and not BROWNDATAHUB_BASE_URL.startswith(('http://', 'https://')):
    BROWNDATAHUB_BASE_URL = 'https://' + BROWNDATAHUB_BASE_URL

BROWNDATAHUB_NETWORK_MAP = {
    'MTN': 'MTN',
    'AT':  'AT',
    'TEL': 'TELECEL',
}


def get_headers():
    return {
        'Authorization': f'Bearer {BROWNDATAHUB_API_KEY}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }


def get_bundles(network=None):
    try:
        if network:
            mapped = BROWNDATAHUB_NETWORK_MAP.get(network.upper(), network.upper())
            r = requests.get(
                f'{BROWNDATAHUB_BASE_URL}/plans/{mapped}',
                headers=get_headers(),
                timeout=15,
            )
        else:
            r = requests.get(
                f'{BROWNDATAHUB_BASE_URL}/networks',
                headers=get_headers(),
                timeout=15,
            )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') != 'success':
            return {'status': 'error', 'message': data.get('message', 'Failed')}

        payload = data.get('data', [])
        if network:
            if isinstance(payload, dict):
                plans = [p for p in payload.values() if isinstance(p, dict)]
            elif isinstance(payload, list):
                plans = [p for p in payload if isinstance(p, dict)]
            else:
                plans = []
            bundles = []
            for p in plans:
                if not p.get('is_active', True):
                    continue
                name = str(p.get('name') or p.get('volume') or p.get('data_size') or p.get('size') or '')
                price = p.get('price')
                try:
                    price = float(price)
                except (TypeError, ValueError):
                    price = 0.0
                bundles.append({
                    'plan_id': str(p.get('id', '')),
                    'plan_name': name,
                    'price': price,
                    'network': network.upper(),
                })
            print(f'[BrownDataHub] {network} ({mapped}): got {len(bundles)} bundles, payload_type={type(payload).__name__}')
            if not bundles:
                import json as _json
                try:
                    raw = _json.dumps(data)[:500]
                except Exception:
                    raw = str(data)[:500]
                print(f'[BrownDataHub] {network} ({mapped}): EMPTY — response={raw}')
            if not bundles and isinstance(payload, dict):
                alt = None
                for k in payload:
                    if isinstance(payload[k], (list, dict)):
                        alt = k
                        break
                if alt:
                    print(f'[BrownDataHub] {network} ({mapped}): trying alternative key "{alt}"')
                    plans = [p for p in (payload[alt].values() if isinstance(payload[alt], dict) else payload[alt]) if isinstance(p, dict)]
                    for p in plans:
                        if not p.get('is_active', True):
                            continue
                        name = str(p.get('name') or p.get('volume') or p.get('data_size') or p.get('size') or '')
                        price = p.get('price')
                        try:
                            price = float(price)
                        except (TypeError, ValueError):
                            price = 0.0
                        if not name or price <= 0:
                            continue
                        bundles.append({
                            'plan_id': str(p.get('id', '')),
                            'plan_name': name,
                            'price': price,
                            'network': network.upper(),
                        })
            return {'status': 'success', 'data': {'bundles': bundles}}

        if isinstance(payload, dict):
            networks = [{'id': k, 'network': v.get('network', k), 'plan_count': v.get('plan_count', 0)}
                        for k, v in payload.items() if isinstance(v, dict)]
        elif isinstance(payload, list):
            networks = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                networks.append({
                    'id': item.get('id'),
                    'network': item.get('network'),
                    'plan_count': item.get('plan_count', 0),
                })
        else:
            networks = []
        print(f'[BrownDataHub] networks endpoint: {networks}')
        return {'status': 'success', 'data': {'networks': networks}}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def resolve_plan_id(network, volume):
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
    plan_id = resolve_plan_id(network, volume)
    payload = {
        'plan_id': int(plan_id) if str(plan_id).isdigit() else plan_id,
        'number': customer_number,
    }
    if externalref:
        payload['reference'] = externalref
    try:
        r = requests.post(
            f'{BROWNDATAHUB_BASE_URL}/order',
            headers=get_headers(),
            json=payload,
            timeout=30,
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
            order_data = data.get('data', {})
            order_id = str(order_data.get('order_id') or order_data.get('reference') or '')
            return {
                'status': 1,
                'message': 'Order created',
                'order_id': order_id,
                'network': network,
                'volume': volume,
                'number': customer_number,
            }
        from app.services.provider import placement_response_uncertain
        return {'status': 0, 'message': data.get('message', 'Order failed'),
                'outcome_unknown': placement_response_uncertain(r.status_code, data)}
    except requests.RequestException as e:
        return {'status': 0, 'message': str(e), 'outcome_unknown': True}


def get_balance():
    try:
        r = requests.get(
            f'{BROWNDATAHUB_BASE_URL}/balance',
            headers=get_headers(),
            timeout=10,
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        print(f'[BrownDataHub] get_balance status_code={r.status_code} response={data}')
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') == 'success':
            balance = data.get('data', {}).get('balance', 0)
            if balance is None:
                balance = 0
            return {'status': 'success', 'data': {'balance': float(balance)}}
        return {'status': 'error', 'message': data.get('message', 'Failed')}
    except requests.RequestException as e:
        print(f'[BrownDataHub] get_balance error: {e}')
        return {'status': 'error', 'message': str(e)}


def get_order_status(order_id):
    try:
        r = requests.get(
            f'{BROWNDATAHUB_BASE_URL}/order/{order_id}',
            headers=get_headers(),
            timeout=15,
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}', '_raw': data}
        if data.get('status') == 'success':
            inner = data.get('data') or {}
            order_status = inner.get('status', '').lower()
            if order_status == 'delivered':
                order_status = 'completed'
            return {
                'status': 'success',
                'data': {
                    'status': order_status,
                    'order_id': inner.get('order_id') or inner.get('reference') or order_id,
                    'message': inner.get('api_response', ''),
                    '_raw': data,
                },
            }
        return {'status': 'error', 'message': data.get('message', 'Failed'), '_raw': data}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}
