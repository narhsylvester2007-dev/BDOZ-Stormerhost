"""
Central SMS dispatcher.
Reads sms_provider_delivery / sms_provider_topup from SiteConfig
and routes to arkesel / wigal / mnotify. Falls back if the first provider fails.
"""


def _get_provider(config_key: str) -> str:
    try:
        from app.models import SiteConfig
        return (SiteConfig.get(config_key, 'arkesel') or 'arkesel').strip().lower()
    except Exception:
        return 'arkesel'


def _get_sender(provider: str):
    if provider == 'wigal':
        from app.services.wigal import send_sms as _send
    elif provider == 'mnotify':
        from app.services.mnotify import send_sms as _send
    else:
        from app.services.arkesel import send_sms as _send
    return _send


def _get_confirm_fn(provider: str):
    if provider == 'wigal':
        from app.services.wigal import send_order_confirmation as _send
    elif provider == 'mnotify':
        from app.services.mnotify import send_order_confirmation as _send
    else:
        from app.services.arkesel import send_order_confirmation as _send
    return _send


def send_sms(phone: str, message: str, config_key: str = 'sms_provider_delivery') -> dict:
    provider = _get_provider(config_key)
    result = _get_sender(provider)(phone, message)
    if result.get('status') == 'success':
        return result
    print('SMS via %s failed: %s' % (provider, result.get('message')))
    for fallback in ('wigal', 'arkesel', 'mnotify'):
        if fallback == provider:
            continue
        try:
            alt = _get_sender(fallback)(phone, message)
            if alt.get('status') == 'success':
                print('SMS sent via fallback %s' % fallback)
                return alt
            print('SMS fallback %s: %s' % (fallback, alt.get('message')))
        except Exception as e:
            print('SMS fallback %s error: %s' % (fallback, e))
    return result


def send_sms_by_provider(phone: str, message: str, provider: str) -> dict:
    sender = _get_sender(provider)
    return sender(phone, message)


def send_order_confirmation(phone: str, network: str, volume: str,
                            recipient: str, reference: str, agent_slug: str = '') -> dict:
    """Delivery SMS — configured provider, then fallbacks."""
    provider = _get_provider('sms_provider_delivery')
    result = _get_confirm_fn(provider)(phone, network, volume, recipient, reference, agent_slug)
    if result.get('status') == 'success':
        print('Delivery SMS sent via %s to %s ref=%s' % (provider, phone, reference))
        return result
    print('Delivery SMS via %s failed for %s: %s' % (provider, phone, result.get('message')))
    for fallback in ('wigal', 'arkesel', 'mnotify'):
        if fallback == provider:
            continue
        try:
            alt = _get_confirm_fn(fallback)(phone, network, volume, recipient, reference, agent_slug)
            if alt.get('status') == 'success':
                print('Delivery SMS sent via fallback %s to %s' % (fallback, phone))
                return alt
            print('Delivery SMS fallback %s: %s' % (fallback, alt.get('message')))
        except Exception as e:
            print('Delivery SMS fallback %s error: %s' % (fallback, e))
    return result


def send_topup_confirmation(phone: str, amount: float, new_balance: float,
                            reference: str) -> dict:
    message = (
        'GHS %.2f has been added to your BestDataOfferZone wallet. '
        'New balance: GHS %.2f. Ref: %s.' % (amount, new_balance, reference)
    )
    return send_sms(phone, message, 'sms_provider_topup')
