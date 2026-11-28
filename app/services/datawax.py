import requests
import os

DATAWAX_API_KEY = os.environ.get('DATAWAX_API_KEY', '')
DATAWAX_BASE_URL = 'https://datawax.site/wp-json/api/v1'

NETWORK_MAP = {
    'MTN': 'MTN',
    'AT':  'AT',
    'TEL': 'TEL',
    'BIG': 'AT',  # BigTime uses AT code on DataWax
}

def _get_headers():
    return {
        'X-API-KEY': DATAWAX_API_KEY,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }

def place_order(network, volume, customer_number, externalref=''):
    """Place a data order via DataWax API."""
    mapped_network = NETWORK_MAP.get(network.upper(), network.upper())
    payload = {
        'network': mapped_network,
        'volume': str(volume),
        'customer_number': customer_number,
        'externalref': externalref
    }
    try:
        response = requests.post(
            f'{DATAWAX_BASE_URL}/place',
            json=payload,
            headers=_get_headers(),
            timeout=30
        )
        return response.json()
    except requests.RequestException as e:
        return {'status': 0, 'message': str(e)}

def get_bundles(network=None):
    """Fetch available bundles from DataWax."""
    params = {}
    if network:
        params['network'] = NETWORK_MAP.get(network.upper(), network.upper())
    try:
        r = requests.get(
            f'{DATAWAX_BASE_URL}/bundles',
            headers=_get_headers(),
            params=params,
            timeout=15
        )
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}

def get_balance():
    """Check DataWax wallet balance."""
    try:
        r = requests.get(
            f'{DATAWAX_BASE_URL}/balance',
            headers=_get_headers(),
            timeout=10
        )
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}

def get_order_status(reference):
    """Check status of an order by reference."""
    try:
        r = requests.get(
            f'{DATAWAX_BASE_URL}/order-status',
            headers=_get_headers(),
            params={'reference': reference},
            timeout=15
        )
        return r.json()
    except requests.RequestException as e:
        return {'status': 'error', 'message': str(e)}
