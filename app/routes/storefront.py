import base64
import re
import hmac
import os
import secrets
import unicodedata
from binascii import Error as Base64DecodeError
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from types import SimpleNamespace
import warnings

from flask import Blueprint, Response, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from PIL import Image, UnidentifiedImageError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import db
from app.email_utils import normalize_email
from app.models import (
    AuditLog, BundlePrice, DeliveryStatusEvent, Notification, SiteConfig, Storefront, StorefrontAdvertisement,
    StorefrontAgent, StorefrontAgentPayoutRequest, StorefrontAgentPrice,
    StorefrontAgentTopup, StorefrontAgentWallet, StorefrontAgentWalletEntry,
    StorefrontAnnouncement, StorefrontApplication, StorefrontAuditEvent,
    StorefrontBundlePromoClaim, StorefrontBundlePromoCode,
    StorefrontBundle, StorefrontOrder, StorefrontOrderEmail, StorefrontPayoutLedger,
    StorefrontPayoutRequest, StorefrontRefundRequest,
    StorefrontPromoClaim, StorefrontPromoCode, StorefrontSupportTicket,
    StorefrontWallet, StorefrontWalletAdjustment,
    StorefrontWalletEntry, User, Wallet,
)


storefront_bp = Blueprint('storefront', __name__)

RESERVED_SUBDOMAINS = {
    'admin', 'api', 'app', 'assets', 'auth', 'dashboard', 'help', 'login',
    'mail', 'register', 'static', 'support', 'www',
}
SUBDOMAIN_PATTERN = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
DOMAIN_PATTERN = re.compile(r'^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')
COLOR_PATTERN = re.compile(r'^#[0-9a-fA-F]{6}$')
PRICE_FIELD_PATTERN = re.compile(r'^price_(\d+)$')
MAX_STOREFRONT_LOGO_BYTES = 5 * 1024 * 1024
MAX_FLYER_BYTES = 2 * 1024 * 1024
MAX_FLYER_PIXELS = 20_000_000
STOREFRONT_LOGO_SIGNATURES = (
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
    (b'\xff\xd8\xff', 'image/jpeg'),
)
RESERVED_AGENT_PATHS = {
    'dashboard', 'favicon.ico', 'login', 'logout', 'manifest.json', 'signup',
    'static',
}


def _flyer_image_mime(image):
    if not image or len(image) > MAX_FLYER_BYTES:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(image)) as candidate:
                mime = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}.get(candidate.format)
                if not mime or candidate.width * candidate.height > MAX_FLYER_PIXELS:
                    return None
                candidate.verify()
            with Image.open(BytesIO(image)) as candidate:
                candidate.load()
        return mime
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None


def _agent_csrf_key(shop):
    return f'storefront_agent_csrf_{shop.id}'


def _new_agent_csrf_token(shop):
    token = secrets.token_urlsafe(32)
    session[_agent_csrf_key(shop)] = token
    return token


def _owner_customer_purchase_url(shop):
    base_domain = current_app.config.get(
        'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
    ).strip().lower()
    host = (
        shop.custom_domain
        if shop.custom_domain and shop.custom_domain_status == 'verified'
        else f'{shop.subdomain}.{base_domain}'
    )
    return f'https://{host}/buy/owner'


def _storefront_payment_email(order):
    domain = current_app.config.get(
        'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
    ).strip().lower()
    return f'no-reply+{order.reference.lower()}@{domain}'


def _record_storefront_activity(storefront_id, actor_type, actor_id, action, details):
    db.session.add(StorefrontAuditEvent(
        storefront_id=storefront_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        details=(details or '')[:500] or None,
    ))


def _valid_agent_csrf(shop):
    data = request.get_json(silent=True) if request.is_json else None
    submitted = request.form.get('form_token', '') or str(
        (data or {}).get('form_token') or ''
    )
    expected = session.get(_agent_csrf_key(shop), '')
    return bool(submitted and expected and hmac.compare_digest(submitted, expected))


def _available_agent_path(display_name, storefront_id):
    normalized = unicodedata.normalize('NFKD', display_name)
    ascii_name = normalized.encode('ascii', 'ignore').decode('ascii').lower()
    base = re.sub(r'[^a-z0-9]+', '-', ascii_name).strip('-')[:40].strip('-') or 'agent'
    candidate = base
    suffix_number = 2
    while (
        candidate in RESERVED_AGENT_PATHS
        or StorefrontAgent.query.filter_by(
            storefront_id=storefront_id, path_slug=candidate
        ).first()
    ):
        suffix = f'-{suffix_number}'
        candidate = f'{base[:40 - len(suffix)].rstrip("-")}{suffix}'
        suffix_number += 1
    return candidate


def _render_agent_auth(shop, mode, status=200):
    return render_template(
        'public/storefront_agent_auth.html',
        storefront=shop,
        owner_purchase_url=_owner_customer_purchase_url(shop),
        mode=mode,
        form_token=_new_agent_csrf_token(shop),
    ), status


def _shop_agent_for_session(shop):
    if session.get('storefront_agent_storefront_id') != shop.id:
        return None
    agent_id = session.get('storefront_agent_id')
    agent = StorefrontAgent.query.filter_by(id=agent_id, storefront_id=shop.id).first()
    if not agent or agent.status in ('suspended', 'deleted'):
        session.pop('storefront_agent_id', None)
        session.pop('storefront_agent_storefront_id', None)
        return None
    return agent


def _shop_owner_for_session(shop):
    if session.get('storefront_owner_storefront_id') != shop.id:
        return None
    owner = User.query.filter_by(id=session.get('storefront_owner_id')).first()
    if (
        not owner or owner.id != shop.owner_id or owner.role != 'agent'
        or not owner.is_active or not owner.is_approved
    ):
        session.pop('storefront_owner_id', None)
        session.pop('storefront_owner_storefront_id', None)
        return None
    return owner


def _dashboard_delivery_summary(shop, agent=None):
    orders = StorefrontOrder.query.filter_by(storefront_id=shop.id)
    if agent is not None:
        orders = orders.filter_by(storefront_agent_id=agent.id)
    active = orders.filter(StorefrontOrder.status.in_(
        ('pending', 'processing', 'on_hold')
    )).order_by(StorefrontOrder.created_at.asc(), StorefrontOrder.id.asc()).first()
    completion_time = db.session.query(db.func.max(DeliveryStatusEvent.created_at)).filter(
        DeliveryStatusEvent.storefront_order_id == StorefrontOrder.id,
        DeliveryStatusEvent.status == 'completed',
    ).correlate(StorefrontOrder).scalar_subquery()
    completed = orders.filter_by(status='completed').order_by(
        completion_time.isnot(None).desc(), completion_time.desc(),
        StorefrontOrder.updated_at.desc(), StorefrontOrder.id.desc()
    ).first()
    event = None
    if completed:
        event = DeliveryStatusEvent.query.filter_by(
            storefront_order_id=completed.id, status='completed'
        ).order_by(DeliveryStatusEvent.created_at.desc(), DeliveryStatusEvent.id.desc()).first()

    def format_time(value):
        return value.strftime('%d %b %Y %H:%M UTC') if value else 'Unavailable'

    last_delivered = 'No completed delivery recorded.'
    last_duration = 'Unavailable'
    if completed:
        delivered_at = event.created_at if event else None
        last_delivered = (f'{completed.reference} — placed {format_time(completed.created_at)}, '
                          f'delivery recorded {format_time(delivered_at)}')
        if delivered_at and completed.created_at and delivered_at >= completed.created_at:
            seconds = int((delivered_at - completed.created_at).total_seconds())
            hours, seconds = divmod(seconds, 3600)
            minutes, seconds = divmod(seconds, 60)
            last_duration = f'{hours}h {minutes}m {seconds}s' if hours else f'{minutes}m {seconds}s'

    if active and active.status == 'on_hold':
        label = 'On hold'
        message = 'An order is on hold. Open its details for the latest recorded update.'
    elif active:
        label = 'In progress'
        message = 'An order is pending or being processed. Delivery times can vary.'
    else:
        label = 'No active orders'
        message = 'There are no pending or processing orders to track.'

    return {
        'label': label,
        'message': message,
        'last_duration': last_duration,
        'last_delivered': last_delivered,
        'checking': (f'{active.reference} — placed {format_time(active.created_at)}'
                     if active else 'No active order.'),
        'checking_reference': active.reference if active else None,
        'last_checked': format_time(datetime.utcnow()),
    }


def _review_agent_membership(shop, agent, decision, reason, approver_id):
    if decision == 'approve' and agent.status in ('pending', 'rejected'):
        agent.status = 'active'
        agent.review_reason = None
        agent.approved_by = approver_id
        agent.approved_at = datetime.utcnow()
    elif decision == 'reject' and agent.status == 'pending':
        if not reason or len(reason) > 500:
            return False
        agent.status = 'rejected'
        agent.review_reason = reason
        agent.approved_by = approver_id
        agent.approved_at = datetime.utcnow()
    else:
        return False
    _record_storefront_activity(
        shop.id,
        'owner' if approver_id == shop.owner_id else 'admin',
        approver_id,
        f'agent_membership_{decision}',
        f'{agent.display_name} ({agent.email}).',
    )
    db.session.commit()
    return True


def _bdoz_bundle_costs():
    admin = User.query.filter_by(role='admin').order_by(User.id).first()
    if not admin:
        return {}
    costs = {}
    prices = BundlePrice.query.filter_by(
        owner_id=admin.id, price_type='api', is_active=True
    ).order_by(BundlePrice.network, BundlePrice.volume).all()
    for price in prices:
        if SiteConfig.get(f'network_disabled_{price.network.upper()}', '0') == '1':
            continue
        costs.setdefault((price.network.upper(), price.volume), Decimal(str(price.price)))
    return costs


def _sort_bundle_rows(rows):
    def sort_key(row):
        match = re.search(r'[\d.]+', str(row['volume']))
        return row['network'], float(match.group()) if match else 0
    return sorted(rows, key=sort_key)


def _storefront_bundle_choices(shop):
    costs = _bdoz_bundle_costs()
    selected_bundles = {
        (bundle.network.upper(), bundle.volume): bundle
        for bundle in StorefrontBundle.query.filter_by(
            storefront_id=shop.id, is_active=True
        ).all()
    }
    return _sort_bundle_rows([
        {
            'network': network,
            'volume': volume,
            'cost': cost,
            'owner_margin': Decimal(str(selected_bundles[(network, volume)].owner_margin or 0))
                if (network, volume) in selected_bundles else Decimal('0.00'),
            'agent_price': _storefront_agent_price(
                selected_bundles[(network, volume)], cost
            ) if (network, volume) in selected_bundles else cost,
            'customer_price': (
                Decimal(str(selected_bundles[(network, volume)].customer_price))
                if (network, volume) in selected_bundles
                and selected_bundles[(network, volume)].customer_price is not None
                else (
                    _storefront_agent_price(selected_bundles[(network, volume)], cost)
                    if (network, volume) in selected_bundles else cost
                )
            ),
            'selected': (network, volume) in selected_bundles,
            'available': _storefront_network_available(shop, network),
            'available': _storefront_network_available(shop, network),
        }
        for (network, volume), cost in costs.items()
    ])


def _agent_bundle_prices(shop, agent):
    costs = _bdoz_bundle_costs()
    existing_prices = {
        (price.network.upper(), price.volume): price
        for price in StorefrontAgentPrice.query.filter_by(
            storefront_agent_id=agent.id, is_active=True
        ).all()
    }
    rows = []
    for bundle in StorefrontBundle.query.filter_by(
        storefront_id=shop.id, is_active=True
    ).all():
        key = (bundle.network.upper(), bundle.volume)
        if key not in costs:
            continue
        price_row = existing_prices.get(key)
        agent_price = _storefront_agent_price(bundle, costs[key])
        price = (
            Decimal(str(price_row.price)) if price_row
            else (
                Decimal(str(bundle.customer_price))
                if bundle.customer_price is not None else agent_price
            )
        )
        rows.append({
            'id': bundle.id,
            'network': bundle.network,
            'volume': bundle.volume,
            'cost': costs[key],
            'owner_margin': Decimal(str(bundle.owner_margin or 0)),
            'agent_price': agent_price,
            'price': price,
            'available': (_storefront_network_available(shop, bundle.network)
                          and agent_price >= costs[key] and price >= agent_price),
            'pricing_needs_review': agent_price < costs[key] or price < agent_price,
        })
    return _sort_bundle_rows(rows)


def _owner_bundle_prices(shop):
    costs = _bdoz_bundle_costs()
    rows = []
    for bundle in StorefrontBundle.query.filter_by(
        storefront_id=shop.id, is_active=True
    ).all():
        key = (bundle.network.upper(), bundle.volume)
        cost = costs.get(key)
        if cost is None:
            continue
        price = (
            Decimal(str(bundle.customer_price))
            if bundle.customer_price is not None
            else _storefront_agent_price(bundle, cost)
        )
        agent_price = _storefront_agent_price(bundle, cost)
        rows.append({
            'id': bundle.id,
            'network': bundle.network,
            'volume': bundle.volume,
            'cost': cost,
            'price': price,
            'charge_amount': price,
            'available': (_storefront_network_available(shop, bundle.network)
                          and agent_price >= cost and price >= agent_price),
            'pricing_needs_review': agent_price < cost or price < agent_price,
        })
    return _sort_bundle_rows(rows)


def _storefront_agent_price(bundle, cost):
    if bundle.agent_price is not None:
        return Decimal(str(bundle.agent_price))
    return Decimal(str(cost)) + Decimal(str(bundle.owner_margin or 0))


def _storefront_network_available(shop, network):
    attribute = {
        'MTN': 'mtn_available',
        'AT': 'at_available',
        'TEL': 'tel_available',
    }.get(network.upper())
    return bool(getattr(shop, attribute)) if attribute else False


def _record_storefront_delivery_event(order, status, source, message=None):
    latest = DeliveryStatusEvent.query.filter_by(
        storefront_order_id=order.id
    ).order_by(DeliveryStatusEvent.created_at.desc(), DeliveryStatusEvent.id.desc()).first() if order.id else None
    if latest and latest.status == status:
        return
    default_messages = {
        'awaiting_payment': 'Order created. Waiting for payment confirmation.',
        'pending': 'Payment confirmed. Your order is queued for delivery.',
        'processing': 'Your bundle is being delivered to the recipient.',
        'on_hold': 'Delivery is temporarily on hold while the provider reviews it.',
        'completed': 'Your bundle was delivered successfully.',
        'failed': 'Delivery failed. Contact the shop for assistance.',
    }
    event = DeliveryStatusEvent(
        storefront_order=order,
        status=status,
        message=message or default_messages.get(status, 'Order status updated.'),
        source=source,
    )
    db.session.add(event)
    if status in ('completed', 'failed', 'on_hold') and order.id:
        from app.services.storefront_order_email import order_email_table_available
        if not order_email_table_available():
            current_app.logger.error(
                'Storefront order email table is missing; no status emails queued for %s.',
                order.reference,
            )
        else:
            recipients = {order.storefront.owner.email}
            if order.agent and order.agent.status == 'active':
                recipients.add(order.agent.email)
            for recipient in recipients:
                if recipient:
                    db.session.add(StorefrontOrderEmail(event=event, recipient=recipient))


def _storefront_order_result(order):
    message = {
        'awaiting_payment': 'Payment is awaiting confirmation.',
        'pending': 'Payment confirmed. Your order is queued.',
        'processing': 'Your order is being processed.',
        'on_hold': 'Your order is on hold. Please check again later.',
        'completed': 'Your order is complete.',
        'failed': 'Your order could not be completed. Contact the shop with this reference.',
    }.get(order.status, 'Order status updated.')
    if order.payment_status == 'failed':
        message = 'Payment was not completed. Place a new order if you want to try again.'
    elif order.payment_status == 'refund_requested':
        message = 'Your refund request was received and is awaiting review.'
    elif order.payment_status == 'refunded':
        message = 'A refund has been recorded for this order.'
    events = DeliveryStatusEvent.query.filter_by(
        storefront_order_id=order.id
    ).order_by(DeliveryStatusEvent.created_at.asc(), DeliveryStatusEvent.id.asc()).all()
    return {
        'status': order.status,
        'payment_status': order.payment_status,
        'reference': order.reference,
        'message': message,
        'events': [{
            'status': event.status,
            'message': event.message,
            'created_at': event.created_at.isoformat(),
        } for event in events],
    }


def _settle_storefront_order(paystack_ref, paid_pesewas, currency='GHS'):
    order = StorefrontOrder.query.filter_by(paystack_ref=paystack_ref).with_for_update().first()
    if not order:
        return {'status': 'error', 'message': 'Storefront order not found.'}
    if order.payment_status in ('paid', 'refund_required'):
        return _storefront_order_result(order)
    if order.payment_status != 'awaiting_payment' or order.status != 'awaiting_payment':
        return _storefront_order_result(order)
    try:
        expected_pesewas = int(Decimal(str(order.charge_amount)) * 100)
        received_pesewas = int(paid_pesewas)
    except (ValueError, TypeError, InvalidOperation):
        return {'status': 'error', 'message': 'Invalid Paystack amount.'}
    if currency.upper() != 'GHS' or received_pesewas != expected_pesewas:
        current_app.logger.warning(
            'Storefront payment mismatch for %s: received=%s expected=%s currency=%s',
            order.reference, paid_pesewas, expected_pesewas, currency,
        )
        return {'status': 'error', 'message': 'Payment amount or currency did not match.'}

    if order.payment_mode == 'owner_paystack':
        _submit_owner_storefront_order(order, order.storefront.owner, charge_wallet=False)
        return _storefront_order_result(order)

    from app.services.provider import _duplicate_order_exists, get_provider_for_network, place_order
    duplicate = _duplicate_order_exists(order.recipient, order.network)
    if not duplicate:
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        duplicate = StorefrontOrder.query.filter(
            StorefrontOrder.recipient == order.recipient,
            StorefrontOrder.network == order.network,
            StorefrontOrder.status.in_(('pending', 'processing', 'on_hold')),
            StorefrontOrder.created_at >= today,
            StorefrontOrder.id != order.id,
        ).order_by(StorefrontOrder.id.desc()).first()
    if duplicate:
        order.status = 'failed'
        order.payment_status = 'refund_required'
        _record_storefront_delivery_event(
            order, 'failed', 'system',
            'A recent order for this recipient and network is still processing.',
        )
        db.session.commit()
        return _storefront_order_result(order)

    order.status = 'on_hold'
    order.payment_status = 'paid'
    order.provider = get_provider_for_network(order.network)
    order.provider_ref = None
    _record_storefront_delivery_event(
        order, 'on_hold', 'provider_unknown',
        f'Provider submission is awaiting confirmation. Attempt: {order.reference}.',
    )
    db.session.commit()
    order_id = order.id
    attempt_reference = order.reference
    try:
        result = place_order(order.network, order.volume, order.recipient, attempt_reference)
    except Exception:
        current_app.logger.exception('Storefront provider placement outcome unknown for %s', attempt_reference)
        result = {'outcome_unknown': True}

    order = StorefrontOrder.query.filter_by(id=order_id).populate_existing().with_for_update().first()
    latest = DeliveryStatusEvent.query.filter_by(storefront_order_id=order_id).order_by(
        DeliveryStatusEvent.id.desc()
    ).first()
    if (not order or order.status != 'on_hold' or order.provider_ref
            or not latest or latest.source != 'provider_unknown'
            or attempt_reference not in latest.message):
        db.session.rollback()
        if not order:
            return {'status': 'error', 'message': 'Storefront order not found after provider submission.'}
        return _storefront_order_result(order)

    if isinstance(result, dict) and result.get('status') == 0 and result.get('outcome_unknown') is False:
        order.status = 'failed'
        order.payment_status = 'refund_required'
        _record_storefront_delivery_event(
            order, 'failed', 'provider', 'Provider rejected the delivery request. Contact the shop for assistance.'
        )
        db.session.commit()
        current_app.logger.error(
            'Storefront provider rejected paid order %s: %s',
            order.reference, result.get('message', 'unknown provider error'),
        )
        return _storefront_order_result(order)

    if not isinstance(result, dict) or result.get('status') != 1 or not result.get('order_id'):
        current_app.logger.error(
            'Storefront provider submission outcome uncertain for order %s; review before retrying or refunding.',
            attempt_reference,
        )
        return _storefront_order_result(order)

    order.status = 'pending'
    order.provider = result.get('provider', order.provider)
    order.provider_ref = str(result['order_id'])
    _record_storefront_delivery_event(order, 'pending', 'provider')
    db.session.commit()
    return _storefront_order_result(order)


def _credit_storefront_earning(order):
    existing = StorefrontWalletEntry.query.filter_by(
        order_id=order.id, entry_type='sale_margin'
    ).first()
    if existing:
        return
    wallet = StorefrontWallet.query.filter_by(
        storefront_id=order.storefront_id
    ).with_for_update().first()
    if not wallet:
        wallet = StorefrontWallet(storefront_id=order.storefront_id, balance=Decimal('0.00'))
        db.session.add(wallet)
        db.session.flush()
    owner_earning = (
        Decimal(str(order.owner_earning))
        if order.owner_earning is not None
        else Decimal(str(order.shop_earning))
    )
    wallet.balance = Decimal(str(wallet.balance)) + owner_earning
    db.session.add(StorefrontWalletEntry(
        storefront_id=order.storefront_id,
        order_id=order.id,
        amount=owner_earning,
        balance_after=wallet.balance,
    ))
    agent_earning = Decimal(str(order.agent_earning or 0))
    if agent_earning <= 0 or StorefrontAgentWalletEntry.query.filter_by(
        source_reference=order.reference,
        balance_type='earnings',
        entry_type='sale_margin',
    ).first():
        return
    agent_wallet = StorefrontAgentWallet.query.filter_by(
        storefront_agent_id=order.storefront_agent_id
    ).with_for_update().first()
    if not agent_wallet:
        agent_wallet = StorefrontAgentWallet(
            storefront_agent_id=order.storefront_agent_id,
            prepaid_balance=Decimal('0.00'),
            earnings_balance=Decimal('0.00'),
        )
        db.session.add(agent_wallet)
        db.session.flush()
    agent_wallet.earnings_balance = Decimal(str(agent_wallet.earnings_balance)) + agent_earning
    db.session.add(StorefrontAgentWalletEntry(
        storefront_agent_id=order.storefront_agent_id,
        source_reference=order.reference,
        balance_type='earnings',
        amount=agent_earning,
        balance_after=agent_wallet.earnings_balance,
        entry_type='sale_margin',
    ))


