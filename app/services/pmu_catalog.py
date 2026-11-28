"""API-tier bundle prices for PMU purchases."""
from app.models import BundlePrice
from app.services.commission import add_paystack_fee, get_admin_user, get_price


def get_pmu_bundle(network, volume):
    from app.routes.dashboard import NETWORKS, _is_network_disabled

    if network not in NETWORKS or _is_network_disabled(network):
        return None
    admin = get_admin_user()
    if not admin:
        return None
    price = get_price(admin.id, network, volume, 'api')
    cost = get_price(admin.id, network, volume, 'base')
    if price is None or cost is None or price <= 0 or cost <= 0 or price < cost:
        return None
    charge = add_paystack_fee(price)
    return {
        'network': network,
        'volume': volume,
        'price': price,
        'cost': cost,
        'fee': charge - price,
        'charge': charge,
    }


def list_pmu_bundles():
    from app.routes.dashboard import _numeric_sort_key

    admin = get_admin_user()
    if not admin:
        return []
    prices = BundlePrice.query.filter_by(
        owner_id=admin.id, price_type='api', is_active=True,
    ).order_by(BundlePrice.network, BundlePrice.volume).all()
    result = []
    for price in prices:
        bundle = get_pmu_bundle(price.network, price.volume)
        if bundle:
            result.append(bundle)
    result.sort(key=lambda bundle: (bundle['network'], _numeric_sort_key(bundle), bundle['volume']))
    return result
