"""DataSika Developer API service for data bundle delivery."""
import logging
import os
import re
from decimal import Decimal, InvalidOperation

import requests

DATASIKA_API_KEY = os.environ.get('DATASIKA_API_KEY', '')
DATASIKA_BASE_URL = os.environ.get(
    'DATASIKA_BASE_URL',
    'https://nrsfvhztpzwkadwciizp.supabase.co/functions/v1',
).rstrip('/')

NETWORK_ALIASES = {
    'MTN': 'MTN',
    'AT': 'AT',
    'AIRTELTIGO': 'AT',
    'AIRTEL TIGO': 'AT',
    'TEL': 'TEL',
    'TELECEL': 'TEL',
}


def get_headers():
    return {
        'Authorization': f'Bearer {os.environ.get("DATASIKA_API_KEY", "") or DATASIKA_API_KEY}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }


def _request_json(method, endpoint, timeout=15, **kwargs):
    try:
        response = requests.request(
            method, f'{DATASIKA_BASE_URL}/{endpoint.lstrip("/")}',
            headers=get_headers(), timeout=timeout, **kwargs,
        )
    except requests.RequestException as exc:
        return None, {'status': 'error', 'message': str(exc)}
    try:
        data = response.json()
    except ValueError:
        return None, {'status': 'error', 'message': 'Invalid DataSika response'}
    if not isinstance(data, dict):
        return None, {'status': 'error', 'message': 'Invalid DataSika response'}
    if response.status_code >= 400:
        message = data.get('message') or data.get('error') or f'DataSika HTTP {response.status_code}'
        return None, {'status': 'error', 'message': str(message), 'http_status': response.status_code, 'response': data}
    return data, None


def _internal_network(network):
    return NETWORK_ALIASES.get(str(network or '').strip().upper(), '')


def _format_gb(value):
    try:
        size = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return ''
    if not size.is_finite() or size <= 0:
        return ''
    return f'{size.normalize():f}GB'


def get_bundles(network=None):
    """Fetch DataSika's catalog and return bundles in BDOZ's provider format."""
    data, error = _request_json('GET', 'api-catalog')
    if error:
        return error

    services = data.get('services')
    bundle_service = services.get('data_bundles') if isinstance(services, dict) else None
    if not isinstance(bundle_service, dict):
        return {'status': 'error', 'message': 'DataSika catalog has no data_bundles service'}
    if bundle_service.get('available') is False:
        return {'status': 'error', 'message': 'DataSika data bundles are unavailable'}

    wanted_network = _internal_network(network) if network else None
    unavailable = bundle_service.get('unavailable_networks', [])
    if wanted_network and isinstance(unavailable, list):
        unavailable_networks = {_internal_network(item) for item in unavailable}
        if wanted_network in unavailable_networks:
            return {'status': 'error', 'message': f'DataSika {wanted_network} bundles are unavailable'}

    items = bundle_service.get('items')
    if not isinstance(items, list):
        return {'status': 'error', 'message': 'Invalid DataSika bundle catalog'}

    bundles = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_network = _internal_network(item.get('network'))
        plan_name = _format_gb(item.get('bundle_gb'))
        product_id = str(item.get('product_id') or '').strip()
        try:
            price = Decimal(str(item.get('price')))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not item_network or not plan_name or not product_id or not price.is_finite() or price <= 0:
            continue
        if wanted_network and item_network != wanted_network:
            continue
        bundles.append({
            'plan_id': product_id,
            'product_id': product_id,
            'plan_name': plan_name,
            'price': float(price),
            'network': item_network,
        })
    return {'status': 'success', 'data': {'bundles': bundles}}


def place_order(network, volume, customer_number, externalref=''):
    """Place a DataSika order with the BDOZ reference as its idempotency key."""
    if not externalref:
        return {'status': 0, 'message': 'DataSika requires an idempotency key', 'outcome_unknown': False}

    requested_network = _internal_network(network)
    if not requested_network:
        return {'status': 0, 'message': f'Unsupported DataSika network: {network}', 'outcome_unknown': False}
    bundles_result = get_bundles(requested_network)
    if bundles_result.get('status') != 'success':
        return {'status': 0, 'message': bundles_result.get('message', 'Could not load DataSika catalog'),
                'outcome_unknown': False}

    try:
        requested_size = Decimal(re.sub(r'[^0-9.]', '', str(volume)))
    except (InvalidOperation, TypeError, ValueError):
        requested_size = Decimal('0')
    matches = [
        bundle for bundle in bundles_result['data']['bundles']
        if Decimal(re.sub(r'[^0-9.]', '', bundle['plan_name'])) == requested_size
    ]
    if len(matches) != 1:
        message = 'Bundle is not available in the DataSika catalog' if not matches else 'DataSika catalog has ambiguous bundle sizes'
        return {'status': 0, 'message': message, 'outcome_unknown': False}

    try:
        response = requests.post(
            f'{DATASIKA_BASE_URL}/api-buy-data',
            json={'product_id': matches[0]['product_id'], 'recipient': customer_number},
            headers={
                **get_headers(),
                'Idempotency-Key': str(externalref),
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        return {'status': 0, 'message': str(exc), 'outcome_unknown': True}

    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code >= 500 or response.status_code in (408, 409, 429):
        return {
            'status': 0,
            'message': f'DataSika HTTP {response.status_code}',
            'outcome_unknown': True,
        }
    if response.status_code >= 400:
        message = data.get('message') or data.get('error') if isinstance(data, dict) else None
        return {'status': 0, 'message': message or f'DataSika HTTP {response.status_code}',
                'outcome_unknown': False}
    if not isinstance(data, dict):
        return {'status': 0, 'message': 'Invalid DataSika order response', 'outcome_unknown': True}

    order_id = data.get('order_id')
    if not order_id:
        return {'status': 0, 'message': 'DataSika response did not include an order ID',
                'outcome_unknown': True}
    return {
        'status': 1,
        'message': 'Order created',
        'order_id': str(order_id),
        'network': requested_network,
        'volume': volume,
        'number': customer_number,
    }


def _normalize_status(status, terminal, held_for_review=False):
    normalized = str(status or '').strip().lower()
    if held_for_review:
        return 'on_hold'
    status_map = {
        'pending': 'pending',
        'processing': 'processing',
        'delivered': 'completed',
        'failed': 'failed',
        'refunded': 'refunded',
        'refund_processing': 'processing',
    }
    mapped = status_map.get(normalized)
    if mapped is None:
        return None
    if not terminal and mapped in ('completed', 'failed', 'refunded'):
        return 'processing'
    return mapped


def get_order_status(order_id):
    """Check a DataSika order and normalize it to BDOZ's internal statuses."""
    data, error = _request_json(
        'GET', 'api-order-status', params={'order_id': str(order_id).strip()},
    )
    if error:
        return error
    terminal = data.get('terminal')
    if not isinstance(terminal, bool):
        return {'status': 'error', 'message': 'DataSika status response has no terminal flag', '_raw': data}
    status = _normalize_status(
        data.get('status'), terminal, data.get('held_for_review') is True,
    )
    if status is None:
        logging.getLogger(__name__).warning(
            'Unrecognized DataSika status for order %s: %r', order_id, data.get('status'),
        )
        return {'status': 'error', 'message': f'Unrecognized DataSika status: {data.get("status")!r}', '_raw': data}
    return {
        'status': 'success',
        'data': {
            'status': status,
            'terminal': terminal,
            'order_id': str(data.get('order_id') or order_id),
            'message': data.get('message', ''),
            '_raw': data,
        },
    }


def get_balance():
    """Read the DataSika wallet balance."""
    data, error = _request_json('GET', 'api-wallet', timeout=10)
    if error:
        return error
    balance_data = data.get('data') if isinstance(data.get('data'), dict) else data
    balance = balance_data.get('balance')
    try:
        amount = float(balance)
    except (TypeError, ValueError):
        return {'status': 'error', 'message': 'DataSika wallet response has no valid balance'}
    return {'status': 'success', 'data': {'balance': amount}}