def _get_storefront_agent_wallet(agent, create=False, lock=False):
    query = StorefrontAgentWallet.query.filter_by(
        storefront_agent_id=agent.id
    )
    if lock:
        query = query.with_for_update()
    wallet = query.first()
    if wallet or not create:
        return wallet
    wallet = StorefrontAgentWallet(
        storefront_agent_id=agent.id,
        prepaid_balance=Decimal('0.00'),
        earnings_balance=Decimal('0.00'),
    )
    db.session.add(wallet)
    db.session.flush()
    return wallet


def _apply_agent_wallet_change(agent, source_reference, balance_type, amount, entry_type):
    existing = StorefrontAgentWalletEntry.query.filter_by(
        source_reference=source_reference,
        balance_type=balance_type,
        entry_type=entry_type,
    ).first()
    if existing:
        return False
    wallet = _get_storefront_agent_wallet(agent, create=True, lock=True)
    balance_field = (
        'prepaid_balance' if balance_type == 'prepaid' else 'earnings_balance'
    )
    balance = Decimal(str(getattr(wallet, balance_field)))
    change = Decimal(str(amount))
    if balance + change < 0:
        return False
    balance += change
    setattr(wallet, balance_field, balance)
    db.session.add(StorefrontAgentWalletEntry(
        storefront_agent_id=agent.id,
        source_reference=source_reference,
        balance_type=balance_type,
        amount=change,
        balance_after=balance,
        entry_type=entry_type,
    ))
    return True


def _settle_storefront_agent_topup(topup, payment):
    if topup.status == 'completed':
        return True
    if topup.status != 'awaiting_payment':
        return False
    try:
        expected_pesewas = int(Decimal(str(topup.charge_amount)) * 100)
        received_pesewas = int(payment.get('amount'))
    except (ValueError, TypeError, InvalidOperation):
        return False
    if (
        str(payment.get('reference') or '') != topup.paystack_ref
        or str(payment.get('status') or '').lower() != 'success'
        or str(payment.get('currency') or '').upper() != 'GHS'
        or received_pesewas != expected_pesewas
    ):
        current_app.logger.warning(
            'Storefront agent top-up verification mismatch for %s',
            topup.reference,
        )
        return False
    agent = StorefrontAgent.query.filter_by(
        id=topup.storefront_agent_id,
        status='active',
    ).first()
    if not agent:
        current_app.logger.error(
            'Storefront agent top-up %s belongs to an inactive agent',
            topup.reference,
        )
        return False
    if not _apply_agent_wallet_change(
        agent, topup.reference, 'prepaid', topup.amount, 'topup'
    ):
        if StorefrontAgentWalletEntry.query.filter_by(
            source_reference=topup.reference,
            balance_type='prepaid',
            entry_type='topup',
        ).first():
            topup.status = 'completed'
            db.session.commit()
            return True
        return False
    _record_storefront_activity(
        agent.storefront_id, 'agent', agent.id, 'agent_wallet_topup',
        f'GH₵{topup.amount:.2f} prepaid top-up confirmed.',
    )
    topup.status = 'completed'
    db.session.commit()
    return True


def _reverse_storefront_earning(order):
    credited = StorefrontWalletEntry.query.filter_by(
        order_id=order.id, entry_type='sale_margin'
    ).first()
    if not credited or StorefrontWalletEntry.query.filter_by(
        order_id=order.id, entry_type='sale_reversal'
    ).first():
        return
    wallet = StorefrontWallet.query.filter_by(
        storefront_id=order.storefront_id
    ).with_for_update().first()
    if not wallet:
        current_app.logger.error(
            'Storefront wallet missing while reversing order margin %s', order.reference
        )
        return
    wallet.balance = Decimal(str(wallet.balance)) - Decimal(str(credited.amount))
    db.session.add(StorefrontWalletEntry(
        storefront_id=order.storefront_id,
        order_id=order.id,
        amount=-Decimal(str(credited.amount)),
        balance_after=wallet.balance,
        entry_type='sale_reversal',
    ))
    agent_credit = StorefrontAgentWalletEntry.query.filter_by(
        source_reference=order.reference,
        balance_type='earnings',
        entry_type='sale_margin',
    ).first()
    if not agent_credit or StorefrontAgentWalletEntry.query.filter_by(
        source_reference=order.reference,
        balance_type='earnings',
        entry_type='sale_reversal',
    ).first():
        return
    agent_wallet = StorefrontAgentWallet.query.filter_by(
        storefront_agent_id=order.storefront_agent_id
    ).with_for_update().first()
    if not agent_wallet:
        current_app.logger.error(
            'Storefront agent wallet missing while reversing order margin %s',
            order.reference,
        )
        return
    amount = Decimal(str(agent_credit.amount))
    agent_wallet.earnings_balance = Decimal(str(agent_wallet.earnings_balance)) - amount
    db.session.add(StorefrontAgentWalletEntry(
        storefront_agent_id=order.storefront_agent_id,
        source_reference=order.reference,
        balance_type='earnings',
        amount=-amount,
        balance_after=agent_wallet.earnings_balance,
        entry_type='sale_reversal',
    ))


def _release_storefront_payout(payout, entry_type):
    wallet = StorefrontWallet.query.filter_by(
        storefront_id=payout.storefront_id
    ).with_for_update().first()
    if not wallet:
        raise RuntimeError('Storefront wallet is missing for the payout request.')
    wallet.balance = Decimal(str(wallet.balance)) + Decimal(str(payout.amount))
    db.session.add(StorefrontPayoutLedger(
        payout_request_id=payout.id,
        storefront_id=payout.storefront_id,
        amount=payout.amount,
        balance_after=wallet.balance,
        entry_type=entry_type,
    ))


def _sync_storefront_order(order):
    order = StorefrontOrder.query.filter_by(id=order.id).populate_existing().with_for_update().first()
    if not order:
        return False
    if order.status not in ('pending', 'processing', 'on_hold') or not order.provider_ref:
        return False
    from app.services.provider import get_order_status
    try:
        result = get_order_status(order.provider_ref, order.provider or 'elsbee')
    except Exception:
        current_app.logger.exception('Could not sync storefront order %s', order.reference)
        return False
    if result.get('status') != 'success':
        current_app.logger.warning(
            'Provider status check failed for storefront order %s: %s',
            order.reference, result.get('message', 'unknown error'),
        )
        return False
    raw_status = (result.get('data') or {}).get('status', '')
    from app.routes.webhook import map_elsbee_status
    normalized = map_elsbee_status(raw_status)
    if not normalized:
        current_app.logger.warning(
            'Unrecognized provider status for storefront order %s: %r',
            order.reference, raw_status,
        )
        return False
    return _apply_storefront_delivery_status(order, normalized, 'provider')


def _apply_storefront_delivery_status(order, normalized, source):
    status_order = {'pending': 0, 'processing': 1, 'on_hold': 1, 'completed': 2, 'failed': 3}
    can_move = bool(normalized) and (
        (source == 'admin' and order.status in ('pending', 'processing', 'on_hold')
         and normalized in ('pending', 'processing', 'on_hold', 'completed', 'failed')
         and normalized != order.status)
        or
        (order.status == 'on_hold' and normalized in ('pending', 'processing', 'completed', 'failed'))
        or (normalized == 'on_hold' and order.status in ('pending', 'processing'))
        or status_order.get(normalized, -1) > status_order.get(order.status, -1)
    )
    if can_move:
        order.status = normalized
        _record_storefront_delivery_event(order, normalized, source)
        if normalized == 'completed' and order.payment_mode not in (
            'promo', 'owner_wallet', 'owner_paystack'
        ):
            _credit_storefront_earning(order)
        elif normalized == 'failed':
            if order.payment_mode == 'promo' and order.bundle_promo_claim:
                claim = order.bundle_promo_claim
                if claim.status in ('processing', 'claimed'):
                    claim.status = 'failed'
                    promo = claim.promo_code
                    promo.uses = max(0, promo.uses - 1)
                    order.payment_status = 'paid'
                    _record_storefront_activity(
                        order.storefront_id, 'system', None,
                        'bundle_promo_delivery_failed',
                        f'{promo.code} delivery failed; one use was restored.',
                    )
            else:
                if order.payment_mode == 'owner_wallet':
                    wallet = Wallet.query.filter_by(
                        user_id=order.storefront.owner_id
                    ).with_for_update().first()
                    if wallet:
                        wallet.balance = Decimal(str(wallet.balance)) + Decimal(
                            str(order.amount)
                        )
                        order.payment_status = 'failed'
                        _record_storefront_activity(
                            order.storefront_id, 'system', None,
                            'owner_order_wallet_refunded',
                            f'{order.reference}: GH₵{Decimal(str(order.amount)):.2f}.',
                        )
                    else:
                        order.payment_status = 'refund_required'
                        current_app.logger.error(
                            'Could not refund BDOZ wallet for failed owner order %s',
                            order.reference,
                        )
                elif order.payment_mode == 'agent_wallet':
                    debit = StorefrontAgentWalletEntry.query.filter_by(
                        storefront_agent_id=order.storefront_agent_id,
                        source_reference=order.reference,
                        balance_type='prepaid',
                        entry_type='bulk_order_debit',
                    ).first()
                    if debit and order.agent and _apply_agent_wallet_change(
                        order.agent, order.reference, 'prepaid',
                        -Decimal(str(debit.amount)), 'bulk_order_refund'
                    ):
                        order.payment_status = 'failed'
                    else:
                        order.payment_status = 'refund_required'
                        current_app.logger.error(
                            'Could not refund prepaid wallet for failed storefront order %s',
                            order.reference,
                        )
                else:
                    order.payment_status = 'refund_required'
                _reverse_storefront_earning(order)
        db.session.commit()
        return True
    return False


def _storefront_active_order_exists(recipient, network, exclude_order_id=None):
    from app.services.provider import _duplicate_order_exists

    if _duplicate_order_exists(recipient, network):
        return True
    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    query = StorefrontOrder.query.filter(
        StorefrontOrder.recipient == recipient,
        StorefrontOrder.network == network,
        StorefrontOrder.status.in_(('pending', 'processing', 'on_hold')),
        StorefrontOrder.created_at >= today,
    )
    if exclude_order_id is not None:
        query = query.filter(StorefrontOrder.id != exclude_order_id)
    return query.first() is not None


def _owner_order_rejection_message(message):
    detail = str(message or '').lower()
    if 'balance' in detail or 'insufficient fund' in detail:
        return 'The delivery provider reported insufficient funds. Contact BDOZ support.'
    if any(term in detail for term in ('plan', 'bundle', 'capacity', 'package')):
        return 'The delivery provider rejected this bundle. Contact BDOZ support.'
    if any(term in detail for term in ('phone', 'number', 'recipient', 'beneficiary')):
        return 'The delivery provider rejected the recipient number. Check it and contact BDOZ support.'
    if any(term in detail for term in ('stock', 'unavailable', 'maintenance')):
        return 'The delivery provider reports that this service is unavailable. Try again later.'
    return 'The delivery provider rejected the order. Contact BDOZ support with the order reference.'


def _owner_order_retry_allowed(order, latest_event):
    if not order or order.status != 'failed' or not latest_event or latest_event.status != 'failed':
        return False
    if order.payment_mode == 'owner_wallet':
        if order.payment_status != 'failed':
            return False
    elif order.payment_mode == 'owner_paystack':
        if order.payment_status not in ('failed', 'refund_required') or order.refund_request:
            return False
    else:
        return False
    return (
        latest_event.source in ('provider_rejected', 'wallet', 'paystack')
        or (latest_event.source == 'system' and latest_event.message == 'A recent order for this recipient and network is still processing.')
        or (latest_event.source == 'provider' and bool(order.provider_ref))
        or (latest_event.source == 'admin' and latest_event.message.startswith('Provider confirmed no order;'))
    )


def _submit_owner_storefront_order(order, owner, charge_wallet, provider_reference=None):
    if _storefront_active_order_exists(
        order.recipient, order.network, exclude_order_id=order.id
    ):
        order.status = 'failed'
        order.payment_status = 'failed' if charge_wallet else 'refund_required'
        _record_storefront_delivery_event(
            order, 'failed', 'system',
            'A recent order for this recipient and network is still processing.',
        )
        db.session.commit()
        return False, 'A recent order for this recipient and network is still processing.'

    wallet = None
    if charge_wallet:
        wallet = Wallet.query.filter_by(user_id=owner.id).with_for_update().first()
        if not wallet or Decimal(str(wallet.balance)) < Decimal(str(order.amount)):
            order.status = 'failed'
            order.payment_status = 'failed'
            _record_storefront_delivery_event(
                order, 'failed', 'wallet', 'Insufficient BDOZ wallet balance.'
            )
            db.session.commit()
            return False, 'Insufficient BDOZ wallet balance. Top up your BDOZ wallet and retry.'
        wallet.balance = Decimal(str(wallet.balance)) - Decimal(str(order.amount))
        order.payment_status = 'paid'

    from app.services.provider import get_provider_for_network, place_order
    order.status = 'on_hold'
    order.payment_status = 'paid'
    order.provider = get_provider_for_network(order.network)
    order.provider_ref = None
    attempt_reference = provider_reference or order.reference
    _record_storefront_delivery_event(
        order, 'on_hold', 'provider_unknown',
        f'Provider submission is awaiting confirmation. Attempt: {attempt_reference}.',
    )
    db.session.commit()
    try:
        result = place_order(
            order.network, order.volume, order.recipient,
            attempt_reference,
        )
    except Exception:
        current_app.logger.exception(
            'Provider request failed for owner storefront order %s', order.reference
        )
        result = {'status': 0, 'message': 'Provider request failed.', 'outcome_unknown': True}

    order = StorefrontOrder.query.filter_by(id=order.id).populate_existing().with_for_update().first()
    latest = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).order_by(
        DeliveryStatusEvent.id.desc()
    ).first() if order else None
    if (not order or order.status != 'on_hold' or order.provider_ref
            or not latest or latest.source != 'provider_unknown'
            or attempt_reference not in latest.message):
        db.session.rollback()
        return False, 'The order changed while the provider was responding. Check its current status before retrying.'

    if not isinstance(result, dict):
        result = {'status': 0, 'message': 'Invalid provider response.', 'outcome_unknown': True}
    if result.get('status') == 1 and not result.get('order_id'):
        result = {
            'status': 0,
            'message': 'Provider accepted the request without an order reference.',
            'outcome_unknown': True,
        }
    if result.get('status') != 1:
        current_app.logger.error(
            'Owner storefront order %s provider %s response: %s',
            order.reference, order.provider, result.get('message', 'unknown provider error'),
        )
        if result.get('outcome_unknown') is not False:
            order.status = 'on_hold'
            order.payment_status = 'paid'
            latest.message = (f'Provider response could not be confirmed. Attempt: {attempt_reference}. '
                              'Contact BDOZ support before retrying.')
            db.session.commit()
            return False, (
                f'The provider response could not be confirmed for {order.reference}. '
                'Your payment is held; contact BDOZ support before retrying.'
            )
        order.status = 'failed'
        refunded = False
        if charge_wallet:
            wallet = Wallet.query.filter_by(user_id=owner.id).with_for_update().first()
            if wallet:
                wallet.balance = Decimal(str(wallet.balance)) + Decimal(str(order.amount))
                order.payment_status = 'failed'
                refunded = True
            else:
                order.payment_status = 'refund_required'
                current_app.logger.error(
                    'Could not refund BDOZ wallet for rejected owner order %s',
                    order.reference,
                )
        else:
            order.payment_status = 'refund_required'
        reason = _owner_order_rejection_message(result.get('message'))
        _record_storefront_delivery_event(
            order, 'failed', 'provider_rejected', reason,
        )
        db.session.commit()
        if refunded:
            return False, f'{reason} Your BDOZ wallet was refunded. Reference: {order.reference}.'
        if charge_wallet:
            return False, f'{reason} The wallet refund needs support review. Reference: {order.reference}.'
        return False, f'{reason} Reference: {order.reference}.'

    order.status = 'pending'
    order.payment_status = 'paid'
    order.provider = result.get('provider', 'elsbee')
    order.provider_ref = str(result.get('order_id') or '')
    _record_storefront_delivery_event(order, 'pending', 'provider')
    _record_storefront_activity(
        order.storefront_id, 'owner', owner.id, 'owner_order_submitted',
        f'{order.reference}: {order.network} {order.volume} to {order.recipient} '
        f'via {"BDOZ wallet" if order.payment_mode == "owner_wallet" else "Paystack"}.',
    )
    db.session.commit()
    return True, 'Order submitted to the provider.'


def _start_owner_storefront_paystack(order, owner):
    if not os.environ.get('PAYSTACK_SECRET_KEY', '').strip():
        return False, 'Paystack payments are not configured.'
    from app.services.paystack import initialize_card

    callback_url = request.url_root.rstrip('/') + f'/orders/{order.reference}'
    try:
        result = initialize_card(
            owner.email,
            int(Decimal(str(order.charge_amount)) * 100),
            order.paystack_ref,
            callback_url,
        )
    except Exception:
        current_app.logger.exception(
            'Could not initialize Paystack for owner order %s', order.reference
        )
        return False, 'Could not start Paystack checkout. Please retry from Wallet Purchase.'
    authorization_url = (result.get('data') or {}).get('authorization_url')
    if result.get('status') is True and authorization_url:
        return True, authorization_url
    current_app.logger.error(
        'Paystack rejected owner order initialization %s: %s',
        order.reference, result.get('message', 'unknown provider error'),
    )
    return False, result.get('message') or 'Could not start Paystack checkout.'


