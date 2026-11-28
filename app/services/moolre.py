"""Moolre payment helpers used by the site checkout and wallet top-up flows."""
import os
import re
import requests

# Support both older env names (MOOLRE_USERNAME / MOOLRE_PRIVATE_API_KEY) and the
# newer Moolre contract names used by the integration sample.
MOOLRE_API_USER = os.environ.get('MOOLRE_API_USER', os.environ.get('MOOLRE_USERNAME', ''))
MOOLRE_API_KEY = os.environ.get('MOOLRE_API_KEY', os.environ.get('MOOLRE_PRIVATE_API_KEY', ''))
MOOLRE_API_PUBKEY = os.environ.get('MOOLRE_API_PUBKEY', os.environ.get('MOOLRE_PUBLIC_API_KEY', ''))
MOOLRE_ACCOUNT_NUMBER = os.environ.get('MOOLRE_ACCOUNT_NUMBER', '')
MOOLRE_MODE = os.environ.get('MOOLRE_MODE', 'live').lower()
MOOLRE_BASE_URL = os.environ.get('MOOLRE_BASE_URL', 'https://sandbox.moolre.com' if MOOLRE_MODE == 'sandbox' else 'https://api.moolre.com')


def _sanitize_reference(value):
    cleaned = re.sub(r'[^A-Za-z0-9-]', '-', str(value or '')).strip('-')
    return cleaned[:40] or 'ORDER'


def _normalize_amount(amount):
    try:
        return f"{float(amount):.2f}"
    except Exception:
        return str(amount)


def get_headers(use_private_key=False):
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'X-API-USER': MOOLRE_API_USER,
    }
    if use_private_key:
        headers['X-API-KEY'] = MOOLRE_API_KEY
    else:
        headers['X-API-PUBKEY'] = MOOLRE_API_PUBKEY
    return headers


def _normalize_response(response):
    try:
        return response.json()
    except Exception:
        return response.text


def _extract_payment_url(payload):
    if isinstance(payload, dict):
        for key in ('payment_url', 'paymentLink', 'link', 'url', 'redirect', 'callback'):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
        nested = payload.get('data')
        if isinstance(nested, dict):
            return _extract_payment_url(nested)
    return ''


def initiate_payment(payer, amount='1.00', currency='GHS', externalref='ORDER-1001', reference='Test transaction'):
    payload = {
        'type': 1,
        'channel': '1',
        'currency': currency,
        'payer': payer,
        'amount': amount,
        'externalref': externalref,
        'otpcode': '',
        'reference': reference,
        'sessionid': '',
        'accountnumber': MOOLRE_ACCOUNT_NUMBER,
    }
    response = requests.post(
        f'{MOOLRE_BASE_URL}/open/transact/payment',
        json=payload,
        headers=get_headers(use_private_key=True),
        timeout=30,
    )
    return _normalize_response(response), response.status_code


def create_payment_id(phone, name='', currency='GHS', externalref='ORDER-1001'):
    payload = {
        'type': 2,
        'phone': phone,
        'name': name,
        'currency': currency,
        'externalref': externalref,
        'accountnumber': MOOLRE_ACCOUNT_NUMBER,
    }
    response = requests.post(
        f'{MOOLRE_BASE_URL}/open/account/create',
        json=payload,
        headers=get_headers(use_private_key=False),
        timeout=30,
    )
    return _normalize_response(response), response.status_code


def create_bank_account_number(currency='GHS', amount=0.5, firstname='Kofi', lastname='Adeniyi2', phone='+233267606822', email='zagey@moolre.com', uref='uref001'):
    payload = {
        'type': 9,
        'currency': currency,
        'amount': amount,
        'firstname': firstname,
        'lastname': lastname,
        'phone': phone,
        'email': email,
        'uref': uref,
        'accountnumber': MOOLRE_ACCOUNT_NUMBER,
    }
    response = requests.post(
        f'{MOOLRE_BASE_URL}/open/account/create',
        json=payload,
        headers=get_headers(use_private_key=False),
        timeout=30,
    )
    return _normalize_response(response), response.status_code


