"""Paystack Charge + Verify helpers (Ghana MoMo STK and card initialize)."""
import os
import re
import requests

PAYSTACK_BASE = 'https://api.paystack.co'

MOMO_PROVIDER = {
    'MTN': 'mtn',
    'AT':  'tgo',
    'TEL': 'vod',
}

_GH_PREFIXES = {
    'MTN': {'054', '055', '059', '024', '025', '053'},
    'AT':  {'027', '057', '026', '056'},
    'TEL': {'020', '050', '030'},
}


def _secret():
    return os.environ.get('PAYSTACK_SECRET_KEY', '').strip()


def _headers():
    return {
        'Authorization': 'Bearer ' + _secret(),
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }


def normalize_local_phone(phone):
    digits = re.sub(r'\D', '', str(phone or ''))
    if digits.startswith('233') and len(digits) == 12:
        digits = '0' + digits[3:]
    return digits


def detect_momo_provider(phone):
    digits = normalize_local_phone(phone)
    if len(digits) == 10 and digits.startswith('0'):
        prefix = digits[:3]
        for net, prefixes in _GH_PREFIXES.items():
            if prefix in prefixes:
                return MOMO_PROVIDER[net]
    return None


def charge_mobile_money(email, amount_pesewas, reference, phone, provider=None):
    """POST /charge — USSD STK push. amount_pesewas is integer pesewas."""
    phone = normalize_local_phone(phone)
    provider = (provider or detect_momo_provider(phone) or 'mtn').lower()
    if provider in ('telecel', 'vodafone', 'tel'):
        provider = 'vod'
    if provider in ('airteltigo', 'at', 'atl'):
        provider = 'tgo'
    payload = {
        'email': email,
        'amount': str(int(amount_pesewas)),
        'currency': 'GHS',
        'reference': reference,
        'mobile_money': {
            'phone': phone,
            'provider': provider,
        },
    }
    r = requests.post(
        PAYSTACK_BASE + '/charge',
        headers=_headers(),
        json=payload,
        timeout=25,
    )
    try:
        data = r.json()
    except Exception:
        data = {'status': False, 'message': r.text[:200]}
    data['_http'] = r.status_code
    return data


def submit_mobile_money_otp(reference, otp):
    """Submit the verification code Paystack requests for a MoMo charge."""
    r = requests.post(
        PAYSTACK_BASE + '/charge/submit_otp',
        headers=_headers(),
        json={'reference': reference, 'otp': otp},
        timeout=20,
        allow_redirects=False,
    )
    try:
        data = r.json()
    except ValueError:
        data = {'status': False, 'message': r.text[:200]}
    if not isinstance(data, dict):
        data = {'status': False, 'message': 'Invalid Paystack response'}
    data['_http'] = r.status_code
    return data


def initialize_card(email, amount_pesewas, reference, callback_url=None):
    payload = {
        'email': email,
        'amount': str(int(amount_pesewas)),
        'currency': 'GHS',
        'reference': reference,
        'channels': ['card'],
    }
    if callback_url:
        payload['callback_url'] = callback_url
    r = requests.post(
        PAYSTACK_BASE + '/transaction/initialize',
        headers=_headers(),
        json=payload,
        timeout=20,
    )
    try:
        data = r.json()
    except Exception:
        data = {'status': False, 'message': r.text[:200]}
    return data


def verify_transaction(reference, timeout=5):
    r = requests.get(
        PAYSTACK_BASE + '/transaction/verify/' + str(reference),
        headers=_headers(),
        timeout=timeout,
    )
    try:
        return r.json()
    except Exception:
        return {'status': False, 'message': r.text[:200]}