def _serve_storefront_path(shop):
    path = request.path.strip('/')
    if path == 'dashboard/assistant/feedback':
        if request.method != 'POST':
            return jsonify({'error': 'Method not allowed.'}), 405
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return jsonify({'error': 'Sign in as an active shop agent.'}), 401
        if not _valid_agent_csrf(shop):
            return jsonify({'error': 'Session expired. Reload the page and try again.'}), 403
        from app.routes.ai import _check_rate_limit
        from app.services.assistant_feedback import save_feedback
        if not _check_rate_limit(f'storefront_feedback_{agent.id}'):
            return jsonify({'error': 'Too many requests. Please wait a minute.'}), 429
        try:
            save_feedback(request.get_json(silent=True), f'shop:{shop.id}:agent:{agent.id}')
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Could not save shop assistant feedback')
            return jsonify({'error': 'Feedback is temporarily unavailable.'}), 503
        return jsonify({'status': 'ok'})
    if path == 'dashboard/assistant/chat':
        if request.method != 'POST':
            return jsonify({'error': 'Method not allowed.'}), 405
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return jsonify({'error': 'Sign in as an active shop agent.'}), 401
        if not _valid_agent_csrf(shop):
            return jsonify({'error': 'Session expired. Reload the page and try again.'}), 403
        data = request.get_json(silent=True)
        message = data.get('message') if isinstance(data, dict) else None
        if not isinstance(message, str) or not message.strip() or len(message.strip()) > 2000:
            return jsonify({'error': 'Enter a message of 1–2000 characters.'}), 400
        from app.routes.ai import _check_rate_limit, storefront_agent_answer
        if not _check_rate_limit(f'storefront_{agent.id}'):
            return jsonify({'error': 'Too many requests. Please wait a minute.'}), 429
        try:
            answer = storefront_agent_answer(message.strip(), agent, shop)
        except Exception:
            current_app.logger.exception('Shop assistant lookup failed for agent_id=%s', agent.id)
            return jsonify({'error': 'Account information is temporarily unavailable.'}), 503
        from app.services.assistant_feedback import feedback_token
        token = feedback_token(message.strip(), f'shop:{shop.id}:agent:{agent.id}',
                               answer.startswith('I could not find an answer'))
        response = jsonify({'reply': answer, 'feedback_token': token})
        response.headers['Cache-Control'] = 'no-store'
        return response
    if path == 'dashboard/delivery-summary':
        if request.method != 'GET':
            return jsonify({'error': 'Method not allowed.'}), 405
        owner = _shop_owner_for_session(shop)
        agent = None if owner else _shop_agent_for_session(shop)
        if not owner and not agent:
            return jsonify({'error': 'Sign in to view the delivery tracker.'}), 401
        response = jsonify(_dashboard_delivery_summary(shop, agent))
        response.headers['Cache-Control'] = 'no-store'
        return response
    flyer_match = re.fullmatch(r'storefront-assets/flyers/(\d+)', path)
    if flyer_match:
        if not db.inspect(db.session.connection()).has_table(StorefrontAdvertisement.__tablename__):
            current_app.logger.error('Storefront advertisements table is missing; run the storefront database repair.')
            return '', 404
        flyer = StorefrontAdvertisement.query.filter_by(
            id=int(flyer_match.group(1)), storefront_id=shop.id
        ).first_or_404()
        try:
            image = base64.b64decode(flyer.image_data, validate=True)
        except (Base64DecodeError, ValueError):
            current_app.logger.error('Invalid flyer image data for advertisement %s', flyer.id)
            return '', 404
        if flyer.image_mime not in ('image/png', 'image/jpeg', 'image/webp'):
            current_app.logger.error('Invalid flyer image type for advertisement %s', flyer.id)
            return '', 404
        response = Response(image, mimetype=flyer.image_mime)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-store'
        return response
    if path == 'storefront-assets/logo':
        if not shop.logo_data or shop.logo_mime not in ('image/png', 'image/jpeg', 'image/webp'):
            return '', 404
        try:
            logo_bytes = base64.b64decode(shop.logo_data, validate=True)
        except (Base64DecodeError, ValueError):
            current_app.logger.error('Invalid stored storefront logo data for shop %s', shop.id)
            return '', 404
        response = Response(logo_bytes, mimetype=shop.logo_mime)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    if path == 'orders/lookup':
        reference = request.args.get('ref', '').strip().upper()
        order = None
        error = None
        if reference:
            order = StorefrontOrder.query.filter_by(
                storefront_id=shop.id, reference=reference
            ).first()
            if not order:
                error = 'No order was found with that reference.'
        delivery_events = (
            DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id)
            .order_by(DeliveryStatusEvent.created_at.asc(), DeliveryStatusEvent.id.asc())
            .all()
            if order else []
        )
        return render_template(
            'public/storefront_track.html',
            storefront=shop,
            order=order,
            error=error,
            reference=reference,
            delivery_events=delivery_events,
        )
    order_match = re.fullmatch(
        r'orders/([A-Z0-9]+)(?:/(status|card|momo|otp|refund))?', path, re.IGNORECASE
    )
    if path == 'orders/create':
        if request.method != 'POST':
            return jsonify({'error': 'Method not allowed.'}), 405
        data = request.get_json(silent=True) or {}
        submitted = str(data.get('form_token') or '')
        expected = session.get(_agent_csrf_key(shop), '')
        if not submitted or not expected or not hmac.compare_digest(submitted, expected):
            return jsonify({'error': 'This form expired. Reload the page and try again.'}), 400
        if shop.status == 'pending_setup':
            return jsonify({
                'error': 'This shop is still being set up. BDOZ must activate it before customers can order.'
            }), 403
        if shop.status == 'suspended':
            return jsonify({
                'error': 'This shop has been paused by BDOZ and is not accepting orders right now.'
            }), 403
        if shop.status != 'active':
            return jsonify({
                'error': 'This shop is not active. Contact the shop owner or BDOZ support.'
            }), 403
        if shop.payment_mode not in ('owner', 'bdoz'):
            current_app.logger.error(
                'Storefront %s has unsupported payment mode %r',
                shop.id, shop.payment_mode,
            )
            return jsonify({
                'error': 'This shop is not configured to accept payments. Contact BDOZ support.'
            }), 503
        network = str(data.get('network') or '').strip().upper()
        volume = str(data.get('volume') or '').strip()
        recipient = re.sub(r'\D', '', str(data.get('recipient') or ''))
        if recipient.startswith('233') and len(recipient) == 12:
            recipient = '0' + recipient[3:]
        email = normalize_email(data.get('email') or '')
        if network not in ('MTN', 'AT', 'TEL') or not re.fullmatch(r'0\d{9}', recipient):
            return jsonify({'error': 'Choose a network and enter a valid 10-digit recipient number.'}), 400
        from app.routes.dashboard import _network_mismatch_error
        mismatch = _network_mismatch_error(network, recipient)
        if mismatch:
            return jsonify({'error': mismatch}), 400
        if email and (
            len(email) > 120
            or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email)
        ):
            return jsonify({
                'error': 'Enter a valid email address for your receipt, or leave it blank.'
            }), 400
        selected = StorefrontBundle.query.filter_by(
            storefront_id=shop.id, network=network, volume=volume, is_active=True
        ).first()
        owner_sale = str(data.get('agent') or '') == 'owner'
        agent = None if owner_sale else StorefrontAgent.query.filter_by(
            storefront_id=shop.id, status='active'
        ).filter_by(path_slug=str(data.get('agent') or '')).first()
        price_row = StorefrontAgentPrice.query.filter_by(
            storefront_agent_id=agent.id if agent else 0,
            network=network, volume=volume, is_active=True,
        ).first() if agent else None
        costs = _bdoz_bundle_costs()
        cost = costs.get((network, volume))
        if not selected or (not owner_sale and not agent) or cost is None:
            return jsonify({'error': 'That bundle is no longer available.'}), 400
        if not _storefront_network_available(shop, network):
            return jsonify({'error': f'{network} is currently out of stock at this shop.'}), 409
        minimum_price = _storefront_agent_price(selected, cost)
        price = (
            Decimal(str(selected.customer_price))
            if owner_sale and selected.customer_price is not None
            else (
                Decimal(str(price_row.price)) if price_row
                else (
                    Decimal(str(selected.customer_price))
                    if selected.customer_price is not None else minimum_price
                )
            )
        )
        if minimum_price < cost or price < minimum_price:
            return jsonify({'error': 'This bundle needs a shop price update before it can be sold.'}), 400
        if not os.environ.get('PAYSTACK_SECRET_KEY', '').strip():
            return jsonify({'error': 'Storefront payments are not configured.'}), 503
        reference = 'SFO' + secrets.token_hex(14).upper()
        from app.services.commission import add_paystack_fee
        charge_amount = add_paystack_fee(price)
        order = StorefrontOrder(
            reference=reference,
            paystack_ref=reference,
            storefront_id=shop.id,
            storefront_agent_id=agent.id if agent else None,
            network=network,
            volume=volume,
            recipient=recipient,
            customer_email=email or None,
            amount=price,
            charge_amount=charge_amount,
            cost=cost,
            shop_earning=price - cost,
            owner_earning=price - cost if owner_sale else minimum_price - cost,
            agent_earning=Decimal('0.00') if owner_sale else price - minimum_price,
            payment_mode='bdoz',
        )
        db.session.add(order)
        db.session.add(DeliveryStatusEvent(
            storefront_order=order,
            status='awaiting_payment',
            message='Order created. Waiting for payment confirmation.',
            source='storefront',
        ))
        _record_storefront_activity(
            shop.id, 'owner' if owner_sale else 'agent',
            shop.owner_id if owner_sale else agent.id,
            'customer_order_created',
            f'{reference}: {network} {volume} to {recipient}.',
        )
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            current_app.logger.exception('Could not create storefront order for shop %s', shop.id)
            return jsonify({'error': 'Could not start this order. Please try again.'}), 503
        return jsonify({
            'reference': order.reference,
            'amount': float(order.amount),
            'charge_amount': float(order.charge_amount),
            'status_url': f'/orders/{order.reference}',
        })

    if order_match:
        reference, action = order_match.groups()
        order = StorefrontOrder.query.filter_by(
            storefront_id=shop.id, reference=reference.upper()
        ).first_or_404()
        if action is None and request.method == 'GET':
            return render_template(
                'public/storefront_order.html',
                storefront=shop,
                order=order,
                delivery_events=DeliveryStatusEvent.query.filter_by(
                    storefront_order_id=order.id
                ).order_by(
                    DeliveryStatusEvent.created_at.asc(),
                    DeliveryStatusEvent.id.asc(),
                ).all(),
                needs_otp=(
                    request.args.get('otp') == '1'
                    and order.payment_mode == 'bdoz'
                    and order.payment_status == 'awaiting_payment'
                ),
                form_token=session.get(_agent_csrf_key(shop))
                    or _new_agent_csrf_token(shop),
            )
        if action == 'card' and request.method == 'POST':
            if order.payment_status != 'awaiting_payment' or order.status != 'awaiting_payment':
                return jsonify(_storefront_order_result(order)), 409
            from app.services.paystack import initialize_card
            callback_url = request.url_root.rstrip('/') + f'/orders/{order.reference}'
            try:
                result = initialize_card(
                    order.customer_email or _storefront_payment_email(order),
                    int(Decimal(str(order.charge_amount)) * 100),
                    order.paystack_ref,
                    callback_url,
                )
            except Exception:
                current_app.logger.exception('Could not initialize storefront card payment %s', order.reference)
                return jsonify({'error': 'Could not start card payment. Please try again.'}), 502
            details = result.get('data') or {}
            if result.get('status') is True and details.get('authorization_url'):
                return jsonify({'authorization_url': details['authorization_url']})
            current_app.logger.error(
                'Paystack rejected storefront card initialization %s: %s',
                order.reference, result.get('message', 'unknown error'),
            )
            return jsonify({'error': result.get('message') or 'Could not start card payment.'}), 502
        if action == 'momo' and request.method == 'POST':
            if order.payment_status != 'awaiting_payment' or order.status != 'awaiting_payment':
                return jsonify(_storefront_order_result(order)), 409
            data = request.get_json(silent=True) or {}
            from app.services.paystack import charge_mobile_money, detect_momo_provider, normalize_local_phone
            payer = normalize_local_phone(data.get('payer') or order.recipient)
            provider = detect_momo_provider(payer)
            if len(payer) != 10 or not provider:
                return jsonify({'error': 'Enter a valid Ghanaian MoMo number.'}), 400
            try:
                result = charge_mobile_money(
                    order.customer_email or _storefront_payment_email(order),
                    int(Decimal(str(order.charge_amount)) * 100),
                    order.paystack_ref,
                    payer,
                    provider,
                )
            except Exception:
                current_app.logger.exception('Could not start storefront MoMo payment %s', order.reference)
                return jsonify({'error': 'Could not send the MoMo prompt. Please try again.'}), 502
            gateway_status = ((result.get('data') or {}).get('status') or '').lower()
            if result.get('status') is True or gateway_status in (
                'pending', 'pay_offline', 'send_otp', 'open_url', 'success'
            ):
                if gateway_status in ('', 'pending', 'pay_offline', 'send_otp', 'open_url'):
                    from app.services.momo_reminders import record_momo_order
                    record_momo_order(order, payer)
                return jsonify({
                    'status': 'pending',
                    'reference': order.reference,
                    'gateway_status': gateway_status or 'pending',
                    'message': (result.get('data') or {}).get('display_text')
                        or 'Approve the payment prompt on your phone.',
                })
            current_app.logger.error(
                'Paystack rejected storefront MoMo payment %s: %s',
                order.reference, result.get('message', 'unknown error'),
            )
            return jsonify({'error': result.get('message') or 'Could not send the MoMo prompt.'}), 502
        if action == 'otp' and request.method == 'POST':
            if (
                order.payment_mode != 'bdoz'
                or order.payment_status != 'awaiting_payment'
                or order.status != 'awaiting_payment'
            ):
                return jsonify({'error': 'This payment is no longer awaiting verification.'}), 409
            data = request.get_json(silent=True) or {}
            otp = str(data.get('otp') or '').strip()
            if not re.fullmatch(r'\d{4,10}', otp):
                return jsonify({'error': 'Enter the verification code sent by Paystack.'}), 400
            from app.services.paystack import submit_mobile_money_otp
            import requests
            try:
                result = submit_mobile_money_otp(order.paystack_ref, otp)
            except requests.RequestException:
                current_app.logger.exception(
                    'Could not submit Paystack MoMo code for storefront order %s',
                    order.reference,
                )
                return jsonify({
                    'error': 'Could not confirm code submission. Check payment status before retrying.'
                }), 502
            details = result.get('data') if isinstance(result, dict) else None
            if (
                not isinstance(result, dict)
                or result.get('_http') != 200
                or result.get('status') is not True
                or not isinstance(details, dict)
            ):
                message = (
                    result.get('message') if isinstance(result, dict) else None
                ) or 'Paystack did not accept the code. Check it and try again.'
                return jsonify({'error': message}), 400
            gateway_status = str(details.get('status') or '').lower()
            if gateway_status not in ('pending', 'pay_offline', 'send_otp', 'open_url', 'success'):
                return jsonify({
                    'error': details.get('message') or 'Paystack could not continue the payment.'
                }), 400
            return jsonify({
                'status': 'pending',
                'gateway_status': gateway_status,
                'message': details.get('display_text')
                    or 'Code accepted. Waiting for payment confirmation.',
            })
        if action == 'status' and request.method == 'GET':
            if order.payment_status == 'awaiting_payment':
                from app.services.paystack import verify_transaction
                try:
                    verified = verify_transaction(order.paystack_ref, timeout=5)
                except Exception:
                    current_app.logger.exception('Could not verify storefront payment %s', order.reference)
                    return jsonify({
                        **_storefront_order_result(order),
                        'message': 'Payment confirmation is temporarily unavailable. Check again shortly.',
                    })
                payment = verified.get('data') or {}
                if (
                    verified.get('status') is True
                    and str(payment.get('reference') or '') == order.paystack_ref
                    and str(payment.get('status') or '').lower() == 'success'
                ):
                    result = _settle_storefront_order(
                        order.paystack_ref,
                        payment.get('amount'),
                        payment.get('currency') or '',
                    )
                    return jsonify(result)
                if (
                    verified.get('status') is True
                    and str(payment.get('reference') or '') == order.paystack_ref
                    and str(payment.get('status') or '').lower() in ('failed', 'abandoned')
                ):
                    order.status = 'failed'
                    order.payment_status = 'failed'
                    _record_storefront_delivery_event(
                        order, 'failed', 'paystack', 'Payment was not completed.'
                    )
                    db.session.commit()
            if order.payment_status == 'paid':
                _sync_storefront_order(order)
            return jsonify(_storefront_order_result(order))
        if action == 'refund' and request.method == 'POST':
            if not _valid_agent_csrf(shop):
                flash('This form expired. Reload and try again.', 'error')
                return redirect(f'/orders/{order.reference}')
            if (
                order.status != 'failed'
                or order.payment_status != 'refund_required'
                or order.payment_mode in ('owner_wallet', 'owner_paystack')
            ):
                flash('This order is not eligible for a refund request.', 'error')
                return redirect(f'/orders/{order.reference}')
            from app.services.paystack import normalize_local_phone
            refund_number = normalize_local_phone(request.form.get('momo_number', ''))
            refund_network = request.form.get('momo_network', '').strip().upper()
            if (
                len(refund_number) != 10 or not refund_number.startswith('0')
                or refund_network not in ('MTN', 'AT', 'TEL')
            ):
                flash('Enter a valid Ghanaian MoMo number and network for the refund.', 'error')
                return redirect(f'/orders/{order.reference}')
            db.session.add(StorefrontRefundRequest(
                order_id=order.id,
                storefront_id=shop.id,
                momo_number=refund_number,
                momo_network=refund_network,
            ))
            order.payment_status = 'refund_requested'
            db.session.commit()
            flash('Refund request submitted to the shop and BDOZ administrators.', 'success')
            return redirect(f'/orders/{order.reference}')
        return jsonify({'error': 'Method not allowed.'}), 405

    if not path:
        from sqlalchemy.orm import load_only
        advertisements = []
        if db.inspect(db.session.connection()).has_table(StorefrontAdvertisement.__tablename__):
            advertisements = StorefrontAdvertisement.query.options(
                load_only(StorefrontAdvertisement.id, StorefrontAdvertisement.note, StorefrontAdvertisement.social_url)
            ).filter_by(storefront_id=shop.id).order_by(
                StorefrontAdvertisement.created_at.desc(), StorefrontAdvertisement.id.desc()
            ).all()
        return render_template(
            'public/storefront.html',
            storefront=shop,
            owner_purchase_url=_owner_customer_purchase_url(shop),
            is_owner=_shop_owner_for_session(shop) is not None,
            advertisements=advertisements,
        )
    if path == 'buy/owner' and shop.status == 'active':
        prices = _owner_bundle_prices(shop)
        from app.services.commission import add_paystack_fee
        for bundle in prices:
            bundle['charge_amount'] = add_paystack_fee(bundle['price'])
        return render_template(
            'public/storefront_agent_profile.html',
            storefront=shop,
            agent=SimpleNamespace(
                display_name=shop.name, path_slug='owner', landing_design='classic'
            ),
            bundle_prices=prices,
            form_token=_new_agent_csrf_token(shop),
        )
    purchase_match = re.fullmatch(r'buy/([a-z0-9-]+)', path)
    if purchase_match and shop.status == 'active':
        agent = StorefrontAgent.query.filter_by(
            storefront_id=shop.id,
            path_slug=purchase_match.group(1),
            status='active',
        ).first()
        if agent:
            prices = [
                bundle for bundle in _agent_bundle_prices(shop, agent)
                if bundle['price'] is not None
            ]
            from app.services.commission import add_paystack_fee
            for bundle in prices:
                bundle['charge_amount'] = add_paystack_fee(bundle['price'])
            return render_template(
                'public/storefront_agent_profile.html',
                storefront=shop,
                agent=agent,
                bundle_prices=prices,
                form_token=_new_agent_csrf_token(shop),
            )
    if path == 'signup':
        if shop.status == 'suspended':
            return redirect('/')
        if request.method == 'POST':
            if not _valid_agent_csrf(shop):
                return _render_agent_auth(shop, 'signup', 400)
            display_name = request.form.get('display_name', '').strip()
            email = normalize_email(request.form.get('email', ''))
            phone = request.form.get('phone', '').strip()
            password = request.form.get('password', '')
            password_confirm = request.form.get('password_confirm', '')
            errors = []
            if not display_name or len(display_name) > 120:
                errors.append('Enter a name of 1–120 characters.')
            if not email or len(email) > 120 or '@' not in email:
                errors.append('Enter a valid email address.')
            if len(phone) > 30:
                errors.append('Phone number must be 30 characters or fewer.')
            if len(password) < 10:
                errors.append('Password must be at least 10 characters.')
            if password != password_confirm:
                errors.append('The passwords do not match.')
            if email and (
                User.query.filter(db.func.lower(User.email) == email).first()
                or StorefrontAgent.query.filter(
                    db.func.lower(StorefrontAgent.email) == email
                ).first()
            ):
                errors.append('That email is already in use. Shop and BDOZ accounts must use different email addresses.')
            if errors:
                for error in errors:
                    flash(error, 'error')
                return _render_agent_auth(shop, 'signup')

            agent = StorefrontAgent(
                storefront_id=shop.id,
                display_name=display_name,
                email=email,
                phone=phone or None,
                path_slug=_available_agent_path(display_name, shop.id),
                status='pending',
            )
            agent.set_password(password)
            db.session.add(agent)
            db.session.flush()
            db.session.add(StorefrontAgentWallet(
                storefront_agent_id=agent.id,
                prepaid_balance=Decimal('0.00'),
                earnings_balance=Decimal('0.00'),
            ))
            db.session.add(Notification(
                user_id=shop.owner_id,
                message=f'New shop-agent signup request from {display_name}.',
                type='info',
                link='/storefront/application',
            ))
            _record_storefront_activity(
                shop.id, 'agent', agent.id, 'agent_signup',
                f'{display_name} requested shop membership.',
            )
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash('That email or shop path was just claimed. Please use different details.', 'error')
                return _render_agent_auth(shop, 'signup')
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = shop.id
            flash('Account created. Your shop owner must approve your membership before your path is public.', 'success')
            return redirect('/dashboard')
        return _render_agent_auth(shop, 'signup')

    if path == 'login':
        if request.method == 'POST':
            if not _valid_agent_csrf(shop):
                return _render_agent_auth(shop, 'login', 400)
            email = normalize_email(request.form.get('email', ''))
            password = request.form.get('password', '')
            owner = User.query.filter(
                db.func.lower(User.email) == email,
                User.id == shop.owner_id,
                User.role == 'agent',
                User.is_active.is_(True),
                User.is_approved.is_(True),
            ).first()
            if owner and owner.check_password(password):
                session.clear()
                if owner.two_fa_enabled:
                    from app.routes.auth import _send_otp
                    session['storefront_pending_owner_id'] = owner.id
                    session['storefront_pending_owner_storefront_id'] = shop.id
                    if not _send_otp(owner):
                        session.clear()
                        flash('Could not send a verification code. Please try again or contact support.', 'error')
                        return _render_agent_auth(shop, 'login', 503)
                    return redirect('/verify-otp')
                session['storefront_owner_id'] = owner.id
                session['storefront_owner_storefront_id'] = shop.id
                return redirect('/dashboard')
            agent = StorefrontAgent.query.filter_by(
                storefront_id=shop.id, email=email
            ).first()
            if not agent or not agent.check_password(password) or agent.status in ('suspended', 'deleted'):
                flash('Invalid email or password.', 'error')
                return _render_agent_auth(shop, 'login')
            session.clear()
            session['storefront_agent_id'] = agent.id
            session['storefront_agent_storefront_id'] = shop.id
            return redirect('/dashboard')
        return _render_agent_auth(shop, 'login')

    if path == 'verify-otp':
        owner_id = session.get('storefront_pending_owner_id')
        if session.get('storefront_pending_owner_storefront_id') != shop.id or not owner_id:
            return redirect('/login')
        if request.method == 'POST':
            if not _valid_agent_csrf(shop):
                return _render_agent_auth(shop, 'otp', 400)
            from app.models import OTPCode
            code = request.form.get('code', '').strip()
            otp = OTPCode.query.filter_by(
                user_id=owner_id, code=code, used=False
            ).filter(OTPCode.expires_at > datetime.utcnow()).first()
            if otp:
                otp.used = True
                db.session.commit()
                session.pop('storefront_pending_owner_id', None)
                session.pop('storefront_pending_owner_storefront_id', None)
                session['storefront_owner_id'] = owner_id
                session['storefront_owner_storefront_id'] = shop.id
                return redirect('/dashboard')
            flash('Invalid or expired code.', 'error')
        return _render_agent_auth(shop, 'otp')

    if path == 'logout':
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            return _render_agent_auth(shop, 'login', 400)
        if session.get('storefront_agent_storefront_id') == shop.id:
            session.pop('storefront_agent_id', None)
            session.pop('storefront_agent_storefront_id', None)
        if session.get('storefront_owner_storefront_id') == shop.id:
            session.pop('storefront_owner_id', None)
            session.pop('storefront_owner_storefront_id', None)
        return redirect('/')

    if path == 'account/password':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/settings')
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')
        if not owner.check_password(current_password):
            flash('Your current password is incorrect.', 'error')
        elif len(new_password) < 10:
            flash('The new password must be at least 10 characters.', 'error')
        elif new_password != confirm_password:
            flash('The new passwords do not match.', 'error')
        else:
            owner.set_password(new_password)
            db.session.commit()
            flash('Your BDOZ account password has been updated.', 'success')
        return redirect('/dashboard/settings')

    delete_agent_match = re.fullmatch(r'agents/(\d+)/delete', path)
    if delete_agent_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/agents')
        agent = StorefrontAgent.query.filter_by(
            id=int(delete_agent_match.group(1)),
            storefront_id=shop.id,
        ).first_or_404()
        agent.status = 'deleted'
        for price_row in StorefrontAgentPrice.query.filter_by(
            storefront_agent_id=agent.id,
            is_active=True,
        ).all():
            price_row.is_active = False
        if session.get('storefront_agent_id') == agent.id:
            session.pop('storefront_agent_id', None)
            session.pop('storefront_agent_storefront_id', None)
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'agent_deleted',
            f'{agent.display_name} ({agent.email}).',
        )
        db.session.commit()
        flash('Agent access was deleted. Order history is retained for your records.', 'success')
        return redirect('/dashboard/agents')

    if path == 'dashboard/support' and request.method == 'POST':
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return redirect('/login')
        if not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/support')
        subject = request.form.get('subject', '').strip()
        message = request.form.get('message', '').strip()
        if not subject or len(subject) > 160 or not message or len(message) > 5000:
            flash('Enter a subject and message within the supported lengths.', 'error')
            return redirect('/dashboard/support')
        ticket = StorefrontSupportTicket(
            storefront_id=shop.id,
            storefront_agent_id=agent.id,
            subject=subject,
            message=message,
        )
        db.session.add(ticket)
        db.session.flush()
        _record_storefront_activity(
            shop.id, 'agent', agent.id, 'support_ticket_created',
            f'Ticket {ticket.id}: {subject}',
        )
        db.session.commit()
        flash('Support ticket sent to the shop owner.', 'success')
        return redirect('/dashboard/support')

    support_reply_match = re.fullmatch(r'support/tickets/(\d+)/reply', path)
    if support_reply_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/support-tickets')
        ticket = StorefrontSupportTicket.query.filter_by(
            id=int(support_reply_match.group(1)),
            storefront_id=shop.id,
        ).first_or_404()
        response_text = request.form.get('owner_response', '').strip()
        action = request.form.get('action', 'reply').strip()
        if len(response_text) > 5000 or (action == 'reply' and not response_text):
            flash('Enter a response of at most 5,000 characters.', 'error')
            return redirect('/dashboard/support-tickets')
        if response_text:
            ticket.owner_response = response_text
        ticket.status = 'resolved' if action == 'resolve' else 'open'
        ticket.updated_at = datetime.utcnow()
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'support_ticket_updated',
            f'Ticket {ticket.id} marked {ticket.status}.',
        )
        db.session.commit()
        flash('Support ticket updated.', 'success')
        return redirect('/dashboard/support-tickets')

    if path == 'announcements' and request.method == 'POST':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/announcements')
        title = request.form.get('title', '').strip()
        body = request.form.get('body', '').strip()
        if not title or len(title) > 160 or not body or len(body) > 3000:
            flash('Enter an announcement title and message within the supported lengths.', 'error')
            return redirect('/dashboard/announcements')
        db.session.add(StorefrontAnnouncement(
            storefront_id=shop.id,
            owner_id=owner.id,
            title=title,
            body=body,
        ))
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'announcement_created', title,
        )
        db.session.commit()
        flash('Announcement posted for your shop agents.', 'success')
        return redirect('/dashboard/announcements')

    if path == 'bundle-status' and request.method == 'POST':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/bundle-status')
        network = request.form.get('network', '').strip().upper()
        attribute = {
            'MTN': 'mtn_available',
            'AT': 'at_available',
            'TEL': 'tel_available',
        }.get(network)
        value = request.form.get('available', '')
        if not attribute or value not in ('0', '1'):
            flash('Choose a valid network availability setting.', 'error')
            return redirect('/dashboard/bundle-status')
        setattr(shop, attribute, value == '1')
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'network_availability_updated',
            f'{network} marked {"available" if value == "1" else "out of stock"}.',
        )
        db.session.commit()
        flash(
            f'{network} marked {"available" if value == "1" else "out of stock"}.',
            'success',
        )
        return redirect('/dashboard/bundle-status')

    if path == 'promo-codes' and request.method == 'POST':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/promo-codes')
        action = request.form.get('action', 'create').strip()
        if action == 'deactivate':
            promo = StorefrontBundlePromoCode.query.filter_by(
                id=request.form.get('code_id', type=int),
                storefront_id=shop.id,
            ).first()
            if not promo:
                flash('That promo code was not found in this shop.', 'error')
            else:
                promo.is_active = False
                _record_storefront_activity(
                    shop.id, 'owner', owner.id, 'bundle_promo_deactivated',
                    f'{promo.code} ({promo.network} {promo.volume}).',
                )
                db.session.commit()
                flash('Promo code deactivated.', 'success')
            return redirect('/dashboard/promo-codes')
        if action != 'create':
            flash('Choose a valid promo-code action.', 'error')
            return redirect('/dashboard/promo-codes')

        network = request.form.get('network', '').strip().upper()
        volume = (request.form.get('volume') or '').strip().upper()
        try:
            max_uses = int((request.form.get('max_uses') or '1').strip())
            count = int((request.form.get('count') or '1').strip())
        except ValueError:
            max_uses = 0
            count = 0
        expiry_input = request.form.get('expires_at', '').strip()
        expires_at = None
        if expiry_input:
            try:
                expires_at = datetime.strptime(
                    expiry_input, '%Y-%m-%d'
                ) + timedelta(days=1, microseconds=-1)
            except ValueError:
                flash('Enter a valid expiry date.', 'error')
                return redirect('/dashboard/promo-codes')
        available_bundles = _bdoz_bundle_costs()
        if (
            network not in ('MTN', 'AT', 'TEL')
            or (network, volume) not in available_bundles
            or not _storefront_network_available(shop, network)
            or not 1 <= max_uses <= 100
            or not 1 <= count <= 50
            or (expires_at is not None and expires_at.date() < datetime.utcnow().date())
        ):
            flash('Choose an available network and bundle, set 1–100 uses and 1–50 codes, and use a future expiry date.', 'error')
            return redirect('/dashboard/promo-codes')
        promos = []
        for _ in range(count):
            code = secrets.token_hex(8).upper()
            while StorefrontBundlePromoCode.query.filter_by(
                storefront_id=shop.id, code=code
            ).first():
                code = secrets.token_hex(8).upper()
            promos.append(StorefrontBundlePromoCode(
                storefront_id=shop.id,
                created_by=owner.id,
                code=code,
                network=network,
                volume=volume,
                max_uses=max_uses,
                expires_at=expires_at,
            ))
        db.session.add_all(promos)
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'bundle_promo_codes_generated',
            f'{count} {network} {volume} code(s), {max_uses} use(s) each.',
        )
        db.session.commit()
        flash(f'{count} {network} {volume} promo code(s) generated.', 'success')
        return redirect('/dashboard/promo-codes')

    if path == 'promo/claim':
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/claim-promo')
        code = request.form.get('code', '').strip().upper()
        phone = re.sub(r'\D', '', request.form.get('phone', '').strip())
        if phone.startswith('233') and len(phone) == 12:
            phone = '0' + phone[3:]
        if not re.fullmatch(r'0\d{9}', phone):
            flash('Enter a valid 10-digit recipient phone number.', 'error')
            return redirect('/dashboard/claim-promo')
        promo = StorefrontBundlePromoCode.query.filter_by(
            storefront_id=shop.id,
            code=code,
        ).with_for_update().first()
        if (
            not promo
            or not promo.is_active
            or promo.uses >= promo.max_uses
            or (promo.expires_at and promo.expires_at <= datetime.utcnow())
        ):
            flash('That promo code is invalid, expired, or fully used.', 'error')
            return redirect('/dashboard/claim-promo')
        existing_claim = StorefrontBundlePromoClaim.query.filter_by(
            promo_code_id=promo.id,
            storefront_agent_id=agent.id,
        ).filter(
            StorefrontBundlePromoClaim.status.in_(('processing', 'claimed'))
        ).first()
        if existing_claim:
            flash('You have already claimed this code or its delivery is still processing.', 'error')
            return redirect('/dashboard/claim-promo')
        if not _storefront_network_available(shop, promo.network):
            flash(f'{promo.network} is currently marked out of stock by the shop.', 'error')
            return redirect('/dashboard/claim-promo')

        from app.routes.dashboard import _network_mismatch_error
        mismatch = _network_mismatch_error(promo.network, phone)
        if mismatch:
            flash(mismatch, 'error')
            return redirect('/dashboard/claim-promo')

        reference = 'SFP' + secrets.token_hex(14).upper()
        order = StorefrontOrder(
            reference=reference,
            paystack_ref=reference,
            storefront_id=shop.id,
            storefront_agent_id=agent.id,
            network=promo.network,
            volume=promo.volume,
            recipient=phone,
            customer_email=agent.email,
            amount=Decimal('0.00'),
            charge_amount=Decimal('0.00'),
            cost=Decimal('0.00'),
            shop_earning=Decimal('0.00'),
            owner_earning=Decimal('0.00'),
            agent_earning=Decimal('0.00'),
            payment_mode='promo',
            payment_status='paid',
            status='processing',
        )
        db.session.add(order)
        db.session.flush()
        claim = StorefrontBundlePromoClaim(
            promo_code_id=promo.id,
            storefront_agent_id=agent.id,
            storefront_order_id=order.id,
            phone=phone,
            status='processing',
        )
        db.session.add(claim)
        promo.uses += 1
        _record_storefront_delivery_event(
            order, 'processing', 'promo',
            'Promo code accepted. Your free bundle is being delivered.',
        )
        _record_storefront_activity(
            shop.id, 'agent', agent.id, 'bundle_promo_claim_started',
            f'{agent.display_name} claimed {promo.code} for {phone}.',
        )
        db.session.commit()

        try:
            from app.services.provider import place_order
            result = place_order(promo.network, promo.volume, phone, reference)
        except Exception:
            current_app.logger.exception(
                'Storefront promo delivery failed for claim %s', reference
            )
            result = {'status': 0, 'message': 'Provider request failed.'}
        if result.get('status') == 1:
            order.status = 'pending'
            order.provider = result.get('provider', 'elsbee')
            order.provider_ref = str(result.get('order_id') or '')
            claim.status = 'claimed'
            _record_storefront_delivery_event(order, 'pending', 'provider')
            _record_storefront_activity(
                shop.id, 'agent', agent.id, 'bundle_promo_claimed',
                f'{agent.display_name} redeemed {promo.code}.',
            )
            db.session.commit()
            flash(f'{promo.network} {promo.volume} promo bundle is on its way to {phone}.', 'success')
        else:
            promo.uses = max(0, promo.uses - 1)
            order.status = 'failed'
            order.payment_status = 'failed'
            claim.status = 'failed'
            _record_storefront_delivery_event(
                order, 'failed', 'provider',
                'Promo code delivery failed. The code use has been restored; contact the shop owner if this continues.',
            )
            db.session.commit()
            flash('Promo delivery failed. The code use has been restored; please try again.', 'error')
        return redirect('/dashboard/claim-promo')

    wallet_topup_init = 'dashboard/topup/init'
    if path == wallet_topup_init:
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return jsonify({'error': 'An active shop-agent account is required.'}), 403
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            return jsonify({'error': 'This form expired. Reload and try again.'}), 400
        data = request.get_json(silent=True) or {}
        try:
            amount = Decimal(str(data.get('amount') or '0'))
        except InvalidOperation:
            return jsonify({'error': 'Enter a valid top-up amount.'}), 400
        if (
            not amount.is_finite()
            or amount < Decimal('1.00')
            or amount > Decimal('9999999999.99')
            or amount != amount.quantize(Decimal('0.01'))
        ):
            return jsonify({'error': 'Top-ups must be at least GH₵1.00 with up to two decimal places.'}), 400
        if not os.environ.get('PAYSTACK_SECRET_KEY', '').strip():
            return jsonify({'error': 'Paystack top-ups are not configured.'}), 503
        from app.services.commission import add_paystack_fee
        reference = 'SFT' + secrets.token_hex(16).upper()
        topup = StorefrontAgentTopup(
            reference=reference,
            paystack_ref=reference,
            storefront_agent_id=agent.id,
            amount=amount,
            charge_amount=add_paystack_fee(amount),
            status='awaiting_payment',
        )
        db.session.add(topup)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            current_app.logger.exception(
                'Could not create shop-agent top-up for agent %s', agent.id
            )
            return jsonify({'error': 'Could not start the top-up. Please try again.'}), 503
        return jsonify({
            'reference': topup.reference,
            'amount': float(topup.amount),
            'charge_amount': float(topup.charge_amount),
        })

    topup_card_match = re.fullmatch(r'dashboard/topup/card/([A-Z0-9]+)', path, re.IGNORECASE)
    if topup_card_match:
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return jsonify({'error': 'An active shop-agent account is required.'}), 403
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            return jsonify({'error': 'This form expired. Reload and try again.'}), 400
        topup = StorefrontAgentTopup.query.filter_by(
            reference=topup_card_match.group(1).upper(),
            storefront_agent_id=agent.id,
            status='awaiting_payment',
        ).first()
        if not topup:
            return jsonify({'error': 'Pending top-up not found.'}), 404
        from app.services.paystack import initialize_card
        callback_url = (
            request.url_root.rstrip('/')
            + '/dashboard/topup/result?reference=' + topup.reference
        )
        try:
            result = initialize_card(
                agent.email,
                int(Decimal(str(topup.charge_amount)) * 100),
                topup.paystack_ref,
                callback_url,
            )
        except Exception:
            current_app.logger.exception(
                'Could not initialize Paystack card top-up %s', topup.reference
            )
            return jsonify({'error': 'Could not start card payment. Please try again.'}), 502
        details = result.get('data') or {}
        if result.get('status') is True and details.get('authorization_url'):
            return jsonify({'authorization_url': details['authorization_url']})
        current_app.logger.error(
            'Paystack rejected shop-agent top-up initialization %s: %s',
            topup.reference, result.get('message', 'unknown error'),
        )
        return jsonify({'error': result.get('message') or 'Could not start card payment.'}), 502

    topup_momo_match = re.fullmatch(r'dashboard/topup/momo/([A-Z0-9]+)', path, re.IGNORECASE)
    if topup_momo_match:
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return jsonify({'error': 'An active shop-agent account is required.'}), 403
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            return jsonify({'error': 'This form expired. Reload and try again.'}), 400
        topup = StorefrontAgentTopup.query.filter_by(
            reference=topup_momo_match.group(1).upper(),
            storefront_agent_id=agent.id,
            status='awaiting_payment',
        ).first()
        if not topup:
            return jsonify({'error': 'Pending top-up not found.'}), 404
        data = request.get_json(silent=True) or {}
        from app.services.paystack import (
            charge_mobile_money, detect_momo_provider, normalize_local_phone,
        )
        payer = normalize_local_phone(data.get('payer') or '')
        provider = detect_momo_provider(payer)
        if not re.fullmatch(r'0\d{9}', payer) or not provider:
            return jsonify({'error': 'Enter a valid Ghanaian MoMo number.'}), 400
        try:
            result = charge_mobile_money(
                agent.email,
                int(Decimal(str(topup.charge_amount)) * 100),
                topup.paystack_ref,
                payer,
                provider,
            )
        except Exception:
            current_app.logger.exception(
                'Could not start Paystack MoMo top-up %s', topup.reference
            )
            return jsonify({'error': 'Could not send the MoMo payment request.'}), 502
        details = result.get('data') or {}
        gateway_status = str(details.get('status') or '').lower()
        if result.get('status') is True or gateway_status in (
            'pending', 'pay_offline', 'send_otp', 'open_url', 'success'
        ):
            if gateway_status == 'success':
                from app.services.paystack import verify_transaction
                try:
                    verified = verify_transaction(topup.paystack_ref, timeout=5)
                except Exception:
                    current_app.logger.exception(
                        'Could not verify immediate MoMo top-up %s', topup.reference
                    )
                    return jsonify({'error': 'Payment verification is unavailable.'}), 503
                if (
                    verified.get('status') is not True
                    or not _settle_storefront_agent_topup(topup, verified.get('data') or {})
                ):
                    return jsonify({'error': 'MoMo payment could not be verified.'}), 409
            return jsonify({
                'status': 'success' if gateway_status == 'success' else 'pending',
                'reference': topup.reference,
                'display_text': details.get('display_text')
                    or 'Approve the payment request on your phone.',
            })
        return jsonify({
            'error': result.get('message') or details.get('message')
                or 'Could not send the MoMo payment request.',
        }), 400

    topup_status_match = re.fullmatch(r'dashboard/topup/status/([A-Z0-9]+)', path, re.IGNORECASE)
    if topup_status_match:
        if request.method != 'GET':
            return jsonify({'error': 'Method not allowed.'}), 405
        agent = _shop_agent_for_session(shop)
        if not agent:
            return jsonify({'error': 'Shop-agent sign-in required.'}), 401
        topup = StorefrontAgentTopup.query.filter_by(
            reference=topup_status_match.group(1).upper(),
            storefront_agent_id=agent.id,
        ).first_or_404()
        if topup.status == 'completed':
            return jsonify({'status': 'success', 'amount': float(topup.amount)})
        if topup.status != 'awaiting_payment':
            return jsonify({'status': 'failed', 'message': 'This top-up is no longer pending.'})
        from app.services.paystack import verify_transaction
        try:
            verified = verify_transaction(topup.paystack_ref, timeout=5)
        except Exception:
            current_app.logger.exception(
                'Could not verify shop-agent top-up %s', topup.reference
            )
            return jsonify({'status': 'error', 'message': 'Payment verification is unavailable.'}), 503
        payment = verified.get('data') or {}
        gateway_status = str(payment.get('status') or '').lower()
        if verified.get('status') is True and gateway_status == 'success':
            if not _settle_storefront_agent_topup(topup, payment):
                return jsonify({'status': 'error', 'message': 'Payment details did not match.'}), 409
            return jsonify({'status': 'success', 'amount': float(topup.amount)})
        if verified.get('status') is True and gateway_status in ('failed', 'abandoned'):
            topup.status = 'failed'
            db.session.commit()
            return jsonify({'status': 'failed', 'message': 'Payment was not completed.'})
        return jsonify({'status': 'pending', 'message': 'Waiting for Paystack confirmation.'})

    if path == 'dashboard/topup/result':
        if request.method != 'GET':
            return jsonify({'error': 'Method not allowed.'}), 405
        agent = _shop_agent_for_session(shop)
        reference = request.args.get('reference', '').strip().upper()
        topup = StorefrontAgentTopup.query.filter_by(
            reference=reference,
            storefront_agent_id=agent.id if agent else 0,
        ).first()
        if not agent or not topup:
            flash('That shop-agent top-up was not found.', 'error')
            return redirect('/dashboard/wallet')
        from app.services.paystack import verify_transaction
        try:
            verified = verify_transaction(topup.paystack_ref, timeout=5)
        except Exception:
            current_app.logger.exception(
                'Could not verify returned shop-agent top-up %s', topup.reference
            )
            flash('Payment verification is temporarily unavailable. Check your wallet again shortly.', 'error')
            return redirect('/dashboard/wallet')
        payment = verified.get('data') or {}
        if verified.get('status') is True and _settle_storefront_agent_topup(topup, payment):
            flash('Top-up confirmed and added to your prepaid wallet.', 'success')
        else:
            flash('Top-up is not confirmed yet. Check your wallet again shortly.', 'error')
        return redirect('/dashboard/wallet')

    if path == 'dashboard/withdraw':
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/withdraw')
        try:
            amount = Decimal((request.form.get('amount') or '').strip())
        except InvalidOperation:
            amount = Decimal('0')
        from app.services.paystack import normalize_local_phone
        momo_number = normalize_local_phone(request.form.get('momo_number', ''))
        momo_network = request.form.get('momo_network', '').strip().upper()
        wallet = _get_storefront_agent_wallet(agent, create=True, lock=True)
        if (
            not amount.is_finite()
            or amount <= 0
            or amount != amount.quantize(Decimal('0.01'))
            or amount > Decimal(str(wallet.earnings_balance))
            or not re.fullmatch(r'0\d{9}', momo_number)
            or momo_network not in ('MTN', 'AT', 'TEL')
        ):
            flash('Enter a valid payout amount, MoMo number, and network within your available earnings.', 'error')
            return redirect('/dashboard/withdraw')
        reference = 'SFP' + secrets.token_hex(13).upper()
        payout = StorefrontAgentPayoutRequest(
            reference=reference,
            storefront_id=shop.id,
            storefront_agent_id=agent.id,
            amount=amount,
            momo_number=momo_number,
            momo_network=momo_network,
            handler=shop.agent_payout_handler if shop.agent_payout_handler in ('owner', 'admin') else 'owner',
            status='pending',
        )
        if not _apply_agent_wallet_change(
            agent, reference, 'earnings', -amount, 'payout_reserved'
        ):
            db.session.rollback()
            flash('Your earnings balance changed. Review it and try again.', 'error')
            return redirect('/dashboard/withdraw')
        db.session.add(payout)
        _record_storefront_activity(
            shop.id, 'agent', agent.id, 'agent_payout_requested',
            f'{reference}: GH₵{amount:.2f} to {momo_network} {momo_number}.',
        )
        db.session.commit()
        flash('Withdrawal request submitted for review.', 'success')
        return redirect('/dashboard/withdraw')

    agent_payout_review_match = re.fullmatch(r'agent-payouts/(\d+)/review', path)
    if agent_payout_review_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/withdrawals')
        payout = StorefrontAgentPayoutRequest.query.filter_by(
            id=int(agent_payout_review_match.group(1)),
            storefront_id=shop.id,
            handler='owner',
            status='pending',
        ).with_for_update().first()
        if not payout:
            flash('Pending shop-agent payout request not found.', 'error')
            return redirect('/dashboard/withdrawals')
        decision = request.form.get('decision', '').strip()
        if decision == 'paid':
            payment_reference = request.form.get('payment_reference', '').strip()
            if not payment_reference or len(payment_reference) > 100:
                flash('Enter the external MoMo payment reference.', 'error')
                return redirect('/dashboard/withdrawals')
            payout.status = 'paid'
            payout.payment_reference = payment_reference
        elif decision == 'reject':
            reason = request.form.get('reason', '').strip()
            if not reason or len(reason) > 500:
                flash('Enter a reason of at most 500 characters.', 'error')
                return redirect('/dashboard/withdrawals')
            if not _apply_agent_wallet_change(
                payout.agent, payout.reference, 'earnings',
                payout.amount, 'payout_reversal',
            ):
                db.session.rollback()
                current_app.logger.error(
                    'Could not release reserved shop-agent payout %s',
                    payout.reference,
                )
                flash('The reserved agent earnings could not be restored; contact support.', 'error')
                return redirect('/dashboard/withdrawals')
            payout.status = 'rejected'
            payout.review_note = reason
        else:
            flash('Choose whether to mark the payout paid or reject it.', 'error')
            return redirect('/dashboard/withdrawals')
        payout.reviewed_by = owner.id
        payout.reviewed_at = datetime.utcnow()
        db.session.commit()
        flash('Shop-agent payout request updated.', 'success')
        return redirect('/dashboard/withdrawals')

    if path == 'dashboard/bulk-order':
        agent = _shop_agent_for_session(shop)
        if not agent or agent.status != 'active':
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/bulk-order')
        network = request.form.get('network', '').strip().upper()
        volume = request.form.get('volume', '').strip()
        bundle_choice = request.form.get('bundle', '').strip()
        if bundle_choice:
            network, separator, volume = bundle_choice.partition('|')
            network = network.strip().upper()
            volume = volume.strip()
            if not separator:
                flash('Choose a valid bundle.', 'error')
                return redirect('/dashboard/bulk-order')
        recipients = [
            re.sub(r'\D', '', value.strip())
            for value in re.split(r'[\n,]+', request.form.get('numbers', ''))
            if value.strip()
        ]
        if len(recipients) > 50 or not recipients:
            flash('Enter between 1 and 50 recipient numbers.', 'error')
            return redirect('/dashboard/bulk-order')
        if len(set(recipients)) != len(recipients):
            flash('Remove duplicate recipient numbers before submitting.', 'error')
            return redirect('/dashboard/bulk-order')
        if network not in ('MTN', 'AT', 'TEL') or any(
            not re.fullmatch(r'0\d{9}', recipient) for recipient in recipients
        ):
            flash('Choose a network and enter valid 10-digit recipient numbers.', 'error')
            return redirect('/dashboard/bulk-order')
        bundle = StorefrontBundle.query.filter_by(
            storefront_id=shop.id,
            network=network,
            volume=volume,
            is_active=True,
        ).first()
        cost = _bdoz_bundle_costs().get((network, volume))
        if not bundle or cost is None:
            flash('That bundle is not available in this shop.', 'error')
            return redirect('/dashboard/bulk-order')
        if not _storefront_network_available(shop, network):
            flash(f'{network} is currently marked out of stock by the shop.', 'error')
            return redirect('/dashboard/bulk-order')
        from app.routes.dashboard import _network_mismatch_error
        if any(_network_mismatch_error(network, recipient) for recipient in recipients):
            flash('One or more recipient numbers do not match the selected network.', 'error')
            return redirect('/dashboard/bulk-order')
        wallet = _get_storefront_agent_wallet(agent, create=True, lock=True)
        total_cost = cost * len(recipients)
        if Decimal(str(wallet.prepaid_balance)) < total_cost:
            flash(
                f'Insufficient prepaid balance. GH₵{total_cost:.2f} is required.',
                'error',
            )
            return redirect('/dashboard/topup')

        from app.services.provider import _duplicate_order_exists, place_order
        references = []
        for recipient in recipients:
            today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            storefront_duplicate = StorefrontOrder.query.filter(
                StorefrontOrder.recipient == recipient,
                StorefrontOrder.network == network,
                StorefrontOrder.status.in_(('pending', 'processing', 'on_hold')),
                StorefrontOrder.created_at >= today,
            ).first()
            if _duplicate_order_exists(recipient, network) or storefront_duplicate:
                db.session.rollback()
                flash(
                    f'A recent order for {recipient} is already processing. No bulk order was placed.',
                    'error',
                )
                return redirect('/dashboard/bulk-order')
            reference = 'SFB' + secrets.token_hex(14).upper()
            order = StorefrontOrder(
                reference=reference,
                paystack_ref=reference,
                storefront_id=shop.id,
                storefront_agent_id=agent.id,
                network=network,
                volume=volume,
                recipient=recipient,
                customer_email=agent.email,
                amount=cost,
                charge_amount=cost,
                cost=cost,
                shop_earning=Decimal('0.00'),
                owner_earning=Decimal('0.00'),
                agent_earning=Decimal('0.00'),
                payment_mode='agent_wallet',
                payment_status='paid',
                status='processing',
            )
            if not _apply_agent_wallet_change(
                agent, reference, 'prepaid', -cost, 'bulk_order_debit'
            ):
                db.session.rollback()
                flash('The prepaid wallet balance changed. Review it and try again.', 'error')
                return redirect('/dashboard/bulk-order')
            db.session.add(order)
            _record_storefront_delivery_event(order, 'processing', 'agent')
            db.session.commit()
            try:
                result = place_order(network, volume, recipient, reference)
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    'Shop-agent bulk fulfillment failed for order %s', reference
                )
                result = {'status': 0, 'message': 'Provider request failed.'}
            order = StorefrontOrder.query.filter_by(reference=reference).first()
            if not order:
                current_app.logger.error(
                    'Shop-agent bulk order %s disappeared after provider request',
                    reference,
                )
                continue
            if result.get('status') == 1:
                order.status = 'pending'
                order.provider = result.get('provider', 'elsbee')
                order.provider_ref = str(result.get('order_id') or '')
                _record_storefront_delivery_event(order, 'pending', 'provider')
            else:
                order.status = 'failed'
                order.payment_status = 'failed'
                _record_storefront_delivery_event(order, 'failed', 'provider')
                if not _apply_agent_wallet_change(
                    agent, reference, 'prepaid', cost, 'bulk_order_refund'
                ):
                    db.session.rollback()
                    current_app.logger.error(
                        'Could not refund prepaid balance for failed order %s',
                        reference,
                    )
                    flash('A failed order could not be refunded automatically; contact shop support.', 'error')
                    return redirect('/dashboard/orders')
            db.session.commit()
            references.append(reference)
        flash(
            f'{len(references)} bulk orders submitted. Track them in My Orders.',
            'success' if references else 'error',
        )
        return redirect('/dashboard/orders')

    if path == 'shop-style':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard')
        shop.theme_style = 'light' if shop.theme_style == 'dark' else 'dark'
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'shop_style_changed',
            f'Shop style changed to {shop.theme_style}.',
        )
        db.session.commit()
        flash(f'{shop.theme_style.title()} shop style enabled.', 'success')
        return redirect('/dashboard')

    if path == 'dashboard/orders/place':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/all-orders')
        bundle_choice = request.form.get('bundle', '').strip()
        network, separator, volume = bundle_choice.partition('|')
        network = network.strip().upper()
        volume = volume.strip()
        recipient = re.sub(r'\D', '', request.form.get('recipient', '').strip())
        payment_method = request.form.get('payment_method', '').strip()
        costs = _bdoz_bundle_costs()
        bundle = StorefrontBundle.query.filter_by(
            storefront_id=shop.id,
            network=network,
            volume=volume,
            is_active=True,
        ).first()
        cost = costs.get((network, volume))
        if (
            not separator or not bundle or cost is None
            or not _storefront_network_available(shop, network)
            or not re.fullmatch(r'0\d{9}', recipient)
            or payment_method not in ('wallet', 'paystack')
        ):
            flash('Choose an available shop bundle, enter a valid recipient, and select a payment method.', 'error')
            return redirect('/dashboard/all-orders')
        from app.routes.dashboard import _network_mismatch_error
        if _network_mismatch_error(network, recipient):
            flash('The recipient number does not match the selected network.', 'error')
            return redirect('/dashboard/all-orders')
        if _storefront_active_order_exists(recipient, network):
            flash('A recent order for this recipient and network is already processing.', 'error')
            return redirect('/dashboard/all-orders')

        reference = 'SFO' + secrets.token_hex(14).upper()
        charge_amount = cost
        if payment_method == 'paystack':
            from app.services.commission import add_paystack_fee
            charge_amount = add_paystack_fee(cost)
        order = StorefrontOrder(
            reference=reference,
            paystack_ref=reference,
            storefront_id=shop.id,
            network=network,
            volume=volume,
            recipient=recipient,
            customer_email=owner.email,
            amount=cost,
            charge_amount=charge_amount,
            cost=cost,
            shop_earning=Decimal('0.00'),
            owner_earning=Decimal('0.00'),
            agent_earning=Decimal('0.00'),
            payment_mode='owner_wallet' if payment_method == 'wallet' else 'owner_paystack',
            payment_status='awaiting_payment',
            status='processing' if payment_method == 'wallet' else 'awaiting_payment',
        )
        db.session.add(order)
        _record_storefront_delivery_event(
            order,
            'processing' if payment_method == 'wallet' else 'awaiting_payment',
            'owner',
        )
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'owner_order_created',
            f'{reference}: {network} {volume} to {recipient} via {payment_method}.',
        )
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            current_app.logger.exception(
                'Could not create owner order for storefront %s', shop.id
            )
            flash('Could not create this order. Please try again.', 'error')
            return redirect('/dashboard/all-orders')

        if payment_method == 'wallet':
            success, message = _submit_owner_storefront_order(
                order, owner, charge_wallet=True
            )
            flash(message, 'success' if success else 'error')
            return redirect('/dashboard/all-orders')

        success, result = _start_owner_storefront_paystack(order, owner)
        if success:
            return redirect(result)
        order.status = 'failed'
        order.payment_status = 'failed'
        _record_storefront_delivery_event(order, 'failed', 'paystack', result)
        db.session.commit()
        flash(result, 'error')
        return redirect('/dashboard/all-orders')

    retry_owner_order_match = re.fullmatch(r'dashboard/orders/(\d+)/retry', path)
    if retry_owner_order_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/all-orders')
        order = StorefrontOrder.query.filter_by(
            id=int(retry_owner_order_match.group(1)),
            storefront_id=shop.id,
        ).with_for_update().first()
        latest = DeliveryStatusEvent.query.filter_by(storefront_order_id=order.id).order_by(
            DeliveryStatusEvent.id.desc()
        ).first() if order else None
        if not _owner_order_retry_allowed(order, latest):
            flash('This owner order is not eligible for retry. Ask BDOZ support to confirm its provider status first.', 'error')
            return redirect('/dashboard/all-orders')

        if order.payment_mode == 'owner_paystack' and order.payment_status == 'failed':
            order.paystack_ref = 'SFP' + secrets.token_hex(14).upper()
            order.status = 'awaiting_payment'
            order.payment_status = 'awaiting_payment'
            _record_storefront_delivery_event(
                order, 'awaiting_payment', 'owner', 'Retrying Paystack payment.'
            )
            db.session.commit()
            success, result = _start_owner_storefront_paystack(order, owner)
            if success:
                return redirect(result)
            order.status = 'failed'
            order.payment_status = 'failed'
            _record_storefront_delivery_event(order, 'failed', 'paystack', result)
            db.session.commit()
            flash(result, 'error')
            return redirect('/dashboard/all-orders')

        provider_reference = 'SFR' + secrets.token_hex(14).upper()
        success, message = _submit_owner_storefront_order(
            order,
            owner,
            charge_wallet=order.payment_mode == 'owner_wallet',
            provider_reference=provider_reference,
        )
        flash(message, 'success' if success else 'error')
        return redirect('/dashboard/all-orders')

    if path == 'dashboard/advertisements':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if not db.inspect(db.session.connection()).has_table(StorefrontAdvertisement.__tablename__):
            current_app.logger.error('Storefront advertisements table is missing; run the storefront database repair.')
            flash('Flyer management needs a database update. Ask BDOZ to create the missing storefront commerce tables.', 'error')
            return redirect('/dashboard')
        if request.method == 'POST':
            if not _valid_agent_csrf(shop):
                flash('This form expired. Reload and try again.', 'error')
                return redirect('/dashboard/advertisements')
            action = request.form.get('action', '')
            if action == 'delete':
                advertisement = StorefrontAdvertisement.query.filter_by(
                    id=request.form.get('advertisement_id', type=int), storefront_id=shop.id
                ).first()
                if not advertisement:
                    flash('Flyer not found.', 'error')
                else:
                    db.session.delete(advertisement)
                    db.session.commit()
                    flash('Flyer removed.', 'success')
            elif action == 'create':
                from urllib.parse import urlsplit
                note = request.form.get('note', '').strip()
                social_url = request.form.get('social_url', '').strip()
                try:
                    parsed_url = urlsplit(social_url)
                    valid_url = (
                        parsed_url.scheme.lower() in ('https', 'http') and parsed_url.hostname
                        and not parsed_url.username and not parsed_url.password
                        and parsed_url.port != 0
                        and '\\' not in social_url
                        and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in social_url)
                    )
                except ValueError:
                    valid_url = False
                image_file = request.files.get('flyer')
                image = image_file.stream.read(MAX_FLYER_BYTES + 1) if image_file and image_file.filename else b''
                image_mime = _flyer_image_mime(image)
                if not note or len(note) > 240 or len(social_url) > 500 or not valid_url:
                    flash('Enter a short note, a valid HTTP(S) social link and a PNG, JPEG or WebP flyer up to 2 MB.', 'error')
                elif not image_mime:
                    flash('Choose a valid PNG, JPEG or WebP flyer up to 2 MB and 20 million pixels.', 'error')
                else:
                    Storefront.query.filter_by(id=shop.id).with_for_update().one()
                    existing = db.session.query(StorefrontAdvertisement.id).filter_by(
                        storefront_id=shop.id
                    ).with_for_update().all()
                    if len(existing) >= 10:
                        flash('You can publish up to 10 flyers. Remove one before adding another.', 'error')
                    else:
                        db.session.add(StorefrontAdvertisement(
                            storefront_id=shop.id, note=note, social_url=social_url,
                            image_data=base64.b64encode(image).decode('ascii'), image_mime=image_mime,
                        ))
                        db.session.commit()
                        flash('Flyer published.', 'success')
            else:
                flash('Unknown flyer action.', 'error')
            return redirect('/dashboard/advertisements')
        from sqlalchemy.orm import load_only
        return render_template(
            'public/storefront_advertisements.html', storefront=shop,
            advertisements=StorefrontAdvertisement.query.options(
                load_only(StorefrontAdvertisement.id, StorefrontAdvertisement.note,
                          StorefrontAdvertisement.social_url)
            ).filter_by(storefront_id=shop.id)
                .order_by(StorefrontAdvertisement.created_at.desc(), StorefrontAdvertisement.id.desc()).all(),
            form_token=session.get(_agent_csrf_key(shop)) or _new_agent_csrf_token(shop),
        )

    dashboard_pages = {
        'dashboard': 'overview',
        'dashboard/orders': 'orders',
        'dashboard/agents': 'agents',
        'dashboard/catalog': 'catalog',
        'dashboard/earnings': 'earnings',
        'dashboard/settings': 'settings',
        'dashboard/prices': 'prices',
        'dashboard/profile': 'profile',
        'dashboard/track-order': 'track',
        'dashboard/transactions': 'transactions',
        'dashboard/wallet': 'wallet',
        'dashboard/topup': 'topup',
        'dashboard/withdraw': 'withdraw',
        'dashboard/bulk-order': 'bulk',
        'dashboard/leaderboard': 'leaderboard',
        'dashboard/support': 'support',
        'dashboard/assistant': 'assistant',
        'dashboard/claim-promo': 'promo',
        'dashboard/manage-users': 'manage-users',
        'dashboard/all-orders': 'all-orders',
        'dashboard/withdrawals': 'withdrawals',
        'dashboard/audit-log': 'audit-log',
        'dashboard/analytics': 'analytics',
        'dashboard/order-status': 'order-status',
        'dashboard/bundle-status': 'bundle-status',
        'dashboard/support-tickets': 'support-tickets',
        'dashboard/announcements': 'announcements',
        'dashboard/promo-codes': 'promo-codes',
        'dashboard/bundle-prices': 'bundle-prices',
    }
    if path in dashboard_pages:
        dashboard_page = dashboard_pages[path]
        owner = _shop_owner_for_session(shop)
        if owner:
            if dashboard_page not in (
                'overview', 'orders', 'agents', 'catalog', 'earnings', 'settings',
                'manage-users', 'all-orders', 'withdrawals', 'audit-log',
                'analytics', 'order-status', 'bundle-status', 'support-tickets',
                'announcements', 'promo-codes', 'bundle-prices',
            ):
                return render_template('errors/404.html'), 404
            agents = StorefrontAgent.query.filter_by(
                storefront_id=shop.id
            ).order_by(
                (StorefrontAgent.status == 'pending').desc(),
                StorefrontAgent.created_at.desc(),
            ).all()
            order_query = StorefrontOrder.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontOrder.created_at.desc(), StorefrontOrder.id.desc())
            order_total = order_query.count()
            order_page_size = 50
            order_pages = max(1, (order_total + order_page_size - 1) // order_page_size)
            order_page = max(1, request.args.get('page', 1, type=int) or 1)
            if dashboard_page == 'all-orders':
                order_page = min(order_page, order_pages)
                orders = order_query.offset(
                    (order_page - 1) * order_page_size
                ).limit(order_page_size).all()
            else:
                orders = order_query.limit(30).all()
                order_page = 1
            owner_order_messages = {}
            owner_retry_ids = set()
            owner_order_ids = [
                order.id for order in orders
                if order.payment_mode in ('owner_wallet', 'owner_paystack')
                and order.status in ('failed', 'on_hold')
            ]
            if owner_order_ids:
                latest_ids = db.session.query(db.func.max(DeliveryStatusEvent.id)).filter(
                    DeliveryStatusEvent.storefront_order_id.in_(owner_order_ids)
                ).group_by(DeliveryStatusEvent.storefront_order_id)
                events = DeliveryStatusEvent.query.filter(
                    DeliveryStatusEvent.id.in_(latest_ids)
                ).all()
                for event in events:
                    matching_order = next((order for order in orders if order.id == event.storefront_order_id), None)
                    if _owner_order_retry_allowed(matching_order, event):
                        owner_retry_ids.add(event.storefront_order_id)
                    if event.source == 'provider_unknown':
                        owner_order_messages[event.storefront_order_id] = (
                            'Provider response unconfirmed. Payment is held; contact BDOZ support before retrying.'
                        )
                    elif event.status == 'failed' and event.source in ('provider', 'provider_rejected'):
                        owner_order_messages[event.storefront_order_id] = (
                            _owner_order_rejection_message(event.message)
                        )
                    if event.status == 'failed' and event.storefront_order_id not in owner_retry_ids:
                        owner_order_messages[event.storefront_order_id] = (
                            'Provider outcome must be confirmed by BDOZ support before retrying.'
                        )
            shop_wallet = StorefrontWallet.query.filter_by(storefront_id=shop.id).first()
            payout_requests = StorefrontPayoutRequest.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontPayoutRequest.created_at.desc()).limit(20).all()
            agent_payout_requests = StorefrontAgentPayoutRequest.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontAgentPayoutRequest.created_at.desc()).limit(50).all()
            audit_events = StorefrontAuditEvent.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontAuditEvent.created_at.desc()).limit(100).all()
            support_tickets = StorefrontSupportTicket.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontSupportTicket.updated_at.desc()).limit(100).all()
            announcements = StorefrontAnnouncement.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontAnnouncement.created_at.desc()).limit(50).all()
            promo_codes = StorefrontBundlePromoCode.query.filter_by(
                storefront_id=shop.id
            ).order_by(StorefrontBundlePromoCode.created_at.desc()).limit(100).all()
            agent_topup_references = {
                agent.id: 'SFM' + secrets.token_hex(12).upper()
                for agent in agents if agent.status == 'active'
            }
            analytics = {
                'orders': StorefrontOrder.query.filter_by(storefront_id=shop.id).count(),
                'completed': StorefrontOrder.query.filter_by(
                    storefront_id=shop.id, status='completed'
                ).count(),
                'pending': StorefrontOrder.query.filter(
                    StorefrontOrder.storefront_id == shop.id,
                    StorefrontOrder.status.in_(('pending', 'processing', 'on_hold')),
                ).count(),
                'sales': db.session.query(
                    db.func.coalesce(db.func.sum(StorefrontOrder.amount), 0)
                ).filter(
                    StorefrontOrder.storefront_id == shop.id,
                    StorefrontOrder.payment_status == 'paid',
                    StorefrontOrder.payment_mode.notin_(
                        ('owner_wallet', 'owner_paystack')
                    ),
                ).scalar(),
                'owner_earnings': db.session.query(
                    db.func.coalesce(db.func.sum(db.func.coalesce(
                        StorefrontOrder.owner_earning, StorefrontOrder.shop_earning
                    )), 0)
                ).filter_by(storefront_id=shop.id, status='completed').scalar(),
                'agent_earnings': db.session.query(
                    db.func.coalesce(db.func.sum(db.func.coalesce(
                        StorefrontOrder.agent_earning, 0
                    )), 0)
                ).filter_by(storefront_id=shop.id, status='completed').scalar(),
            }
            popular_bundles = []
            agent_performance = []
            if dashboard_page == 'analytics':
                completed_sales = (
                    StorefrontOrder.storefront_id == shop.id,
                    StorefrontOrder.status == 'completed',
                    StorefrontOrder.payment_mode.notin_(
                        ('owner_wallet', 'owner_paystack', 'promo', 'agent_wallet')
                    ),
                )
                analytics['completed_sales'] = db.session.query(
                    db.func.coalesce(db.func.sum(StorefrontOrder.amount), 0)
                ).filter(*completed_sales).scalar()
                popular_bundles = db.session.query(
                    StorefrontOrder.network, StorefrontOrder.volume,
                    db.func.count(StorefrontOrder.id).label('count'),
                ).filter(*completed_sales).group_by(
                    StorefrontOrder.network, StorefrontOrder.volume,
                ).order_by(db.desc('count'), StorefrontOrder.network, StorefrontOrder.volume).limit(10).all()
                agent_performance = db.session.query(
                    StorefrontAgent.display_name,
                    db.func.count(StorefrontOrder.id).label('count'),
                    db.func.coalesce(db.func.sum(StorefrontOrder.amount), 0).label('sales'),
                    db.func.coalesce(db.func.sum(StorefrontOrder.agent_earning), 0).label('earnings'),
                ).join(
                    StorefrontOrder, StorefrontOrder.storefront_agent_id == StorefrontAgent.id
                ).filter(*completed_sales, StorefrontAgent.storefront_id == shop.id).group_by(
                    StorefrontAgent.id, StorefrontAgent.display_name
                ).order_by(db.desc('count'), StorefrontAgent.display_name).limit(20).all()
            order_statuses = db.session.query(
                StorefrontOrder.status, db.func.count(StorefrontOrder.id)
            ).filter_by(
                storefront_id=shop.id
            ).group_by(StorefrontOrder.status).order_by(StorefrontOrder.status).all()
            bdoz_wallet_balance = (
                owner.wallet.balance if owner.wallet else Decimal('0.00')
            )
            if request.method == 'POST' and dashboard_page == 'settings':
                if not _valid_agent_csrf(shop):
                    flash('This form expired. Reload and try again.', 'error')
                    return redirect('/dashboard/' + dashboard_page if dashboard_page != 'overview' else '/dashboard')
                shop_name = request.form.get('shop_name', '').strip()
                tagline = request.form.get('tagline', '').strip()
                description = request.form.get('description', '').strip()
                landing_title = request.form.get('landing_title', '').strip()
                landing_subtitle = request.form.get('landing_subtitle', '').strip()
                primary_color = request.form.get('primary_color', '').strip()
                accent_color = request.form.get('accent_color', '').strip()
                background_color = request.form.get('background_color', '').strip()
                sidebar_color = request.form.get('sidebar_color', '').strip()
                sidebar_text_color = request.form.get('sidebar_text_color', '').strip()
                sidebar_brand_color = request.form.get('sidebar_brand_color', '').strip()
                sidebar_contact_color = request.form.get('sidebar_contact_color', '').strip()
                theme_style = request.form.get('theme_style', 'dark').strip()
                landing_design = request.form.get('landing_design', 'aurora').strip()
                dashboard_design = request.form.get('dashboard_design', 'aurora').strip()
                contact_email = request.form.get('contact_email', '').strip()
                whatsapp_input = request.form.get('whatsapp_number', '').strip()
                whatsapp_number = re.sub(r'[^0-9]', '', whatsapp_input)
                agent_payout_handler = request.form.get(
                    'agent_payout_handler', shop.agent_payout_handler or 'owner'
                ).strip()
                logo_file = request.files.get('logo')
                logo_bytes = None
                logo_mime = None
                if logo_file and logo_file.filename:
                    logo_bytes = logo_file.stream.read(MAX_STOREFRONT_LOGO_BYTES + 1)
                    if len(logo_bytes) > MAX_STOREFRONT_LOGO_BYTES:
                        flash('The logo must be 5 MB or smaller.', 'error')
                        return redirect('/dashboard/settings')
                    if logo_bytes.startswith(b'RIFF') and logo_bytes[8:12] == b'WEBP':
                        logo_mime = 'image/webp'
                    else:
                        logo_mime = next(
                            (mime for signature, mime in STOREFRONT_LOGO_SIGNATURES
                             if logo_bytes.startswith(signature)),
                            None,
                        )
                if (
                    not shop_name or len(shop_name) > 120
                    or len(tagline) > 160 or len(description) > 2000
                    or len(landing_title) > 160 or len(landing_subtitle) > 240
                    or not COLOR_PATTERN.fullmatch(primary_color)
                    or not COLOR_PATTERN.fullmatch(accent_color)
                    or not COLOR_PATTERN.fullmatch(background_color)
                    or not COLOR_PATTERN.fullmatch(sidebar_color)
                    or not COLOR_PATTERN.fullmatch(sidebar_text_color)
                    or not COLOR_PATTERN.fullmatch(sidebar_brand_color)
                    or not COLOR_PATTERN.fullmatch(sidebar_contact_color)
                    or theme_style not in ('dark', 'light')
                    or landing_design not in ('aurora', 'spotlight', 'minimal')
                    or dashboard_design not in ('aurora', 'clean', 'compact')
                    or len(contact_email) > 254
                    or (
                        contact_email
                        and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', contact_email)
                    )
                    or len(whatsapp_input) > 30
                    or (
                        whatsapp_input
                        and (
                            not re.fullmatch(r'\+?[0-9\s().-]+', whatsapp_input)
                            or not 7 <= len(whatsapp_number) <= 15
                        )
                    )
                    or agent_payout_handler not in ('owner', 'admin')
                    or (logo_bytes is not None and not logo_mime)
                ):
                    flash('Check the shop details, contact channels, colors, style, and logo file. Use a valid email, WhatsApp number, and PNG, JPEG, or WebP logo.', 'error')
                else:
                    if logo_bytes is not None and db.engine.dialect.name == 'mysql':
                        try:
                            from sqlalchemy import inspect

                            storefront_columns = inspect(db.engine).get_columns(
                                'storefronts'
                            )
                            logo_column = next(
                                (
                                    column for column in storefront_columns
                                    if column['name'] == 'logo_data'
                                ),
                                None,
                            )
                        except SQLAlchemyError:
                            db.session.rollback()
                            current_app.logger.exception(
                                'Could not verify storefront logo storage capacity'
                            )
                            flash(
                                'The server could not verify logo storage capacity. '
                                'Please try again or contact an administrator.',
                                'error',
                            )
                            return redirect('/dashboard/settings')
                        logo_type = str(logo_column['type']).upper() if logo_column else ''
                        if 'MEDIUMTEXT' not in logo_type and 'LONGTEXT' not in logo_type:
                            current_app.logger.warning(
                                'Storefront logo upload blocked: storefronts.logo_data '
                                'must be upgraded to MEDIUMTEXT or LONGTEXT'
                            )
                            flash(
                                'This database still has the old logo storage limit. '
                                'Ask an administrator to open '
                                '/admin/repair-order-retry-columns and choose '
                                '"Expand storefront logo storage for 5 MB uploads", '
                                'then upload the logo again.',
                                'error',
                            )
                            return redirect('/dashboard/settings')
                    shop.name = shop_name
                    shop.tagline = tagline or None
                    shop.description = description or None
                    shop.landing_title = landing_title or None
                    shop.landing_subtitle = landing_subtitle or None
                    shop.theme_style = theme_style
                    shop.primary_color = primary_color.lower()
                    shop.accent_color = accent_color.lower()
                    shop.background_color = background_color.lower()
                    shop.sidebar_color = sidebar_color.lower()
                    shop.sidebar_text_color = sidebar_text_color.lower()
                    shop.sidebar_brand_color = sidebar_brand_color.lower()
                    shop.sidebar_contact_color = sidebar_contact_color.lower()
                    shop.landing_design = landing_design
                    shop.dashboard_design = dashboard_design
                    shop.contact_email = contact_email or None
                    shop.whatsapp_number = whatsapp_number or None
                    shop.agent_payout_handler = agent_payout_handler
                    if logo_bytes is not None:
                        shop.logo_data = base64.b64encode(logo_bytes).decode('ascii')
                        shop.logo_mime = logo_mime
                    elif request.form.get('remove_logo') == '1':
                        shop.logo_data = None
                        shop.logo_mime = None
                    _record_storefront_activity(
                        shop.id, 'owner', owner.id, 'shop_settings_updated',
                        'Updated storefront branding and payout handling.',
                    )
                    db.session.commit()
                    flash('Shop updated.', 'success')
                    return redirect('/dashboard/settings')
            form_token = session.get(_agent_csrf_key(shop)) or _new_agent_csrf_token(shop)
            return render_template(
                'public/storefront_owner_dashboard.html',
                storefront=shop,
                agents=agents,
                available_bundles=_storefront_bundle_choices(shop),
                orders=orders,
                owner_order_messages=owner_order_messages,
                owner_retry_ids=owner_retry_ids,
                shop_wallet=shop_wallet,
                bdoz_wallet_balance=bdoz_wallet_balance,
                payout_requests=payout_requests,
                agent_payout_requests=agent_payout_requests,
                audit_events=audit_events,
                support_tickets=support_tickets,
                announcements=announcements,
                promo_codes=promo_codes,
                agent_topup_references=agent_topup_references,
                network_statuses={
                    'MTN': shop.mtn_available,
                    'AT': shop.at_available,
                    'TEL': shop.tel_available,
                },
                analytics=analytics,
                popular_bundles=popular_bundles,
                agent_performance=agent_performance,
                delivery_summary=_dashboard_delivery_summary(shop) if dashboard_page == 'overview' else None,
                order_statuses=order_statuses,
                order_page=order_page,
                order_pages=order_pages,
                bdoz_login_url=(
                    'https://' + current_app.config['STOREFRONT_BASE_DOMAIN'] + '/login'
                ),
                form_token=form_token,
                page=dashboard_page,
            )
        agent = _shop_agent_for_session(shop)
        if not agent:
            return redirect('/login')
        if dashboard_page not in (
            'overview', 'orders', 'prices', 'profile', 'track', 'transactions',
            'wallet', 'topup', 'withdraw', 'bulk', 'leaderboard', 'support',
            'promo', 'earnings', 'assistant',
        ):
            return render_template('errors/404.html'), 404
        if request.method == 'POST' and dashboard_page == 'prices':
            if not _valid_agent_csrf(shop):
                flash('This form expired. Reload and try again.', 'error')
                return redirect('/dashboard/prices')
            costs = _bdoz_bundle_costs()
            bundles = StorefrontBundle.query.filter_by(
                storefront_id=shop.id, is_active=True
            ).all()
            errors = []
            updates = []
            submitted_fields = {
                int(match.group(1)): value.strip()
                for key, value in request.form.items()
                if (match := PRICE_FIELD_PATTERN.fullmatch(key))
            }
            for bundle in bundles:
                value = submitted_fields.get(bundle.id)
                existing = StorefrontAgentPrice.query.filter_by(
                    storefront_agent_id=agent.id,
                    network=bundle.network,
                    volume=bundle.volume,
                ).first()
                if not value:
                    if existing and existing.is_active:
                        updates.append((existing, None))
                    continue
                try:
                    customer_price = Decimal(value)
                except InvalidOperation:
                    errors.append(
                        f'Enter a valid customer price for {bundle.network} {bundle.volume}.'
                    )
                    continue
                cost = costs.get((bundle.network.upper(), bundle.volume))
                minimum_price = (
                    _storefront_agent_price(bundle, cost) if cost is not None
                    else Decimal('0.00')
                )
                if cost is not None and minimum_price < cost:
                    errors.append(
                        f'The shop owner must update the agent price for {bundle.network} {bundle.volume} before customer prices can be saved.'
                    )
                    continue
                if (
                    not customer_price.is_finite()
                    or customer_price < minimum_price
                    or customer_price > Decimal('9999999999.99')
                    or customer_price != customer_price.quantize(Decimal('0.01'))
                ):
                    errors.append(
                        f'Customer price for {bundle.network} {bundle.volume} must be at least GH₵{minimum_price:.2f} and use two decimal places.'
                    )
                elif cost is None:
                    errors.append(
                        f'{bundle.network} {bundle.volume} is no longer available.'
                    )
                else:
                    updates.append((existing or StorefrontAgentPrice(
                        storefront_agent_id=agent.id,
                        network=bundle.network,
                        volume=bundle.volume,
                    ), customer_price))
            if errors:
                db.session.rollback()
                for error in errors:
                    flash(error, 'error')
                return redirect('/dashboard/prices')
            for price_row, price in updates:
                if price is None:
                    price_row.is_active = False
                else:
                    price_row.price = price
                    price_row.is_active = True
                    db.session.add(price_row)
            _record_storefront_activity(
                shop.id, 'agent', agent.id, 'agent_customer_prices_updated',
                f'Updated customer prices for {sum(price is not None for _, price in updates)} bundles.',
            )
            db.session.commit()
            flash('Customer prices saved.', 'success')
            return redirect('/dashboard/prices')
        wallet = _get_storefront_agent_wallet(agent)
        tracked_order = None
        tracked_events = []
        if dashboard_page == 'track':
            reference = request.args.get('reference', '').strip().upper()
            if reference:
                tracked_order = StorefrontOrder.query.filter_by(
                    reference=reference,
                    storefront_id=shop.id,
                    storefront_agent_id=agent.id,
                ).first()
                if tracked_order:
                    tracked_events = DeliveryStatusEvent.query.filter_by(
                        storefront_order_id=tracked_order.id
                    ).order_by(
                        DeliveryStatusEvent.created_at.asc(),
                        DeliveryStatusEvent.id.asc(),
                    ).all()
        leaderboard = []
        if dashboard_page == 'leaderboard':
            leaderboard = db.session.query(
                StorefrontAgent.id,
                StorefrontAgent.display_name,
                db.func.coalesce(db.func.sum(StorefrontOrder.agent_earning), 0).label('earnings'),
            ).outerjoin(
                StorefrontOrder,
                (StorefrontOrder.storefront_agent_id == StorefrontAgent.id)
                & (StorefrontOrder.status == 'completed'),
            ).filter(
                StorefrontAgent.storefront_id == shop.id,
                StorefrontAgent.status == 'active',
            ).group_by(
                StorefrontAgent.id, StorefrontAgent.display_name
            ).order_by(
                db.func.sum(StorefrontOrder.agent_earning).desc(),
                StorefrontAgent.display_name,
            ).all()
        agent_payouts = StorefrontAgentPayoutRequest.query.filter_by(
            storefront_agent_id=agent.id
        ).order_by(StorefrontAgentPayoutRequest.created_at.desc()).limit(20).all()
        support_tickets = StorefrontSupportTicket.query.filter_by(
            storefront_agent_id=agent.id
        ).order_by(StorefrontSupportTicket.updated_at.desc()).limit(30).all()
        announcements = StorefrontAnnouncement.query.filter_by(
            storefront_id=shop.id, is_active=True
        ).order_by(StorefrontAnnouncement.created_at.desc()).limit(20).all()
        available_promos = StorefrontBundlePromoCode.query.filter(
            StorefrontBundlePromoCode.storefront_id == shop.id,
            StorefrontBundlePromoCode.is_active.is_(True),
            StorefrontBundlePromoCode.uses < StorefrontBundlePromoCode.max_uses,
            db.or_(
                StorefrontBundlePromoCode.expires_at.is_(None),
                StorefrontBundlePromoCode.expires_at > datetime.utcnow(),
            ),
        ).order_by(StorefrontBundlePromoCode.created_at.desc()).all()
        agent_order_query = StorefrontOrder.query.filter_by(
                storefront_id=shop.id, storefront_agent_id=agent.id
        ).order_by(StorefrontOrder.created_at.desc(), StorefrontOrder.id.desc())
        agent_order_total = agent_order_query.count()
        agent_orders = agent_order_query.limit(30).all()
        if request.method == 'POST' and dashboard_page == 'profile':
            if not _valid_agent_csrf(shop):
                flash('This form expired. Reload the page and try again.', 'error')
                return redirect('/dashboard/profile')
            display_name = request.form.get('display_name', '').strip()
            phone = request.form.get('phone', '').strip()
            landing_design = request.form.get('landing_design', 'classic').strip()
            if (
                not display_name or len(display_name) > 120 or len(phone) > 30
                or landing_design not in ('classic', 'aurora', 'minimal')
            ):
                flash('Check your name, phone number, and landing-page design selection.', 'error')
                return redirect('/dashboard/profile')
            agent.display_name = display_name
            agent.phone = phone or None
            agent.landing_design = landing_design
            _record_storefront_activity(
                shop.id, 'agent', agent.id, 'agent_profile_updated',
                f'{display_name} updated their shop profile.',
            )
            db.session.commit()
            flash('Shop profile updated.', 'success')
            return redirect('/dashboard/profile')
        return render_template(
            'public/storefront_agent_dashboard.html',
            storefront=shop,
            agent=agent,
            bundles=_agent_bundle_prices(shop, agent),
            available_bundles=_storefront_bundle_choices(shop),
            orders=agent_orders,
            order_total=agent_order_total,
            wallet=wallet,
            wallet_entries=StorefrontAgentWalletEntry.query.filter_by(
                storefront_agent_id=agent.id
            ).order_by(StorefrontAgentWalletEntry.created_at.desc()).limit(30).all(),
            topups=StorefrontAgentTopup.query.filter_by(
                storefront_agent_id=agent.id
            ).order_by(StorefrontAgentTopup.created_at.desc()).limit(20).all(),
            agent_payouts=agent_payouts,
            support_tickets=support_tickets,
            announcements=announcements,
            available_promos=available_promos,
            tracked_order=tracked_order,
            tracked_events=tracked_events,
            leaderboard=leaderboard,
            delivery_summary=_dashboard_delivery_summary(shop, agent) if dashboard_page == 'overview' else None,
            form_token=_new_agent_csrf_token(shop),
            page=dashboard_page,
        )

    if path == 'catalog':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/bundle-prices')
        network = request.form.get('network', '').strip().upper()
        volume = request.form.get('volume', '').strip()
        action = request.form.get('action', '').strip()
        bundle = StorefrontBundle.query.filter_by(
            storefront_id=shop.id, network=network, volume=volume
        ).first()
        cost = _bdoz_bundle_costs().get((network, volume))
        if action == 'set_prices' and bundle and bundle.is_active:
            raw_agent_price = request.form.get('agent_price', '').strip()
            raw_customer_price = request.form.get('customer_price', '').strip()
            try:
                agent_price = Decimal(raw_agent_price)
                customer_price = Decimal(raw_customer_price)
            except InvalidOperation:
                agent_price = Decimal('-1')
                customer_price = Decimal('-1')
            if (
                cost is None
                or not agent_price.is_finite()
                or agent_price < cost
                or agent_price > Decimal('9999999999.99')
                or agent_price != agent_price.quantize(Decimal('0.01'))
                or not customer_price.is_finite()
                or customer_price < agent_price
                or customer_price > Decimal('9999999999.99')
                or customer_price != customer_price.quantize(Decimal('0.01'))
            ):
                flash('Set a valid agent price at or above the BDOZ API price, and a customer price at or above the agent price. Use two decimal places.', 'error')
            else:
                previous_floor = _storefront_agent_price(bundle, cost)
                new_floor = agent_price
                agent_prices = StorefrontAgentPrice.query.join(
                    StorefrontAgent,
                    StorefrontAgent.id == StorefrontAgentPrice.storefront_agent_id,
                ).filter(
                    StorefrontAgent.storefront_id == shop.id,
                    StorefrontAgentPrice.network == bundle.network,
                    StorefrontAgentPrice.volume == bundle.volume,
                    StorefrontAgentPrice.is_active.is_(True),
                ).all()
                if any(
                    Decimal(str(price_row.price)) - previous_floor + new_floor
                    > Decimal('9999999999.99')
                    for price_row in agent_prices
                ):
                    flash('This agent price would push an existing customer price above the supported limit.', 'error')
                    return redirect('/dashboard/bundle-prices')
                bundle.agent_price = agent_price
                bundle.owner_margin = agent_price - cost
                bundle.customer_price = customer_price
                for price_row in agent_prices:
                    agent_margin = max(
                        Decimal(str(price_row.price)) - previous_floor,
                        Decimal('0.00'),
                    )
                    price_row.price = new_floor + agent_margin
                _record_storefront_activity(
                    shop.id, 'owner', shop.owner_id, 'bundle_prices_updated',
                    f'{bundle.network} {bundle.volume}: agent price GH₵{agent_price:.2f}, customer price GH₵{customer_price:.2f}.',
                )
                db.session.commit()
                flash(f'Prices saved for {bundle.network} {bundle.volume}.', 'success')
            return redirect('/dashboard/bundle-prices')
        if action == 'add_all':
            costs = _bdoz_bundle_costs()
            existing_bundles = {
                (item.network.upper(), item.volume): item
                for item in StorefrontBundle.query.filter_by(
                    storefront_id=shop.id
                ).all()
            }
            added_count = 0
            reactivated_count = 0
            for available_network, available_volume in costs:
                existing = existing_bundles.get(
                    (available_network.upper(), available_volume)
                )
                if existing:
                    if not existing.is_active:
                        existing.is_active = True
                        reactivated_count += 1
                else:
                    db.session.add(StorefrontBundle(
                        storefront_id=shop.id,
                        network=available_network,
                        volume=available_volume,
                        is_active=True,
                    ))
                    added_count += 1
            if added_count or reactivated_count:
                _record_storefront_activity(
                    shop.id, 'owner', owner.id, 'all_bundles_added',
                    f'Added {added_count} and reactivated {reactivated_count} available bundles.',
                )
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    current_app.logger.exception(
                        'Could not add all available bundles for storefront %s',
                        shop.id,
                    )
                    flash('The bundle catalog changed while applying this update. Reload and try again.', 'error')
                    return redirect('/dashboard/catalog')
                flash(
                    f'Catalog updated: {added_count} bundles added and '
                    f'{reactivated_count} restored.',
                    'success',
                )
            else:
                flash('All available bundles are already in your catalog.', 'success')
            return redirect('/dashboard/catalog')
        if action == 'add':
            if (network, volume) not in _bdoz_bundle_costs():
                flash('That bundle is not currently available.', 'error')
            elif bundle:
                bundle.is_active = True
                _record_storefront_activity(
                    shop.id, 'owner', shop.owner_id, 'bundle_added',
                    f'{network} {volume}.',
                )
                db.session.commit()
                flash('Bundle added to shop.', 'success')
            else:
                db.session.add(StorefrontBundle(
                    storefront_id=shop.id,
                    network=network,
                    volume=volume,
                    is_active=True,
                ))
                _record_storefront_activity(
                    shop.id, 'owner', shop.owner_id, 'bundle_added',
                    f'{network} {volume}.',
                )
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    flash('That bundle was just added.', 'success')
                    return redirect('/dashboard/catalog')
                flash('Bundle added to shop.', 'success')
        elif action == 'remove' and bundle and bundle.is_active:
            bundle.is_active = False
            _record_storefront_activity(
                shop.id, 'owner', shop.owner_id, 'bundle_removed',
                f'{network} {volume}.',
            )
            db.session.commit()
            flash('Bundle removed from shop.', 'success')
        else:
            flash('That catalog change could not be applied.', 'error')
        return redirect('/dashboard/catalog')

    if path == 'payouts/request':
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/earnings')
        try:
            amount = Decimal((request.form.get('amount') or '').strip())
        except InvalidOperation:
            amount = Decimal('0')
        momo_number = re.sub(r'\D', '', request.form.get('momo_number', ''))
        if momo_number.startswith('233') and len(momo_number) == 12:
            momo_number = '0' + momo_number[3:]
        momo_network = request.form.get('momo_network', '').strip().upper()
        if (
            not amount.is_finite() or amount <= 0
            or amount != amount.quantize(Decimal('0.01'))
            or amount > Decimal('9999999999.99')
            or not re.fullmatch(r'0\d{9}', momo_number)
            or momo_network not in ('MTN', 'AT', 'TEL')
        ):
            flash('Enter a valid payout amount, Ghanaian MoMo number, and network.', 'error')
            return redirect('/dashboard/earnings')
        wallet = StorefrontWallet.query.filter_by(
            storefront_id=shop.id
        ).with_for_update().first()
        if not wallet or amount > Decimal(str(wallet.balance)):
            flash('The requested amount exceeds the available shop balance.', 'error')
            return redirect('/dashboard/earnings')
        pending = StorefrontPayoutRequest.query.filter_by(
            storefront_id=shop.id, status='pending'
        ).first()
        if pending:
            flash('A payout request is already awaiting review.', 'error')
            return redirect('/dashboard/earnings')
        payout = StorefrontPayoutRequest(
            reference='SFP' + secrets.token_hex(13).upper(),
            storefront_id=shop.id,
            amount=amount,
            momo_number=momo_number,
            momo_network=momo_network,
        )
        wallet.balance = Decimal(str(wallet.balance)) - amount
        db.session.add(payout)
        db.session.flush()
        db.session.add(StorefrontPayoutLedger(
            payout_request_id=payout.id,
            storefront_id=shop.id,
            amount=-amount,
            balance_after=wallet.balance,
            entry_type='payout_reserved',
        ))
        db.session.commit()
        flash('Payout request submitted. The amount is reserved while BDOZ reviews it.', 'success')
        return redirect('/dashboard/earnings')

    payout_cancel_match = re.fullmatch(r'payouts/(\d+)/cancel', path)
    if payout_cancel_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/earnings')
        payout = StorefrontPayoutRequest.query.filter_by(
            id=int(payout_cancel_match.group(1)),
            storefront_id=shop.id,
            status='pending',
        ).with_for_update().first()
        if not payout:
            flash('That pending payout request was not found.', 'error')
            return redirect('/dashboard/earnings')
        payout.status = 'cancelled'
        payout.review_note = 'Cancelled by shop owner.'
        payout.reviewed_at = datetime.utcnow()
        _release_storefront_payout(payout, 'payout_reversal')
        db.session.commit()
        flash('Payout request cancelled and funds returned to the shop balance.', 'success')
        return redirect('/dashboard/earnings')

    agent_topup_match = re.fullmatch(r'agents/(\d+)/wallet/topup', path)
    if agent_topup_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/manage-users')
        agent = StorefrontAgent.query.filter_by(
            id=int(agent_topup_match.group(1)),
            storefront_id=shop.id,
            status='active',
        ).first()
        if not agent:
            flash('Only active shop agents can receive a manual top-up.', 'error')
            return redirect('/dashboard/manage-users')
        try:
            amount = Decimal((request.form.get('amount') or '').strip())
        except InvalidOperation:
            amount = Decimal('-1')
        if (
            not amount.is_finite()
            or amount <= 0
            or amount > Decimal('9999999999.99')
            or amount != amount.quantize(Decimal('0.01'))
        ):
            flash('Enter a top-up amount with two decimal places.', 'error')
            return redirect('/dashboard/manage-users')
        reference = (request.form.get('reference') or '').strip().upper()
        if not re.fullmatch(r'SFM[A-F0-9]{24}', reference):
            flash('Reload the agent list and try the top-up again.', 'error')
            return redirect('/dashboard/manage-users')
        if StorefrontAgentWalletEntry.query.filter_by(
            source_reference=reference,
            balance_type='prepaid',
            entry_type='owner_topup',
        ).first():
            flash('This manual top-up was already processed.', 'error')
            return redirect('/dashboard/manage-users')
        if not _apply_agent_wallet_change(
            agent, reference, 'prepaid', amount, 'owner_topup'
        ):
            db.session.rollback()
            current_app.logger.error(
                'Could not manually top up storefront agent %s', agent.id
            )
            flash('Could not update the agent prepaid wallet. Please try again.', 'error')
            return redirect('/dashboard/manage-users')
        _record_storefront_activity(
            shop.id, 'owner', owner.id, 'agent_wallet_manually_topped_up',
            f'{agent.display_name}: GH₵{amount:.2f} prepaid top-up ({reference}).',
        )
        db.session.commit()
        flash(f'GH₵{amount:.2f} added to {agent.display_name}’s prepaid wallet.', 'success')
        return redirect('/dashboard/manage-users')

    review_match = re.fullmatch(r'agents/(\d+)/review', path)
    if review_match:
        owner = _shop_owner_for_session(shop)
        if not owner:
            return redirect('/login')
        if request.method != 'POST' or not _valid_agent_csrf(shop):
            flash('This form expired. Reload and try again.', 'error')
            return redirect('/dashboard/agents')
        agent = StorefrontAgent.query.filter_by(
            id=int(review_match.group(1)), storefront_id=shop.id
        ).first_or_404()
        decision = request.form.get('decision', '').strip()
        reason = request.form.get('reason', '').strip()
        if not _review_agent_membership(shop, agent, decision, reason, owner.id):
            flash('Check the request status and rejection reason.', 'error')
        else:
            flash('Agent request updated.', 'success')
        return redirect('/dashboard/agents')

    if shop.status == 'suspended' and path and '/' not in path:
        return render_template(
            'public/storefront.html',
            storefront=shop,
            owner_purchase_url=_owner_customer_purchase_url(shop),
            is_owner=False,
            advertisements=[],
        )

    if '/' not in path:
        agent = StorefrontAgent.query.filter_by(
            storefront_id=shop.id, path_slug=path, status='active'
        ).first()
        if agent:
            return redirect(f'/buy/{agent.path_slug}', code=301)
    return render_template('errors/404.html'), 404