def create_payment_link(amount, reference, email, callback_url=None, metadata=None, payer=None, channel='13', currency='GHS'):
    """Create a Moolre payment initiation request for checkout/top-up flows."""
    if not MOOLRE_API_USER or not MOOLRE_API_PUBKEY or not MOOLRE_ACCOUNT_NUMBER:
        return {'status': 0, 'message': 'Moolre credentials are not configured'}
    try:
        sanitized_ref = _sanitize_reference(reference)
        normalized_amount = _normalize_amount(amount)
        payer_value = (payer or email or 'customer@example.com').strip() or 'customer@example.com'

        payload = {
            'type': 1,
            'channel': str(channel),
            'currency': currency,
            'amount': normalized_amount,
            'payer': payer_value,
            'externalref': sanitized_ref,
            'accountnumber': MOOLRE_ACCOUNT_NUMBER,
        }
        if callback_url:
            payload['callback'] = callback_url
            payload['redirect'] = callback_url
        if metadata:
            payload['metadata'] = metadata

        response = requests.post(
            f'{MOOLRE_BASE_URL}/open/transact/payment',
            json=payload,
            headers=get_headers(use_private_key=False),
            timeout=30,
        )
        data = _normalize_response(response)
        if not isinstance(data, dict):
            return {'status': 0, 'message': f'Invalid JSON response: {str(data)[:100]}' }
        if data.get('status') == 1 or data.get('status') == 'success':
            return {
                'status': 1,
                'message': data.get('message', 'Payment initiated'),
                'data': data.get('data', data),
                'payment_url': _extract_payment_url(data),
            }

        fallback_payload = {
            'type': 1,
            'amount': normalized_amount,
            'email': payer_value,
            'externalref': sanitized_ref,
            'callback': callback_url,
            'redirect': callback_url,
            'currency': currency,
            'accountnumber': MOOLRE_ACCOUNT_NUMBER,
        }
        fallback_response = requests.post(
            f'{MOOLRE_BASE_URL}/embed/link',
            json=fallback_payload,
            headers=get_headers(use_private_key=False),
            timeout=30,
        )
        fallback_data = _normalize_response(fallback_response)
        if not isinstance(fallback_data, dict):
            return {'status': 0, 'message': data.get('message', data.get('msg', 'Failed to create payment link'))}
        return {
            'status': 1 if fallback_data.get('status') == 1 or fallback_data.get('status') == 'success' else 0,
            'message': fallback_data.get('message', fallback_data.get('msg', 'Payment initiated')),
            'data': fallback_data.get('data', fallback_data),
            'payment_url': _extract_payment_url(fallback_data),
        }
    except requests.RequestException as exc:
        return {'status': 0, 'message': str(exc)}


def payment_status(externalref):
    payload = {
        'type': 1,
        'idtype': 'externalref',
        'id': externalref,
        'accountnumber': MOOLRE_ACCOUNT_NUMBER,
    }
    response = requests.post(
        f'{MOOLRE_BASE_URL}/open/transact/status',
        json=payload,
        headers=get_headers(use_private_key=False),
        timeout=30,
    )
    return _normalize_response(response), response.status_code


def verify_transaction(reference=None, externalref=None):
    """Verify a Moolre transaction by reference."""
    ref = externalref or reference
    try:
        response = requests.post(
            f'{MOOLRE_BASE_URL}/open/transact/status',
            json={
                'type': 1,
                'idtype': 'externalref',
                'id': ref,
                'accountnumber': MOOLRE_ACCOUNT_NUMBER,
            },
            headers=get_headers(use_private_key=False),
            timeout=30,
        )
        data = _normalize_response(response)
        if not isinstance(data, dict):
            return {'status': 0, 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') == 1 or data.get('status') == 'success':
            return {
                'status': 1,
                'message': data.get('message', 'Transaction verified'),
                'data': data.get('data', {}),
            }
        return {
            'status': 0,
            'message': data.get('message', data.get('msg', 'Failed to verify transaction')),
        }
    except requests.RequestException as exc:
        return {'status': 0, 'message': str(exc)}


def get_balance():
    """Check Moolre wallet balance."""
    try:
        response = requests.post(
            f'{MOOLRE_BASE_URL}/open/wallet-balance',
            headers=get_headers(use_private_key=False),
            timeout=30,
        )
        data = _normalize_response(response)
        if not isinstance(data, dict):
            return {'status': 'error', 'message': f'Invalid JSON response: {str(data)[:100]}'}
        if data.get('status') == 1 or data.get('status') == 'success':
            balance = data.get('data', {}).get('balance', 0)
            return {'status': 'success', 'data': {'balance': float(balance)}}
        return {'status': 'error', 'message': data.get('message', data.get('msg', 'Failed to get balance'))}
    except requests.RequestException as exc:
        return {'status': 'error', 'message': str(exc)}
