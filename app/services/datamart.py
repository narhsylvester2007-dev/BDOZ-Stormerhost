import requests
import os
import re

DATAMART_API_KEY      = os.environ.get('DATAMART_API_KEY', '')
DATAMART_BASE_URL     = 'https://api.datamartgh.shop/api/developer'
DATAMART_CHECKER_URL  = 'https://api.datamartgh.shop/api/checkers'

# Network map: internal → DataMart
DATAMART_NETWORK_MAP = {
    'MTN': 'YELLO',
    'AT':  'AT_PREMIUM',
    'TEL': 'TELECEL',
}

# Reverse map: DataMart → internal
DATAMART_NETWORK_REVERSE = {v: k for k, v in DATAMART_NETWORK_MAP.items()}


def get_headers():
    return {
        'Content-Type': 'application/json',
        'X-API-Key': DATAMART_API_KEY,
        'x-api-key': DATAMART_API_KEY,  # include both cases for safety
    }


def get_checker_headers():
    return {
        'Content-Type': 'application/json',
        'x-api-key': DATAMART_API_KEY,
    }


# ── Data Bundle Functions ─────────────────────────────────────────────────────

def get_bundles(network=None):
    """Fetch available data packages from DataMart."""
    try:
        params = {}
        if network:
            dm_network = DATAMART_NETWORK_MAP.get(network.upper(), network.upper())
            params['network'] = dm_network

        r = requests.get(
            f'{DATAMART_BASE_URL}/data-packages',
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
            return {'status': 'error', 'message': data.get('message', 'Failed')}

        raw = data.get('data', {})
        bundles = []

        # DataMart returns data as:
        # - dict {network: [plans]} when no network filter
        # - list [plans] when filtered by network
        if isinstance(raw, list):
            # Filtered by network — raw is a list of plans
            dm_network = DATAMART_NETWORK_MAP.get(network.upper(), network.upper()) if network else 'UNKNOWN'
            internal_net = DATAMART_NETWORK_REVERSE.get(dm_network, network or dm_network)
            for p in raw:
                capacity = p.get('capacity', 0)
                bundles.append({
                    'plan_id':   str(capacity),
                    'plan_name': f'{capacity}GB',
                    'price':     float(p.get('price', 0)),
                    'network':   internal_net,
                })
        elif isinstance(raw, dict):
            # No filter — raw is {network: [plans]}
            for dm_net, plans in raw.items():
                internal_net = DATAMART_NETWORK_REVERSE.get(dm_net, dm_net)
                if network and internal_net.upper() != network.upper():
                    continue
                for p in plans:
                    capacity = p.get('capacity', 0)
                    bundles.append({
                        'plan_id':   str(capacity),
                        'plan_name': f'{capacity}GB',
                        'price':     float(p.get('price', 0)),
                        'network':   internal_net,
                    })

        return {'status': 'success', 'data': {'bundles': bundles}}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def _resolve_capacity(volume):
    """Convert volume string like '1GB', '2GB' to numeric capacity string."""
    numeric = re.sub(r'[^0-9.]', '', str(volume).strip())
    return numeric if numeric else str(volume)


def place_order(network, volume, customer_number, externalref=''):
    """Place a data order via DataMart API."""
    dm_network = DATAMART_NETWORK_MAP.get(network.upper(), network.upper())
    capacity   = _resolve_capacity(volume)

    payload = {
        'phoneNumber': customer_number,
        'network':     dm_network,
        'capacity':    capacity,
        'gateway':     'wallet',
    }
    if externalref:
        payload['ref'] = externalref

    try:
        r = requests.post(
            f'{DATAMART_BASE_URL}/purchase',
            json=payload,
            headers=get_headers(),
            timeout=30
        )
        if r.status_code >= 500:
            return {'status': 0, 'message': f'Provider HTTP {r.status_code}', 'outcome_unknown': True}
        try:
            data = r.json()
        except ValueError:
            return {'status': 0, 'message': 'Invalid provider response', 'outcome_unknown': True}
        if not isinstance(data, dict):
            return {'status': 0, 'message': 'Invalid provider response', 'outcome_unknown': True}

        if data.get('status') == 'success':
            order_data = data.get('data', {})
            # Try all possible DataMart order ID fields — prefer orderReference
            order_ref = (
                order_data.get('orderReference') or
                order_data.get('reference') or
                order_data.get('trackId') or
                order_data.get('purchaseId') or
                order_data.get('transactionReference') or
                str(order_data.get('id', '')) or
                order_data.get('ref') or
                externalref
            )
            print(f'DataMart place_order response data: {order_data}')  # debug
            print(f'DataMart resolved order_ref: {order_ref}')  # debug
            return {
                'status':   1,
                'message':  'Order created',
                'order_id': order_ref,
                'network':  network,
                'volume':   volume,
                'number':   customer_number,
            }
        else:
            msg = data.get('message', 'Order failed')
            from app.services.provider import placement_response_uncertain
            return {'status': 0, 'message': msg,
                    'outcome_unknown': placement_response_uncertain(r.status_code, data)}

    except requests.RequestException as e:
        return {'status': 0, 'message': str(e), 'outcome_unknown': True}


def get_order_status_data(order_id):
    """Check status of a data order by orderReference or external ref."""
    try:
        r = requests.get(
            f'{DATAMART_BASE_URL}/order-status/{order_id}',
            headers=get_headers(),
            timeout=15
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') == 'success':
            inner        = data.get('data', {})
            order_status = inner.get('orderStatus', inner.get('status', ''))

            # Normalize DataMart status to internal status
            status_map = {
                'pending':         'pending',
                'waiting':         'pending',
                'processing':      'processing',
                'duplicate_hold':  'processing',
                'completed':       'completed',
                'delivered':       'completed',
                'success':         'completed',
                'successful':      'completed',
                'failed':          'failed',
                'refunded':        'failed',
                'cancelled':       'failed',
            }
            normalized = status_map.get(order_status.lower(), '')
            if not normalized:
                print(f'DataMart unknown status: "{order_status}" for order {order_id} — raw: {data}')
                normalized = 'pending'

            return {
                'status': 'success',
                'data': {
                    'status':   normalized,
                    'order_id': (inner.get('reference') or
                                 inner.get('orderReference') or
                                 inner.get('trackId') or
                                 str(inner.get('orderId', '')) or
                                 order_id),
                    'message':  inner.get('message', ''),
                    '_raw':     data,
                }
            }

        msg = data.get('message', 'Failed') if isinstance(data, dict) else str(data)
        return {'status': 'error', 'message': msg, '_raw': data}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def get_balance_data():
    """Check DataMart wallet balance for data bundles."""
    try:
        r = requests.get(
            f'{DATAMART_BASE_URL}/balance',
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
        msg = data.get('message', 'Failed') if isinstance(data, dict) else str(data)
        return {'status': 'error', 'message': msg}
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


# ── Result Checker Functions (unchanged) ─────────────────────────────────────

def get_products():
    """Get available result checker products with stock info."""
    try:
        r = requests.get(f'{DATAMART_CHECKER_URL}/products', headers=get_checker_headers(), timeout=15)
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def purchase_checker(checker_type, phone_number, ref, skip_sms=False, webhook_url=None):
    """Purchase a WAEC or BECE result checker."""
    # DataMart accepts local format (0XXXXXXXXX) directly
    phone = str(phone_number).strip()
    payload = {
        'checkerType': checker_type,
        'phoneNumber': phone,
        'ref': ref,
        'skipSms': skip_sms
    }
    if webhook_url:
        payload['webhookUrl'] = webhook_url
    try:
        r = requests.post(f'{DATAMART_CHECKER_URL}/purchase',
                          json=payload, headers=get_checker_headers(), timeout=30)
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def get_order_status(reference):
    """Check status of a checker purchase by reference."""
    try:
        r = requests.get(f'{DATAMART_CHECKER_URL}/order-status/{reference}',
                         headers=get_checker_headers(), timeout=15)
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def get_balance():
    """Check DataMart checker wallet balance."""
    try:
        r = requests.get(f'{DATAMART_CHECKER_URL}/balance', headers=get_checker_headers(), timeout=10)
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


# ── DataMart Withdrawal API ───────────────────────────────────────────────────
DATAMART_WITHDRAWAL_URL = 'https://api.datamartgh.shop/api/developer/v1/withdrawals'
DATAMART_SIGNING_SECRET = os.environ.get('DATAMART_SIGNING_SECRET', '')


def _withdrawal_signature(body_str: str, method: str, path: str) -> tuple:
    """Generate HMAC-SHA256 signature for DataMart withdrawal requests."""
    import hmac as _hmac, hashlib, time
    timestamp = str(int(time.time() * 1000))
    payload   = f"{timestamp}.{method}.{path}.{body_str}"
    signature = _hmac.new(
        DATAMART_SIGNING_SECRET.encode(),
        payload.encode(),
        hashlib.sha256
    ).hexdigest()
    return timestamp, signature


def send_withdrawal(amount: float, phone_number: str, network: str,
                    client_ref: str, recipient_name: str = '') -> dict:
    """
    Send a MoMo payout via DataMart Withdrawal API.
    Requires DATAMART_SIGNING_SECRET to be set.
    network: MTN | TELECEL | AIRTELTIGO
    Returns {'status': 'success', 'data': {...}} or {'status': 'error', 'message': '...'}
    """
    import json, uuid
    if not DATAMART_SIGNING_SECRET:
        return {'status': 'error', 'message': 'DATAMART_SIGNING_SECRET not configured'}

    # Normalize network name
    network_map = {
        'MTN': 'MTN', 'AT': 'AIRTELTIGO', 'TEL': 'TELECEL',
        'TELECEL': 'TELECEL', 'AIRTELTIGO': 'AIRTELTIGO',
    }
    dm_network = network_map.get(network.upper(), network.upper())

    body = {
        'amount':        float(amount),
        'phoneNumber':   str(phone_number).strip(),
        'network':       dm_network,
        'clientRef':     client_ref,
    }
    if recipient_name:
        body['recipientName'] = recipient_name

    path     = '/api/developer/v1/withdrawals'
    body_str = json.dumps(body, separators=(',', ':'))
    ts, sig  = _withdrawal_signature(body_str, 'POST', path)
    idem_key = str(uuid.uuid4())

    try:
        r = requests.post(
            DATAMART_WITHDRAWAL_URL,
            data=body_str,
            headers={
                'Content-Type':       'application/json',
                'X-API-Key':          DATAMART_API_KEY,
                'X-Idempotency-Key':  idem_key,
                'X-Signature':        sig,
                'X-Timestamp':        ts,
            },
            timeout=30
        )
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def get_withdrawal_status(reference: str) -> dict:
    """Check status of a DataMart withdrawal by reference."""
    try:
        r = requests.get(
            f'{DATAMART_WITHDRAWAL_URL}/{reference}',
            headers={'X-API-Key': DATAMART_API_KEY},
            timeout=15
        )
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}


def verify_number(phone_number: str) -> dict:
    """Verify whether a phone number can be served on the delivery network."""
    try:
        r = requests.post(
            f'{DATAMART_BASE_URL}/verify-number',
            headers=get_headers(),
            json={'phoneNumber': str(phone_number).strip()},
            timeout=30
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': 'Invalid response from verification service'}
        if data.get('status') == 'success':
            inner = data.get('data', {})
            return {
                'status': 'success',
                'data': {
                    'phoneNumber': inner.get('phoneNumber', phone_number),
                    'network': inner.get('network', ''),
                    'servable': inner.get('servable', False),
                    'recommendation': inner.get('recommendation', ''),
                    'message': inner.get('message', ''),
                    'cached': inner.get('cached', False),
                }
            }
        return {'status': 'error', 'message': data.get('message', 'Verification failed')}
    except requests.Timeout:
        return {'status': 'error', 'message': 'Verification service timed out. Please try again later.'}
    except requests.ConnectionError:
        return {'status': 'error', 'message': 'Verification service is temporarily unavailable. Please try again later.'}
    except Exception:
        return {'status': 'error', 'message': 'Verification service is temporarily unavailable. Please try again later.'}


def verify_number_bulk(numbers: list) -> dict:
    """Verify up to 100 phone numbers in one request."""
    try:
        payload = {'numbers': numbers}
        r = requests.post(
            f'{DATAMART_BASE_URL}/verify-number/bulk',
            headers=get_headers(),
            json=payload,
            timeout=30
        )
        try:
            data = r.json()
        except Exception:
            data = r.text
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        return data
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}