@storefront_bp.before_app_request
def serve_storefront_host():
    if (
        request.path.startswith('/static/')
        or request.path == '/admin/repair-order-retry-columns'
    ):
        return None
    host = request.host.split(':', 1)[0].strip('.').lower()
    base_domain = current_app.config.get(
        'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
    ).strip('.').lower()
    if not host or host in (base_domain, 'www.' + base_domain):
        return None
    if '.' not in host:
        return None

    shop = None
    suffix = '.' + base_domain
    if host.endswith(suffix):
        label = host[:-len(suffix)]
        if label and '.' not in label:
            shop = Storefront.query.filter_by(subdomain=label).first()
    if shop is None:
        shop = Storefront.query.filter_by(
            custom_domain=host,
            custom_domain_status='verified',
        ).first()
    if shop is None:
        return None
    return _serve_storefront_path(shop)


def _normalize_custom_domain(value):
    domain = (value or '').strip().lower().rstrip('.')
    if not domain:
        return None
    if domain.startswith('http://') or domain.startswith('https://') or '/' in domain:
        return ''
    return domain if DOMAIN_PATTERN.fullmatch(domain) else ''


def _record_admin_action(application, action, detail):
    db.session.add(AuditLog(
        admin_id=current_user.id,
        action=action,
        target=f'storefront_application:{application.id}',
        detail=detail[:500],
        ip_address=(request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip())[:45],
    ))


