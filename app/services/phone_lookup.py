"""Paystack Mobile Money name enquiry (Ghana). Fail-open. Cache + rate limit."""
import os
import time
import threading
import requests

PREFIX_TO_NET = {
    "024": "MTN", "025": "MTN", "053": "MTN", "054": "MTN", "055": "MTN", "059": "MTN",
    "020": "TEL", "050": "TEL",
    "026": "AT", "027": "AT", "056": "AT", "057": "AT",
}

BANK_FALLBACKS = {
    "MTN": ["MTN", "mtn"],
    "AT": ["ATL", "ATM", "atl"],
    "TEL": ["VOD", "VDF", "vod"],
}

CACHE_TTL = 30 * 60
RATE_LIMIT = 12
RATE_WINDOW = 60

_lock = threading.Lock()
_cache = {}
_hits = {}


def normalize_phone(raw: str) -> str:
    digits = "".join(c for c in (raw or "") if c.isdigit())
    if digits.startswith("233") and len(digits) >= 12:
        digits = "0" + digits[3:]
    if digits.startswith("2330") and len(digits) >= 13:
        digits = digits[3:]
    return digits[:10] if len(digits) > 10 else digits


def detect_network(phone: str):
    if len(phone) >= 3:
        return PREFIX_TO_NET.get(phone[:3])
    return None


def _rate_ok(ip: str) -> bool:
    now = time.time()
    with _lock:
        stamps = [t for t in _hits.get(ip, []) if now - t < RATE_WINDOW]
        if len(stamps) >= RATE_LIMIT:
            _hits[ip] = stamps
            return False
        stamps.append(now)
        _hits[ip] = stamps
        return True


def _cache_get(key: str):
    now = time.time()
    with _lock:
        item = _cache.get(key)
        if not item:
            return None
        expires, payload = item
        if expires < now:
            _cache.pop(key, None)
            return None
        return payload


def _cache_set(key: str, payload: dict):
    with _lock:
        _cache[key] = (time.time() + CACHE_TTL, payload)


def _try_resolve(secret, account_number, bank_code):
    r = requests.get(
        "https://api.paystack.co/bank/resolve",
        params={"account_number": account_number, "bank_code": bank_code},
        headers={"Authorization": "Bearer " + secret},
        timeout=8,
    )
    try:
        data = r.json()
    except Exception:
        return None, "paystack_http_%s" % r.status_code
    if data.get("status") and (data.get("data") or {}).get("account_name"):
        return str(data["data"]["account_name"]).strip(), None
    msg = data.get("message") or ("http_%s" % r.status_code)
    return None, str(msg)


def lookup_name(phone_raw: str, network_hint: str = "", ip: str = "") -> dict:
    phone = normalize_phone(phone_raw)
    if len(phone) != 10 or not phone.startswith("0"):
        return {"success": False, "message": "need_10_digit_local"}

    if ip and not _rate_ok(ip):
        return {"success": False, "message": "rate_limited"}

    hint = (network_hint or "").upper().strip()
    if hint in ("AIRTELTIGO", "TIGO", "ATL", "ATM"):
        hint = "AT"
    if hint in ("TELECEL", "VODAFONE", "VOD", "VDF"):
        hint = "TEL"
    if hint not in ("MTN", "AT", "TEL"):
        hint = detect_network(phone) or ""

    if not hint:
        return {"success": False, "message": "unknown_prefix"}

    cache_key = "%s:%s" % (phone, hint)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    secret = os.environ.get("PAYSTACK_SECRET_KEY", "").strip()
    if not secret:
        return {"success": False, "message": "missing_PAYSTACK_SECRET_KEY"}

    intl = "233" + phone[1:]
    last_err = None
    for code in BANK_FALLBACKS.get(hint, [hint]):
        for acct in (phone, intl):
            try:
                name, err = _try_resolve(secret, acct, code)
            except Exception as e:
                last_err = type(e).__name__
                continue
            if name:
                payload = {
                    "success": True,
                    "name": name,
                    "network": hint.lower(),
                    "source": "paystack",
                }
                _cache_set(cache_key, payload)
                return payload
            last_err = err

    return {"success": False, "message": last_err or "not_resolved"}