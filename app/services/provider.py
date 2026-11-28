from __future__ import annotations
"""
Provider router — routes data orders to the correct API based on
per-network admin settings stored in SiteConfig.

SiteConfig keys:
  provider_MTN = 'elsbee' | 'datamart' | 'databosshub' | 'browndatahub' | 'datasika'
  provider_AT  = same providers (default: elsbee)
  provider_TEL = same providers (default: elsbee)
"""

VALID_PROVIDERS = ('elsbee', 'datamart', 'databosshub', 'browndatahub', 'datasika')
NETWORKS = ('MTN', 'AT', 'TEL')


def placement_response_uncertain(http_status, data):
    """Distinguish an explicit rejection from an ambiguous placement response."""
    if http_status in (408, 409, 429) or http_status >= 500:
        return True
    if http_status >= 400:
        return False
    status = data.get('status')
    return status not in ('error', 'failed', 'failure', False, 0) and data.get('success') is not False


from datetime import datetime, timezone, timedelta


def _duplicate_order_exists(recipient: str, network: str, exclude_tx_id: int = None, lock: bool = False):
    """
    Return the most recent Transaction for the same recipient + network
    on today's UTC date whose status is active or on hold.

    Orders already awaiting_payment, completed, or failed do NOT block a new
    purchase — the number is free again after any terminal/finished state.

    If exclude_tx_id is given, that record is skipped so an update does not
    flag itself as a duplicate.

    Returns the conflicting Transaction or None.
    """
    from app.models import Transaction
    today   = datetime.now(timezone.utc).date()
    tomorrow = today + timedelta(days=1)

    query = Transaction.query.filter(
        Transaction.recipient == recipient,
        Transaction.network  == network,
        Transaction.status.in_(['pending', 'processing', 'on_hold']),
        Transaction.created_at >= today,
        Transaction.created_at <  tomorrow,
    )
    if exclude_tx_id:
        query = query.filter(Transaction.id != exclude_tx_id)
    if lock:
        query = query.with_for_update()

    return query.order_by(Transaction.id.desc()).first()


def get_provider_for_network(network):
    """Return the configured provider for a network ('elsbee' or 'datamart')."""
    from app.models import SiteConfig
    key = f'provider_{network.upper()}'
    provider = SiteConfig.get(key, 'elsbee').lower().strip()
    return provider if provider in VALID_PROVIDERS else 'elsbee'


def place_order(network, volume, customer_number, externalref=''):
    """
    Route a data order to the correct provider based on per-network admin setting.
    Returns same format as elsbee.place_order:
      {'status': 1, 'order_id': '...', ...}  on success
      {'status': 0, 'message': '...'}         on failure
    Also returns 'provider' key so caller can store which provider was used.
    """
    provider = get_provider_for_network(network)

    if provider == 'datamart':
        from app.services.datamart import place_order as dm_place_order
        result = dm_place_order(network, volume, customer_number, externalref)
    elif provider == 'databosshub':
        from app.services.databosshub import place_order as dbh_place_order
        result = dbh_place_order(network, volume, customer_number, externalref)
    elif provider == 'browndatahub':
        from app.services.browndatahub import place_order as bdh_place_order
        result = bdh_place_order(network, volume, customer_number, externalref)
    elif provider == 'datasika':
        from app.services.datasika import place_order as ds_place_order
        result = ds_place_order(network, volume, customer_number, externalref)
    else:
        from app.services.elsbee import place_order as eb_place_order
        result = eb_place_order(network, volume, customer_number, externalref)

    result['provider'] = provider
    return result


def get_order_status(order_id, provider='elsbee'):
    """Check order status using the correct provider."""
    if provider == 'datamart':
        from app.services.datamart import get_order_status_data
        return get_order_status_data(order_id)
    elif provider == 'databosshub':
        from app.services.databosshub import get_order_status as dbh_status
        return dbh_status(order_id)
    elif provider == 'browndatahub':
        from app.services.browndatahub import get_order_status as bdh_status
        return bdh_status(order_id)
    elif provider == 'datasika':
        from app.services.datasika import get_order_status as ds_status
        return ds_status(order_id)
    else:
        from app.services.elsbee import get_order_status as eb_status
        return eb_status(order_id)


def get_balance(provider='elsbee'):
    """Get wallet balance from the specified provider."""
    if provider == 'datamart':
        from app.services.datamart import get_balance_data
        return get_balance_data()
    elif provider == 'databosshub':
        from app.services.databosshub import get_balance as dbh_balance
        return dbh_balance()
    elif provider == 'browndatahub':
        from app.services.browndatahub import get_balance as bdh_balance
        return bdh_balance()
    elif provider == 'datasika':
        from app.services.datasika import get_balance as ds_balance
        return ds_balance()
    else:
        from app.services.elsbee import get_balance as eb_balance
        return eb_balance()


def get_bundles(network=None, provider='elsbee'):
    """Get available bundles from the specified provider."""
    if provider == 'datamart':
        from app.services.datamart import get_bundles as dm_bundles
        return dm_bundles(network)
    elif provider == 'databosshub':
        from app.services.databosshub import get_bundles as dbh_bundles
        return dbh_bundles(network)
    elif provider == 'browndatahub':
        from app.services.browndatahub import get_bundles as bdh_bundles
        return bdh_bundles(network)
    elif provider == 'datasika':
        from app.services.datasika import get_bundles as ds_bundles
        return ds_bundles(network)
    else:
        from app.services.elsbee import get_bundles as eb_bundles
        return eb_bundles(network)