def _delete_storefront_without_agents(shop, application, admin):
    if StorefrontAgent.query.filter_by(storefront_id=shop.id).first():
        return False

    shop_id = shop.id
    order_ids = db.session.query(StorefrontOrder.id).filter_by(
        storefront_id=shop_id
    )
    promo_code_ids = db.session.query(StorefrontPromoCode.id).filter_by(
        storefront_id=shop_id
    )
    bundle_promo_code_ids = db.session.query(StorefrontBundlePromoCode.id).filter_by(
        storefront_id=shop_id
    )
    payout_request_ids = db.session.query(StorefrontPayoutRequest.id).filter_by(
        storefront_id=shop_id
    )

    event_ids = db.session.query(DeliveryStatusEvent.id).filter(
        DeliveryStatusEvent.storefront_order_id.in_(order_ids)
    )
    from app.services.storefront_order_email import order_email_table_available
    if order_email_table_available():
        db.session.query(StorefrontOrderEmail).filter(
            StorefrontOrderEmail.event_id.in_(event_ids)
        ).delete(synchronize_session=False)
    db.session.query(DeliveryStatusEvent).filter(
        DeliveryStatusEvent.storefront_order_id.in_(order_ids)
    ).delete(synchronize_session=False)
    db.session.query(StorefrontBundlePromoClaim).filter(
        db.or_(
            StorefrontBundlePromoClaim.storefront_order_id.in_(order_ids),
            StorefrontBundlePromoClaim.promo_code_id.in_(bundle_promo_code_ids),
        )
    ).delete(synchronize_session=False)
    db.session.query(StorefrontRefundRequest).filter_by(
        storefront_id=shop_id
    ).delete(synchronize_session=False)
    db.session.query(StorefrontWalletEntry).filter_by(
        storefront_id=shop_id
    ).delete(synchronize_session=False)
    db.session.query(StorefrontOrder).filter_by(
        storefront_id=shop_id
    ).delete(synchronize_session=False)

    db.session.query(StorefrontPromoClaim).filter(
        StorefrontPromoClaim.promo_code_id.in_(promo_code_ids)
    ).delete(synchronize_session=False)
    db.session.query(StorefrontPromoCode).filter_by(
        storefront_id=shop_id
    ).delete(synchronize_session=False)
    db.session.query(StorefrontBundlePromoCode).filter_by(
        storefront_id=shop_id
    ).delete(synchronize_session=False)
    db.session.query(StorefrontPayoutLedger).filter(
        db.or_(
            StorefrontPayoutLedger.storefront_id == shop_id,
            StorefrontPayoutLedger.payout_request_id.in_(payout_request_ids),
        )
    ).delete(synchronize_session=False)
    db.session.query(StorefrontPayoutRequest).filter_by(
        storefront_id=shop_id
    ).delete(synchronize_session=False)

    for model in (
        StorefrontAgentPayoutRequest,
        StorefrontSupportTicket,
        StorefrontAnnouncement,
        StorefrontAuditEvent,
        StorefrontBundle,
        StorefrontWalletAdjustment,
        StorefrontWallet,
    ):
        db.session.query(model).filter_by(
            storefront_id=shop_id
        ).delete(synchronize_session=False)
    if db.inspect(db.session.connection()).has_table(StorefrontAdvertisement.__tablename__):
        StorefrontAdvertisement.query.filter_by(storefront_id=shop_id).delete(synchronize_session=False)

    db.session.query(Storefront).filter_by(id=shop_id).delete(
        synchronize_session=False
    )
    application.status = 'rejected'
    application.review_reason = 'Storefront deleted by an administrator.'
    application.reviewed_by = admin.id
    application.reviewed_at = datetime.utcnow()
    db.session.add(AuditLog(
        admin_id=admin.id,
        action='storefront_deleted',
        target=f'storefront:{shop_id}',
        detail=(
            f'Deleted storefront "{shop.name}" and its storefront data; '
            'retained the owner BDOZ account. No shop agents were registered.'
        )[:500],
        ip_address=(request.remote_addr or '')[:45],
    ))
    db.session.add(Notification(
        user_id=application.owner_id,
        message='Your storefront was deleted by BDOZ. Your BDOZ account remains active.',
        type='error',
        link=url_for('storefront.application'),
    ))
    db.session.commit()
    return True


@storefront_bp.route('/admin/storefront-commerce', methods=['GET', 'POST'])
@login_required
def admin_storefront_commerce():
    if current_user.role != 'admin' or not current_user.is_active:
        flash('Administrator access is required.', 'error')
        return redirect(url_for('dashboard.index'))
    token = session.get('storefront_commerce_admin_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['storefront_commerce_admin_token'] = token
    if request.method == 'POST':
        submitted = request.form.get('form_token', '')
        if not submitted or not hmac.compare_digest(token, submitted):
            if request.accept_mimetypes.best == 'application/json':
                return jsonify({'error': 'This form expired. Reload and try again.'}), 400
            flash('This form expired. Reload and try again.', 'error')
            return redirect(url_for('storefront.admin_storefront_commerce'))
        action = request.form.get('action', '').strip()
        if action == 'admin_retry_owner_order':
            order = StorefrontOrder.query.filter_by(
                id=request.form.get('order_id', type=int)
            ).populate_existing().with_for_update().first()
            confirmation = request.form.get('confirmation', '').strip()
            if (not order or order.status != 'failed' or order.refund_request
                    or order.payment_mode != 'owner_wallet'
                    or order.payment_status not in ('failed', 'refund_required')
                    or not confirmation or len(confirmation) > 100
                    or request.form.get('confirmed') != 'yes'):
                flash('Select a failed owner wallet order and confirm the provider did not deliver it.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            owner = db.session.get(User, order.storefront.owner_id)
            if not owner:
                flash('The store owner account was not found. Review the order before retrying.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            charge_wallet = order.payment_status == 'failed'
            attempt = 'SFR' + secrets.token_hex(14).upper()
            db.session.add(AuditLog(
                admin_id=current_user.id, action='storefront_owner_admin_retry',
                target=f'storefront_order:{order.id}',
                detail=f'Provider confirmation: {confirmation}; attempt: {attempt}; '
                       f'payment: {"wallet charge" if charge_wallet else "retained"}',
                ip_address=(request.remote_addr or '')[:45],
            ))
            success, message = _submit_owner_storefront_order(
                order, owner, charge_wallet=charge_wallet, provider_reference=attempt,
            )
            flash(message, 'success' if success else 'error')
            return redirect(url_for('storefront.admin_storefront_commerce'))
        if action == 'owner_confirm_failed_for_retry':
            order = StorefrontOrder.query.filter_by(
                id=request.form.get('order_id', type=int)
            ).populate_existing().with_for_update().first()
            confirmation = request.form.get('confirmation', '').strip()
            if (not order or order.status != 'failed'
                    or not ((order.payment_mode == 'owner_wallet' and order.payment_status == 'failed')
                            or (order.payment_mode == 'owner_paystack' and order.payment_status == 'refund_required'))
                    or order.refund_request or not confirmation or len(confirmation) > 100
                    or request.form.get('confirmed') != 'yes'):
                flash('Select a failed owner order and confirm with the provider that no delivery occurred.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            db.session.add(DeliveryStatusEvent(
                storefront_order_id=order.id, status='failed', source='admin',
                message='Provider confirmed no order; administrator authorized a retry.',
            ))
            db.session.add(AuditLog(
                admin_id=current_user.id, action='storefront_owner_retry_confirmed',
                target=f'storefront_order:{order.id}', detail=f'Provider confirmation: {confirmation}',
                ip_address=(request.remote_addr or '')[:45],
            ))
            db.session.commit()
            flash('Provider confirmation recorded. The owner can retry this order.', 'success')
            return redirect(url_for('storefront.admin_storefront_commerce'))
        if action in ('order_retry_paid', 'order_set_status'):
            order = StorefrontOrder.query.filter_by(
                id=request.form.get('order_id', type=int)
            ).populate_existing().with_for_update().first()
            confirmation = request.form.get('confirmation', '').strip()
            if not order or len(confirmation) > 100 or (action == 'order_retry_paid' and not confirmation):
                if action == 'order_set_status' and request.accept_mimetypes.best == 'application/json':
                    return jsonify({'error': 'Select an order.'}), 400
                flash('Select an order and enter a provider confirmation reference.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if action == 'order_set_status':
                new_status = request.form.get('status', '').strip()
                if (order.status not in ('pending', 'processing', 'on_hold')
                        or order.payment_status != 'paid' or not order.provider_ref
                        or new_status not in ('pending', 'processing', 'on_hold', 'completed', 'failed')
                        or new_status == order.status):
                    if request.accept_mimetypes.best == 'application/json':
                        return jsonify({'error': 'This status change is unavailable. Reconcile uncertain or refunded orders first.'}), 409
                    flash('This delivery status change is not available. Reconcile uncertain or refunded orders first.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                old_status = order.status
                db.session.add(AuditLog(
                    admin_id=current_user.id, action='storefront_status_change',
                    target=f'storefront_order:{order.id}',
                    detail=f'{old_status} -> {new_status}',
                    ip_address=(request.remote_addr or '')[:45],
                ))
                _apply_storefront_delivery_status(order, new_status, 'admin')
                if request.accept_mimetypes.best == 'application/json':
                    return jsonify({'success': True, 'status': new_status})
                flash('Status recorded with the normal settlement rules.', 'success')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if (order.status != 'failed' or order.payment_mode not in ('bdoz', 'owner_paystack')
                    or order.payment_status not in ('paid', 'refund_required') or order.refund_request
                    or request.form.get('confirmed') != 'yes'):
                flash('Retry requires a failed Paystack order with payment retained, no refund request, and provider confirmation.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if _storefront_active_order_exists(order.recipient, order.network, exclude_order_id=order.id):
                flash('Another active order exists for this recipient and network; review it before retrying.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            from app.services.provider import get_provider_for_network, place_order
            attempt = 'SFR' + secrets.token_hex(14).upper()
            order.status = 'on_hold'
            order.payment_status = 'paid'
            order.provider_ref = None
            order.provider = get_provider_for_network(order.network)
            _record_storefront_delivery_event(
                order, 'on_hold', 'provider_unknown',
                f'Administrator submitted retry {attempt}; provider confirmation is pending.',
            )
            db.session.add(AuditLog(
                admin_id=current_user.id, action='storefront_order_retry',
                target=f'storefront_order:{order.id}',
                detail=f'Confirmation: {confirmation}; attempt: {attempt}',
                ip_address=(request.remote_addr or '')[:45],
            ))
            db.session.commit()
            try:
                result = place_order(order.network, order.volume, order.recipient, attempt)
            except Exception:
                current_app.logger.exception('Storefront retry outcome unknown order_id=%s', order.id)
                result = {'outcome_unknown': True}
            order = StorefrontOrder.query.filter_by(id=order.id).populate_existing().with_for_update().first()
            if not order or order.status != 'on_hold' or order.provider_ref:
                db.session.rollback()
                flash('The order changed while retrying. Review its current status.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if isinstance(result, dict) and result.get('status') == 1 and result.get('order_id'):
                order.provider = result.get('provider', order.provider)
                order.provider_ref = str(result['order_id'])
                order.status = 'pending'
                message = 'Retry accepted by provider.'
            elif isinstance(result, dict) and result.get('status') == 0 and result.get('outcome_unknown') is False:
                order.status = 'failed'
                order.payment_status = 'refund_required'
                message = 'Provider explicitly rejected the retry; payment remains held.'
            else:
                order.status = 'on_hold'
                message = 'Retry outcome is uncertain; check the provider before taking further action.'
            _record_storefront_delivery_event(order, order.status,
                                              'provider_unknown' if order.status == 'on_hold' else 'provider',
                                              message)
            db.session.commit()
            flash(message, 'success' if order.status == 'pending' else 'error')
            return redirect(url_for('storefront.admin_storefront_commerce'))
        if action == 'sync_orders':
            active_orders = StorefrontOrder.query.filter(
                StorefrontOrder.status.in_(('pending', 'processing', 'on_hold')),
                StorefrontOrder.provider_ref.isnot(None),
                StorefrontOrder.provider_ref != '',
            ).order_by(StorefrontOrder.created_at.asc()).limit(50).all()
            updated = sum(1 for order in active_orders if _sync_storefront_order(order))
            flash(f'Checked {len(active_orders)} active shop orders; updated {updated}.', 'success')
            return redirect(url_for('storefront.admin_storefront_commerce'))
        if action in ('owner_order_confirm_accepted', 'owner_order_confirm_rejected'):
            order = StorefrontOrder.query.filter_by(
                id=request.form.get('order_id', type=int)
            ).with_for_update().first()
            latest = DeliveryStatusEvent.query.filter_by(
                storefront_order_id=order.id
            ).order_by(DeliveryStatusEvent.id.desc()).first() if order else None
            if (
                not order or order.payment_mode not in ('owner_wallet', 'owner_paystack', 'bdoz')
                or order.status != 'on_hold' or order.payment_status != 'paid'
                or order.provider_ref or not latest or latest.source != 'provider_unknown'
            ):
                flash('This order is not awaiting provider reconciliation.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if ((latest.message.startswith('Administrator submitted retry')
                 or latest.message.startswith('Provider submission is awaiting confirmation.'))
                    and latest.created_at > datetime.utcnow() - timedelta(minutes=5)):
                flash('Wait at least five minutes and confirm the provider result before reconciling this submission.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if action == 'owner_order_confirm_accepted':
                provider_ref = request.form.get('provider_ref', '').strip()
                if not provider_ref or len(provider_ref) > 100:
                    flash('Enter the confirmed provider order reference.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                order.provider_ref = provider_ref
                order.status = 'pending'
                _record_storefront_delivery_event(
                    order, 'pending', 'admin',
                    'Administrator confirmed that the provider accepted this order.',
                )
                detail = f'Provider accepted; reference {provider_ref}.'
            else:
                if order.payment_mode == 'owner_wallet':
                    wallet = Wallet.query.filter_by(
                        user_id=order.storefront.owner_id
                    ).with_for_update().first()
                    if not wallet:
                        current_app.logger.error(
                            'Cannot reconcile owner order %s: BDOZ wallet missing',
                            order.reference,
                        )
                        flash('The BDOZ wallet is missing; the order was not changed.', 'error')
                        return redirect(url_for('storefront.admin_storefront_commerce'))
                    wallet.balance = Decimal(str(wallet.balance)) + Decimal(str(order.amount))
                    order.payment_status = 'failed'
                    detail = 'Provider confirmed no order; BDOZ wallet refunded.'
                else:
                    order.payment_status = 'refund_required'
                    detail = 'Provider confirmed no order; Paystack payment retained for retry or refund.'
                order.status = 'failed'
                _record_storefront_delivery_event(
                    order, 'failed', 'admin', detail,
                )
            db.session.add(AuditLog(
                admin_id=current_user.id,
                action='storefront_owner_order_reconciled',
                target=f'storefront_order:{order.id}',
                detail=detail,
                ip_address=(request.remote_addr or '')[:45],
            ))
            db.session.commit()
            flash('Provider reconciliation recorded.', 'success')
            return redirect(url_for('storefront.admin_storefront_commerce'))
        if action == 'refund_wallet':
            order = StorefrontOrder.query.filter_by(
                id=request.form.get('order_id', type=int)
            ).populate_existing().with_for_update().first()
            confirmation = request.form.get('confirmation', '').strip()
            if (not order or order.payment_mode not in ('owner_wallet', 'agent_wallet')
                    or len(confirmation) > 100
                    or request.form.get('confirmed') != 'yes'):
                return jsonify({'error': 'A wallet order and confirmation that the provider did not deliver are required.'}), 400
            if order.status == 'failed' and order.payment_status == 'failed':
                return jsonify({'error': 'This wallet payment has already been refunded; no second refund was made.'}), 409
            if (order.status not in ('pending', 'processing', 'on_hold')
                    or order.payment_status != 'paid' or not order.provider_ref):
                return jsonify({'error': 'This wallet refund needs reconciliation. Only paid active orders with a confirmed provider reference can be refunded here.'}), 409
            db.session.add(AuditLog(
                admin_id=current_user.id, action='storefront_status_change',
                target=f'storefront_order:{order.id}',
                detail=f'{order.status} -> failed; wallet refund',
                ip_address=(request.remote_addr or '')[:45],
            ))
            _apply_storefront_delivery_status(order, 'failed', 'admin')
            if order.payment_status != 'failed':
                return jsonify({'success': True, 'status': 'failed',
                                'message': 'Delivery marked failed, but the wallet refund needs support review. No refund was recorded.'})
            return jsonify({'success': True, 'status': 'failed',
                            'message': 'Wallet refunded. Delivery status remains Failed so the order can follow the existing retry rules.'})
        if action == 'refund_paid':
            order = StorefrontOrder.query.filter_by(
                id=request.form.get('order_id', type=int)
            ).with_for_update().first()
            refund_reference = request.form.get('refund_reference', '').strip()
            json_request = request.accept_mimetypes.best == 'application/json'
            error = None
            if not order:
                error = 'Order not found. Refresh the page and try again.'
            elif order.status != 'failed':
                error = f'The delivery status is {order.status.replace("_", " ")}; an external refund can only be recorded for a failed order. Refresh the page.'
            elif json_request and order.payment_mode not in ('bdoz', 'owner_paystack'):
                error = f'The stored payment method is {order.payment_mode.replace("_", " ")}; use the matching wallet or refund workflow.'
            elif not (order.payment_status in ('refund_required', 'refund_requested')
                      or (order.payment_status == 'paid'
                          and order.payment_mode in ('bdoz', 'owner_paystack'))):
                error = f'The payment status is {order.payment_status.replace("_", " ")}. Review the existing payment and refund before taking further action.'
            elif len(refund_reference) > 100:
                error = 'The refund reference must be 100 characters or fewer.'
            elif request.form.get('confirmed') != 'yes':
                error = 'Confirm that the external refund has already been completed; recording it does not send money.'
            if error:
                if json_request:
                    return jsonify({'error': error}), 409
                flash(error, 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            order.payment_status = 'refunded'
            refund_request = StorefrontRefundRequest.query.filter_by(
                order_id=order.id
            ).first()
            if refund_request:
                refund_request.status = 'refunded'
                refund_request.refund_reference = refund_reference or None
                refund_request.reviewed_by = current_user.id
                refund_request.reviewed_at = datetime.utcnow()
            db.session.add(AuditLog(
                admin_id=current_user.id,
                action='storefront_order_refunded',
                target=f'storefront_order:{order.id}',
                detail=(f'Full refund GH₵{order.charge_amount:.2f}; '
                        + (f'reference {refund_reference}' if refund_reference else 'confirmed externally without reference'))[:500],
                ip_address=(request.remote_addr or '')[:45],
            ))
            db.session.commit()
            if json_request:
                return jsonify({'success': True, 'status': order.status, 'payment_status': 'refunded',
                                'message': 'External refund recorded. No payment was sent by BDOZ; delivery status remains Failed.'})
            flash('Refund recorded. The order is marked refunded.', 'success')
        elif action in ('payout_paid', 'payout_reject'):
            payout = StorefrontPayoutRequest.query.filter_by(
                id=request.form.get('payout_id', type=int), status='pending'
            ).with_for_update().first()
            if not payout:
                flash('Pending payout request not found.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if action == 'payout_paid':
                payment_reference = request.form.get('payment_reference', '').strip()
                if not payment_reference or len(payment_reference) > 100:
                    flash('Enter the external payout transaction reference.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                payout.status = 'paid'
                payout.payment_reference = payment_reference
                payout.reviewed_by = current_user.id
                payout.reviewed_at = datetime.utcnow()
                wallet = StorefrontWallet.query.filter_by(
                    storefront_id=payout.storefront_id
                ).first()
                if not wallet:
                    current_app.logger.error(
                        'Storefront wallet missing while marking payout %s paid',
                        payout.reference,
                    )
                    db.session.rollback()
                    flash('The shop wallet could not be found; payout was not changed.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                db.session.add(StorefrontPayoutLedger(
                    payout_request_id=payout.id,
                    storefront_id=payout.storefront_id,
                    amount=Decimal('0.00'),
                    balance_after=wallet.balance,
                    entry_type='payout_paid',
                ))
                detail = (
                    f'Paid GH₵{payout.amount:.2f} to {payout.momo_network} '
                    f'{payout.momo_number}; reference {payment_reference}'
                )
                db.session.add(AuditLog(
                    admin_id=current_user.id,
                    action='storefront_payout_paid',
                    target=f'storefront_payout:{payout.id}',
                    detail=detail[:500],
                    ip_address=(request.remote_addr or '')[:45],
                ))
                db.session.commit()
                flash('Payout marked paid and recorded.', 'success')
            else:
                reason = request.form.get('reason', '').strip()
                if not reason or len(reason) > 500:
                    flash('Enter a rejection reason of at most 500 characters.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                payout.status = 'rejected'
                payout.review_note = reason
                payout.reviewed_by = current_user.id
                payout.reviewed_at = datetime.utcnow()
                _release_storefront_payout(payout, 'payout_reversal')
                db.session.add(AuditLog(
                    admin_id=current_user.id,
                    action='storefront_payout_rejected',
                    target=f'storefront_payout:{payout.id}',
                    detail=reason[:500],
                    ip_address=(request.remote_addr or '')[:45],
                ))
                db.session.commit()
                flash('Payout rejected and reserved funds returned to the shop.', 'success')
        elif action in ('agent_payout_paid', 'agent_payout_reject'):
            payout = StorefrontAgentPayoutRequest.query.filter_by(
                id=request.form.get('agent_payout_id', type=int),
                handler='admin',
                status='pending',
            ).with_for_update().first()
            if not payout:
                flash('Pending shop-agent payout request not found.', 'error')
                return redirect(url_for('storefront.admin_storefront_commerce'))
            if action == 'agent_payout_paid':
                payment_reference = request.form.get('payment_reference', '').strip()
                if not payment_reference or len(payment_reference) > 100:
                    flash('Enter the external payout transaction reference.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                payout.status = 'paid'
                payout.payment_reference = payment_reference
            else:
                reason = request.form.get('reason', '').strip()
                if not reason or len(reason) > 500:
                    flash('Enter a payout rejection reason of at most 500 characters.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                if not _apply_agent_wallet_change(
                    payout.agent, payout.reference, 'earnings',
                    payout.amount, 'payout_reversal',
                ):
                    db.session.rollback()
                    current_app.logger.error(
                        'Could not release rejected shop-agent payout %s',
                        payout.reference,
                    )
                    flash('Reserved agent earnings could not be restored; contact support.', 'error')
                    return redirect(url_for('storefront.admin_storefront_commerce'))
                payout.status = 'rejected'
                payout.review_note = reason
            payout.reviewed_by = current_user.id
            payout.reviewed_at = datetime.utcnow()
            db.session.add(AuditLog(
                admin_id=current_user.id,
                action='storefront_agent_payout_' + payout.status,
                target=f'storefront_agent_payout:{payout.id}',
                detail=(
                    f'{payout.storefront.name} / {payout.agent.display_name}: '
                    f'GH₵{payout.amount:.2f} {payout.momo_network} '
                    f'{payout.momo_number} {payout.payment_reference or payout.review_note or ""}'
                )[:500],
                ip_address=(request.remote_addr or '')[:45],
            ))
            db.session.commit()
            flash('Shop-agent payout request updated.', 'success')
        else:
            flash('Unknown storefront commerce action.', 'error')
        return redirect(url_for('storefront.admin_storefront_commerce'))

    latest_event_id = db.session.query(db.func.max(DeliveryStatusEvent.id)).filter(
        DeliveryStatusEvent.storefront_order_id == StorefrontOrder.id,
    ).correlate(StorefrontOrder).scalar_subquery()
    uncertain_orders = StorefrontOrder.query.filter(
        StorefrontOrder.payment_mode.in_(('owner_wallet', 'owner_paystack', 'bdoz')),
        StorefrontOrder.status == 'on_hold',
        StorefrontOrder.payment_status == 'paid',
        db.or_(StorefrontOrder.provider_ref.is_(None), StorefrontOrder.provider_ref == ''),
        StorefrontOrder.delivery_status_events.any(db.and_(
            DeliveryStatusEvent.id == latest_event_id,
            DeliveryStatusEvent.source == 'provider_unknown',
        )),
    ).order_by(StorefrontOrder.created_at.asc()).limit(100).all()
    orders = StorefrontOrder.query.order_by(StorefrontOrder.created_at.desc()).limit(100).all()
    selected_id = request.args.get('order_id', type=int)
    if selected_id and not any(order.id == selected_id for order in orders):
        selected = db.session.get(StorefrontOrder, selected_id)
        if selected:
            orders.insert(0, selected)
    payouts = StorefrontPayoutRequest.query.order_by(
        (StorefrontPayoutRequest.status == 'pending').desc(),
        StorefrontPayoutRequest.created_at.desc(),
    ).limit(100).all()
    agent_payouts = StorefrontAgentPayoutRequest.query.filter_by(
        handler='admin'
    ).order_by(
        (StorefrontAgentPayoutRequest.status == 'pending').desc(),
        StorefrontAgentPayoutRequest.created_at.desc(),
    ).limit(100).all()
    wallets = StorefrontWallet.query.order_by(StorefrontWallet.storefront_id).all()
    return render_template(
        'dashboard/admin_storefront_commerce.html',
        orders=orders,
        uncertain_orders=uncertain_orders,
        payouts=payouts,
        agent_payouts=agent_payouts,
        wallets=wallets,
        form_token=token,
    )


@storefront_bp.route('/storefront/application', methods=['GET', 'POST'])
@login_required
def application():
    if current_user.role != 'agent' or not current_user.is_active or not current_user.is_approved:
        flash('Storefront applications are currently available to approved agents.', 'error')
        return redirect(url_for('dashboard.index'))

    application = StorefrontApplication.query.filter_by(owner_id=current_user.id).order_by(
        StorefrontApplication.created_at.desc()
    ).first()
    storefront = Storefront.query.filter_by(owner_id=current_user.id).first()
    storefront_agents = StorefrontAgent.query.filter_by(
        storefront_id=storefront.id
    ).order_by(
        (StorefrontAgent.status == 'pending').desc(),
        StorefrontAgent.created_at.desc(),
    ).all() if storefront else []
    member_form_token = secrets.token_urlsafe(32)
    session['storefront_member_review_token'] = member_form_token

    if request.method == 'POST':
        if storefront:
            if request.form.get('action') != 'save_branding':
                flash('This storefront is already approved. Update its branding below.', 'error')
                return redirect(url_for('storefront.application'))
            shop_name = request.form.get('shop_name', '').strip()
            tagline = request.form.get('tagline', '').strip()
            description = request.form.get('description', '').strip()
            primary_color = request.form.get('primary_color', '').strip()
            accent_color = request.form.get('accent_color', '').strip()
            errors = []
            if not shop_name or len(shop_name) > 120:
                errors.append('Shop name is required and must be 120 characters or fewer.')
            if len(tagline) > 160:
                errors.append('Tagline must be 160 characters or fewer.')
            if len(description) > 2000:
                errors.append('Shop description must be 2,000 characters or fewer.')
            if not COLOR_PATTERN.fullmatch(primary_color) or not COLOR_PATTERN.fullmatch(accent_color):
                errors.append('Choose valid six-digit hex colors.')
            if errors:
                for error in errors:
                    flash(error, 'error')
            else:
                storefront.name = shop_name
                storefront.tagline = tagline or None
                storefront.description = description or None
                storefront.primary_color = primary_color.lower()
                storefront.accent_color = accent_color.lower()
                db.session.commit()
                flash('Storefront branding saved.', 'success')
                return redirect(url_for('storefront.application'))

            return render_template(
                'dashboard/storefront_application.html',
                application=application,
                storefront=storefront,
                storefront_agents=storefront_agents,
                owner_purchase_url=_owner_customer_purchase_url(storefront),
                member_form_token=member_form_token,
                base_domain=current_app.config.get(
                    'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
                ),
            )

        if storefront or (application and application.status in ('pending', 'approved')):
            flash('You already have an active storefront application.', 'error')
            return redirect(url_for('storefront.application'))

        shop_name = request.form.get('shop_name', '').strip()
        subdomain = request.form.get('subdomain', '').strip().lower()
        custom_domain = _normalize_custom_domain(request.form.get('custom_domain'))
        business_name = request.form.get('business_name', '').strip()
        description = request.form.get('business_description', '').strip()
        contact_name = request.form.get('contact_name', '').strip()
        contact_email = request.form.get('contact_email', '').strip().lower()
        contact_phone = request.form.get('contact_phone', '').strip()
        payment_mode = 'bdoz'

        errors = []
        if not shop_name or len(shop_name) > 120:
            errors.append('Enter a shop name of 1–120 characters.')
        if not SUBDOMAIN_PATTERN.fullmatch(subdomain) or subdomain in RESERVED_SUBDOMAINS:
            errors.append('Choose a valid, non-reserved subdomain.')
        if custom_domain == '':
            errors.append('Enter a valid custom domain without a URL or path.')
        if custom_domain:
            base_domain = current_app.config.get(
                'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
            ).lower()
            if custom_domain == base_domain or custom_domain.endswith('.' + base_domain):
                errors.append('Use the subdomain field for a BDOZ domain.')
        if not business_name or len(business_name) > 160:
            errors.append('Enter your business name.')
        if not contact_name or len(contact_name) > 120 or len(contact_phone) > 30 or not contact_phone:
            errors.append('Enter valid contact details.')
        if not contact_email or len(contact_email) > 120 or '@' not in contact_email:
            errors.append('Enter valid contact details.')
        if len(description) > 2000:
            errors.append('Business description must be 2,000 characters or fewer.')
        if StorefrontApplication.query.filter(
            StorefrontApplication.requested_subdomain == subdomain,
            StorefrontApplication.owner_id != current_user.id,
            StorefrontApplication.status.in_(('pending', 'approved')),
        ).first() or Storefront.query.filter_by(subdomain=subdomain).first():
            errors.append('That subdomain is already requested or in use.')
        if custom_domain and (
            Storefront.query.filter_by(custom_domain=custom_domain).first()
            or StorefrontApplication.query.filter(
                StorefrontApplication.custom_domain == custom_domain,
                StorefrontApplication.owner_id != current_user.id,
                StorefrontApplication.status.in_(('pending', 'approved')),
            ).first()
        ):
            errors.append('That custom domain is already requested or in use.')

        if errors:
            for error in errors:
                flash(error, 'error')
        else:
            if application is None:
                application = StorefrontApplication(owner_id=current_user.id)
                db.session.add(application)
            application.shop_name = shop_name
            application.requested_subdomain = subdomain
            application.custom_domain = custom_domain
            application.business_name = business_name
            application.business_description = description or None
            application.contact_name = contact_name
            application.contact_email = contact_email
            application.contact_phone = contact_phone
            application.payment_mode = payment_mode
            application.paystack_account_name = None
            application.paystack_account_email = None
            application.status = 'pending'
            application.review_reason = None
            application.reviewed_by = None
            application.reviewed_at = None
            for admin in User.query.filter_by(role='admin', is_active=True).all():
                db.session.add(Notification(
                    user_id=admin.id,
                    message=f'New storefront application from {current_user.username}: {shop_name}',
                    type='info',
                    link=url_for('storefront.admin_applications'),
                ))
            db.session.commit()
            flash('Storefront application submitted for BDOZ review.', 'success')
            return redirect(url_for('storefront.application'))

    return render_template(
        'dashboard/storefront_application.html',
        application=application,
        storefront=storefront,
        storefront_agents=storefront_agents,
        owner_purchase_url=_owner_customer_purchase_url(storefront) if storefront else None,
        member_form_token=member_form_token,
        base_domain=current_app.config.get(
            'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
        ),
    )


@storefront_bp.route('/storefront/agents/<int:agent_id>/review', methods=['POST'])
@login_required
def review_agent(agent_id):
    if current_user.role != 'agent' or not current_user.is_active or not current_user.is_approved:
        flash('Only the approved shop owner can review agent requests.', 'error')
        return redirect(url_for('dashboard.index'))
    shop = Storefront.query.filter_by(owner_id=current_user.id).first_or_404()
    token = request.form.get('form_token', '')
    expected = session.get('storefront_member_review_token', '')
    if not token or not expected or not hmac.compare_digest(token, expected):
        flash('This review form expired. Reload the storefront page and try again.', 'error')
        return redirect(url_for('storefront.application'))

    agent = StorefrontAgent.query.filter_by(
        id=agent_id, storefront_id=shop.id
    ).first_or_404()
    decision = request.form.get('decision', '').strip()
    reason = request.form.get('reason', '').strip()
    if not _review_agent_membership(shop, agent, decision, reason, current_user.id):
        flash('Check the request status and rejection reason.', 'error')
        return redirect(url_for('storefront.application'))
    flash('Shop-agent membership updated.', 'success')
    return redirect(url_for('storefront.application'))


@storefront_bp.route('/admin/storefront-applications', methods=['GET', 'POST'])
@login_required
def admin_applications():
    if current_user.role != 'admin' or not current_user.is_active:
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.index'))

    activation_token = session.get('storefront_activation_token')
    if not activation_token:
        activation_token = secrets.token_urlsafe(32)
        session['storefront_activation_token'] = activation_token

    if request.method == 'POST':
        application_id = request.form.get('application_id', type=int)
        decision = request.form.get('decision', '').strip()
        reason = request.form.get('reason', '').strip()
        application = StorefrontApplication.query.filter_by(id=application_id).with_for_update().first()
        if not application:
            flash('Storefront application not found.', 'error')
            return redirect(url_for('storefront.admin_applications'))

        if decision == 'delete':
            submitted_token = request.form.get('form_token', '')
            if not submitted_token or not hmac.compare_digest(
                activation_token, submitted_token
            ):
                flash('This storefront deletion form expired. Reload and try again.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            if application.status != 'approved':
                flash('Only approved storefront accounts can be deleted here.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            shop = Storefront.query.filter_by(
                application_id=application.id
            ).with_for_update().first()
            if not shop:
                flash('This storefront no longer exists.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            if request.form.get('delete_confirmed') != 'yes':
                flash('Confirm that you want to permanently delete this storefront and its data.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            if StorefrontAgent.query.filter_by(storefront_id=shop.id).first():
                flash(
                    'This storefront cannot be deleted because its owner has recruited agents.',
                    'error',
                )
                return redirect(url_for('storefront.admin_applications'))
            try:
                if not _delete_storefront_without_agents(
                    shop, application, current_user
                ):
                    flash(
                        'This storefront cannot be deleted because its owner has recruited agents.',
                        'error',
                    )
                    return redirect(url_for('storefront.admin_applications'))
            except SQLAlchemyError:
                db.session.rollback()
                current_app.logger.exception(
                    'Could not delete storefront for application %s',
                    application.id,
                )
                flash(
                    'Storefront deletion failed. No partial deletion was saved; check the application logs.',
                    'error',
                )
                return redirect(url_for('storefront.admin_applications'))
            flash(
                'Storefront and its data were deleted. The owner BDOZ account was retained.',
                'success',
            )
            return redirect(url_for('storefront.admin_applications'))

        if decision == 'activate':
            submitted_token = request.form.get('form_token', '')
            if not submitted_token or not hmac.compare_digest(
                activation_token, submitted_token
            ):
                flash('This activation form expired. Reload and try again.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            if application.status != 'approved':
                flash('Only approved storefronts can be activated.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            shop = Storefront.query.filter_by(
                application_id=application.id
            ).with_for_update().first()
            if not shop or shop.status != 'pending_setup':
                flash('This storefront is not waiting for activation.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            if request.form.get('activation_confirmed') != 'yes':
                flash(
                    'Confirm that the storefront URL and HTTPS have been checked '
                    'before activating it.',
                    'error',
                )
                return redirect(url_for('storefront.admin_applications'))

            shop.status = 'active'
            shop.custom_domain_status = (
                'verified' if shop.custom_domain else 'not_configured'
            )
            public_host = (
                shop.custom_domain
                or f"{shop.subdomain}.{current_app.config.get('STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop')}"
            )
            public_url = f'https://{public_host}'
            db.session.add(Notification(
                user_id=application.owner_id,
                message=f'Your storefront is live: {public_url}',
                type='success',
                link=url_for('storefront.application'),
            ))
            _record_admin_action(
                application,
                'storefront_activated',
                f'Activated {public_url} after confirming DNS and HTTPS readiness.',
            )
            db.session.commit()
            flash(f'Storefront activated: {public_url}', 'success')
            return redirect(url_for('storefront.admin_applications'))

        if decision in ('suspend', 'resume'):
            submitted_token = request.form.get('form_token', '')
            if not submitted_token or not hmac.compare_digest(
                activation_token, submitted_token
            ):
                flash('This storefront control form expired. Reload and try again.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            if application.status != 'approved':
                flash('Only approved storefronts can be suspended or resumed.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            shop = Storefront.query.filter_by(
                application_id=application.id
            ).with_for_update().first()
            expected_status = 'active' if decision == 'suspend' else 'suspended'
            target_status = 'suspended' if decision == 'suspend' else 'active'
            if not shop or shop.status != expected_status:
                flash(
                    'This storefront status has changed. Reload and try again.',
                    'error',
                )
                return redirect(url_for('storefront.admin_applications'))
            if request.form.get('control_confirmed') != 'yes':
                flash(
                    'Confirm that you want to ' + decision + ' this storefront.',
                    'error',
                )
                return redirect(url_for('storefront.admin_applications'))

            shop.status = target_status
            public_host = (
                shop.custom_domain
                if shop.custom_domain and shop.custom_domain_status == 'verified'
                else (
                    f"{shop.subdomain}."
                    f"{current_app.config.get('STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop')}"
                )
            )
            public_url = f'https://{public_host}'
            action = 'storefront_suspended' if decision == 'suspend' else 'storefront_resumed'
            message = (
                f'Your storefront has been suspended by BDOZ: {public_url}'
                if decision == 'suspend'
                else f'Your storefront is active again: {public_url}'
            )
            db.session.add(Notification(
                user_id=application.owner_id,
                message=message,
                type='error' if decision == 'suspend' else 'success',
                link=url_for('storefront.application'),
            ))
            _record_admin_action(
                application,
                action,
                f'{decision.title()} storefront {public_url}. '
                'The owner BDOZ account and storefront data were retained.',
            )
            db.session.commit()
            flash(
                'Storefront suspended; its owner account and data remain intact.'
                if decision == 'suspend'
                else 'Storefront resumed.',
                'success',
            )
            return redirect(url_for('storefront.admin_applications'))

        if application.status != 'pending':
            flash('Pending application not found.', 'error')
            return redirect(url_for('storefront.admin_applications'))

        if decision == 'reject':
            if not reason:
                flash('A rejection reason is required.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            application.status = 'rejected'
            application.review_reason = reason[:500]
            application.reviewed_by = current_user.id
            application.reviewed_at = datetime.utcnow()
            db.session.add(Notification(
                user_id=application.owner_id,
                message=f'Storefront application rejected: {reason[:400]}',
                type='error',
                link=url_for('storefront.application'),
            ))
            _record_admin_action(application, 'storefront_application_rejected', reason)
        elif decision == 'approve':
            conflicts = [
                Storefront.owner_id == application.owner_id,
                Storefront.subdomain == application.requested_subdomain,
            ]
            if application.custom_domain:
                conflicts.append(Storefront.custom_domain == application.custom_domain)
            if Storefront.query.filter(db.or_(*conflicts)).first():
                flash('This owner or domain is already assigned to a storefront.', 'error')
                return redirect(url_for('storefront.admin_applications'))
            application.status = 'approved'
            application.review_reason = None
            application.reviewed_by = current_user.id
            application.reviewed_at = datetime.utcnow()
            db.session.add(Storefront(
                application_id=application.id,
                owner_id=application.owner_id,
                name=application.shop_name,
                subdomain=application.requested_subdomain,
                custom_domain=application.custom_domain,
                payment_mode='bdoz',
                paystack_account_name=None,
                paystack_account_email=None,
                description=application.business_description,
                custom_domain_status='pending' if application.custom_domain else 'not_configured',
                status='pending_setup',
            ))
            db.session.add(Notification(
                user_id=application.owner_id,
                message='Your storefront application was approved. BDOZ will complete domain activation after DNS and HTTPS checks.',
                type='success',
                link=url_for('storefront.application'),
            ))
            _record_admin_action(application, 'storefront_application_approved', application.requested_subdomain)
        else:
            flash('Choose approve or reject.', 'error')
            return redirect(url_for('storefront.admin_applications'))

        db.session.commit()
        flash('Application review saved.', 'success')
        return redirect(url_for('storefront.admin_applications'))

    applications = StorefrontApplication.query.order_by(
        (StorefrontApplication.status == 'pending').desc(),
        StorefrontApplication.created_at.desc(),
    ).all()
    storefront_ids = [
        application.storefront.id
        for application in applications
        if application.storefront
    ]
    storefront_agent_counts = {
        storefront_id: count
        for storefront_id, count in db.session.query(
            StorefrontAgent.storefront_id, db.func.count(StorefrontAgent.id)
        ).filter(
            StorefrontAgent.storefront_id.in_(storefront_ids)
        ).group_by(StorefrontAgent.storefront_id).all()
    } if storefront_ids else {}
    return render_template(
        'dashboard/admin_storefront_applications.html',
        applications=applications,
        activation_token=activation_token,
        storefront_agent_counts=storefront_agent_counts,
    )
