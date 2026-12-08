from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash, Response, current_app, session, send_file, make_response
from flask_login import login_required, current_user
from app.models import User, Wallet, Transaction, BundlePrice, Earning, WithdrawalRequest, PromoCode, PromoCodeClaim, Beneficiary, AuditLog, DeliveryStatusEvent, StorefrontAgent, StorefrontBundle, StorefrontAgentPrice
from app.services.elsbee import get_balance as elsbee_balance, get_bundles as elsbee_bundles
from app.services.commission import get_cost_for_user, distribute_commissions, get_price
from app.services import provider as data_provider
from app.services.provider import place_order
from app import db
from decimal import Decimal
import secrets, requests as req, os, csv, io, threading
from datetime import datetime, timedelta
from functools import wraps

import re as _re

def _numeric_sort_key(bundle):
    """Extract numeric value from volume string for proper sorting (1GB < 2GB < 10GB)."""
    m = _re.search(r'[\d.]+', str(bundle.get('volume', bundle) if isinstance(bundle, dict) else bundle))
    return float(m.group()) if m else 0

dashboard_bp = Blueprint('dashboard', __name__)
_repair_attempts = {}

NETWORKS = ['MTN', 'AT', 'TEL']


def _find_seller(username):
    from urllib.parse import unquote
    raw = unquote((username or '').strip())
    if not raw:
        return None
    if raw.lower() == 'pmu':
        return None
    if raw.lower() in ('direct-purchase', 'direct_purchase'):
        return User.query.filter_by(role='admin').order_by(User.id).first()
    variants = []
    for v in (raw, raw.replace('-', ' '), raw.replace(' ', '-'), raw.replace('_', ' ')):
        v = v.strip()
        if v and v.lower() not in [x.lower() for x in variants]:
            variants.append(v)
    lowered = [v.lower() for v in variants]
    seller = User.query.filter(db.func.lower(User.username).in_(lowered)).first()
    if seller:
        return seller
    return User.query.filter(User.purchase_slug.in_(variants)).first()


def _resolve_wallet_balance(user=None):
    """Return the effective top-up wallet balance for the given user.
    Admins share the first admin's wallet."""
    if user is None:
        user = current_user
    try:
        if user.role == 'admin':
            first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
            wallet_user = first_admin if first_admin else user
            return wallet_user.wallet.balance if wallet_user.wallet else Decimal('0.00')
        return user.wallet.balance if user.wallet else Decimal('0.00')
    except Exception:
        return Decimal('0.00')


def _admin_wallet_uid(user=None):
    """Return the effective wallet user_id. Admins share the first admin's wallet."""
    if user is None:
        user = current_user
    if user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        return first_admin.id if first_admin else user.id
    return user.id


def _refund_failed_order(tx):
    """
    Refund failed orders back to the buyer's wallet.
    - Wallet purchases: refund tx.amount to buyer
    - Paystack purchases: no internal wallet to refund
    """
    if not tx.amount or tx.wallet_refunded:
        return
    if tx.payment_method in ('wallet', 'api'):
        wallet = Wallet.query.filter_by(user_id=tx.user_id).first()
        if wallet:
            wallet.balance += Decimal(str(tx.amount))
            tx.wallet_refunded = True
    try:
        from app.routes.webhook import _send_failure_email
        _send_failure_email(tx)
    except Exception:
        pass
def _refund_order(tx, refund_from_admin=False):
    """
    Refund an order back to the buyer's wallet without sending a failure email.
    Used for manual refunded status changes.
    - Wallet purchases: refund tx.amount to buyer
    - Paystack/link purchases: refund tx.amount from admin wallet to buyer wallet
      because AI cannot refund directly from Paystack.
    """
    if not tx.amount or tx.wallet_refunded:
        return
    if tx.payment_method in ('wallet', 'api'):
        wallet = Wallet.query.filter_by(user_id=tx.user_id).first()
        if wallet:
            wallet.balance += Decimal(str(tx.amount))
            tx.wallet_refunded = True
    else:
        # For Paystack/link orders: deduct from admin wallet and credit buyer wallet
        admin_wallet = Wallet.query.filter_by(user_id=_admin_wallet_uid()).first()
        buyer_wallet = Wallet.query.filter_by(user_id=tx.user_id).first()
        if admin_wallet and buyer_wallet:
            admin_wallet.balance -= Decimal(str(tx.amount))
            buyer_wallet.balance += Decimal(str(tx.amount))
            tx.wallet_refunded = True

# --- Rate limiting (simple in-memory, per-user per-minute) ---
_rate_cache = {}

def _check_rate_limit(user_id, limit=10, window=60):
    """Return True if request is allowed, False if rate limited."""
    now = datetime.utcnow()
    key = f'api_{user_id}'
    hits = _rate_cache.get(key, [])
    hits = [t for t in hits if (now - t).total_seconds() < window]
    if len(hits) >= limit:
        return False
    hits.append(now)
    _rate_cache[key] = hits
    return True

# --- Audit log helper ---
def audit(action, target=None, detail=None):
    try:
        from app.models import AuditLog
        ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
        db.session.add(AuditLog(
            admin_id=current_user.id,
            action=action,
            target=target,
            detail=detail,
            ip_address=ip[:45]
        ))
    except Exception:
        pass

def get_provider_balances():
    """Fetch provider balances. Returns cached value if available."""
    from flask import g
    if hasattr(g, '_provider_balances'):
        return g._provider_balances
    balances = {'elsbee': None, 'datamart': None, 'databosshub': None, 'browndatahub': None, 'datasika': None}
    try:
        from app.services.elsbee import get_balance
        result = get_balance()
        if result.get('status') == 'success':
            balances['elsbee'] = result['data']['balance']
    except Exception:
        pass
    try:
        from app.services.datamart import get_balance_data
        result = get_balance_data()
        if result.get('status') == 'success':
            balances['datamart'] = result['data']['balance']
    except Exception:
        pass
    try:
        from app.services.databosshub import get_balance
        result = get_balance()
        if result.get('status') == 'success':
            balances['databosshub'] = result['data']['balance']
    except Exception:
        pass
    try:
        from app.services.browndatahub import get_balance
        result = get_balance()
        if result.get('status') == 'success':
            balances['browndatahub'] = result['data']['balance']
    except Exception:
        pass
    try:
        from app.services.datasika import get_balance
        result = get_balance()
        if result.get('status') == 'success':
            balances['datasika'] = result['data']['balance']
    except Exception:
        pass
    g._provider_balances = balances
    return balances


def check_low_balances_and_send_alerts():
    """Check all provider balances and send alerts if they're below thresholds."""
    from app.models import SiteConfig
    from datetime import datetime, timedelta
    import os

    # Get thresholds from SiteConfig or use defaults
    thresholds = {
        'elsbee': float(SiteConfig.get('low_balance_threshold_elsbee', '50')),
        'datamart': float(SiteConfig.get('low_balance_threshold_datamart', '50')),
        'databosshub': float(SiteConfig.get('low_balance_threshold_databosshub', '50')),
        'browndatahub': float(SiteConfig.get('low_balance_threshold_browndatahub', '50')),
        'datasika': float(SiteConfig.get('low_balance_threshold_datasika', '50')),
    }
    balances = get_provider_balances()
    now = datetime.utcnow()
    cooldown_hours = 4  # Don't send alerts more than once every 4 hours

    alerts_to_send = []
    for provider, balance in balances.items():
        if balance is None:
            continue
        try:
            balance_float = float(balance)
        except ValueError:
            continue

        if balance_float <= thresholds[provider]:
            # Check when we last sent an alert for this provider
            last_alert_str = SiteConfig.get(f'last_low_balance_alert_{provider}', '')
            last_alert = None
            if last_alert_str:
                try:
                    last_alert = datetime.fromisoformat(last_alert_str)
                except ValueError:
                    pass

            if not last_alert or (now - last_alert) > timedelta(hours=cooldown_hours):
                alerts_to_send.append((provider, balance_float))

    if not alerts_to_send:
        return

    # Prepare alert message
    alert_lines = ["⚠️ Low Balance Alert!"]
    for provider, balance in alerts_to_send:
        alert_lines.append(f"• {provider.capitalize()}: GH₵{balance:.2f}")
    alert_lines.append("Please top up your account soon!")
    alert_message = "\n".join(alert_lines)
    html_alert = "<br>".join(alert_lines)

    # Send email
    admin_email = os.environ.get('MAIL_USERNAME', '')
    if admin_email:
        try:
            from app import mail
            from flask_mail import Message
            msg = Message(
                subject="⚠️ Low Provider Balance Alert",
                recipients=[admin_email],
                html=f"<div style='font-family:sans-serif;max-width:480px;margin:auto;padding:24px'><h2 style='color:#dc2626'>{alert_lines[0]}</h2><p style='color:#1f2937'>{html_alert}</p></div>"
            )
            mail.send(msg)
        except Exception as e:
            print(f"Low balance email error: {e}")

    # Send SMS via configured provider if we have admin phone in env
    admin_phone = os.environ.get('ADMIN_PHONE', '')
    if admin_phone:
        try:
            from app.services.sms import send_sms
            send_sms(admin_phone, alert_message)
        except Exception as e:
            print(f"Low balance SMS error: {e}")

    # Update last alert times
    for provider, _ in alerts_to_send:
        SiteConfig.set(f'last_low_balance_alert_{provider}', now.isoformat())
    db.session.commit()

def _is_network_disabled(network):
    """Return True if the admin has disabled this network via Bundle Status page."""
    from app.models import SiteConfig
    return SiteConfig.get(f'network_disabled_{network.upper()}', '0') == '1'


# Ghana mobile number prefix → network mapping
_GH_PREFIXES = {
    'MTN': {'054', '055', '059', '024', '025', '053'},
    'AT':  {'027', '057', '026', '056'},   # AirtelTigo
    'TEL': {'020', '050','030'},                         # Telecel (formerly Vodafone)
}

def _validate_phone_format(phone: str) -> bool:
    """
    Validate that phone number matches exact format: 0241899321 (10 digits, starts with 0)
    Rejects formats like: 0241 899 321, +233241899321, 233241899321
    """
    # Must be exactly 10 digits starting with 0
    return bool(_re.match(r'^0[0-9]{9}$', phone))

def _detect_number_network(phone: str):
    """
    Return the network slug ('MTN', 'AT', 'TEL') for a Ghana mobile number,
    or None if unrecognised.
    Strips leading +233 / 233 / 0 and works on the 10-digit local form.
    """
    digits = _re.sub(r'\D', '', phone)
    # Normalise to 10-digit local format
    if digits.startswith('233') and len(digits) == 12:
        digits = '0' + digits[3:]
    elif digits.startswith('0') and len(digits) == 10:
        pass
    else:
        return None
    prefix = digits[:3]
    for network, prefixes in _GH_PREFIXES.items():
        if prefix in prefixes:
            return network
    return None


def _network_mismatch_error(selected: str, phone: str):
    """
    Return an error message string if the phone number does not belong to
    the selected network, or None if everything is fine.
    """
    detected = _detect_number_network(phone)
    if detected is None:
        return None   # unrecognised prefix — let the provider handle it
    if detected != selected.upper():
        network_names = {'MTN': 'MTN', 'AT': 'AirtelTigo', 'TEL': 'Telecel'}
        selected_name = network_names.get(selected.upper(), selected)
        detected_name = network_names.get(detected, detected)
        return (
            f'Number {phone} appears to be a {detected_name} number but you selected '
            f'{selected_name}. Please check the number or change the network.'
        )
    return None


def get_my_bundles(user, price_type='customer'):
    """Get bundles this user has set for a given price_type, sorted numerically.
    For agents/subagents, silently excludes any customer prices below their cost floor.
    Disabled networks (set via Bundle Status) are excluded entirely.
    Falls back to base prices when customer prices don't exist, so public buy
    pages always show available bundles even before customer prices are set."""
    prices = BundlePrice.query.filter_by(
        owner_id=user.id, price_type=price_type, is_active=True
    ).order_by(BundlePrice.network).all()
    import sys
    print(f'[GET_MY_BUNDLES] user={user.username}, price_type={price_type}, found {len(prices)} active bundles', file=sys.stderr)
    result = {}
    for p in prices:
        if _is_network_disabled(p.network):
            continue
        if price_type == 'customer' and user.role in ('agent', 'subagent'):
            cost = get_cost_for_user(user, p.network, p.volume)
            if cost and p.price < cost:
                continue
        result.setdefault(p.network, []).append({'volume': p.volume, 'price': float(p.price)})
    if price_type == 'customer' and not result:
        base_prices = BundlePrice.query.filter_by(
            owner_id=user.id, price_type='base', is_active=True
        ).order_by(BundlePrice.network).all()
        print(f'[GET_MY_BUNDLES] No customer prices, fallback to {len(base_prices)} base prices', file=sys.stderr)
        for p in base_prices:
            if _is_network_disabled(p.network):
                continue
            result.setdefault(p.network, []).append({'volume': p.volume, 'price': float(p.price)})
    import re
    def _num(b):
        m = re.search(r'[\d.]+', str(b['volume']))
        return float(m.group()) if m else 0
    for net in result:
        result[net].sort(key=_num)
    print(f'[GET_MY_BUNDLES] returning: {result}', file=sys.stderr)
    return result


@dashboard_bp.route('/')
@login_required
def index():
    # Admins share dashboard — show first admin's transactions
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        shared_uid = first_admin.id if first_admin else current_user.id
        transactions = Transaction.query.filter_by(user_id=shared_uid).order_by(Transaction.created_at.desc()).limit(10).all()
    else:
        transactions = current_user.transactions.order_by(Transaction.created_at.desc()).limit(10).all()
    # For admins, show bundles from the shared first-admin account
    # For agents/subagents, show admin's agent/base prices (what they pay to buy)
    first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
    if current_user.role == 'admin':
        bundle_user = first_admin if first_admin else current_user
        bundles = get_my_bundles(bundle_user, 'customer')
    elif current_user.role in ('agent', 'subagent'):
        # Show the agent/subagent's own customer prices (same as their purchase link)
        bundles = get_my_bundles(current_user, 'customer')
    else:
        bundle_user = current_user
        bundles = get_my_bundles(bundle_user, 'customer')
    total_earnings = db.session.query(db.func.sum(Earning.amount)).filter_by(user_id=current_user.id).scalar() or 0
    # Don't fetch provider balances synchronously — loaded via AJAX to avoid blocking page render
    provider_balances = None
    maintenance_on = False
    if current_user.role == 'admin':
        from app.models import SiteConfig
        maintenance_on = SiteConfig.get('maintenance', '0') == '1'
        support_widget_enabled = SiteConfig.get('widget_support_enabled', '1') == '1'
        ai_widget_enabled = SiteConfig.get('widget_ai_enabled', '1') == '1'
        from app.models import Storefront
        pending_storefronts = Storefront.query.filter_by(
            status='pending_setup'
        ).order_by(Storefront.created_at.asc()).limit(10).all()
        active_storefront = Storefront.query.filter_by(
            status='active'
        ).order_by(Storefront.created_at.desc()).first()
        suspended_storefronts = Storefront.query.filter_by(
            status='suspended'
        ).order_by(Storefront.created_at.desc()).limit(
            9 if active_storefront else 10
        ).all()
        managed_storefronts = (
            ([active_storefront] if active_storefront else [])
            + suspended_storefronts
        )
        managed_storefronts.sort(
            key=lambda shop: shop.created_at, reverse=True
        )
        storefront_agent_counts = {
            storefront_id: count
            for storefront_id, count in db.session.query(
                StorefrontAgent.storefront_id, db.func.count(StorefrontAgent.id)
            ).filter(
                StorefrontAgent.storefront_id.in_(
                    [shop.id for shop in managed_storefronts]
                )
            ).group_by(StorefrontAgent.storefront_id).all()
        } if managed_storefronts else {}
        storefront_activation_token = session.get('storefront_activation_token')
        if not storefront_activation_token:
            storefront_activation_token = secrets.token_urlsafe(32)
            session['storefront_activation_token'] = storefront_activation_token
    else:
        support_widget_enabled = True
        ai_widget_enabled = True
        pending_storefronts = []
        managed_storefronts = []
        storefront_agent_counts = {}
        storefront_activation_token = None

    # Total orders count (avoid COUNT in template)
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        shared_uid = first_admin.id if first_admin else current_user.id
        total_orders_count = Transaction.query.filter_by(user_id=shared_uid).count()
    else:
        total_orders_count = current_user.transactions.count()

    # Resolve wallet balance (top-up only for agents/subagents)
    wallet_balance = _resolve_wallet_balance()

    # Commission balance for agents/subagents
    commission_balance = Decimal('0.00')
    if current_user.role in ('agent', 'subagent'):
        commission_balance = current_user.wallet.safe_commission_balance if current_user.wallet else Decimal('0.00')

    # Total agent + subagent wallet balances (admin only) — sum both balance types
    agents_total_wallet = None
    if current_user.role == 'admin':
        try:
            agents_total_wallet = db.session.query(
                db.func.sum(Wallet.balance + db.func.coalesce(Wallet.commission_balance, 0))
            ).join(User, User.id == Wallet.user_id)\
                .filter(User.role.in_(['agent', 'subagent']))\
                .scalar() or Decimal('0')
        except Exception:
            agents_total_wallet = db.session.query(db.func.sum(Wallet.balance))\
                .join(User, User.id == Wallet.user_id)\
                .filter(User.role.in_(['agent', 'subagent']))\
                .scalar() or Decimal('0')

    # Earnings summary for agents/subagents
    earnings_week = earnings_month = 0
    if current_user.role in ('agent', 'subagent'):
        now = datetime.utcnow()
        earnings_week = float(db.session.query(db.func.sum(Earning.amount)).filter(
            Earning.user_id == current_user.id,
            Earning.created_at >= now - timedelta(days=7)
        ).scalar() or 0)
        earnings_month = float(db.session.query(db.func.sum(Earning.amount)).filter(
            Earning.user_id == current_user.id,
            Earning.created_at >= now - timedelta(days=30)
        ).scalar() or 0)

    # Onboarding checklist for agents/subagents
    checklist = None
    if current_user.role in ('agent', 'subagent'):
        has_prices = BundlePrice.query.filter_by(
            owner_id=current_user.id, price_type='customer', is_active=True
        ).first() is not None
        has_balance = (current_user.wallet.balance > 0) if current_user.wallet else False
        has_orders = current_user.transactions.filter(Transaction.network != 'TOPUP').first() is not None
        checklist = {
            'prices': has_prices,
            'balance': has_balance,
            'orders': has_orders,
            'done': has_prices and has_balance and has_orders
        }

    # Delivery tracker summary (dashboard first card)
    delivery_card = None
    if transactions:
        tx0 = transactions[0]
        from datetime import datetime as _dt
        now = _dt.utcnow()

        scope_uid = shared_uid if current_user.role == 'admin' else current_user.id

        # Check for processing orders (priority)
        processing = Transaction.query.filter(
            Transaction.user_id == scope_uid,
            Transaction.status == 'processing',
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.asc()).first()

        # Check for queued orders (pending status)
        pending = Transaction.query.filter(
            Transaction.user_id == scope_uid,
            Transaction.status == 'pending',
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.asc()).first()

        # Check for completed orders
        last_delivered = Transaction.query.filter(
            Transaction.user_id == scope_uid,
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.desc()).first()

        if processing:
            active = processing
            active_status = 'processing'
        elif pending:
            active = pending
            active_status = 'pending'
        else:
            active = None
            active_status = 'completed'

        placed = active.created_at if active else None
        age_sec = (now - placed).total_seconds() if placed else None

        def _fmt(seconds):
            if not seconds or seconds < 0:
                return '—'
            m, s = divmod(int(seconds), 60)
            h, m = divmod(m, 60)
            if h:
                return f'{h}h {m}m'
            if m:
                return f'{m}m {s}s'
            return f'{s}s'

        same_network_recent = Transaction.query.filter(
            Transaction.user_id == scope_uid,
            Transaction.network == (active.network if active else tx0.network),
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.desc()).limit(5).all()
        secs_list = []
        for r in same_network_recent:
            if r.updated_at and r.created_at:
                secs_list.append(int((r.updated_at - r.created_at).total_seconds()))
        if secs_list:
            secs_list.sort()
            median_sec = secs_list[len(secs_list) // 2]
            m, s = divmod(median_sec, 60)
            h, m = divmod(m, 60)
            est_txt = f'{h}h {m}m' if h else f'{m}m {s}s'
        else:
            est_txt = '4+ hours'

        since_delivered = (_dt.utcnow() - last_delivered.updated_at).total_seconds() if last_delivered and last_delivered.updated_at else None

        if processing:
            if since_delivered is not None and since_delivered <= 15 * 60:
                delivery_msg = 'Currently, delivery is in a minutes'
            elif since_delivered is not None and since_delivered <= 60 * 60:
                delivery_msg = 'Currently, delivery is within an hour'
            elif since_delivered is not None and since_delivered < 4 * 60 * 60:
                delivery_msg = 'Delivery is within 2-4hours'
            else:
                delivery_msg = 'Your order is in progress. Please wait while we deliver your data bundle.'
        elif pending:
            delivery_msg = 'Your order is in a queue and will be delivered shortly.'
        else:
            if since_delivered is not None and since_delivered <= 15 * 60:
                delivery_msg = 'Currently, delivery is in a minutes'
            elif since_delivered is not None and since_delivered <= 60 * 60:
                delivery_msg = 'Currently, delivery is within an hour'
            elif since_delivered is not None and since_delivered < 4 * 60 * 60:
                delivery_msg = 'Delivery is within 2-4hours'
            else:
                delivery_msg = 'All orders are delivered. Keep your orders coming.'

        delivery_card = {
            'reference': (active.reference if active else tx0.reference),
            'status': active_status,
            'network': (active.network if active else '—'),
            'volume': (active.volume if active else '—'),
            'recipient': (active.recipient if active else '—'),
            'placed_at': placed.strftime('%d %b %Y %H:%M') if placed else '—',
            'age': _fmt(age_sec),
            'fulfillment': _fmt((active.updated_at - placed).total_seconds()) if active and active.status == 'completed' and placed and active.updated_at else '—',
            'label': 'In Progress' if active else 'All Caught Up',
            'estimated': est_txt,
            'validation': f'There may be a validation issue on the {(active.network if active else "")} portal.' if active else 'There may be a validation issue on the portal.',
            'current_wait': '',
            'last_delivered_ref': last_delivered.reference if last_delivered else '—',
            'last_delivered_placed': last_delivered.created_at.strftime('%b %d, %I:%M %p') if last_delivered else '—',
            'last_delivered_at': last_delivered.updated_at.strftime('%b %d, %I:%M %p') if last_delivered else '—',
            'checking_ref': (active.reference if active else '—'),
            'checking_placed': placed.strftime('%I:%M %p') if placed and active else '—',
            'last_checked': now.strftime('%I:%M:%S %p'),
            'delivery_msg': delivery_msg,
        }
        if last_delivered:
            dur = last_delivered.updated_at - last_delivered.created_at
            secs = int(dur.total_seconds()) if dur else 0
            m, s = divmod(secs, 60)
            h, m = divmod(m, 60)
            delivery_card['current_wait'] = f'last batch delivered in {h}h {m}m' if h else f'last batch delivered in {m}m {s}s'

    return render_template('dashboard/index.html',
        transactions=transactions, bundles=bundles,
        total_earnings=total_earnings, provider_balances=provider_balances,
        maintenance_on=maintenance_on,
        earnings_week=earnings_week, earnings_month=earnings_month,
        checklist=checklist, wallet_balance=wallet_balance,
        commission_balance=commission_balance,
        agents_total_wallet=agents_total_wallet,
        total_orders_count=total_orders_count,
        delivery_card=delivery_card,
        disabled_networks={net: _is_network_disabled(net) for net in ['MTN', 'AT', 'TEL']},
        support_widget_enabled=support_widget_enabled,
        ai_widget_enabled=ai_widget_enabled,
        pending_storefronts=pending_storefronts,
        managed_storefronts=managed_storefronts,
        storefront_agent_counts=storefront_agent_counts,
        storefront_activation_token=storefront_activation_token)


def _storefront_audit_unicode_status():
    if db.engine.dialect.name not in ('mysql', 'mariadb'):
        return 'not_applicable'
    row = db.session.execute(db.text(
        "SELECT COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT, CHARACTER_SET_NAME "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'storefront_audit_events' AND COLUMN_NAME = 'details'"
    )).mappings().first()
    if row is None:
        return 'missing'
    if (row['CHARACTER_SET_NAME'] or '').lower() == 'utf8mb4':
        return 'ready'
    default_is_null = row['COLUMN_DEFAULT'] is None or (
        row['COLUMN_DEFAULT'] == 'NULL' and getattr(db.engine.dialect, 'is_mariadb', False)
    )
    if (str(row['COLUMN_TYPE']).lower() != 'varchar(500)' or row['IS_NULLABLE'] != 'YES'
            or not default_is_null
            or row['EXTRA'] or row['COLUMN_COMMENT']):
        return 'unsupported'
    return 'needs_repair'


def _sms_broadcast_unicode_status():
    if db.engine.dialect.name not in ('mysql', 'mariadb'):
        return 'not_applicable'
    row = db.session.execute(db.text(
        "SELECT COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT, CHARACTER_SET_NAME "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'sms_broadcasts' AND COLUMN_NAME = 'message'"
    )).mappings().first()
    if row is None:
        return 'missing'
    if (row['CHARACTER_SET_NAME'] or '').lower() == 'utf8mb4':
        return 'ready'
    if (str(row['COLUMN_TYPE']).lower() != 'text' or row['IS_NULLABLE'] != 'NO'
            or row['COLUMN_DEFAULT'] is not None or row['EXTRA'] or row['COLUMN_COMMENT']):
        return 'unsupported'
    return 'needs_repair'


@dashboard_bp.route('/admin/repair-order-retry-columns', methods=['GET', 'POST'])
def repair_order_retry_columns():
    """Repair only the order retry columns and storefront tables."""
    from sqlalchemy import inspect
    from datetime import timedelta

    def new_form_token():
        token = secrets.token_urlsafe(32)
        session['order_retry_repair_token'] = token
        return token

    definitions = {
        'wallet_refunded': 'BOOLEAN NOT NULL DEFAULT FALSE',
        'retry_count': 'INT NOT NULL DEFAULT 0',
        'original_reference': 'VARCHAR(100) NULL',
    }
    storefront_column_definitions = {
        'tagline': 'VARCHAR(160) NULL',
        'description': 'TEXT NULL',
        'landing_title': 'VARCHAR(160) NULL',
        'landing_subtitle': 'VARCHAR(240) NULL',
        'logo_data': 'TEXT NULL',
        'logo_mime': 'VARCHAR(40) NULL',
        'theme_style': "VARCHAR(12) NOT NULL DEFAULT 'dark'",
        'primary_color': "VARCHAR(7) NOT NULL DEFAULT '#2563eb'",
        'accent_color': "VARCHAR(7) NOT NULL DEFAULT '#0f172a'",
        'background_color': 'VARCHAR(7) NULL',
        'sidebar_color': 'VARCHAR(7) NULL',
        'sidebar_text_color': 'VARCHAR(7) NULL',
        'sidebar_brand_color': 'VARCHAR(7) NULL',
        'sidebar_contact_color': 'VARCHAR(7) NULL',
        'landing_design': "VARCHAR(20) NOT NULL DEFAULT 'aurora'",
        'dashboard_design': "VARCHAR(20) NOT NULL DEFAULT 'aurora'",
        'contact_email': 'VARCHAR(254) NULL',
        'whatsapp_number': 'VARCHAR(20) NULL',
        'mtn_available': 'BOOLEAN NOT NULL DEFAULT TRUE',
        'at_available': 'BOOLEAN NOT NULL DEFAULT TRUE',
        'tel_available': 'BOOLEAN NOT NULL DEFAULT TRUE',
        'agent_payout_handler': "VARCHAR(12) NOT NULL DEFAULT 'owner'",
    }
    storefront_agent_column_definitions = {
        'landing_design': "VARCHAR(20) NOT NULL DEFAULT 'classic'",
    }
    storefront_bundle_column_definitions = {
        'owner_margin': 'DECIMAL(12,2) NOT NULL DEFAULT 0.00',
        'agent_price': 'DECIMAL(12,2) NULL',
        'customer_price': 'DECIMAL(12,2) NULL',
    }
    storefront_order_column_definitions = {
        'owner_earning': 'DECIMAL(12,2) NULL',
        'agent_earning': 'DECIMAL(12,2) NULL',
    }
    storefront_tables = {
        'storefront_applications': 'StorefrontApplication',
        'storefronts': 'Storefront',
        'storefront_agents': 'StorefrontAgent',
        'storefront_advertisements': 'StorefrontAdvertisement',
        'storefront_bundles': 'StorefrontBundle',
        'storefront_agent_prices': 'StorefrontAgentPrice',
        'storefront_agent_wallets': 'StorefrontAgentWallet',
        'storefront_agent_topups': 'StorefrontAgentTopup',
        'storefront_agent_wallet_entries': 'StorefrontAgentWalletEntry',
        'storefront_agent_payout_requests': 'StorefrontAgentPayoutRequest',
        'storefront_audit_events': 'StorefrontAuditEvent',
        'storefront_support_tickets': 'StorefrontSupportTicket',
        'storefront_announcements': 'StorefrontAnnouncement',
        'storefront_wallet_adjustments': 'StorefrontWalletAdjustment',
        'storefront_promo_codes': 'StorefrontPromoCode',
        'storefront_promo_claims': 'StorefrontPromoClaim',
        'storefront_bundle_promo_codes': 'StorefrontBundlePromoCode',
        'storefront_orders': 'StorefrontOrder',
        'storefront_bundle_promo_claims': 'StorefrontBundlePromoClaim',
        'delivery_status_events': 'DeliveryStatusEvent',
        'storefront_order_emails': 'StorefrontOrderEmail',
        'storefront_wallets': 'StorefrontWallet',
        'storefront_wallet_entries': 'StorefrontWalletEntry',
        'storefront_refund_requests': 'StorefrontRefundRequest',
        'pmu_purchases': 'PmuPurchase',
        'storefront_payout_requests': 'StorefrontPayoutRequest',
        'storefront_payout_ledger': 'StorefrontPayoutLedger',
    }

    try:
        inspector = inspect(db.engine)
        if 'transactions' not in inspector.get_table_names():
            return render_template(
                'dashboard/order_retry_migration.html',
                columns={},
                storefront_tables={},
                added=[],
                created_tables=[],
                error='The transactions table was not found in this database.',
                form_token=new_form_token(),
                needs_admin_login=not (current_user.is_authenticated and current_user.role == 'admin'),
            ), 503
        columns = {column['name'] for column in inspector.get_columns('transactions')}
        existing_tables = set(inspector.get_table_names())
        audit_unicode_status = _storefront_audit_unicode_status()
        sms_unicode_status = _sms_broadcast_unicode_status()
        from app.routes.pmu import schema_ready as pmu_schema_ready
        pmu_checkout_needs_upgrade = not pmu_schema_ready()
        logo_storage_needs_upgrade = False
        storefront_columns = (
            {column['name'] for column in inspector.get_columns('storefronts')}
            if 'storefronts' in existing_tables else set()
        )
        if (
            db.engine.dialect.name == 'mysql'
            and 'storefronts' in existing_tables
            and 'logo_data' in storefront_columns
        ):
            logo_column = next(
                column for column in inspector.get_columns('storefronts')
                if column['name'] == 'logo_data'
            )
            logo_type = str(logo_column['type']).upper()
            logo_storage_needs_upgrade = (
                'MEDIUMTEXT' not in logo_type and 'LONGTEXT' not in logo_type
            )
        storefront_agent_columns = (
            {column['name'] for column in inspector.get_columns('storefront_agents')}
            if 'storefront_agents' in existing_tables else set()
        )
        storefront_bundle_columns = (
            {column['name'] for column in inspector.get_columns('storefront_bundles')}
            if 'storefront_bundles' in existing_tables else set()
        )
        storefront_order_columns = (
            {column['name'] for column in inspector.get_columns('storefront_orders')}
            if 'storefront_orders' in existing_tables else set()
        )
        storefront_customer_email_needs_upgrade = False
        storefront_owner_orders_need_upgrade = False
        if (
            db.engine.dialect.name == 'mysql'
            and 'storefront_orders' in existing_tables
        ):
            customer_email_column = next(
                (
                    column for column in inspector.get_columns('storefront_orders')
                    if column['name'] == 'customer_email'
                ),
                None,
            )
            storefront_customer_email_needs_upgrade = bool(
                customer_email_column and not customer_email_column.get('nullable', True)
            )
            agent_column = next(
                (
                    column for column in inspector.get_columns('storefront_orders')
                    if column['name'] == 'storefront_agent_id'
                ),
                None,
            )
            storefront_owner_orders_need_upgrade = bool(
                agent_column and not agent_column.get('nullable', True)
            )
    except Exception:
        current_app.logger.exception('Could not inspect transactions table for retry migration')
        return render_template(
            'dashboard/order_retry_migration.html',
            columns={},
            storefront_tables={},
            added=[],
            created_tables=[],
            error='Could not inspect the database. Check the application error log.',
            form_token=new_form_token(),
            needs_admin_login=not (current_user.is_authenticated and current_user.role == 'admin'),
        ), 503

    added = []
    created_tables = []
    error = None

    def upgrade_storefront_logo_storage():
        if (
            db.engine.dialect.name != 'mysql'
            or 'storefronts' not in inspect(db.engine).get_table_names()
        ):
            return False
        inspector.clear_cache()
        logo_column = next(
            (
                column for column in inspector.get_columns('storefronts')
                if column['name'] == 'logo_data'
            ),
            None,
        )
        if not logo_column:
            return False
        logo_type = str(logo_column['type']).upper()
        if 'MEDIUMTEXT' in logo_type or 'LONGTEXT' in logo_type:
            return False
        db.session.execute(db.text(
            'ALTER TABLE storefronts MODIFY COLUMN logo_data MEDIUMTEXT NULL'
        ))
        db.session.commit()
        added.append('storefronts.logo_data (MEDIUMTEXT)')
        return True

    def upgrade_storefront_customer_email():
        if (
            db.engine.dialect.name != 'mysql'
            or 'storefront_orders' not in inspect(db.engine).get_table_names()
        ):
            return False
        inspector.clear_cache()
        customer_email_column = next(
            (
                column for column in inspector.get_columns('storefront_orders')
                if column['name'] == 'customer_email'
            ),
            None,
        )
        if not customer_email_column or customer_email_column.get('nullable', True):
            return False
        db.session.execute(db.text(
            'ALTER TABLE storefront_orders MODIFY COLUMN customer_email VARCHAR(120) NULL'
        ))
        db.session.commit()
        added.append('storefront_orders.customer_email (nullable)')
        return True

    def upgrade_storefront_owner_orders():
        if (
            db.engine.dialect.name != 'mysql'
            or 'storefront_orders' not in inspect(db.engine).get_table_names()
        ):
            return False
        inspector.clear_cache()
        agent_column = next(
            (
                column for column in inspector.get_columns('storefront_orders')
                if column['name'] == 'storefront_agent_id'
            ),
            None,
        )
        if not agent_column or agent_column.get('nullable', True):
            return False
        db.session.execute(db.text(
            'ALTER TABLE storefront_orders MODIFY COLUMN storefront_agent_id INTEGER NULL'
        ))
        db.session.commit()
        added.append('storefront_orders.storefront_agent_id (nullable)')
        return True

    if request.method == 'POST':
        token = request.form.get('form_token', '')
        if not token or token != session.get('order_retry_repair_token'):
            return render_template(
                'dashboard/order_retry_migration.html',
                columns={name: name in columns for name in definitions},
                storefront_tables={name: name in existing_tables for name in storefront_tables},
                storefront_owner_orders_need_upgrade=storefront_owner_orders_need_upgrade,
                error='This form expired. Reload the page and try again.',
                form_token=new_form_token(),
            ), 400

        client_ip = (request.remote_addr or '')[:45]
        now = datetime.utcnow()
        recent_attempts = [
            attempt for attempt in _repair_attempts.get(client_ip, [])
            if now - attempt < timedelta(minutes=15)
        ]
        if len(recent_attempts) >= 5:
            return render_template(
                'dashboard/order_retry_migration.html',
                columns={name: name in columns for name in definitions},
                storefront_tables={name: name in existing_tables for name in storefront_tables},
                storefront_owner_orders_need_upgrade=storefront_owner_orders_need_upgrade,
                error='Too many attempts. Wait 15 minutes before trying again.',
                form_token=new_form_token(),
            ), 429

        password = request.form.get('password', '')
        confirmed = request.form.get('confirm') == 'yes'
        admin = current_user if current_user.is_authenticated and current_user.role == 'admin' else None
        if admin and not admin.is_active:
            admin = None
        if admin is None:
            email = request.form.get('email', '').strip().lower()
            admin = User.query.filter(
                db.func.lower(User.email) == email,
                User.role == 'admin',
                User.is_active.is_(True),
            ).first() if email else None

        if not admin or not admin.check_password(password):
            recent_attempts.append(now)
            _repair_attempts[client_ip] = recent_attempts
            return render_template(
                'dashboard/order_retry_migration.html',
                columns={name: name in columns for name in definitions},
                storefront_tables={name: name in existing_tables for name in storefront_tables},
                storefront_owner_orders_need_upgrade=storefront_owner_orders_need_upgrade,
                error='Active admin credentials could not be verified. No database changes were made.',
                form_token=new_form_token(),
                needs_admin_login=not (current_user.is_authenticated and current_user.role == 'admin'),
            ), 403
        if not confirmed:
            return render_template(
                'dashboard/order_retry_migration.html',
                columns={name: name in columns for name in definitions},
                storefront_tables={name: name in existing_tables for name in storefront_tables},
                storefront_owner_orders_need_upgrade=storefront_owner_orders_need_upgrade,
                error='Confirm that you have backed up the database before continuing.',
                form_token=new_form_token(),
                needs_admin_login=not (current_user.is_authenticated and current_user.role == 'admin'),
            ), 400

        try:
            action = request.form.get('action', 'repair_columns')
            if action == 'repair_columns':
                for name, definition in definitions.items():
                    if name in columns:
                        continue
                    db.session.execute(db.text(
                        f'ALTER TABLE transactions ADD COLUMN {name} {definition}'
                    ))
                    db.session.commit()
                    added.append(name)
                    columns.add(name)
            elif action == 'create_momo_reminder_tables':
                if 'storefront_orders' not in existing_tables:
                    error = 'Create the storefront tables before adding MoMo reminders.'
                else:
                    from app.models import MomoReminderOrder, MomoReminderPayer
                    for model in (MomoReminderPayer, MomoReminderOrder):
                        table_name = model.__tablename__
                        if table_name not in existing_tables:
                            model.__table__.create(bind=db.engine, checkfirst=True)
                            created_tables.append(table_name)
                            existing_tables.add(table_name)
            elif action == 'create_sms_broadcast_tables':
                from app.models import SmsBroadcast, SmsBroadcastRecipient
                for model in (SmsBroadcast, SmsBroadcastRecipient):
                    table_name = model.__tablename__
                    if table_name not in existing_tables:
                        model.__table__.create(bind=db.engine, checkfirst=True)
                        created_tables.append(table_name)
                        existing_tables.add(table_name)
                sms_unicode_status = _sms_broadcast_unicode_status()
            elif action == 'create_storefront_tables':
                from app.models import (
                    Storefront, StorefrontAdvertisement, StorefrontAgent, StorefrontAgentPayoutRequest,
                    StorefrontAgentPrice, StorefrontAgentTopup,
                    StorefrontAgentWallet, StorefrontAgentWalletEntry,
                    StorefrontAnnouncement, StorefrontApplication,
                    StorefrontAuditEvent, StorefrontBundle, StorefrontOrder,
                    DeliveryStatusEvent, StorefrontOrderEmail,
                    StorefrontPromoClaim, StorefrontPromoCode,
                    StorefrontBundlePromoClaim, StorefrontBundlePromoCode,
                    StorefrontPayoutLedger, StorefrontPayoutRequest,
                    StorefrontRefundRequest, StorefrontSupportTicket,
                    StorefrontWallet, StorefrontWalletAdjustment,
                    StorefrontWalletEntry, PmuPurchase,
                )

                models = {
                    'storefront_applications': StorefrontApplication,
                    'storefronts': Storefront,
                    'storefront_agents': StorefrontAgent,
                    'storefront_advertisements': StorefrontAdvertisement,
                    'storefront_bundles': StorefrontBundle,
                    'storefront_agent_prices': StorefrontAgentPrice,
                    'storefront_agent_wallets': StorefrontAgentWallet,
                    'storefront_agent_topups': StorefrontAgentTopup,
                    'storefront_agent_wallet_entries': StorefrontAgentWalletEntry,
                    'storefront_agent_payout_requests': StorefrontAgentPayoutRequest,
                    'storefront_audit_events': StorefrontAuditEvent,
                    'storefront_support_tickets': StorefrontSupportTicket,
                    'storefront_announcements': StorefrontAnnouncement,
                    'storefront_wallet_adjustments': StorefrontWalletAdjustment,
                    'storefront_promo_codes': StorefrontPromoCode,
                    'storefront_promo_claims': StorefrontPromoClaim,
                    'storefront_bundle_promo_codes': StorefrontBundlePromoCode,
                    'storefront_orders': StorefrontOrder,
                    'storefront_bundle_promo_claims': StorefrontBundlePromoClaim,
                    'delivery_status_events': DeliveryStatusEvent,
                    'storefront_order_emails': StorefrontOrderEmail,
                    'storefront_wallets': StorefrontWallet,
                    'storefront_wallet_entries': StorefrontWalletEntry,
                    'storefront_refund_requests': StorefrontRefundRequest,
                    'pmu_purchases': PmuPurchase,
                    'storefront_payout_requests': StorefrontPayoutRequest,
                    'storefront_payout_ledger': StorefrontPayoutLedger,
                }
                for table_name, model in models.items():
                    if table_name in existing_tables:
                        continue
                    model.__table__.create(bind=db.engine, checkfirst=True)
                    db.session.commit()
                    created_tables.append(table_name)
                    existing_tables.add(table_name)
                pmu_columns = {column['name'] for column in inspect(db.engine).get_columns('pmu_purchases')}
                for name, definition in {
                    'request_id': 'VARCHAR(36)',
                    'method': 'VARCHAR(16)',
                    'access_code': 'VARCHAR(255)',
                    'gateway_status': 'VARCHAR(32)',
                    'refund_reference': 'VARCHAR(100)',
                }.items():
                    if name not in pmu_columns:
                        db.session.execute(db.text(f'ALTER TABLE pmu_purchases ADD COLUMN {name} {definition}'))
                        db.session.commit()
                        added.append(f'pmu_purchases.{name}')
                pmu_indexes = inspect(db.engine).get_indexes('pmu_purchases')
                pmu_uniques = inspect(db.engine).get_unique_constraints('pmu_purchases')
                if not any(item.get('unique') and item.get('column_names') == ['request_id'] for item in pmu_indexes) \
                        and not any(item.get('column_names') == ['request_id'] for item in pmu_uniques):
                    db.session.execute(db.text('CREATE UNIQUE INDEX uq_pmu_request_id ON pmu_purchases (request_id)'))
                    db.session.commit()
                    added.append('pmu_purchases.uq_pmu_request_id')
                if not any(item.get('unique') and item.get('column_names') == ['transaction_id'] for item in pmu_indexes) \
                        and not any(item.get('column_names') == ['transaction_id'] for item in pmu_uniques):
                    db.session.execute(db.text('CREATE UNIQUE INDEX uq_pmu_transaction_id ON pmu_purchases (transaction_id)'))
                    db.session.commit()
                    added.append('pmu_purchases.uq_pmu_transaction_id')
                pmu_checkout_needs_upgrade = not pmu_schema_ready()
                if pmu_checkout_needs_upgrade:
                    error = 'PMU checkout schema is still incomplete. Check the pmu_purchases table and application error log.'
                storefront_columns = {
                    column['name']
                    for column in inspect(db.engine).get_columns('storefronts')
                }
                storefront_agent_columns = (
                    {column['name'] for column in inspect(db.engine).get_columns('storefront_agents')}
                    if 'storefront_agents' in existing_tables else set()
                )
                storefront_bundle_columns = (
                    {column['name'] for column in inspect(db.engine).get_columns('storefront_bundles')}
                    if 'storefront_bundles' in existing_tables else set()
                )
                storefront_order_columns = (
                    {column['name'] for column in inspect(db.engine).get_columns('storefront_orders')}
                    if 'storefront_orders' in existing_tables else set()
                )
            elif action == 'add_storefront_branding_columns':
                if 'storefronts' not in existing_tables:
                    error = 'Create the storefront tables first.'
                else:
                    for name, definition in storefront_column_definitions.items():
                        if name in storefront_columns:
                            continue
                        if name == 'logo_data' and db.engine.dialect.name == 'mysql':
                            definition = 'MEDIUMTEXT NULL'
                        db.session.execute(db.text(
                            f'ALTER TABLE storefronts ADD COLUMN {name} {definition}'
                        ))
                        db.session.commit()
                        added.append(f'storefronts.{name}')
                        storefront_columns.add(name)
                    if 'storefront_agents' in existing_tables:
                        for name, definition in storefront_agent_column_definitions.items():
                            if name in storefront_agent_columns:
                                continue
                            db.session.execute(db.text(
                                f'ALTER TABLE storefront_agents ADD COLUMN {name} {definition}'
                            ))
                            db.session.commit()
                            added.append(f'storefront_agents.{name}')
                            storefront_agent_columns.add(name)
                    if 'storefront_bundles' in existing_tables:
                        for name, definition in storefront_bundle_column_definitions.items():
                            if name in storefront_bundle_columns:
                                continue
                            db.session.execute(db.text(
                                f'ALTER TABLE storefront_bundles ADD COLUMN {name} {definition}'
                            ))
                            db.session.commit()
                            added.append(f'storefront_bundles.{name}')
                            storefront_bundle_columns.add(name)
                    if 'storefront_orders' in existing_tables:
                        for name, definition in storefront_order_column_definitions.items():
                            if name in storefront_order_columns:
                                continue
                            db.session.execute(db.text(
                                f'ALTER TABLE storefront_orders ADD COLUMN {name} {definition}'
                            ))
                            db.session.commit()
                            added.append(f'storefront_orders.{name}')
                            storefront_order_columns.add(name)
                    logo_storage_needs_upgrade = upgrade_storefront_logo_storage()
            elif action == 'upgrade_storefront_logo_storage':
                if upgrade_storefront_logo_storage():
                    logo_storage_needs_upgrade = False
                else:
                    error = 'The logo storage field does not need an upgrade.'
            elif action == 'upgrade_storefront_customer_email':
                if upgrade_storefront_customer_email():
                    storefront_customer_email_needs_upgrade = False
                else:
                    error = 'The storefront receipt email field does not need an upgrade.'
            elif action == 'upgrade_storefront_owner_orders':
                if upgrade_storefront_owner_orders():
                    storefront_owner_orders_need_upgrade = False
                else:
                    error = 'The storefront order agent field does not need an upgrade.'
            elif action == 'upgrade_storefront_audit_unicode':
                audit_unicode_status = _storefront_audit_unicode_status()
                if audit_unicode_status != 'needs_repair':
                    error = 'The audit column is not eligible for this repair. Reload the page and check its status.'
                else:
                    db.session.execute(db.text(
                        'ALTER TABLE storefront_audit_events MODIFY COLUMN details VARCHAR(500) '
                        'CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NULL'
                    ))
                    db.session.commit()
                    audit_unicode_status = _storefront_audit_unicode_status()
                    if audit_unicode_status != 'ready':
                        raise RuntimeError('Storefront audit column encoding verification failed')
                    added.append('storefront_audit_events.details (utf8mb4)')
            elif action == 'upgrade_sms_broadcast_unicode':
                sms_unicode_status = _sms_broadcast_unicode_status()
                if sms_unicode_status != 'needs_repair':
                    error = 'The SMS message column is not eligible for this repair. Reload the page and check its status.'
                else:
                    db.session.execute(db.text(
                        'ALTER TABLE sms_broadcasts MODIFY COLUMN message TEXT '
                        'CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL'
                    ))
                    db.session.commit()
                    sms_unicode_status = _sms_broadcast_unicode_status()
                    if sms_unicode_status != 'ready':
                        raise RuntimeError('SMS message column encoding verification failed')
                    added.append('sms_broadcasts.message (utf8mb4)')
            else:
                error = 'Unknown repair action; no database changes were made.'

            if added or created_tables:
                db.session.add(AuditLog(
                    admin_id=admin.id,
                    action=('sms_broadcast_schema_repair' if action in ('create_sms_broadcast_tables', 'upgrade_sms_broadcast_unicode')
                            else 'momo_reminder_schema_repair' if action == 'create_momo_reminder_tables' else 'storefront_schema_repair' if created_tables or any(
                        name.startswith(('storefronts.', 'storefront_agents.', 'storefront_bundles.', 'storefront_audit_events.',
                                         'storefront_orders.', 'pmu_purchases.')) for name in added
                    ) else 'order_retry_schema_repair'),
                    target=('sms_broadcasts' if action in ('create_sms_broadcast_tables', 'upgrade_sms_broadcast_unicode')
                            else 'momo_reminders' if action == 'create_momo_reminder_tables' else 'storefronts' if created_tables or any(
                        name.startswith(('storefronts.', 'storefront_agents.', 'storefront_bundles.', 'storefront_audit_events.',
                                         'storefront_orders.', 'pmu_purchases.')) for name in added
                    ) else 'transactions'),
                    detail=(
                        'Created tables: ' + ', '.join(created_tables)
                        if created_tables else
                        'Added columns: ' + ', '.join(added)
                    ),
                    ip_address=client_ip,
                ))
                db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Browser database repair failed')
            error = 'Migration stopped before completion. Check the application error log and reload this page to see which columns remain.'

    response = current_app.make_response(render_template(
        'dashboard/order_retry_migration.html',
        columns={name: name in columns for name in definitions},
        storefront_columns={
            name: name in storefront_columns for name in storefront_column_definitions
        },
        storefront_agent_columns={
            name: name in storefront_agent_columns
            for name in storefront_agent_column_definitions
        },
        storefront_bundle_columns={
            name: name in storefront_bundle_columns
            for name in storefront_bundle_column_definitions
        },
        storefront_order_columns={
            name: name in storefront_order_columns
            for name in storefront_order_column_definitions
        },
        storefront_customer_email_needs_upgrade=storefront_customer_email_needs_upgrade,
        storefront_owner_orders_need_upgrade=storefront_owner_orders_need_upgrade,
        audit_unicode_status=audit_unicode_status,
        sms_unicode_status=sms_unicode_status,
        pmu_checkout_needs_upgrade=pmu_checkout_needs_upgrade,
        storefront_tables={name: name in existing_tables for name in storefront_tables},
        momo_tables={
            name: name in existing_tables
            for name in ('momo_reminder_payers', 'momo_reminder_orders')
        },
        sms_broadcast_tables={
            name: name in existing_tables
            for name in ('sms_broadcasts', 'sms_broadcast_recipients')
        },
        added=added,
        created_tables=created_tables,
        error=error,
        form_token=new_form_token(),
        needs_admin_login=not (current_user.is_authenticated and current_user.role == 'admin'),
    ))
    response.headers['Cache-Control'] = 'no-store'
    if error:
        response.status_code = 500
    return response


@dashboard_bp.route('/api/delivery-tracker')
@login_required
def api_delivery_tracker():
    from datetime import datetime as _dt
    now_str = _dt.utcnow().strftime('%I:%M:%S %p')
    processing = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'processing'
    ).order_by(Transaction.created_at.asc()).first()
    pending = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'pending'
    ).order_by(Transaction.created_at.asc()).first()
    completed = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'completed'
    ).order_by(Transaction.created_at.desc()).first()
    out = {
        'status': 'idle', 'label': '—', 'color': 'slate',
        'validation': '', 'estimated': '—', 'current_wait': '—',
        'last_delivered_ref': '—', 'last_delivered_placed': '—', 'last_delivered_at': '—',
        'checking_ref': '—', 'checking_placed': '—', 'last_checked': now_str,
        'network': '—', 'volume': '—', 'recipient': '—',
        'delivery_msg': '',
    }

    if processing:
        out['status'] = 'pending'
        out['color'] = 'amber'
        out['label'] = 'In Progress'
        out['estimated'] = 'Estimated: 4+ hours'
        since_delivered = (_dt.utcnow() - completed.updated_at).total_seconds() if completed and completed.updated_at else None
        if since_delivered is not None and since_delivered < 15 * 60:
            out['delivery_msg'] = 'Deliveries are blazing, your order should be delivered within a minute'
        elif since_delivered is not None and since_delivered < 60 * 60:
            out['delivery_msg'] = 'Deliveries are blazing, your order should be delivered within an hour'
        elif since_delivered is not None and since_delivered < 4 * 60 * 60:
            out['delivery_msg'] = 'Yello is delivering steadily, your order should be delivered within 2-4 hours'
        else:
            out['delivery_msg'] = 'Your order is in a queue and will be delivered shortly.'
            out['validation'] = f'There may be a validation issue on the {processing.network} portal.'
        out['network'] = processing.network
        out['volume'] = processing.volume
        out['recipient'] = processing.recipient
        out['checking_ref'] = processing.reference
        out['checking_placed'] = processing.created_at.strftime('%I:%M %p') if processing.created_at else '—'
    elif pending:
        out['status'] = 'pending'
        out['color'] = 'amber'
        out['label'] = 'In Progress'
        out['estimated'] = 'Estimated: 4+ hours'
        out['delivery_msg'] = 'Your order is in a queue and will be delivered shortly.'
        out['validation'] = f'There may be a validation issue on the {pending.network} portal.'
        out['network'] = pending.network
        out['volume'] = pending.volume
        out['recipient'] = pending.recipient
        out['checking_ref'] = pending.reference
        out['checking_placed'] = pending.created_at.strftime('%I:%M %p') if pending.created_at else '—'
    elif completed:
        out['status'] = 'completed'
        out['color'] = 'green'
        out['label'] = 'All Caught Up'
        out['estimated'] = '—'
        since_delivered = (_dt.utcnow() - completed.updated_at).total_seconds() if completed and completed.updated_at else None
        if since_delivered is not None and since_delivered <= 15 * 60:
            out['delivery_msg'] = 'Currently, delivery is in a minutes'
        elif since_delivered is not None and since_delivered <= 60 * 60:
            out['delivery_msg'] = 'Currently, delivery is within an hour'
        elif since_delivered is not None and since_delivered < 4 * 60 * 60:
            out['delivery_msg'] = 'Delivery is within 2-4hours'
        else:
            out['delivery_msg'] = ''
            out['validation'] = 'There may be a validation issue on the portal.'
        out['network'] = completed.network
        out['volume'] = completed.volume
        out['recipient'] = completed.recipient
        out['checking_ref'] = '—'
        out['checking_placed'] = '—'

        dur = completed.updated_at - completed.created_at
        secs = int(dur.total_seconds()) if dur else 0
        m, s = divmod(secs, 60)
        h, m = divmod(m, 60)
        out['current_wait'] = f'last batch delivered in {h}h {m}m' if h else f'last batch delivered in {m}m {s}s'
        out['last_delivered_ref'] = completed.reference
        out['last_delivered_placed'] = completed.created_at.strftime('%b %d, %I:%M %p') if completed.created_at else '—'
        out['last_delivered_at'] = completed.updated_at.strftime('%b %d, %I:%M %p') if completed.updated_at else '—'

    return jsonify(out)


@dashboard_bp.route('/verify-number', methods=['POST'])
def verify_number():
    """Verify whether a phone number can be served on the delivery network.
    This is a pre-check only — no order is placed and no charge is made."""
    data = request.get_json(silent=True) or {}
    phone_number = str(data.get('phoneNumber', '')).strip()
    if not phone_number:
        return jsonify({'error': 'Phone number is required'}), 400

    try:
        from app.services.datamart import verify_number as dm_verify_number
        result = dm_verify_number(phone_number)
        if result.get('status') == 'success':
            return jsonify(result.get('data', {}))
        return jsonify({'error': result.get('message', 'Verification failed')}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@dashboard_bp.route('/verify-number/bulk', methods=['POST'])
def verify_number_bulk():
    data = request.get_json(silent=True) or {}
    numbers = data.get('numbers') or []
    if not numbers:
        return jsonify({'error': 'numbers array is required'}), 400

    try:
        from app.services.datamart import verify_number_bulk as dm_verify_bulk
        result = dm_verify_bulk(numbers)
        if isinstance(result, dict):
            return jsonify(result)
        return jsonify({'error': 'Invalid response from DataMart'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@dashboard_bp.route('/buy', methods=['POST'])
@login_required
def buy():
    network  = request.form.get('network', '').upper()
    volume   = request.form.get('volume', '').strip()
    recipient = request.form.get('recipient', '').strip()

    # Check phone format - if not 0XXXXXXXXX format, skip provider but still process
    skip_provider = not _validate_phone_format(recipient)

    # Agents and subagents pay their cost price when buying from their own wallet.
    # Their customer price is only used on their public purchase link (Paystack).
    if _is_network_disabled(network):
        flash(f'{network} is currently out of stock. Please try again later.', 'error')
        return redirect(url_for('dashboard.index'))
    mismatch = _network_mismatch_error(network, recipient)
    if mismatch:
        flash(mismatch, 'error')
        return redirect(url_for('dashboard.index'))
    cost = get_cost_for_user(current_user, network, volume)
    if not cost:
        flash('Bundle not available. Contact admin.', 'error')
        return redirect(url_for('dashboard.index'))
    charge = cost

    wallet = Wallet.query.filter_by(user_id=_admin_wallet_uid()).with_for_update().first()
    if not wallet or wallet.balance < charge:
        flash('Insufficient top-up balance. Please top up your wallet to buy data.', 'error')
        return redirect(url_for('dashboard.index'))
    reference = f'BDOZ_{secrets.token_hex(8).upper()}'
    tx = Transaction(
        user_id=_admin_wallet_uid(), reference=reference,
        network=network, volume=volume, recipient=recipient,
        amount=charge, cost=cost, profit=charge - cost,
        status='pending', payment_method='wallet', price_type='direct'
    )
    db.session.add(tx)
    db.session.flush()  # get tx.id without committing

    # If phone format invalid, skip provider but still charge wallet and mark failed
    if skip_provider:
        wallet.balance -= charge
        tx.status = 'failed'
        from app.routes.notifications import push_notification, check_order_failure_alert, send_single_failure_email
        push_notification(current_user.id, f'❌ Order failed: {network} {volume} to {recipient} (invalid format)', type='error')
        from app.models import User as _User
        for _adm in _User.query.filter_by(role='admin', is_active=True).all():
            push_notification(_adm.id, f'❌ Order failed: {network} {volume} by {current_user.username} → {recipient} (invalid format)', type='error')
        try:
            send_single_failure_email(tx, current_user)
        except Exception:
            pass
        try:
            _send_order_confirmation(recipient, network, volume, reference)
        except Exception:
            pass
        try:
            check_order_failure_alert()
            db.session.commit()
        except Exception:
            pass
        flash(f'⚠️ {network} {volume} order recorded for {recipient} (invalid format) — contact support if data needed.', 'warning')
        return redirect(url_for('dashboard.index'))

    # Place order via the configured provider for this network
    result = place_order(network, volume, recipient, reference)
    if result.get('status') == 1:
        # Provider accepted — now deduct wallet and commit everything atomically
        wallet.balance -= charge
        tx.status = 'pending'
        tx.datawax_order = str(result.get('order_id', ''))
        tx.provider = result.get('provider', 'elsbee')
        # No commission on wallet purchases — agent pays cost price directly.
        # Commission is earned on Paystack purchase link sales only.
        from app.services.commission import maybe_pay_referral_bonus
        from app.routes.notifications import push_notification, check_provider_balance_alert, check_sms_balance_alert, check_admin_wallet_alert
        maybe_pay_referral_bonus(current_user)
        db.session.commit()
        _send_order_confirmation(recipient, network, volume, reference)
        push_notification(current_user.id, f'📦 {network} {volume} order placed for {recipient} — pending', type='info', link='/transactions')
        db.session.commit()
        try:
            check_provider_balance_alert()
            check_sms_balance_alert()
            check_admin_wallet_alert()
        except Exception:
            pass
        flash(f'✅ {volume} order placed for {recipient}! Pending delivery...', 'completed')
    else:
        # Provider rejected — mark failed, do NOT deduct wallet
        tx.status = 'failed'
        if result.get('outcome_unknown') is False:
            tx.wallet_refunded = True
        db.session.commit()
        try:
            from app.routes.notifications import push_notification, check_order_failure_alert, send_single_failure_email
            push_notification(current_user.id, f'❌ Order failed: {network} {volume} to {recipient}', type='error')
            try:
                send_single_failure_email(tx, current_user)
            except Exception:
                pass
            from app.models import User as _User
            for _adm in _User.query.filter_by(role='admin', is_active=True).all():
                push_notification(_adm.id, f'❌ Order failed: {network} {volume} by {current_user.username} → {recipient}', type='error')
            try:
                _send_order_confirmation(recipient, network, volume, reference)
            except Exception:
                pass
            check_order_failure_alert()
            db.session.commit()
        except Exception:
            pass
        flash(f"Order failed: {result.get('message', 'Unknown error')}", 'error')

    return redirect(url_for('dashboard.index'))


def _send_order_confirmation(recipient, network, volume, reference):
    """Send order placed confirmation — not delivery, since ElsBee processes async."""
    try:
        from app import mail
        from flask_mail import Message
        support_email = os.environ.get('MAIL_USERNAME', '')
        if not support_email:
            return
        msg = Message(
            subject=f'📦 Order Placed — {network} {volume} to {recipient}',
            recipients=[support_email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#2563eb">📦 Order Placed Successfully</h2>
                <p style="color:#64748b">Your order has been submitted and is being processed. Data will be delivered shortly.</p>
                <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
                    <tr><td style="padding:6px 0;color:#64748b">Network</td><td style="font-weight:600">{network}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Volume</td><td style="font-weight:600">{volume}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Recipient</td><td style="font-weight:600">{recipient}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Reference</td><td style="font-family:monospace;font-size:12px">{reference}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Status</td><td style="font-weight:600;color:#f59e0b">Processing</td></tr>
                </table>
                <p style="color:#64748b;font-size:13px">Use the reference above to track your order status.</p>
            </div>
            '''
        )
        mail.send(msg)
    except Exception:
        pass


# Agent public profile page
@dashboard_bp.route('/agent/<username>')
def agent_profile(username):
    agent = User.query.filter(
        db.func.lower(User.username) == username.lower(),
        User.role.in_(['agent', 'subagent']),
        User.is_active == True,
        User.is_approved == True
    ).first_or_404()
    bundles = get_my_bundles(agent, 'customer')
    return render_template('public/agent_profile.html', agent=agent, bundles=bundles)


# Fixed admin purchase link — always resolves to the first admin's store
@dashboard_bp.route('/buy/direct-purchase', methods=['GET', 'POST'])
def direct_purchase():
    admin = User.query.filter_by(role='admin').order_by(User.id).first()
    if not admin:
        return "Store not available", 404
    return public_buy(admin.username)


@dashboard_bp.route('/buy/direct-purchase/init', methods=['POST'])
def init_direct_purchase_order():
    admin = User.query.filter_by(role='admin').order_by(User.id).first()
    if not admin:
        return jsonify({'error': 'Seller not found'}), 404
    return init_purchase_order(admin.username)


@dashboard_bp.route('/order/success')
def order_success():
    """GET route for order success — safe to refresh."""
    ref = request.args.get('ref', '').strip()
    if not ref:
        return redirect(url_for('auth.login'))
    tx = Transaction.query.filter_by(reference=ref).first_or_404()
    
    # If payment is still pending and payment method is Moolre, verify it
    if tx.status == 'awaiting_payment' and tx.payment_method == 'moolre':
        from app.services.moolre import verify_transaction
        result = verify_transaction(ref)
        
        if result.get('status') == 1 and result.get('transaction', {}).get('transaction_status') == 'success':
            # Credit seller's wallet if top-up, else process transaction
            if tx.type == 'topup':
                from app.services.wallet_service import credit_wallet
                credit_wallet(tx.user_id, tx.amount, ref, f'Topup via Moolre')
                tx.status = 'completed'
                tx.provider_ref = result.get('transaction', {}).get('transaction_ref')
            else:
                # Process data order
                tx.status = 'paid'
                tx.provider_ref = result.get('transaction', {}).get('transaction_ref')
                # Start order processing in background if not skipping provider
                if not tx.skip_provider:
                    db.session.commit()
                    process_order.delay(tx.id)  # type: ignore
            db.session.commit()
    
    seller = User.query.get(tx.user_id)
    return render_template('public/success.html', tx=tx, seller=seller)


# Public purchase link - username format
@dashboard_bp.route('/buy/<username>', methods=['GET', 'POST'])
def public_buy(username):
    from datetime import datetime as dt
    seller = _find_seller(username)
    if not seller:
        from flask import abort
        abort(404)
    bundles = get_my_bundles(seller, 'customer')

    # Check if link is active
    if not seller.link_active:
        response = make_response(render_template('public/closed.html', seller=seller, reason='inactive'))
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response

    # Check operating hours
    if seller.link_open_from and seller.link_open_to:
        now = dt.now().strftime('%H:%M')
        if not (seller.link_open_from <= now <= seller.link_open_to):
            return render_template('public/closed.html', seller=seller,
                                   reason='hours',
                                   open_from=seller.link_open_from,
                                   open_to=seller.link_open_to)

    if request.method == 'POST':
        network   = request.form.get('network', '').upper()
        volume    = request.form.get('volume', '').strip()
        recipient = request.form.get('recipient', '').strip()[:20]

        # Check phone format - if not 0XXXXXXXXX format, store flag for later handling
        skip_provider = not _validate_phone_format(recipient)

        if _is_network_disabled(network):
            flash(f'{network} is currently out of stock. Please try again later.', 'error')
            return redirect(url_for('dashboard.public_buy', username=seller.username))

        mismatch = _network_mismatch_error(network, recipient)
        if mismatch:
            flash(mismatch, 'error')
            return redirect(url_for('dashboard.public_buy', username=seller.username))

        price_bp = BundlePrice.query.filter_by(
            owner_id=seller.id, network=network, volume=volume,
            price_type='customer', is_active=True
        ).first()
        if not price_bp:
            price_bp = BundlePrice.query.filter_by(
                owner_id=seller.id, network=network, volume=volume,
                price_type='base', is_active=True
            ).first()
        if not price_bp:
            flash('Bundle not available', 'error')
            return redirect(url_for('dashboard.public_buy', username=seller.username))

        customer_price = Decimal(str(price_bp.price))
        cost = get_cost_for_user(seller, network, volume)
        if not cost:
            flash('Bundle not available', 'error')
            return redirect(url_for('dashboard.public_buy', username=seller.username))

        # Hard block: never process an order where customer price is below cost
        if customer_price < cost:
            flash('This bundle is temporarily unavailable. Please contact the seller.', 'error')
            return redirect(url_for('dashboard.public_buy', username=seller.username))

        reference = f'PB{secrets.token_hex(8).upper()}'[:20]
        paystack_ref = request.form.get('paystack_ref', reference)
        tx = Transaction(
            user_id=seller.id, reference=reference,
            network=network, volume=volume, recipient=recipient,
            amount=customer_price, cost=cost,
            profit=customer_price - cost,
            status='awaiting_payment', payment_method='paystack',
            price_type='customer', sold_by=seller.id,
            paystack_ref=paystack_ref,
            provider=data_provider.get_provider_for_network(network),
            skip_provider=skip_provider
        )
        db.session.add(tx)
        db.session.commit()
        # ElsBee order is placed in the Paystack webhook AFTER payment is confirmed
        return redirect(url_for('dashboard.order_success', ref=reference))

    from app.models import SiteConfig
    payment_provider = SiteConfig.get('payment_provider', 'paystack')
    response = make_response(render_template('public/buy.html', seller=seller, bundles=bundles,
                           disabled_networks={net: _is_network_disabled(net) for net in ['MTN', 'AT', 'TEL']},
                           paystack_key=__import__('os').environ.get('PAYSTACK_PUBLIC_KEY', ''),
                           moolre_public_key=__import__('os').environ.get('MOOLRE_PUBLIC_API_KEY', ''),
                           moolre_account_number=__import__('os').environ.get('MOOLRE_ACCOUNT_NUMBER', ''),
                           payment_provider=payment_provider))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@dashboard_bp.route('/buy/<username>/init', methods=['POST'])
def init_purchase_order(username):
    """
    Create a pending transaction BEFORE payment processor opens.
    Returns the reference so payment processor uses it — ensuring the transaction
    exists in DB before the webhook fires.
    """
    from datetime import datetime as dt
    from app.models import SiteConfig
    seller = _find_seller(username)
    if not seller:
        return jsonify({'error': 'Seller not found'}), 404

    data      = request.get_json(silent=True) or {}
    network   = data.get('network', '').upper()
    volume    = data.get('volume', '').strip()
    recipient = data.get('recipient', '').strip()[:20]

    # Check phone format - if not 0XXXXXXXXX format, flag to skip provider
    skip_provider = not _validate_phone_format(recipient)

    if not network or not volume or not recipient:
        return jsonify({'error': 'Missing fields'}), 400

    if _is_network_disabled(network):
        return jsonify({'error': f'{network} is currently out of stock'}), 400

    mismatch = _network_mismatch_error(network, recipient)
    if mismatch:
        return jsonify({'error': mismatch}), 400

    price_bp = BundlePrice.query.filter_by(
        owner_id=seller.id, network=network, volume=volume,
        price_type='customer', is_active=True
    ).first()
    if not price_bp:
        return jsonify({'error': 'Bundle not available'}), 400

    customer_price = Decimal(str(price_bp.price))
    cost = get_cost_for_user(seller, network, volume)
    if not cost or customer_price < cost:
        return jsonify({'error': 'Bundle not available'}), 400

    payment_provider = SiteConfig.get('payment_provider', 'paystack')
    
    reference = f'PB{secrets.token_hex(8).upper()}'[:20]
    tx = Transaction(
        user_id=seller.id, reference=reference,
        network=network, volume=volume, recipient=recipient,
        amount=customer_price, cost=cost,
        profit=customer_price - cost,
        status='awaiting_payment', payment_method=payment_provider,
        price_type='customer', sold_by=seller.id,
        provider=data_provider.get_provider_for_network(network),
        skip_provider=skip_provider
    )
    if payment_provider == 'paystack':
        tx.paystack_ref = reference
    db.session.add(tx)
    db.session.commit()
    
    if payment_provider == 'paystack':
        # Add Paystack fee on top so merchant receives full customer_price
        from app.services.commission import add_paystack_fee
        charge_amount = add_paystack_fee(customer_price)
        return jsonify({'reference': reference, 'amount': float(charge_amount)})
    else:
        # Moolre, return customer price as charge amount
        return jsonify({'reference': reference, 'amount': float(customer_price)})


@dashboard_bp.route('/buy/<username>/charge-momo', methods=['POST'])
def charge_momo_public(username):
    """Direct Paystack MoMo STK push. Does not redirect the customer."""
    seller = _find_seller(username)
    if not seller:
        return jsonify({'error': 'Seller not found'}), 404

    data = request.get_json(silent=True) or {}
    reference = str(data.get('reference') or '').strip()
    payer = str(data.get('payer') or data.get('phone') or '').strip()
    if not reference:
        return jsonify({'error': 'Missing reference'}), 400

    tx = Transaction.query.filter_by(reference=reference, status='awaiting_payment').first()
    if not tx or tx.price_type == 'pmu':
        return jsonify({'error': 'Transaction not found'}), 404

    from app.services.commission import add_paystack_fee
    from app.services.paystack import charge_mobile_money, detect_momo_provider, normalize_local_phone

    payer = normalize_local_phone(payer or tx.recipient)
    if len(payer) != 10 or not payer.startswith('0'):
        return jsonify({'error': 'Enter a valid 10-digit MoMo number to pay from'}), 400

    provider = detect_momo_provider(payer)
    if not provider:
        return jsonify({'error': 'Could not detect the MoMo network for that number'}), 400

    charge_cedis = add_paystack_fee(tx.amount)
    pesewas = int(round(float(charge_cedis) * 100))
    email = 'customer-%s@bestdataofferzone.shop' % _re.sub(r'\D', '', payer)
    try:
        result = charge_mobile_money(email, pesewas, tx.paystack_ref or tx.reference, payer, provider)
    except Exception as e:
        return jsonify({'error': 'Paystack charge failed: %s' % e}), 502

    gateway = ((result.get('data') or {}).get('status') or '').lower()
    if result.get('status') is True or gateway in ('pending', 'pay_offline', 'send_otp', 'open_url', 'success'):
        if gateway == 'success':
            from app.routes.webhook import settle_public_paystack_purchase
            settle_public_paystack_purchase(tx.paystack_ref or tx.reference)
        elif gateway in ('', 'pending', 'pay_offline', 'send_otp', 'open_url'):
            from app.services.momo_reminders import record_momo_order
            record_momo_order(tx, payer)
        return jsonify({
            'status': 'pending' if gateway != 'success' else 'success',
            'reference': tx.reference,
            'display_text': (result.get('data') or {}).get('display_text')
                or 'Dial the prompt on your phone and enter your MoMo PIN.',
            'gateway_status': gateway or 'pending',
        })
    msg = result.get('message') or (result.get('data') or {}).get('message') or 'Could not send MoMo prompt'
    return jsonify({'error': msg}), 400


@dashboard_bp.route('/buy/<username>/submit-otp', methods=['POST'])
def submit_public_momo_otp(username):
    """Submit a Paystack verification code for a public purchase."""
    seller = _find_seller(username)
    if not seller:
        return jsonify({'error': 'Seller not found'}), 404

    data = request.get_json(silent=True) or {}
    reference = str(data.get('reference') or '').strip()
    otp = str(data.get('otp') or '').strip()
    if not _re.fullmatch(r'[A-Z0-9_-]{8,32}', reference, _re.IGNORECASE):
        return jsonify({'error': 'Invalid payment reference'}), 400
    if not _re.fullmatch(r'\d{4,10}', otp):
        return jsonify({'error': 'Enter the verification code sent by Paystack'}), 400

    tx = Transaction.query.filter_by(
        reference=reference,
        user_id=seller.id,
        sold_by=seller.id,
        status='awaiting_payment',
        payment_method='paystack',
    ).first()
    if not tx or tx.price_type == 'pmu':
        return jsonify({'error': 'Transaction not found'}), 404

    from app.services.paystack import submit_mobile_money_otp
    try:
        result = submit_mobile_money_otp(tx.paystack_ref or tx.reference, otp)
    except req.RequestException:
        current_app.logger.exception('Could not submit Paystack MoMo code for %s', tx.reference)
        return jsonify({'error': 'Could not confirm code submission. Check payment status before retrying.'}), 502

    details = result.get('data') if isinstance(result, dict) else None
    if (result.get('_http') != 200 or result.get('status') is not True
            or not isinstance(details, dict)):
        message = result.get('message') or 'Paystack did not accept the code. Check it and try again.'
        return jsonify({'error': message}), 400

    gateway = str(details.get('status') or '').lower()
    if gateway not in ('pending', 'pay_offline', 'send_otp', 'open_url', 'success'):
        return jsonify({'error': details.get('message') or 'Paystack could not continue the payment.'}), 400
    return jsonify({
        'status': 'success' if gateway == 'success' else 'pending',
        'gateway_status': gateway,
        'display_text': details.get('display_text') or 'Code accepted. Waiting for payment confirmation.',
    })


@dashboard_bp.route('/buy/<username>/init-card', methods=['POST'])
def init_card_public(username):
    seller = _find_seller(username)
    if not seller:
        return jsonify({'error': 'Seller not found'}), 404
    data = request.get_json(silent=True) or {}
    reference = str(data.get('reference') or '').strip()
    tx = Transaction.query.filter_by(reference=reference, status='awaiting_payment').first()
    if not tx or tx.price_type == 'pmu':
        return jsonify({'error': 'Transaction not found'}), 404
    from app.services.commission import add_paystack_fee
    from app.services.paystack import initialize_card
    pesewas = int(round(float(add_paystack_fee(tx.amount)) * 100))
    email = 'customer-%s@bestdataofferzone.shop' % _re.sub(r'\D', '', tx.recipient or '0')
    callback_url = url_for('dashboard.order_success', ref=tx.reference, _external=True)
    result = initialize_card(email, pesewas, tx.paystack_ref or tx.reference, callback_url)
    inner = result.get('data') or {}
    if result.get('status') is True and inner.get('access_code'):
        return jsonify({
            'access_code': inner.get('access_code'),
            'reference': tx.reference,
        })
    return jsonify({'error': result.get('message') or 'Could not start card checkout'}), 400


@dashboard_bp.route('/api/payments/check-status', methods=['GET'])
def check_payment_status():
    """Public poller for agent-link checkout. Fast-path if webhook already settled."""
    import re as _re2
    reference = str(request.args.get('reference') or '').strip()
    if not _re2.match(r'^[A-Z0-9_\-]{8,32}$', reference, _re2.I):
        return jsonify({'status': 'error', 'message': 'Invalid reference'}), 400

    tx = Transaction.query.filter_by(reference=reference).first()
    if not tx:
        tx = Transaction.query.filter_by(paystack_ref=reference).first()
    if not tx:
        return jsonify({'status': 'error', 'message': 'Transaction not found'}), 404
    if tx.price_type == 'pmu':
        return jsonify({'status': 'error', 'message': 'Transaction not found'}), 404

    if tx.status in ('pending', 'processing', 'completed'):
        return jsonify({
            'status': 'success',
            'tx_status': tx.status,
            'reference': tx.reference,
            'message': 'Payment confirmed',
        })
    if tx.status in ('failed', 'refunded'):
        return jsonify({
            'status': 'failed',
            'tx_status': tx.status,
            'reference': tx.reference,
            'message': 'Payment or order failed',
        })

    from app.services.paystack import verify_transaction
    from app.routes.webhook import settle_public_paystack_purchase
    try:
        verified = verify_transaction(tx.paystack_ref or tx.reference, timeout=5)
    except Exception:
        return jsonify({'status': 'pending', 'message': 'Waiting for confirmation...'})

    gateway = ((verified.get('data') or {}).get('status') or '').lower()
    if verified.get('status') is True and gateway == 'success':
        paid = ((verified.get('data') or {}).get('amount') or 0) / 100.0
        return jsonify(settle_public_paystack_purchase(tx.paystack_ref or tx.reference, paid))
    if gateway in ('failed', 'abandoned'):
        return jsonify({
            'status': 'failed',
            'message': (verified.get('data') or {}).get('gateway_response') or 'Payment was cancelled',
        })
    return jsonify({'status': 'pending', 'message': 'Waiting for confirmation...'})


@dashboard_bp.route('/buy/<username>/moolre', methods=['POST'])
def create_moolre_public_payment(username):
    """Create a Moolre payment link for public buy page."""
    seller = _find_seller(username)
    if not seller:
        return jsonify({'error': 'Seller not found'}), 404

    data      = request.get_json(silent=True) or {}
    reference = data.get('reference', '').strip()
    payer = str(data.get('payer') or data.get('phone') or '').strip()

    tx = Transaction.query.filter_by(reference=reference, status='awaiting_payment').first()
    if not tx or tx.price_type == 'pmu':
        return jsonify({'error': 'Transaction not found'}), 404

    from app.services.moolre import create_payment_link
    callback_url = url_for('dashboard.order_success', ref=reference, _external=True)
    result = create_payment_link(
        amount=float(tx.amount),
        reference=reference,
        email=f'customer-{tx.recipient}@bestdataofferzone.shop',
        callback_url=callback_url,
        payer=payer or tx.recipient,
    )
    
    if result.get('status') == 1:
        from app.services.momo_reminders import record_momo_order
        record_momo_order(tx, payer or tx.recipient)
        return jsonify({'payment_url': result.get('payment_url')})
    else:
        return jsonify({'error': result.get('message', 'Failed to create payment')})


@dashboard_bp.route('/transactions')
@login_required
def transactions():
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        shared_uid = first_admin.id if first_admin else current_user.id
        txs = Transaction.query.filter_by(user_id=shared_uid).order_by(Transaction.created_at.desc()).all()
    else:
        txs = current_user.transactions.order_by(Transaction.created_at.desc()).all()
    return render_template('dashboard/transactions.html', transactions=txs,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/earnings')
@login_required
def earnings_history():
    """Full earnings history for agents/subagents."""
    if current_user.role not in ('agent', 'subagent'):
        return redirect(url_for('dashboard.index'))
    page = request.args.get('page', 1, type=int)
    earnings = Earning.query.filter_by(user_id=current_user.id)\
        .order_by(Earning.created_at.desc())\
        .paginate(page=page, per_page=20, error_out=False)
    total = db.session.query(db.func.sum(Earning.amount))\
        .filter_by(user_id=current_user.id).scalar() or 0
    return render_template('dashboard/earnings_history.html',
                           earnings=earnings, total=total,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/wallet')
@login_required
def wallet():
    earnings = Earning.query.filter_by(user_id=current_user.id).order_by(Earning.created_at.desc()).limit(10).all()
    # Admins share wallet — show transactions from the shared first admin account
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        wallet_uid = first_admin.id if first_admin else current_user.id
        recent_txs = Transaction.query.filter_by(user_id=wallet_uid).order_by(Transaction.created_at.desc()).limit(10).all()
    else:
        recent_txs = current_user.transactions.order_by(Transaction.created_at.desc()).limit(10).all()
    return render_template('dashboard/wallet.html', earnings=earnings, recent_txs=recent_txs,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/wallet/toggle-link', methods=['POST'])
@login_required
def toggle_link():
    current_user.link_active = not current_user.link_active
    db.session.commit()
    status = 'activated' if current_user.link_active else 'deactivated'
    flash(f'Purchase link {status}', 'completed')
    return redirect(url_for('dashboard.wallet'))


@dashboard_bp.route('/wallet/set-hours', methods=['POST'])
@login_required
def set_link_hours():
    open_from = request.form.get('open_from', '').strip()
    open_to   = request.form.get('open_to', '').strip()
    current_user.link_open_from = open_from or None
    current_user.link_open_to   = open_to or None
    db.session.commit()
    if open_from and open_to:
        flash(f'Purchase link hours set: {open_from} – {open_to}', 'completed')
    else:
        flash('Purchase link hours cleared (always open)', 'completed')
    return redirect(url_for('dashboard.wallet'))


@dashboard_bp.route('/profile')
@login_required
def profile():
    return render_template('dashboard/profile.html', wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/profile/update', methods=['POST'])
@login_required
def update_profile():
    username = request.form.get('username', '').strip()
    from app.email_utils import normalize_email
    email = normalize_email(request.form.get('email', ''))

    if not username or not email:
        flash('Username and email are required', 'error')
        return redirect(url_for('dashboard.profile'))

    # Check uniqueness
    if username != current_user.username and User.query.filter_by(username=username).first():
        flash('Username already taken', 'error')
        return redirect(url_for('dashboard.profile'))
    if email != normalize_email(current_user.email) and (
        User.query.filter(
            db.func.lower(User.email) == email,
            User.id != current_user.id,
        ).first()
        or StorefrontAgent.query.filter_by(email=email).first()
    ):
        flash('Email already in use', 'error')
        return redirect(url_for('dashboard.profile'))

    current_user.username = username
    current_user.email = email
    current_user.phone = request.form.get('phone', '').strip() or None
    db.session.commit()
    flash('✅ Profile updated successfully', 'completed')
    return redirect(url_for('dashboard.profile'))


@dashboard_bp.route('/profile/change-password', methods=['POST'])
@login_required
def change_password():
    current_pw = request.form.get('current_password', '')
    new_pw     = request.form.get('new_password', '')
    confirm_pw = request.form.get('confirm_password', '')

    if not current_user.check_password(current_pw):
        flash('Current password is incorrect', 'error')
        return redirect(url_for('dashboard.profile'))
    if len(new_pw) < 4:
        flash('New password must be at least 4 characters', 'error')
        return redirect(url_for('dashboard.profile'))
    if new_pw != confirm_pw:
        flash('Passwords do not match', 'error')
        return redirect(url_for('dashboard.profile'))

    current_user.set_password(new_pw)
    db.session.commit()
    flash('✅ Password changed successfully', 'completed')
    return redirect(url_for('dashboard.profile'))


@dashboard_bp.route('/prices/sync-base', methods=['POST'])
@login_required
def sync_base_prices():
    """Admin: pull live cost prices from ElsBee and save as base prices."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.my_prices'))

    from app.services.elsbee import get_bundles
    first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
    owner_id = first_admin.id if first_admin else current_user.id

    # Clear ALL existing base prices first to avoid duplicates
    BundlePrice.query.filter_by(owner_id=owner_id, price_type='base').delete()
    db.session.flush()

    synced = 0
    for network in ['MTN', 'AT', 'TEL']:
        result = get_bundles(network)
        bundles = result.get('data', {}).get('bundles', [])
        if not isinstance(bundles, list):
            bundles = []
        for b in bundles:
            # IMPORTANT: use plan_name (e.g. "1GB") NOT plan_id (e.g. "120")
            volume = str(b.get('plan_name', '') or b.get('size', '')).strip()
            price  = Decimal(str(b.get('price', 0)))
            if not volume or price <= 0:
                continue
            # Skip if volume looks like a numeric plan ID (old DataBossHub format)
            import re as _re
            if _re.match(r'^\d+$', volume):
                continue
            db.session.add(BundlePrice(
                owner_id=owner_id, network=network,
                volume=volume, price_type='base', price=price
            ))
            synced += 1
    db.session.commit()
    flash(f'✅ Synced {synced} base prices from ElsBee', 'completed')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices/sync-base-datasika', methods=['POST'])
@login_required
def sync_base_prices_datasika():
    """Admin: pull live cost prices from DataSika and save as base prices."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.my_prices'))

    try:
        from app.services.datasika import get_bundles as ds_get_bundles
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_id = first_admin.id if first_admin else current_user.id
        synced = 0
        skipped = []
        for network in ['MTN', 'AT', 'TEL']:
            result = ds_get_bundles(network)
            if result.get('status') != 'success':
                skipped.append(f'{network}: {result.get("message", "No data")}')
                continue
            bundles = result.get('data', {}).get('bundles', [])
            if not isinstance(bundles, list) or not bundles:
                skipped.append(f'{network}: No bundles returned')
                continue
            BundlePrice.query.filter_by(
                owner_id=owner_id, network=network, price_type='base'
            ).delete()
            db.session.flush()
            seen_volumes = set()
            for bundle in bundles:
                volume = str(bundle.get('plan_name', '')).strip()
                price = Decimal(str(bundle.get('price', 0)))
                if not volume or price <= 0 or volume in seen_volumes:
                    continue
                seen_volumes.add(volume)
                db.session.add(BundlePrice(
                    owner_id=owner_id, network=network,
                    volume=volume, price_type='base', price=price,
                ))
                synced += 1
        db.session.commit()
        message = f'✅ Synced {synced} base prices from DataSika'
        if skipped:
            message += f' (skipped: {", ".join(skipped)})'
        flash(message, 'completed' if synced else 'error')
    except Exception as exc:
        db.session.rollback()
        flash(f'❌ DataSika sync error: {type(exc).__name__}: {exc}', 'error')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices/sync-base-datamart', methods=['POST'])
@login_required
def sync_base_prices_datamart():
    """Admin: pull live cost prices from DataMart and save as base prices."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.my_prices'))

    try:
        from app.services.datamart import get_bundles as dm_get_bundles
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_id = first_admin.id if first_admin else current_user.id

        synced = 0
        skipped = []
        for network in ['MTN', 'AT', 'TEL']:
            result = dm_get_bundles(network)
            if result.get('status') != 'success':
                skipped.append(f'{network}: {result.get("message", "No data")}')
                continue
            bundles = result.get('data', {}).get('bundles', [])
            if not isinstance(bundles, list) or not bundles:
                skipped.append(f'{network}: No bundles returned')
                continue
            # Clear existing base prices for this network
            BundlePrice.query.filter_by(
                owner_id=owner_id, network=network, price_type='base'
            ).delete()
            db.session.flush()
            for b in bundles:
                volume = str(b.get('plan_name', '')).strip()
                price  = Decimal(str(b.get('price', 0)))
                if not volume or price <= 0:
                    continue
                db.session.add(BundlePrice(
                    owner_id=owner_id, network=network,
                    volume=volume, price_type='base', price=price
                ))
                synced += 1
        db.session.commit()
        msg = f'✅ Synced {synced} base prices from DataMart'
        if skipped:
            msg += f' (skipped: {", ".join(skipped)})'
        flash(msg, 'completed' if synced else 'error')
    except Exception as e:
        db.session.rollback()
        flash(f'❌ DataMart sync error: {type(e).__name__}: {e}', 'error')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices/sync-base-databosshub', methods=['POST'])
@login_required
def sync_base_prices_databosshub():
    """Admin: pull live cost prices from DataBossHub and save as base prices."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.my_prices'))

    try:
        from app.services.databosshub import get_bundles as dbh_get_bundles
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_id = first_admin.id if first_admin else current_user.id

        synced = 0
        skipped = []
        for network in ['MTN', 'AT', 'TEL']:
            result = dbh_get_bundles(network)
            if result.get('status') != 'success':
                skipped.append(f'{network}: {result.get("message", "No data")}')
                continue
            bundles = result.get('data', {}).get('bundles', [])
            if not isinstance(bundles, list):
                raw = str(result.get('data', {}))[:200]
                skipped.append(f'{network}: Invalid bundles format ({raw})')
                continue
            if not bundles:
                skipped.append(f'{network}: Empty bundles list')
                continue
            from app.models import SiteConfig
            SiteConfig.set(f'network_disabled_{network}', '0')
            BundlePrice.query.filter_by(
                owner_id=owner_id, network=network, price_type='base'
            ).delete()
            db.session.flush()
            seen_volumes = set()
            for b in bundles:
                volume = str(b.get('plan_name', '')).strip()
                price  = Decimal(str(b.get('price', 0)))
                if not volume or price <= 0:
                    continue
                if volume in seen_volumes:
                    continue
                seen_volumes.add(volume)
                db.session.add(BundlePrice(
                    owner_id=owner_id, network=network,
                    volume=volume, price_type='base', price=price
                ))
                synced += 1
        db.session.commit()
        msg = f'✅ Synced {synced} base prices from DataBossHub'
        if skipped:
            msg += f' (skipped: {", ".join(skipped)})'
        flash(msg, 'completed' if synced else 'error')
    except Exception as e:
        db.session.rollback()
        flash(f'❌ DataBossHub sync error: {type(e).__name__}: {e}', 'error')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices/sync-base-browndatahub', methods=['POST'])
@login_required
def sync_base_prices_browndatahub():
    """Admin: pull live cost prices from BrownDataHub and save as base prices."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.my_prices'))

    try:
        from app.services.browndatahub import get_bundles as bdh_get_bundles
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_id = first_admin.id if first_admin else current_user.id

        synced = 0
        skipped = []
        for network in ['MTN', 'AT', 'TEL']:
            result = bdh_get_bundles(network)
            if result.get('status') != 'success':
                skipped.append(f'{network}: {result.get("message", "No data")}')
                continue
            bundles = result.get('data', {}).get('bundles', [])
            if not isinstance(bundles, list):
                raw = str(result.get('data', {}))[:200]
                skipped.append(f'{network}: Invalid bundles format ({raw})')
                continue
            if not bundles:
                skipped.append(f'{network}: Empty bundles list')
                continue
            from app.models import SiteConfig
            SiteConfig.set(f'network_disabled_{network}', '0')
            BundlePrice.query.filter_by(
                owner_id=owner_id, network=network, price_type='base'
            ).delete()
            db.session.flush()
            seen_volumes = set()
            for b in bundles:
                volume = str(b.get('plan_name', '')).strip()
                price  = Decimal(str(b.get('price', 0)))
                if not volume or price <= 0:
                    continue
                if volume in seen_volumes:
                    continue
                seen_volumes.add(volume)
                db.session.add(BundlePrice(
                    owner_id=owner_id, network=network,
                    volume=volume, price_type='base', price=price
                ))
                synced += 1
        db.session.commit()
        msg = f'✅ Synced {synced} base prices from BrownDataHub'
        if skipped:
            msg += f' (skipped: {", ".join(skipped)})'
        flash(msg, 'completed' if synced else 'error')
    except Exception as e:
        db.session.rollback()
        flash(f'❌ BrownDataHub sync error: {type(e).__name__}: {e}', 'error')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices')
@login_required
def my_prices():
    """Each user manages their own prices here."""
    if current_user.role == 'admin':
        price_types = ['base', 'agent', 'api', 'customer']
    elif current_user.role == 'agent':
        price_types = ['customer']
    else:
        price_types = ['customer']

    # For admins, read prices from the shared first admin account
    price_owner_id = current_user.id
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        price_owner_id = first_admin.id if first_admin else current_user.id

    prices = {}
    for pt in price_types:
        prices[pt] = BundlePrice.query.filter_by(
            owner_id=price_owner_id, price_type=pt
        ).order_by(BundlePrice.network, BundlePrice.volume).all()

    # Show cost prices to agents and subagents so they know their buying price
    cost_prices = {}
    if current_user.role in ('agent', 'subagent'):
        admin = User.query.filter_by(role='admin').first()
        if admin:
            for bp in BundlePrice.query.filter_by(owner_id=admin.id, price_type='agent').all():
                cost_prices[f"{bp.network}_{bp.volume}"] = float(bp.price)

    # Fetch all available bundles from DataBossHub for bulk price entry
    # Admins: only fetch live if explicitly requested (slow API call)
    # Agents/subagents: always build from admin's saved base prices (fast, no API)
    from app.services.elsbee import get_bundles as elsbee_get_bundles
    all_bundles = {}

    if current_user.role == 'admin':
        if request.args.get('fetch_bundles'):
            try:
                for net in NETWORKS:
                    result = elsbee_get_bundles(net)
                    bundles = (
                        result.get('data', {}).get('bundles') or
                        result.get('data', []) or
                        result.get('bundles', [])
                    )
                    if not isinstance(bundles, list):
                        bundles = []
                    for b in bundles:
                        plan_id   = str(b.get('plan_id', b.get('id', ''))).strip()
                        plan_name = str(b.get('plan_name', b.get('name', ''))).strip()
                        plan = plan_id or plan_name
                        if plan:
                            all_bundles.setdefault(net, []).append({
                                'volume': plan,
                                'label': plan_name or plan_id,
                                'cost': float(b.get('price', b.get('amount', 0)))
                            })
            except Exception:
                pass
        else:
            # Build from saved base prices so the form is always populated
            admin_user = User.query.filter_by(role='admin').order_by(User.id).first()
            if admin_user:
                for bp in BundlePrice.query.filter_by(
                    owner_id=admin_user.id, price_type='base', is_active=True
                ).order_by(BundlePrice.network).all():
                    all_bundles.setdefault(bp.network, []).append({
                        'volume': bp.volume,
                        'label': bp.volume,
                        'cost': float(bp.price)
                    })
            # If no base prices saved, fall back to live ElsBee API
            if not all_bundles:
                try:
                    for net in NETWORKS:
                        result = db_get_bundles(net)
                        bundles = result.get('data', {}).get('bundles', [])
                        for b in bundles:
                            vol = str(b.get('plan_name', '')).strip()
                            if vol and not vol.isdigit():
                                all_bundles.setdefault(net, []).append({
                                    'volume': vol,
                                    'label': vol,
                                    'cost': float(b.get('price', 0))
                                })
                except Exception:
                    pass
            # Sort each network's bundles numerically
            for net in all_bundles:
                all_bundles[net].sort(key=_numeric_sort_key)
    else:
        # Agents and subagents: build from admin's agent-tier prices (their cost)
        admin_user = User.query.filter_by(role='admin').order_by(User.id).first()
        if admin_user:
            for bp in BundlePrice.query.filter_by(
                owner_id=admin_user.id, price_type='agent', is_active=True
            ).order_by(BundlePrice.network).all():
                all_bundles.setdefault(bp.network, []).append({
                    'volume': bp.volume,
                    'label': bp.volume,
                    'cost': float(bp.price)
                })
        # Sort each network's bundles numerically
        for net in all_bundles:
            all_bundles[net].sort(key=_numeric_sort_key)

    return render_template('dashboard/my_prices.html', prices=prices,
                           price_types=price_types, networks=NETWORKS,
                           cost_prices=cost_prices, all_bundles=all_bundles,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/prices/save-bulk', methods=['POST'])
@login_required
def save_prices_bulk():
    """Save all prices at once from the bulk form."""
    allowed = {
        'admin':    ['base', 'agent', 'api', 'customer'],
        'agent':    ['subagent', 'customer'],
        'subagent': ['customer']
    }
    price_type = request.form.get('price_type', '').strip()
    if price_type not in allowed.get(current_user.role, []):
        flash('Not allowed', 'error')
        return redirect(url_for('dashboard.my_prices'))

    # Admins share prices — always save under first admin
    owner_id = current_user.id
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_id = first_admin.id if first_admin else current_user.id

    saved = 0
    skipped = 0
    for key, val in request.form.items():
        if key.startswith('price_') and val.strip():
            try:
                _, network, volume = key.split('_', 2)
                price = Decimal(val.strip())
                if price <= 0:
                    continue
                # Agents and subagents cannot set customer price below their cost
                if current_user.role in ('agent', 'subagent') and price_type == 'customer':
                    cost_floor = get_cost_for_user(current_user, network, volume)
                    if cost_floor and price < cost_floor:
                        skipped += 1
                        continue
                existing = BundlePrice.query.filter_by(
                    owner_id=owner_id, network=network,
                    volume=volume, price_type=price_type
                ).first()
                if existing:
                    existing.price = price
                    existing.is_active = True
                else:
                    db.session.add(BundlePrice(
                        owner_id=owner_id, network=network,
                        volume=volume, price_type=price_type, price=price
                    ))
                saved += 1
            except Exception:
                continue
    db.session.commit()
    msg = f'✅ Saved {saved} prices'
    if skipped:
        msg += f' ({skipped} skipped — price below your cost)'
    flash(msg, 'completed' if saved else 'error')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices/save', methods=['POST'])
@login_required
def save_price():
    network    = request.form.get('network', '').upper()
    volume     = request.form.get('volume', '').strip()
    price_val  = request.form.get('price', '0')
    price_type = request.form.get('price_type', '').strip()

    # Validate price_type is allowed for this role
    allowed = {
        'admin':    ['base', 'agent', 'api', 'customer'],
        'agent':    ['subagent', 'customer'],
        'subagent': ['customer']
    }
    if price_type not in allowed.get(current_user.role, []):
        flash('Not allowed to set this price type', 'error')
        return redirect(url_for('dashboard.my_prices'))

    # For admins, always save prices under the first admin's account so all admins share the same prices
    owner_id = current_user.id
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_id = first_admin.id if first_admin else current_user.id

    price_val_decimal = Decimal(price_val)

    # Agents and subagents cannot set customer price below their cost
    if current_user.role in ('agent', 'subagent') and price_type == 'customer':
        cost_floor = get_cost_for_user(current_user, network, volume)
        if cost_floor and price_val_decimal < cost_floor:
            flash(f'❌ Price GH₵{price_val} is below your cost (GH₵{float(cost_floor):.2f}). Set a higher price.', 'error')
            return redirect(url_for('dashboard.my_prices'))

    existing = BundlePrice.query.filter_by(
        owner_id=owner_id, network=network, volume=volume, price_type=price_type
    ).first()
    if existing:
        existing.price = price_val_decimal
        existing.is_active = True
    else:
        db.session.add(BundlePrice(
            owner_id=owner_id, network=network,
            volume=volume, price_type=price_type, price=price_val_decimal
        ))
    db.session.commit()
    flash(f'{price_type.title()} price for {network} {volume}GB set to GH₵{price_val}', 'completed')
    return redirect(url_for('dashboard.my_prices'))


@dashboard_bp.route('/prices/delete/<int:price_id>', methods=['POST'])
@login_required
def delete_price(price_id):
    # Admins share prices — allow any admin to delete
    if current_user.role == 'admin':
        bp = BundlePrice.query.get_or_404(price_id)
    else:
        bp = BundlePrice.query.filter_by(id=price_id, owner_id=current_user.id).first_or_404()
    db.session.delete(bp)
    db.session.commit()
    flash('Price removed', 'completed')
    return redirect(url_for('dashboard.my_prices'))


# Admin: provider settings
@dashboard_bp.route('/api/provider-balances')
@login_required
def api_provider_balances():
    """AJAX endpoint — fetch provider balances without blocking page render."""
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    balances = get_provider_balances()
    return jsonify(balances)


@dashboard_bp.route('/api/sms-balances')
@login_required
def api_sms_balances():
    """AJAX endpoint — fetch SMS provider balances for admin dashboard."""
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    from app.models import SiteConfig
    result = {}
    # Always fetch both providers so admin can see both
    try:
        from app.services.arkesel import get_balance as arkesel_balance
        result['arkesel'] = arkesel_balance()
    except Exception as e:
        result['arkesel'] = {'status': 'error', 'message': str(e)}
    try:
        from app.services.wigal import get_balance as wigal_balance
        result['wigal'] = wigal_balance()
    except Exception as e:
        result['wigal'] = {'status': 'error', 'message': str(e)}
    result['active_delivery'] = SiteConfig.get('sms_provider_delivery', 'arkesel')
    result['active_topup']    = SiteConfig.get('sms_provider_topup', 'arkesel')
    return jsonify(result)


@dashboard_bp.route('/admin/provider-settings', methods=['GET', 'POST'])
@login_required
def admin_provider_settings():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig
    if request.method == 'POST':
        for net in ['MTN', 'AT', 'TEL']:
            val = request.form.get(f'provider_{net}', 'elsbee').strip().lower()
            if val not in data_provider.VALID_PROVIDERS:
                val = 'elsbee'
            SiteConfig.set(f'provider_{net}', val)
        checker_val = '1' if request.form.get('checker_available') == '1' else '0'
        SiteConfig.set('checker_available', checker_val)
        sms_delivery = request.form.get('sms_provider_delivery', 'arkesel').strip().lower()
        if sms_delivery not in ('arkesel', 'wigal'):
            sms_delivery = 'arkesel'
        SiteConfig.set('sms_provider_delivery', sms_delivery)

        sms_topup = request.form.get('sms_provider_topup', 'arkesel').strip().lower()
        if sms_topup not in ('arkesel', 'wigal'):
            sms_topup = 'arkesel'
        SiteConfig.set('sms_provider_topup', sms_topup)
        
        # Payment provider
        payment_provider = request.form.get('payment_provider', 'paystack').strip().lower()
        if payment_provider not in ('paystack', 'moolre'):
            payment_provider = 'paystack'
        SiteConfig.set('payment_provider', payment_provider)

        # Alert thresholds
        for key, default in [
            ('balance_alert_threshold', '50'),
            ('sms_balance_alert_threshold', '50'),
            ('admin_wallet_alert_threshold', '20'),
        ]:
            val = request.form.get(key, default).strip()
            try:
                float(val)
                SiteConfig.set(key, val)
            except ValueError:
                pass

        db.session.commit()
        audit('provider_settings_updated', detail=str(request.form.to_dict()))
        flash('✅ Provider settings saved', 'completed')
        return redirect(url_for('dashboard.admin_provider_settings'))

    settings = {
        net: SiteConfig.get(f'provider_{net}', 'elsbee')
        for net in ['MTN', 'AT', 'TEL']
    }
    checker_available     = SiteConfig.get('checker_available', '0') == '1'
    sms_provider_delivery = SiteConfig.get('sms_provider_delivery', 'arkesel')
    sms_provider_topup    = SiteConfig.get('sms_provider_topup', 'arkesel')
    payment_provider      = SiteConfig.get('payment_provider', 'paystack')
    balance_alert_threshold       = SiteConfig.get('balance_alert_threshold', '50')
    sms_balance_alert_threshold   = SiteConfig.get('sms_balance_alert_threshold', '50')
    admin_wallet_alert_threshold  = SiteConfig.get('admin_wallet_alert_threshold', '20')
    return render_template('dashboard/admin_provider_settings.html',
                           settings=settings,
                           checker_available=checker_available,
                           sms_provider_delivery=sms_provider_delivery,
                           sms_provider_topup=sms_provider_topup,
                           payment_provider=payment_provider,
                           balance_alert_threshold=balance_alert_threshold,
                           sms_balance_alert_threshold=sms_balance_alert_threshold,
                           admin_wallet_alert_threshold=admin_wallet_alert_threshold,
                           wallet_balance=_resolve_wallet_balance())


# Admin: bundle status (enable/disable networks)
@dashboard_bp.route('/admin/bundle-status', methods=['GET'])
@login_required
def admin_bundle_status():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig, BundlePrice
    disabled_networks = {
        net: SiteConfig.get(f'network_disabled_{net}', '0') == '1'
        for net in ['MTN', 'AT', 'TEL']
    }
    admin_user = User.query.filter_by(role='admin').order_by(User.id).first()
    bundles = []
    if admin_user:
        bundles = BundlePrice.query.filter_by(
            owner_id=admin_user.id, price_type='base'
        ).order_by(BundlePrice.network, BundlePrice.volume).all()
    response = make_response(render_template('dashboard/admin_bundle_status.html',
                           disabled_networks=disabled_networks,
                           bundles=bundles,
                           wallet_balance=_resolve_wallet_balance()))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@dashboard_bp.route('/admin/bundle-status/toggle', methods=['POST'])
@login_required
def admin_bundle_status_toggle():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig, BundlePrice
    
    network = request.form.get('network', '').upper()
    volume = request.form.get('volume', '').strip()
    disabled = request.form.get('disabled', '0')  # For network
    
    if volume:
        admin_user = User.query.filter_by(role='admin').order_by(User.id).first()
        if not admin_user:
            flash('Admin user not found', 'error')
            return redirect(url_for('dashboard.admin_bundle_status'))
        
        # Find and disable ALL price_type variants of this bundle
        bundles_to_disable = BundlePrice.query.filter_by(
            owner_id=admin_user.id, network=network, volume=volume
        ).all()
        
        if not bundles_to_disable:
            flash('Bundle not found', 'error')
            return redirect(url_for('dashboard.admin_bundle_status'))
        
        # Set is_active for all price types
        new_state = disabled != '1'
        import sys
        print(f'[BUNDLE TOGGLE] {network} {volume}: disabling={disabled}, new_state={new_state}, found {len(bundles_to_disable)} BundlePrice records', file=sys.stderr)
        for bundle in bundles_to_disable:
            print(f'  - Updating {bundle.price_type}: {bundle.price} → is_active={new_state}', file=sys.stderr)
            bundle.is_active = new_state
        
        # Also sync to StorefrontBundle records so they're disabled across all shops
        from app.models import StorefrontBundle
        sf_bundles = StorefrontBundle.query.filter_by(
            network=network, volume=volume
        ).all()
        print(f'  - Found {len(sf_bundles)} StorefrontBundle records before update:', file=sys.stderr)
        for sb in sf_bundles:
            print(f'    * Storefront {sb.storefront_id}: is_active={sb.is_active}', file=sys.stderr)
        
        updated_count = StorefrontBundle.query.filter_by(
            network=network, volume=volume
        ).update({'is_active': new_state}, synchronize_session=False)
        print(f'  - Updated {updated_count} StorefrontBundle records to is_active={new_state}', file=sys.stderr)
        
        db.session.commit()
        
        # Clear SQLAlchemy session cache to ensure fresh queries
        db.session.expunge_all()
        
        # Verify the update worked
        verify_bundles = StorefrontBundle.query.filter_by(
            network=network, volume=volume
        ).all()
        print(f'  - Verification after commit: {len(verify_bundles)} records', file=sys.stderr)
        for vb in verify_bundles:
            print(f'    * Storefront {vb.storefront_id}: is_active={vb.is_active}', file=sys.stderr)
        
        verify_bp = BundlePrice.query.filter_by(
            owner_id=admin_user.id, network=network, volume=volume
        ).all()
        print(f'  - BundlePrice verification: {len(verify_bp)} records', file=sys.stderr)
        for bp in verify_bp:
            print(f'    * Type {bp.price_type}: is_active={bp.is_active}', file=sys.stderr)
        state = 'disabled' if disabled == '1' else 'enabled'
        audit('bundle_toggle', target=f'bundle:{network}_{volume}', detail=state)
        flash(f'✅ {network} {volume} has been {state}.', 'completed')
    elif network in ('MTN', 'AT', 'TEL'):
        SiteConfig.set(f'network_disabled_{network}', '1' if disabled == '1' else '0')
        db.session.commit()
        state = 'disabled' if disabled == '1' else 'enabled'
        audit('bundle_status_toggle', target=f'network:{network}', detail=state)
        flash(f'✅ {network} has been {state}.', 'completed')
    else:
        flash('Invalid network or bundle', 'error')
    
    response = redirect(url_for('dashboard.admin_bundle_status'))
    # Disable caching to ensure fresh data loads
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@dashboard_bp.route('/admin/order-health', methods=['GET', 'POST'])
@login_required
def admin_order_health():
    if current_user.role != 'admin' or not current_user.is_active:
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig, StorefrontOrder, StorefrontOrderEmail
    from app.services.storefront_order_email import order_email_table_available

    token = session.get('order_health_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['order_health_token'] = token
    search = request.values.get('q', '').strip()
    if request.method == 'POST':
        import hmac
        if not hmac.compare_digest(token, request.form.get('form_token', '')):
            flash('This form expired. Reload and try again.', 'error')
        elif request.form.get('kind') == 'storefront':
            from app.routes.storefront import _sync_storefront_order
            order = db.session.get(StorefrontOrder, request.form.get('order_id', type=int))
            if not order or not order.provider_ref or order.status not in ('pending', 'processing', 'on_hold'):
                flash('This order cannot be checked automatically. Review its payment and provider reference.', 'error')
            elif _sync_storefront_order(order):
                flash('Provider status updated.', 'success')
            else:
                flash('No status change was confirmed. Check provider logs if the status is still unexpected.', 'info')
        elif request.form.get('kind') == 'transaction':
            from app.routes.webhook import _apply_status_update
            order = db.session.get(Transaction, request.form.get('order_id', type=int))
            if not order or not order.datawax_order or order.status not in ('pending', 'processing', 'on_hold'):
                flash('This order cannot be checked automatically. Review its provider reference.', 'error')
            else:
                result = data_provider.get_order_status(order.datawax_order, order.provider or 'elsbee')
                if result.get('status') != 'success':
                    current_app.logger.warning('Provider status check failed for %s: %s', order.reference, result.get('message'))
                    flash('Provider status check failed. Check server logs and try again.', 'error')
                elif _apply_status_update(order, (result.get('data') or {}).get('status', ''), source_provider=order.provider):
                    flash('Provider status updated.', 'success')
                else:
                    flash('No status change was confirmed.', 'info')
        else:
            flash('Invalid order type.', 'error')
        return redirect(url_for('dashboard.admin_order_health', q=search))

    now = datetime.utcnow()
    email_queue_ready = order_email_table_available()
    email_failures = StorefrontOrderEmail.query.filter(
        StorefrontOrderEmail.status == 'pending', StorefrontOrderEmail.attempts > 0
    ).count() if email_queue_ready else 0
    balance_thresholds = {
        provider: SiteConfig.get('low_balance_threshold_' + provider, '50')
        for provider in data_provider.VALID_PROVIDERS
    }
    counts = {}
    for model in (Transaction, StorefrontOrder):
        query = db.session.query(model.status, db.func.count(model.id))
        if model is Transaction:
            query = query.filter(Transaction.network != 'TOPUP')
        for status, count in query.group_by(model.status).all():
            counts[status] = counts.get(status, 0) + count
    failures = {}
    for model in (Transaction, StorefrontOrder):
        query = db.session.query(model.provider, db.func.count(model.id)).filter(
            model.status == 'failed', model.updated_at >= now - timedelta(hours=1),
            model.provider.isnot(None), model.provider != '',
        )
        if model is Transaction:
            query = query.filter(Transaction.network != 'TOPUP')
        for provider, count in query.group_by(model.provider).all():
            failures[provider] = failures.get(provider, 0) + count
    results = []
    if search:
        for kind, model in (('transaction', Transaction), ('storefront', StorefrontOrder)):
            query = model.query.filter(db.or_(
                model.reference.ilike(f'%{search}%'), model.recipient.ilike(f'%{search}%')
            ))
            if model is Transaction:
                query = query.filter(Transaction.network != 'TOPUP')
            for order in query.order_by(model.created_at.desc()).limit(25).all():
                event_query = DeliveryStatusEvent.query.filter_by(**{
                    'transaction_id' if kind == 'transaction' else 'storefront_order_id': order.id
                })
                results.append({
                    'kind': kind, 'order': order,
                    'age_minutes': max(0, int((now - order.created_at).total_seconds() // 60)),
                    'events': event_query.order_by(DeliveryStatusEvent.created_at.asc(), DeliveryStatusEvent.id.asc()).all(),
                })
        results.sort(key=lambda result: result['order'].created_at, reverse=True)
    return render_template(
        'dashboard/admin_order_health.html', counts=counts, failures=failures,
        results=results, search=search, form_token=token,
        email_queue_ready=email_queue_ready, email_failures=email_failures,
        balance_thresholds=balance_thresholds,
    )


# Admin: all orders
@dashboard_bp.route('/admin/orders')
@login_required
def admin_orders():
    if current_user.role not in ('admin', 'agent', 'subagent'):
        return redirect(url_for('dashboard.index'))
    from flask import session
    from datetime import datetime
    session['visited_orders'] = datetime.utcnow().isoformat()
    if current_user.role == 'admin':
        for token_key in ('pmu_admin_token', 'storefront_commerce_admin_token'):
            if not session.get(token_key):
                session[token_key] = secrets.token_urlsafe(32)
    type_filter    = request.args.get('type', 'bundle').strip()   # bundle | topup | withdrawal
    status_filter  = request.args.get('status', '').strip()
    network_filter = request.args.get('network', '').strip().upper()
    source_filter  = request.args.get('source', '').strip()
    volume_filter  = request.args.get('volume', '').strip()
    search         = request.args.get('q', '').strip()
    date_from      = request.args.get('from', '').strip()
    date_to        = request.args.get('to', '').strip()

    orders      = []
    order_rows = []
    withdrawals = []
    user_map = {}
    total_revenue = total_cost = 0.0
    pagination = None
    order_timing = {}
    storefront_timing = {}

    if type_filter == 'withdrawal':
        wr_query = WithdrawalRequest.query
        if status_filter:
            wr_query = wr_query.filter(WithdrawalRequest.status == status_filter)
        if search:
            wr_query = wr_query.filter(WithdrawalRequest.momo_number.ilike(f'%{search}%'))
        withdrawals = wr_query.order_by(WithdrawalRequest.created_at.desc()).all()
        user_map = {u.id: u.username for u in User.query.all()}
        total_revenue = sum(float(w.amount) for w in withdrawals if w.status == 'approved')

    else:
        if type_filter == 'topup':
            query = Transaction.query.filter(Transaction.network == 'TOPUP')
        else:  # bundle
            query = Transaction.query.filter(Transaction.network != 'TOPUP')
        if current_user.role in ('agent', 'subagent'):
            query = query.filter(Transaction.user_id == current_user.id)

        if status_filter:
            query = query.filter(Transaction.status == status_filter)
        if network_filter and type_filter == 'bundle':
            query = query.filter(Transaction.network == network_filter)
        if volume_filter and type_filter == 'bundle':
            query = query.filter(Transaction.volume == volume_filter)
        if source_filter == 'storefront':
            query = query.filter(Transaction.id == -1)
        elif source_filter == 'link':
            query = query.filter(Transaction.payment_method == 'paystack')
        elif source_filter == 'wallet':
            query = query.filter(Transaction.payment_method == 'wallet')
        elif source_filter == 'api':
            query = query.filter(Transaction.payment_method == 'api')
        if search:
            query = query.filter(db.or_(
                Transaction.reference.ilike(f'%{search}%'),
                Transaction.recipient.ilike(f'%{search}%'),
            ))

        # Date range
        if date_from:
            try:
                query = query.filter(Transaction.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
            except ValueError:
                pass
        if date_to:
            try:
                query = query.filter(Transaction.created_at <= datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
            except ValueError:
                pass

        # Totals (always sum completed transactions matching current filters, ignoring status filter)
        totals_query = Transaction.query.filter(Transaction.network != 'TOPUP' if type_filter != 'topup' else Transaction.network == 'TOPUP')
        if network_filter and type_filter == 'bundle':
            totals_query = totals_query.filter(Transaction.network == network_filter)
        if volume_filter and type_filter == 'bundle':
            totals_query = totals_query.filter(Transaction.volume == volume_filter)
        if source_filter == 'storefront':
            totals_query = totals_query.filter(Transaction.id == -1)
        elif source_filter == 'link':
            totals_query = totals_query.filter(Transaction.payment_method == 'paystack')
        elif source_filter == 'wallet':
            totals_query = totals_query.filter(Transaction.payment_method == 'wallet')
        elif source_filter == 'api':
            totals_query = totals_query.filter(Transaction.payment_method == 'api')
        if search:
            totals_query = totals_query.filter(db.or_(
                Transaction.reference.ilike(f'%{search}%'),
                Transaction.recipient.ilike(f'%{search}%'),
            ))
        if date_from:
            try:
                totals_query = totals_query.filter(Transaction.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
            except ValueError:
                pass
        if date_to:
            try:
                totals_query = totals_query.filter(Transaction.created_at <= datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
            except ValueError:
                pass
        total_q = totals_query.filter(Transaction.status == 'completed').with_entities(
            db.func.sum(Transaction.amount),
            db.func.sum(Transaction.cost)
        ).first()
        total_revenue = float(total_q[0] or 0)
        total_cost    = float(total_q[1] or 0)

        if not (type_filter == 'bundle' and current_user.role == 'admin'
                and source_filter in ('', 'api', 'storefront')):
            pagination = query.order_by(Transaction.created_at.desc()).paginate(
                page=request.args.get('page', 1, type=int), per_page=50, error_out=False
            )
            orders = pagination.items
        user_map = {u.id: u.username for u in User.query.all()}

        # ── Delivery tracker: compute timing for each order ─────────────────────
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        def _fmt_duration(seconds):
            if not seconds or seconds < 0:
                return '—'
            mins, secs = divmod(int(seconds), 60)
            hrs, mins = divmod(mins, 60)
            if hrs:
                return f'{hrs}h {mins}m'
            if mins:
                return f'{mins}m {secs}s'
            return f'{secs}s'

        now_utc = _dt.now(_tz.utc)
        order_timing = {}

    # Distinct bundle volumes for filter dropdown (bundle tab only)
    bundle_volumes = []
    if type_filter == 'bundle':
        rows = db.session.query(Transaction.volume).filter(
            Transaction.network != 'TOPUP'
        ).distinct().order_by(Transaction.volume).all()
        bundle_volumes = [r[0] for r in rows if r[0]]
        if current_user.role == 'admin':
            from app.models import StorefrontOrder
            shop_volumes = db.session.query(StorefrontOrder.volume).distinct().all()
            bundle_volumes = sorted(set(bundle_volumes) | {r[0] for r in shop_volumes if r[0]})

    oldest_processing = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'processing'
    ).order_by(Transaction.created_at.asc()).first()
    newest_processing = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'processing'
    ).order_by(Transaction.created_at.desc()).first()
    delivery_card = None
    tx0 = oldest_processing or Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'completed'
    ).order_by(Transaction.created_at.desc()).first()
    if tx0:
        now = datetime.utcnow()
        placed = tx0.created_at
        age_sec = (now - placed).total_seconds() if placed else None

        def _fmt(seconds):
            if not seconds or seconds < 0:
                return '—'
            m, s = divmod(int(seconds), 60)
            h, m = divmod(m, 60)
            if h:
                return f'{h}h {m}m'
            if m:
                return f'{m}m {s}s'
            return f'{s}s'

        est_txt = '4+ hours'
        if tx0.status == 'completed' and placed and tx0.updated_at:
            completion_secs = int((tx0.updated_at - placed).total_seconds())
            m, s = divmod(completion_secs, 60)
            h, m = divmod(m, 60)
            est_txt = f'{h}h {m}m' if h else f'{m}m {s}s'
        else:
            recent = Transaction.query.filter(
                Transaction.network == 'MTN',
                Transaction.status == 'completed'
            ).order_by(Transaction.created_at.desc()).limit(3).all()
            vals = []
            for r in recent:
                if r.updated_at and r.created_at:
                    vals.append(int((r.updated_at - r.created_at).total_seconds()))
            if vals:
                vals.sort()
                m, s = divmod(vals[len(vals) // 2], 60)
                h, m = divmod(m, 60)
                est_txt = f'{h}h {m}m' if h else f'{m}m {s}s'

        validation = ''
        if tx0.status in ('pending', 'processing'):
            validation = f'There may be a validation issue on the {tx0.network} portal.'

        last_delivered = Transaction.query.filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.desc()).first()

        checking_tx = tx0
        delivery_card = {
            'status': tx0.status,
            'label': 'In Progress' if tx0.status in ('pending', 'processing') else ('Completed' if tx0.status == 'completed' else tx0.status),
            'estimated': est_txt,
            'validation': validation,
            'current_wait': '',
            'last_delivered_ref': last_delivered.reference if last_delivered else '—',
            'last_delivered_placed': last_delivered.created_at.strftime('%b %d, %I:%M %p') if last_delivered else '—',
            'last_delivered_at': last_delivered.updated_at.strftime('%b %d, %I:%M %p') if last_delivered else '—',
            'checking_ref': checking_tx.reference if checking_tx else '—',
            'checking_placed': checking_tx.created_at.strftime('%I:%M %p') if checking_tx else '—',
            'last_checked': now.strftime('%I:%M:%S %p'),
        }

        if last_delivered:
            dur = last_delivered.updated_at - last_delivered.created_at
            secs = int(dur.total_seconds()) if dur else 0
            m, s = divmod(secs, 60)
            h, m = divmod(m, 60)
            delivery_card['current_wait'] = f'last batch delivered in {h}h {m}m' if h else f'last batch delivered in {m}m {s}s'

            since_delivered = (now - last_delivered.updated_at).total_seconds()
            if since_delivered < 15 * 60:
                delivery_card['delivery_msg'] = 'Deliveries are blazing, your order should be delivered in a minutes'
            elif since_delivered < 60 * 60:
                delivery_card['delivery_msg'] = 'Deliveries are blazing, your order should be delivered in an hour'
            elif since_delivered < 4 * 60 * 60:
                delivery_card['delivery_msg'] = 'Yello is delivering steadily, your order should be delivered within 2-4 hours'
            else:
                delivery_card['delivery_msg'] = validation or 'There may be a validation issue on the portal.'
        else:
            delivery_card['delivery_msg'] = validation or 'There may be a validation issue on the portal.'

    if type_filter == 'bundle' and current_user.role == 'admin' and source_filter in ('', 'api', 'storefront'):
        from sqlalchemy.orm import joinedload
        from app.models import Storefront, StorefrontOrder

        storefront_query = StorefrontOrder.query.options(
            joinedload(StorefrontOrder.storefront).joinedload(Storefront.owner),
            joinedload(StorefrontOrder.agent),
        )
        if network_filter:
            storefront_query = storefront_query.filter(StorefrontOrder.network == network_filter)
        if volume_filter:
            storefront_query = storefront_query.filter(StorefrontOrder.volume == volume_filter)
        if search:
            storefront_query = storefront_query.filter(db.or_(
                StorefrontOrder.reference.ilike(f'%{search}%'),
                StorefrontOrder.recipient.ilike(f'%{search}%'),
                StorefrontOrder.storefront.has(Storefront.name.ilike(f'%{search}%')),
                StorefrontOrder.storefront.has(Storefront.owner.has(User.username.ilike(f'%{search}%'))),
            ))
        if date_from:
            try:
                storefront_query = storefront_query.filter(
                    StorefrontOrder.created_at >= datetime.strptime(date_from, '%Y-%m-%d')
                )
            except ValueError:
                pass
        if date_to:
            try:
                storefront_query = storefront_query.filter(
                    StorefrontOrder.created_at <= datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1)
                )
            except ValueError:
                pass
        storefront_totals = storefront_query.filter(
            StorefrontOrder.status == 'completed'
        ).with_entities(
            db.func.sum(StorefrontOrder.amount),
            db.func.sum(StorefrontOrder.cost),
        ).first()
        total_revenue += float(storefront_totals[0] or 0)
        total_cost += float(storefront_totals[1] or 0)
        if status_filter:
            storefront_query = storefront_query.filter(StorefrontOrder.status == status_filter)
        transaction_keys = query.order_by(None).with_entities(
            Transaction.id.label('order_id'),
            Transaction.created_at.label('created_at'),
            db.literal('transaction').label('order_kind'),
        )
        storefront_keys = storefront_query.order_by(None).with_entities(
            StorefrontOrder.id.label('order_id'),
            StorefrontOrder.created_at.label('created_at'),
            db.literal('storefront').label('order_kind'),
        )
        combined = transaction_keys.union_all(storefront_keys).subquery()
        pagination = db.session.query(combined).order_by(
            combined.c.created_at.desc(), combined.c.order_kind, combined.c.order_id.desc()
        ).paginate(page=request.args.get('page', 1, type=int), per_page=50, error_out=False)
        transaction_ids = [row.order_id for row in pagination.items if row.order_kind == 'transaction']
        storefront_ids = [row.order_id for row in pagination.items if row.order_kind == 'storefront']
        transactions = {tx.id: tx for tx in Transaction.query.filter(Transaction.id.in_(transaction_ids)).all()}
        storefronts = {order.id: order for order in storefront_query.filter(
            StorefrontOrder.id.in_(storefront_ids)
        ).all()}
        orders = list(transactions.values())
        order_rows = [
            (row.order_kind, (transactions if row.order_kind == 'transaction' else storefronts)[row.order_id])
            for row in pagination.items
        ]
    elif type_filter in ('bundle', 'topup'):
        order_rows = [('transaction', tx) for tx in orders]

    if type_filter != 'withdrawal':
        for kind, tx in order_rows:
            placed = tx.created_at.replace(tzinfo=_tz.utc) if tx.created_at and tx.created_at.tzinfo is None else tx.created_at
            updated = tx.updated_at.replace(tzinfo=_tz.utc) if tx.updated_at and tx.updated_at.tzinfo is None else tx.updated_at
            elapsed = (now_utc - placed).total_seconds() if placed else None
            fulfillment = (updated - placed).total_seconds() if tx.status == 'completed' and updated and placed else None
            timing = storefront_timing if kind == 'storefront' else order_timing
            timing[tx.id] = {
                'elapsed': _fmt_duration(elapsed),
                'fulfillment': _fmt_duration(fulfillment),
                'placed': placed.strftime('%d %b %Y %H:%M') if placed else '—',
            }

    if current_user.role == 'admin':
        if not session.get('pmu_admin_token'):
            session['pmu_admin_token'] = secrets.token_urlsafe(32)
        if not session.get('storefront_commerce_admin_token'):
            session['storefront_commerce_admin_token'] = secrets.token_urlsafe(32)

    return render_template('dashboard/admin_orders.html',
        orders=orders, pagination=pagination,
        order_rows=order_rows,
        withdrawals=withdrawals, user_map=user_map,
        total_revenue=total_revenue, total_cost=total_cost,
        type_filter=type_filter, status_filter=status_filter,
        network_filter=network_filter, source_filter=source_filter,
        volume_filter=volume_filter, search=search,
        date_from=date_from, date_to=date_to,
        networks=NETWORKS, bundle_volumes=bundle_volumes,
        order_timing=order_timing, storefront_timing=storefront_timing,
        wallet_balance=_resolve_wallet_balance(),
        delivery_card=delivery_card)


@dashboard_bp.route('/admin/maintenance', methods=['POST'])
@login_required
def toggle_maintenance():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    from app.models import SiteConfig
    current = SiteConfig.get('maintenance', '0')
    new_val = '0' if current == '1' else '1'
    SiteConfig.set('maintenance', new_val)
    db.session.commit()
    status = 'enabled' if new_val == '1' else 'disabled'
    flash(f'🔧 Maintenance mode {status}', 'completed' if new_val == '0' else 'warning')
    return redirect(url_for('dashboard.index'))


@dashboard_bp.route('/admin/seasonal-theme', methods=['POST'])
@login_required
def set_seasonal_theme():
    import hmac
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    token = session.get('seasonal_theme_token', '')
    if not token or not hmac.compare_digest(token, request.form.get('form_token', '')):
        return jsonify({'error': 'The form expired. Reload the page and try again.'}), 403
    from app.services.seasonal import save_settings, validate_settings
    try:
        settings = validate_settings(request.form)
    except ValueError as error:
        return jsonify({'error': str(error)}), 400
    save_settings('dashboard_seasonal_theme', settings)
    db.session.commit()
    flash('Seasonal dashboard theme updated.', 'completed')
    return redirect(url_for('dashboard.index'))


@dashboard_bp.route('/admin/widgets/<widget_name>', methods=['POST'])
@login_required
def toggle_widget(widget_name):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    from app.models import SiteConfig
    key = f'widget_{widget_name}_enabled'
    current = SiteConfig.get(key, '1')
    new_val = '0' if current == '1' else '1'
    SiteConfig.set(key, new_val)
    db.session.commit()
    label = widget_name.replace('_', ' ').title()
    status = 'enabled' if new_val == '1' else 'disabled'
    flash(f'🛠 {label} widget {status}', 'completed')
    return redirect(url_for('dashboard.index'))


@dashboard_bp.route('/admin/users')
@login_required
def admin_users():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from flask import session
    from datetime import datetime
    session['visited_users'] = datetime.utcnow().isoformat()

    search = request.args.get('q', '').strip()
    role_filter = request.args.get('role', '').strip()
    status_filter = request.args.get('status', '').strip()

    query = User.query
    if search:
        query = query.filter(db.or_(
            User.username.ilike(f'%{search}%'),
            User.email.ilike(f'%{search}%')
        ))
    if role_filter:
        query = query.filter(User.role == role_filter)
    if status_filter == 'approved':
        query = query.filter(User.is_approved == True)
    elif status_filter == 'pending':
        query = query.filter(User.is_approved == False)
    elif status_filter == 'inactive':
        query = query.filter(User.is_active == False)

    users = query.order_by(User.created_at.desc()).all()
    return render_template('dashboard/admin_users.html', users=users,
                           wallet_balance=_resolve_wallet_balance(),
                           search=search, role_filter=role_filter, status_filter=status_filter)


@dashboard_bp.route('/admin/toggle-active/<int:user_id>', methods=['POST'])
@login_required
def admin_toggle_active(user_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    user = User.query.get_or_404(user_id)
    if user.role == 'admin':
        flash('Cannot deactivate admin account', 'error')
        return redirect(url_for('dashboard.admin_users'))
    user.is_active = not user.is_active
    db.session.commit()
    status = 'activated' if user.is_active else 'deactivated'
    audit('user_toggle_active', f'user:{user.id}', f'{user.username} {status}')
    db.session.commit()
    flash(f'{user.username} has been {status}', 'completed')
    return redirect(url_for('dashboard.admin_users'))


@dashboard_bp.route('/admin/reset-password/<int:user_id>', methods=['POST'])
@login_required
def admin_reset_password(user_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    user = User.query.get_or_404(user_id)
    if user.role == 'admin':
        flash('Cannot reset admin password', 'error')
        return redirect(url_for('dashboard.admin_users'))
    user.set_password('0000')
    db.session.commit()
    audit('admin_reset_password', f'user:{user.id}', user.username)
    db.session.commit()
    flash(f'{user.username} password reset to 0000', 'completed')
    return redirect(url_for('dashboard.admin_users'))


@dashboard_bp.route('/admin/approve/<int:user_id>', methods=['POST'])
@login_required
def admin_approve(user_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    user = User.query.get_or_404(user_id)
    user.is_approved = True

    # Auto-assign a unique 4-digit USSD code if not already set
    if not user.ussd_code:
        import random
        while True:
            code = str(random.randint(1000, 9999))
            if not User.query.filter_by(ussd_code=code).first():
                user.ussd_code = code
                break

    db.session.commit()
    audit('user_approved', f'user:{user.id}', user.username)
    db.session.commit()

    # Send approval email to the user
    try:
        from app import mail
        from flask_mail import Message
        login_url = os.environ.get('APP_URL', 'https://bestdataofferzone.shop') + '/login'
        mail.send(Message(
            subject='✅ Your Account Has Been Approved — Best Data Offer Zone',
            recipients=[user.email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#16a34a">✅ Account Approved!</h2>
                <p style="color:#334155">Hi <strong>{user.username}</strong>,</p>
                <p style="color:#64748b">Your account on <strong>Best Data Offer Zone</strong> has been approved.
                You can now log in and start buying and selling data bundles.</p>
                <a href="{login_url}"
                   style="display:inline-block;margin-top:16px;background:#2563eb;color:white;
                          padding:12px 28px;border-radius:10px;text-decoration:none;font-weight:700;font-size:15px">
                    Log In Now →
                </a>
                <p style="margin-top:24px;color:#94a3b8;font-size:12px">Best Data Offer Zone</p>
            </div>
            '''
        ))
    except Exception as e:
        print(f'Approval email error: {e}')

    flash(f'{user.username} approved successfully', 'completed')
    return redirect(url_for('dashboard.admin_users'))


@dashboard_bp.route('/admin/delete-user/<int:user_id>', methods=['POST'])
@login_required
def admin_delete_user(user_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    user = User.query.get_or_404(user_id)
    if user.role == 'admin':
        flash('Cannot delete admin account', 'error')
        return redirect(url_for('dashboard.admin_users'))
    username = user.username
    try:
        from app.models import (Earning, WithdrawalRequest, LoginHistory,
                                 Notification, OTPCode, AuditLog, CheckerTransaction)
        from sqlalchemy import text

        uid = user.id

        # Delete all related records before deleting user
        Earning.query.filter_by(user_id=uid).delete()
        Notification.query.filter_by(user_id=uid).delete()
        OTPCode.query.filter_by(user_id=uid).delete()
        LoginHistory.query.filter_by(user_id=uid).delete()
        WithdrawalRequest.query.filter_by(user_id=uid).delete()
        CheckerTransaction.query.filter_by(user_id=uid).delete()

        # Nullify sold_by references in transactions
        Transaction.query.filter_by(sold_by=uid).update({'sold_by': None})

        # Delete earnings linked to this user's transactions
        tx_ids = [t.id for t in Transaction.query.filter_by(user_id=uid).all()]
        if tx_ids:
            Earning.query.filter(Earning.transaction_id.in_(tx_ids)).delete(synchronize_session=False)

        # Delete transactions
        Transaction.query.filter_by(user_id=uid).delete()

        # Detach children (subagents) — set their parent to None
        User.query.filter_by(parent_id=uid).update({'parent_id': None})

        # Delete bundle prices
        BundlePrice.query.filter_by(owner_id=uid).delete()

        # Delete audit logs where this user is the admin actor
        AuditLog.query.filter_by(admin_id=uid).delete()

        db.session.delete(user)
        db.session.commit()
        audit('user_deleted', f'user:{user_id}', username)
        db.session.commit()
        flash(f'{username} has been permanently deleted', 'completed')
    except Exception as e:
        db.session.rollback()
        flash(f'Delete failed: {str(e)}', 'error')
    return redirect(url_for('dashboard.admin_users'))


@dashboard_bp.route('/admin/change-role', methods=['POST'])
@login_required
def admin_change_role():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    user_id = request.form.get('user_id')
    role    = request.form.get('role', '').strip()
    if role not in ('agent', 'subagent'):
        flash('Invalid role', 'error')
        return redirect(url_for('dashboard.admin_users'))
    user = User.query.get(user_id)
    if user and user.role != 'admin':
        old_role = user.role
        user.role = role
        db.session.commit()
        audit('role_change', f'user:{user.id}', f'{user.username}: {old_role} → {role}')
        db.session.commit()
        flash(f'{user.username} is now a {role}', 'completed')
    return redirect(url_for('dashboard.admin_users'))


@dashboard_bp.route('/admin/topup', methods=['POST'])
@login_required
def admin_topup():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    user_id       = request.form.get('user_id')
    amount        = Decimal(request.form.get('amount', '0'))
    action        = request.form.get('action', 'topup')
    wallet_type   = request.form.get('wallet_type', 'topup')  # 'topup' or 'commission'
    wallet        = Wallet.query.filter_by(user_id=user_id).first()
    if wallet and amount > 0:
        label = 'Top-up' if wallet_type == 'topup' else 'Commission'
        if action == 'deduct':
            target_balance = wallet.balance if wallet_type == 'topup' else wallet.commission_balance
            if target_balance < amount:
                flash(f'Cannot deduct more than current {label} balance', 'error')
                return redirect(url_for('dashboard.admin_users'))
            if wallet_type == 'topup':
                wallet.balance -= amount
            else:
                wallet.commission_balance -= amount
            audit('wallet_deduct', f'user:{user_id}', f'GH₵{amount} from {label}')
            flash(f'Deducted GH₵{amount} from {label} balance successfully', 'completed')
        else:
            if wallet_type == 'topup':
                wallet.balance += amount
            else:
                wallet.commission_balance += amount
            audit('wallet_topup', f'user:{user_id}', f'GH₵{amount} to {label}')
            flash(f'Added GH₵{amount} to {label} balance successfully', 'completed')
        db.session.commit()
    return redirect(url_for('dashboard.admin_users'))


@dashboard_bp.route('/orders/sync-status', methods=['POST'])
@login_required
def sync_order_status():
    """Fetch live status from the correct provider for active and on-hold orders."""
    from app.services.provider import get_order_status as provider_get_status
    from app.routes.webhook import _apply_status_update

    tx_id   = request.json.get('tx_id') if request.is_json else None
    updated = []

    def _sync_tx(tx):
        try:
            ref      = tx.datawax_order or tx.reference
            provider = tx.provider or 'elsbee'
            result   = provider_get_status(ref, provider)
            if result.get('status') != 'success':
                return
            raw = (result.get('data') or {}).get('status', '')
            changed = _apply_status_update(tx, raw)
            if changed:
                updated.append({'id': tx.id, 'status': tx.status})
        except Exception as e:
            db.session.rollback()
            print(f'sync_tx error for {tx.reference}: {e}')

    if tx_id:
        tx = Transaction.query.get(tx_id)
        if tx:
            _sync_tx(tx)
    else:
        if current_user.role == 'admin':
            pending = Transaction.query.filter(
                Transaction.status.in_(['pending', 'processing', 'on_hold']),
                Transaction.network != 'TOPUP'
            ).all()
        elif current_user.role == 'agent':
            subagent_ids = [u.id for u in User.query.filter_by(parent_id=current_user.id).all()]
            pending = Transaction.query.filter(
                Transaction.status.in_(['pending', 'processing', 'on_hold']),
                Transaction.network != 'TOPUP',
                db.or_(
                    Transaction.sold_by == current_user.id,
                    Transaction.user_id == current_user.id,
                    Transaction.user_id.in_(subagent_ids)
                )
            ).all()
        else:
            pending = Transaction.query.filter(
                Transaction.status.in_(['pending', 'processing', 'on_hold']),
                Transaction.network != 'TOPUP',
                Transaction.user_id == current_user.id
            ).all()

        for tx in pending:
            try:
                _sync_tx(tx)
            except Exception:
                continue

    return jsonify({'updated': updated})


@dashboard_bp.route('/admin/orders/set-status', methods=['POST'])
@login_required
def admin_set_order_status():
    """Admin: manually override an order's status."""
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    data       = request.get_json(silent=True) or {}
    tx_id      = data.get('tx_id')
    new_status = data.get('status', '').strip().lower()

    valid = {'on_hold', 'pending', 'processing', 'completed', 'failed', 'refunded'}
    if new_status not in valid:
        return jsonify({'error': f'Invalid status. Must be one of: {", ".join(sorted(valid))}'}), 400

    tx = Transaction.query.filter_by(id=tx_id).with_for_update().first()
    if not tx:
        return jsonify({'error': 'Order not found'}), 404
    if tx.price_type == 'pmu':
        return jsonify({'error': 'PMU orders require specialist reconciliation'}), 409
    if (tx.payment_method in ('api', 'wallet') and tx.status in ('pending', 'processing', 'on_hold')
            and tx.retry_count and not tx.datawax_order):
        confirmation = data.get('provider_confirmation', '')
        if (not isinstance(confirmation, str) or not confirmation.strip()
                or len(confirmation.strip()) > 100 or new_status not in ('pending', 'failed')
                or not tx.updated_at or tx.updated_at > datetime.utcnow() - timedelta(minutes=5)):
            return jsonify({'error': 'This retry has an uncertain provider outcome. Reconcile it before changing its status.'}), 409
        confirmation = confirmation.strip()
        if new_status == 'pending':
            tx.datawax_order = confirmation
        db.session.add(AuditLog(admin_id=current_user.id, action='order_retry_reconciled',
                                target=f'tx:{tx.reference}', detail=f'{new_status}: {confirmation}',
                                ip_address=(request.remote_addr or '')[:45]))
    if tx.payment_method == 'api' and tx.wallet_refunded and new_status in ('pending', 'processing', 'completed'):
        return jsonify({'error': 'This API order was refunded. Resolve the payment before changing its delivery status.'}), 409

    old_status = tx.status
    tx.status  = new_status
    if new_status != old_status:
        db.session.add(DeliveryStatusEvent(
            transaction_id=tx.id,
            status=new_status,
            message=f'Administrator updated the order status to {new_status.replace("_", " ")}.',
            source='admin',
        ))

    # On manual completed — credit seller profit if not already done
    if new_status == 'completed':
        try:
            from app.routes.webhook import _credit_seller_profit, _send_delivery_emails
            _credit_seller_profit(tx)
            _send_delivery_emails(tx)
        except Exception as e:
            print(f'Manual complete side-effects error: {e}')

    # On manual failed — refund wallet + send failure email
    if new_status == 'failed' and old_status != 'failed':
        try:
            _refund_failed_order(tx)
        except Exception as e:
            print(f'Manual fail refund error: {e}')

    # On manual refunded — refund wallet without failure email
    if new_status == 'refunded' and old_status != 'refunded' and not tx.wallet_refunded:
        try:
            _refund_order(tx)
        except Exception as e:
            print(f'Manual refund error: {e}')

    db.session.commit()
    audit('manual_status_change',
          target=f'tx:{tx.reference}',
          detail=f'{old_status} → {new_status}')
    db.session.commit()

    return jsonify({'success': True, 'id': tx.id, 'status': new_status, 'old': old_status})


@dashboard_bp.route('/ai/recent-failed-orders', methods=['GET'])
@login_required
def ai_recent_failed_orders():
    """Return the current user's failed orders within the last 24 hours."""
    from datetime import datetime, timezone
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    txs = Transaction.query.filter(
        Transaction.user_id == current_user.id,
        Transaction.status == 'failed',
        Transaction.created_at >= cutoff,
        Transaction.network != 'TOPUP',
    ).order_by(Transaction.created_at.desc()).all()
    return jsonify({
        'orders': [
            {
                'id': tx.id,
                'reference': tx.reference,
                'network': tx.network,
                'volume': tx.volume,
                'recipient': tx.recipient,
                'amount': float(tx.amount or 0),
                'created_at': tx.created_at.isoformat(),
            }
            for tx in txs
        ]
    })


def _retry_wallet_order(tx, cost, audit_action):
    if not tx.wallet_refunded:
        return jsonify({'error': 'The previous wallet payment needs review before retrying. Contact support.'}), 409
    charge = Decimal(str(cost))
    if not charge.is_finite() or charge <= 0:
        return jsonify({'error': 'Bundle price is invalid. Contact support.'}), 400
    wallet = Wallet.query.filter_by(user_id=tx.user_id).with_for_update().first()
    if not wallet:
        return jsonify({'error': 'Order wallet not found. Contact support.'}), 400
    if wallet.balance < charge:
        return jsonify({'error': 'Insufficient wallet balance. Top up before retrying this order.'}), 402

    previous_reference = tx.reference
    reference = f'BDOZ_{secrets.token_hex(8).upper()}'
    wallet.balance -= charge
    tx.amount = charge
    tx.wallet_refunded = False
    tx.reference = reference
    tx.original_reference = tx.original_reference or previous_reference
    tx.retry_count = (tx.retry_count or 0) + 1
    tx.status = 'on_hold'
    tx.datawax_order = None
    tx.provider = data_provider.get_provider_for_network(tx.network)
    db.session.add(DeliveryStatusEvent(
        transaction_id=tx.id, status='on_hold', source='system',
        message='Retry payment reserved; provider submission is being confirmed.',
    ))
    audit(audit_action, target=f'tx:{reference}', detail=f'Wallet retry reserved for user:{tx.user_id}')
    db.session.commit()

    try:
        result = place_order(tx.network, tx.volume, tx.recipient, reference)
    except Exception:
        current_app.logger.exception('Wallet order retry outcome unknown tx_id=%s', tx.id)
        result = {'outcome_unknown': True}

    tx = Transaction.query.filter_by(id=tx.id).populate_existing().with_for_update().first()
    if not tx or tx.reference != reference or tx.status != 'on_hold' or tx.datawax_order:
        db.session.rollback()
        return jsonify({'error': 'The order changed while retrying. Review its current status.'}), 409
    if isinstance(result, dict) and result.get('status') == 1 and result.get('order_id'):
        tx.status = 'pending'
        tx.datawax_order = str(result['order_id'])
        tx.provider = result.get('provider', tx.provider)
        db.session.add(DeliveryStatusEvent(
            transaction_id=tx.id, status='pending', source='provider',
            message='Retry accepted by the provider.',
        ))
        db.session.commit()
        _send_order_confirmation(tx.recipient, tx.network, tx.volume, reference)
        return jsonify({'success': True, 'reference': reference, 'status': 'pending',
                        'message': 'Order retried successfully'})
    if isinstance(result, dict) and result.get('status') == 0 and result.get('outcome_unknown') is False:
        wallet = Wallet.query.filter_by(user_id=tx.user_id).with_for_update().first()
        if not wallet:
            db.session.rollback()
            current_app.logger.error('Cannot restore wallet retry payment tx_id=%s', tx.id)
            return jsonify({'error': 'Provider rejected the retry, but the wallet refund requires support review.'}), 500
        wallet.balance += charge
        tx.wallet_refunded = True
        tx.status = 'failed'
        db.session.add(DeliveryStatusEvent(
            transaction_id=tx.id, status='failed', source='provider',
            message='Provider rejected the retry; the wallet payment was restored.',
        ))
        db.session.commit()
        return jsonify({'error': result.get('message') or 'Provider rejected the order.',
                        'status': 'failed'}), 400
    db.session.rollback()
    return jsonify({'error': 'Provider response is uncertain. Payment is held; contact support before retrying.',
                    'reference': reference, 'status': 'on_hold'}), 502


@dashboard_bp.route('/ai/replace-order', methods=['POST'])
@login_required
def ai_replace_order():
    """Retry a failed order by re-submitting it to the provider."""
    data = request.get_json(silent=True) or {}
    tx_id = data.get('tx_id')
    if not tx_id:
        return jsonify({'error': 'tx_id is required'}), 400

    tx = Transaction.query.filter_by(id=tx_id).with_for_update().first()
    if not tx:
        return jsonify({'error': 'Order not found'}), 404
    if tx.price_type == 'pmu':
        return jsonify({'error': 'PMU orders require manual provider reconciliation before retrying'}), 409
    if tx.status != 'failed':
        return jsonify({'error': 'Only failed orders can be retried'}), 400
    if tx.user_id != current_user.id and current_user.role != 'admin':
        return jsonify({'error': 'You can only retry your own orders'}), 403
    if tx.payment_method == 'api':
        return jsonify({'error': 'Retry API orders from the Orders dashboard'}), 400

    network = tx.network
    volume = tx.volume
    recipient = tx.recipient
    cost = get_cost_for_user(current_user, network, volume)
    if not cost:
        return jsonify({'error': 'Bundle not available. Contact admin.'}), 400
    if tx.payment_method == 'wallet':
        return _retry_wallet_order(tx, cost, 'ai_order_retry')

    previous_reference = tx.reference
    new_reference = f'BDOZ_{secrets.token_hex(8).upper()}'
    tx.status = 'pending'
    tx.reference = new_reference
    tx.retry_count = (tx.retry_count or 0) + 1
    if not tx.original_reference:
        tx.original_reference = previous_reference
    tx.datawax_order = None
    tx.provider = data_provider.get_provider_for_network(tx.network)
    db.session.commit()

    result = place_order(network, volume, recipient, new_reference)
    if result.get('status') == 1:
        tx.status = 'pending'
        tx.datawax_order = str(result.get('order_id', ''))
        tx.provider = result.get('provider', 'elsbee')
        db.session.commit()
        _send_order_confirmation(recipient, network, volume, new_reference)
        return jsonify({'success': True, 'reference': new_reference, 'status': 'pending', 'message': 'Order retried successfully'})
    else:
        tx.status = 'failed'
        db.session.commit()
        return jsonify({'error': result.get('message', 'Provider rejected order')}), 400


@dashboard_bp.route('/admin/orders/retry', methods=['POST'])
@login_required
def admin_retry_order():
    """Retry a failed order by re-submitting it to the provider."""
    if current_user.role not in ('admin', 'agent'):
        return jsonify({'error': 'Unauthorized'}), 403

    data = request.get_json(silent=True) or {}
    tx_id = data.get('tx_id')
    if not tx_id:
        return jsonify({'error': 'tx_id is required'}), 400

    tx = Transaction.query.filter_by(id=tx_id).with_for_update().first()
    if not tx:
        return jsonify({'error': 'Order not found'}), 404
    if tx.price_type == 'pmu':
        return jsonify({'error': 'PMU orders require manual provider reconciliation before retrying'}), 409

    if tx.payment_method == 'api':
        if current_user.role == 'agent':
            child = User.query.filter_by(
                id=tx.user_id, parent_id=current_user.id
            ).first()
            if tx.user_id != current_user.id and not child:
                return jsonify({'error': 'You can only retry your own or your shop agents’ API orders'}), 403
        elif current_user.role != 'admin':
            return jsonify({'error': 'Unauthorized'}), 403

        if tx.network == 'TOPUP':
            return jsonify({'error': 'Only data bundle API orders can be retried'}), 400
        if tx.status not in ('failed', 'refunded'):
            return jsonify({'error': 'Only failed or refunded API orders can be retried'}), 400
        if current_user.role == 'admin' and (tx.wallet_refunded or tx.status == 'refunded'):
            return jsonify({'error': 'Admin retries require the original payment to be retained; refunded orders cannot be retried.'}), 409
        if current_user.role == 'admin' and data.get('provider_confirmed') is not True:
            return jsonify({'error': 'Confirm the provider reported the previous delivery failed before retrying.'}), 400

        from app.services.commission import get_admin_user, get_price
        admin = get_admin_user()
        current_api_price = get_price(admin.id, tx.network, tx.volume, 'api') if admin else None
        wallet = None
        retry_charge = Decimal(str(current_api_price)) if tx.wallet_refunded and current_api_price else None
        if tx.wallet_refunded:
            if retry_charge is None:
                return jsonify({'error': 'Current API price is unavailable for this bundle'}), 400
            wallet = Wallet.query.filter_by(user_id=tx.user_id).with_for_update().first()
            if not wallet:
                return jsonify({'error': 'Order wallet not found'}), 400
            if wallet.balance < retry_charge:
                return jsonify({'error': 'Insufficient wallet balance for retry at the current API price'}), 402

        previous_reference = tx.reference
        retry_reference = f'API_RETRY_{secrets.token_hex(8).upper()}'
        if not tx.original_reference:
            tx.original_reference = previous_reference
        tx.reference = retry_reference
        tx.status = 'pending'
        tx.retry_count = (tx.retry_count or 0) + 1
        tx.datawax_order = None
        tx.provider = None
        if retry_charge is not None:
            wallet.balance -= retry_charge
            tx.amount = retry_charge
            tx.wallet_refunded = False
        db.session.commit()

        try:
            result = place_order(tx.network, tx.volume, tx.recipient, retry_reference)
        except Exception:
            current_app.logger.exception('API order retry outcome unknown tx_id=%s', tx.id)
            return jsonify({
                'error': 'Provider response was unavailable. The order remains pending; refresh its status before retrying again.',
                'status': 'pending',
                'reference': retry_reference,
            }), 502

        tx = Transaction.query.filter_by(id=tx.id).populate_existing().with_for_update().first()
        if not tx or tx.reference != retry_reference or tx.status != 'pending' or tx.datawax_order:
            db.session.rollback()
            return jsonify({'error': 'The order changed while retrying. Review its current status.'}), 409
        if isinstance(result, dict) and result.get('status') == 1 and result.get('order_id'):
            tx.datawax_order = str(result.get('order_id', ''))
            tx.provider = result.get('provider', 'elsbee')
            db.session.commit()
            _send_order_confirmation(tx.recipient, tx.network, tx.volume, retry_reference)
            audit('api_order_retry', target=f'tx:{retry_reference}',
                  detail=f'Retried API order for user:{tx.user_id}')
            db.session.commit()
            return jsonify({
                'success': True,
                'reference': retry_reference,
                'status': 'pending',
                'charged': float(retry_charge or 0),
                'message': 'API order retried successfully',
            })

        if not isinstance(result, dict) or result.get('outcome_unknown') is not False:
            return jsonify({
                'error': 'The provider outcome is uncertain. Check the provider before retrying or refunding.',
                'status': 'pending', 'reference': retry_reference,
            }), 502
        tx.status = 'failed'
        if retry_charge is not None:
            wallet = Wallet.query.filter_by(user_id=tx.user_id).with_for_update().first()
            if not wallet:
                db.session.rollback()
                current_app.logger.error('Cannot restore API retry charge: wallet missing tx_id=%s', tx.id)
                return jsonify({'error': 'Retry rejected but wallet refund requires support review.'}), 500
            wallet.balance += retry_charge
            tx.wallet_refunded = True
        db.session.commit()
        return jsonify({
            'error': result.get('message', 'Provider rejected order'),
            'charged': 0,
            'status': 'failed',
        }), 400

    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    if tx.status != 'failed':
        return jsonify({'error': 'Only failed orders can be retried'}), 400

    network = tx.network
    volume = tx.volume
    recipient = tx.recipient

    previous_reference = tx.reference
    new_reference = f'BDOZ_{secrets.token_hex(8).upper()}'
    tx.status = 'pending'
    tx.reference = new_reference
    tx.retry_count = (tx.retry_count or 0) + 1
    if not tx.original_reference:
        tx.original_reference = previous_reference
    tx.datawax_order = None
    tx.provider = None
    db.session.commit()

    result = place_order(network, volume, recipient, new_reference)
    if result.get('status') == 1:
        tx.status = 'pending'
        tx.datawax_order = str(result.get('order_id', ''))
        tx.provider = result.get('provider', 'elsbee')
        db.session.commit()
        _send_order_confirmation(recipient, network, volume, new_reference)
        audit('admin_retry_order', target=f'tx:{new_reference}', detail=f'Retried failed order for {recipient}')
        db.session.commit()
        return jsonify({'success': True, 'reference': new_reference, 'status': 'pending', 'message': 'Order retried successfully'})
    else:
        tx.status = 'failed'
        db.session.commit()
        return jsonify({'error': result.get('message', 'Provider rejected order')}), 400


@dashboard_bp.route('/ai/refund-order', methods=['POST'])
@login_required
def ai_refund_order():
    """Refund a failed order back to the user's wallet."""
    data = request.get_json(silent=True) or {}
    tx_id = data.get('tx_id')
    if not tx_id:
        return jsonify({'error': 'tx_id is required'}), 400

    tx = Transaction.query.get(tx_id)
    if not tx or tx.user_id != current_user.id:
        return jsonify({'error': 'Order not found'}), 404
    if tx.status != 'failed':
        return jsonify({'error': 'Only failed orders can be refunded'}), 400
    if tx.wallet_refunded:
        return jsonify({'error': 'This order has already been refunded'}), 400

    _refund_order(tx)
    db.session.commit()
    return jsonify({'success': True, 'refunded': float(tx.amount or 0)})


@dashboard_bp.route('/ai/escalate-order', methods=['POST'])
@login_required
def ai_escalate_order():
    """Escalate a failed order to admin for manual review."""
    data = request.get_json(silent=True) or {}
    tx_id = data.get('tx_id')
    reason = (data.get('reason') or 'AI escalation').strip()
    if not tx_id:
        return jsonify({'error': 'tx_id is required'}), 400

    tx = Transaction.query.get(tx_id)
    if not tx or tx.user_id != current_user.id:
        return jsonify({'error': 'Order not found'}), 404
    if tx.status != 'failed':
        return jsonify({'error': 'Only failed orders can be escalated'}), 400

    try:
        from app.routes.support import create_ticket
        ticket = create_ticket(
            user_id=current_user.id,
            subject=f"AI Escalation - Ref {tx.reference}",
            message=f"User requested review for failed order.\nReference: {tx.reference}\nNetwork: {tx.network}\nVolume: {tx.volume}\nRecipient: {tx.recipient}\nReason: {reason}",
            priority='high'
        )
        return jsonify({'success': True, 'ticket_id': ticket.id})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@dashboard_bp.route('/track', methods=['GET', 'POST'])
def track_order():
    result = None
    ref = ''
    orders_by_phone = []
    phone = request.args.get('phone', '').strip()
    delivery_sync_warning = None

    if phone:
        orders_by_phone = Transaction.query.filter(
            Transaction.recipient == phone,
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.desc()).limit(20).all()

    if request.method == 'POST':
        ref = request.form.get('reference', '').strip()
        if ref:
            tx = Transaction.query.filter(
                db.or_(
                    Transaction.reference == ref,
                    Transaction.original_reference == ref,
                )
            ).first()
            if tx:
                # Try to get live status from the correct provider
                if tx.datawax_order:
                    try:
                        from app.services.provider import get_order_status as provider_get_status
                        from app.routes.webhook import _apply_status_update
                        provider = tx.provider or 'elsbee'
                        r = provider_get_status(tx.datawax_order, provider)
                        if r.get('status') == 'success':
                            raw = (r.get('data') or {}).get('status', '')
                            _apply_status_update(tx, raw, source_provider=provider)
                        else:
                            delivery_sync_warning = 'Live provider status is temporarily unavailable; showing the latest recorded update.'
                    except Exception:
                        current_app.logger.exception(
                            'Could not refresh delivery status for public tracker order %s',
                            tx.reference,
                        )
                        delivery_sync_warning = 'Live provider status is temporarily unavailable; showing the latest recorded update.'
                result = tx
                delivery_events = DeliveryStatusEvent.query.filter_by(
                    transaction_id=tx.id
                ).order_by(
                    DeliveryStatusEvent.created_at.asc(),
                    DeliveryStatusEvent.id.asc(),
                ).all()
            else:
                result = 'not_found'
                delivery_events = []
    return render_template('public/track.html', result=result, ref=ref,
                           orders_by_phone=orders_by_phone, phone=phone,
                           delivery_events=delivery_events if ref else [],
                           delivery_sync_warning=delivery_sync_warning)


@dashboard_bp.route('/my-subagents')
@login_required
def my_subagents():
    if current_user.role not in ('admin', 'agent'):
        return redirect(url_for('dashboard.index'))
    subagents = User.query.filter_by(parent_id=current_user.id).order_by(User.created_at.desc()).all()

    # Referral stats per subagent
    from app.models import Earning
    stats = {}
    for s in subagents:
        total_orders = Transaction.query.filter(
            Transaction.user_id == s.id,
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP'
        ).count()
        total_sales = db.session.query(db.func.sum(Transaction.amount)).filter(
            Transaction.user_id == s.id,
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP'
        ).scalar() or 0
        stats[s.id] = {'orders': total_orders, 'sales': float(total_sales)}

    referral_link = f"{request.host_url}register?ref={current_user.username.replace(' ', '-')}"
    return render_template('dashboard/my_subagents.html', subagents=subagents,
                           stats=stats, referral_link=referral_link,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/my-orders')
@login_required
def agent_orders():
    if current_user.role not in ('admin', 'agent', 'subagent'):
        return redirect(url_for('dashboard.index'))
    from flask import session
    from datetime import datetime
    session['visited_orders'] = datetime.utcnow().isoformat()

    is_admin    = current_user.role == 'admin'
    is_subagent = current_user.role == 'subagent'
    # Admins default to their own wallet orders tab
    tab         = 'own' if is_subagent else request.args.get('tab', 'own' if is_admin else 'link').strip()
    status_filter  = request.args.get('status', '').strip()
    network_filter = request.args.get('network', '').strip().upper()
    volume_filter  = request.args.get('volume', '').strip()
    search         = request.args.get('q', '').strip()

    # Build agent/subagent user maps for display
    if is_admin:
        # Admin sees all agents and their subagents
        all_agents    = User.query.filter_by(role='agent').all()
        all_subagents = User.query.filter_by(role='subagent').all()
        agent_ids     = [u.id for u in all_agents]
        subagent_ids  = [u.id for u in all_subagents]
        subagent_map  = {u.id: u.username for u in all_agents + all_subagents}
    else:
        subagent_ids = [u.id for u in User.query.filter_by(parent_id=current_user.id).all()]
        subagent_map = {u.id: u.username for u in User.query.filter_by(parent_id=current_user.id).all()}

    if is_subagent or tab == 'own':
        # Admins share dashboard — use first admin's user_id
        if is_admin:
            first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
            shared_uid = first_admin.id if first_admin else current_user.id
            query = Transaction.query.filter(
                Transaction.user_id == shared_uid,
                Transaction.network != 'TOPUP'
            )
        else:
            query = Transaction.query.filter(
                Transaction.user_id == current_user.id,
                Transaction.network != 'TOPUP'
            )
    elif tab == 'subagent':
        if not subagent_ids:
            # No subagents — return empty result
            query = Transaction.query.filter(Transaction.id == -1)
        else:
            query = Transaction.query.filter(
                Transaction.user_id.in_(subagent_ids),
                Transaction.network != 'TOPUP'
            )
    else:
        # link tab — purchase link orders
        if is_admin:
            query = Transaction.query.filter(
                Transaction.payment_method == 'paystack',
                Transaction.network != 'TOPUP'
            )
        else:
            query = Transaction.query.filter(
                Transaction.sold_by == current_user.id,
                Transaction.network != 'TOPUP'
            )

    if status_filter:
        query = query.filter(Transaction.status == status_filter)
    if network_filter:
        query = query.filter(Transaction.network == network_filter)
    if volume_filter:
        query = query.filter(Transaction.volume == volume_filter)
    if search:
        query = query.filter(db.or_(
            Transaction.reference.ilike(f'%{search}%'),
            Transaction.recipient.ilike(f'%{search}%'),
        ))

    orders = query.order_by(Transaction.created_at.desc()).all()

    total_revenue = sum(float(o.amount) for o in orders if o.status == 'completed')
    total_cost    = sum(float(o.cost or 0) for o in orders if o.status == 'completed')
    total_profit  = total_revenue - total_cost

    # Distinct volumes for filter dropdown
    vol_q = db.session.query(Transaction.volume).filter(Transaction.network != 'TOPUP')
    if is_subagent or tab == 'own':
        if is_admin:
            first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
            shared_uid = first_admin.id if first_admin else current_user.id
            vol_q = vol_q.filter(Transaction.user_id == shared_uid)
        else:
            vol_q = vol_q.filter(Transaction.user_id == current_user.id)
    elif tab == 'subagent':
        vol_q = vol_q.filter(Transaction.user_id.in_(subagent_ids)) if subagent_ids else vol_q.filter(Transaction.id == -1)
    elif is_admin:
        vol_q = vol_q.filter(Transaction.payment_method == 'paystack')
    else:
        vol_q = vol_q.filter(Transaction.sold_by == current_user.id)
    bundle_volumes = [r[0] for r in vol_q.distinct().order_by(Transaction.volume).all() if r[0]]

    delivery_card = None
    tx0 = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'processing'
    ).order_by(Transaction.created_at.asc()).first()
    if not tx0:
        tx0 = Transaction.query.filter(
            Transaction.network == 'MTN',
            Transaction.status == 'completed'
        ).order_by(Transaction.created_at.desc()).first()
    newest_processing = Transaction.query.filter(
        Transaction.network == 'MTN',
        Transaction.status == 'processing'
    ).order_by(Transaction.created_at.desc()).first()
    if tx0:
        now = datetime.utcnow()
        placed = tx0.created_at
        age_sec = (now - placed).total_seconds() if placed else None

        def _fmt(seconds):
            if not seconds or seconds < 0:
                return '—'
            m, s = divmod(int(seconds), 60)
            h, m = divmod(m, 60)
            if h:
                return f'{h}h {m}m'
            if m:
                return f'{m}m {s}s'
            return f'{s}s'

        est_txt = '4+ hours'
        if tx0.status == 'completed' and placed and tx0.updated_at:
            completion_secs = int((tx0.updated_at - placed).total_seconds())
            m, s = divmod(completion_secs, 60)
            h, m = divmod(m, 60)
            est_txt = f'{h}h {m}m' if h else f'{m}m {s}s'
        else:
            recent = Transaction.query.filter(
                Transaction.network == tx0.network,
                Transaction.status == 'completed',
                Transaction.network != 'TOPUP'
            ).order_by(Transaction.created_at.desc()).limit(3).all()
            vals = []
            for r in recent:
                if r.updated_at and r.created_at:
                    vals.append(int((r.updated_at - r.created_at).total_seconds()))
            if vals:
                vals.sort()
                m, s = divmod(vals[len(vals) // 2], 60)
                h, m = divmod(m, 60)
                est_txt = f'{h}h {m}m' if h else f'{m}m {s}s'

        validation = ''
        if tx0.status in ('pending', 'processing'):
            validation = f'There may be a validation issue on the {tx0.network} portal.'

        last_delivered = Transaction.query.filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.desc()).first()

        checking_tx = tx0
        delivery_card = {
            'status': tx0.status,
            'label': 'In Progress' if tx0.status in ('pending', 'processing') else ('Completed' if tx0.status == 'completed' else tx0.status),
            'estimated': est_txt,
            'validation': validation,
            'current_wait': '',
            'last_delivered_ref': last_delivered.reference if last_delivered else '—',
            'last_delivered_placed': last_delivered.created_at.strftime('%b %d, %I:%M %p') if last_delivered else '—',
            'last_delivered_at': last_delivered.updated_at.strftime('%b %d, %I:%M %p') if last_delivered else '—',
            'checking_ref': checking_tx.reference if checking_tx else '—',
            'checking_placed': checking_tx.created_at.strftime('%I:%M %p') if checking_tx else '—',
            'last_checked': now.strftime('%I:%M:%S %p'),
        }
        if last_delivered:
            dur = last_delivered.updated_at - last_delivered.created_at
            secs = int(dur.total_seconds()) if dur else 0
            m, s = divmod(secs, 60)
            h, m = divmod(m, 60)
            delivery_card['current_wait'] = f'last batch delivered in {h}h {m}m' if h else f'last batch delivered in {m}m {s}s'

            since_delivered = (now - last_delivered.updated_at).total_seconds()
            if since_delivered < 15 * 60:
                delivery_card['delivery_msg'] = 'Deliveries are blazing, your order should be delivered in a minutes'
            elif since_delivered < 60 * 60:
                delivery_card['delivery_msg'] = 'Deliveries are blazing, your order should be delivered in an hour'
            elif since_delivered < 4 * 60 * 60:
                delivery_card['delivery_msg'] = 'Yello is delivering steadily, your order should be delivered within 2-4 hours'
            else:
                delivery_card['delivery_msg'] = validation or 'There may be a validation issue on the portal.'
        else:
            delivery_card['delivery_msg'] = validation or 'There may be a validation issue on the portal.'

    return render_template('dashboard/agent_orders.html',
        orders=orders, subagent_map=subagent_map,
        total_revenue=total_revenue, total_cost=total_cost, total_profit=total_profit,
        tab=tab, status_filter=status_filter,
        network_filter=network_filter, volume_filter=volume_filter,
        search=search, networks=NETWORKS, bundle_volumes=bundle_volumes,
        wallet_balance=_resolve_wallet_balance(),
        delivery_card=delivery_card)


@dashboard_bp.route('/my-subagents/<int:user_id>/orders')
@login_required
def subagent_orders(user_id):
    if current_user.role not in ('admin', 'agent'):
        return redirect(url_for('dashboard.index'))
    subagent = User.query.filter_by(id=user_id, parent_id=current_user.id).first_or_404()
    orders = subagent.transactions.filter(
        Transaction.network != 'TOPUP'
    ).order_by(Transaction.created_at.desc()).all()
    return render_template('dashboard/subagent_orders.html', subagent=subagent, orders=orders,
                           wallet_balance=_resolve_wallet_balance())


# ── Bulk Order ────────────────────────────────────────────────────────────────
@dashboard_bp.route('/bulk-order', methods=['GET', 'POST'])
@login_required
def bulk_order():
    bundles = get_my_bundles(current_user, 'customer')
    disabled_networks = {net: _is_network_disabled(net) for net in ['MTN', 'AT', 'TEL']}
    if request.method == 'POST':
        network = request.form.get('network', '').upper()
        volume  = request.form.get('volume', '').strip()
        numbers_raw = request.form.get('numbers', '')
        numbers = [n.strip() for n in numbers_raw.replace(',', '\n').splitlines() if n.strip()]

        if not network or not volume or not numbers:
            flash('Please fill in all fields', 'error')
            return redirect(url_for('dashboard.bulk_order'))

        cost_each = get_cost_for_user(current_user, network, volume)
        if not cost_each:
            flash('Bundle not available. Contact admin.', 'error')
            return redirect(url_for('dashboard.bulk_order'))

        total_cost = cost_each * len(numbers)
        wallet = Wallet.query.filter_by(user_id=_admin_wallet_uid()).with_for_update().first()
        if not wallet:
            flash('Wallet not found. Contact support before placing a bulk order.', 'error')
            return redirect(url_for('dashboard.bulk_order'))
        if wallet.balance < total_cost:
            flash(f'Insufficient balance. Need GH₵{total_cost:.2f}, have GH₵{wallet.balance:.2f}', 'error')
            return redirect(url_for('dashboard.bulk_order'))

        results = []
        for recipient in numbers:
            mismatch = _network_mismatch_error(network, recipient)
            if mismatch:
                results.append({'recipient': recipient, 'status': 'failed', 'msg': f'Wrong network: {recipient} is not a {network} number'})
                continue
            wallet.balance -= cost_each
            reference = f'BULK_{secrets.token_hex(7).upper()}'
            tx = Transaction(
                user_id=_admin_wallet_uid(), reference=reference,
                network=network, volume=volume, recipient=recipient,
                amount=cost_each, cost=cost_each, profit=Decimal('0'),
                status='pending', payment_method='wallet', price_type='direct'
            )
            db.session.add(tx)
            db.session.flush()
            result = place_order(network, volume, recipient, reference)
            if result.get('status') == 1:
                tx.status = 'pending'
                tx.datawax_order = str(result.get('order_id', ''))
                distribute_commissions(tx, current_user)
                results.append({'recipient': recipient, 'status': 'pending', 'ref': reference})
            else:
                tx.status = 'failed'
                wallet.balance += cost_each
                if result.get('outcome_unknown') is False:
                    tx.wallet_refunded = True
                results.append({'recipient': recipient, 'status': 'failed', 'msg': result.get('message', '')})
        db.session.commit()
        success_count = sum(1 for r in results if r['status'] == 'pending')
        flash(f'Bulk order done: {success_count}/{len(numbers)} successful', 'completed' if success_count else 'error')
        return render_template('dashboard/bulk_order.html', results=results, done=True,
                               wallet_balance=_resolve_wallet_balance(),
                               bundles=bundles, disabled_networks=disabled_networks)

    return render_template('dashboard/bulk_order.html', results=None, done=False,
                           wallet_balance=_resolve_wallet_balance(),
                           bundles=bundles, disabled_networks=disabled_networks)


# ── CSV Export ────────────────────────────────────────────────────────────────
@dashboard_bp.route('/export/transactions')
@login_required
def export_transactions():
    date_from = request.args.get('from', '')
    date_to   = request.args.get('to', '')

    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        shared_uid = first_admin.id if first_admin else current_user.id
        query = Transaction.query.filter(Transaction.user_id == shared_uid, Transaction.network != 'TOPUP')
    else:
        query = current_user.transactions.filter(Transaction.network != 'TOPUP')
    if date_from:
        try:
            query = query.filter(Transaction.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        except ValueError:
            pass
    if date_to:
        try:
            query = query.filter(Transaction.created_at <= datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            pass

    txs = query.order_by(Transaction.created_at.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Reference', 'Network', 'Volume', 'Recipient', 'Amount', 'Cost', 'Status', 'Method', 'Date'])
    for tx in txs:
        writer.writerow([
            tx.reference, tx.network, tx.volume, tx.recipient,
            float(tx.amount), float(tx.cost or 0),
            tx.status, tx.payment_method,
            tx.created_at.strftime('%Y-%m-%d %H:%M:%S')
        ])

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=transactions_{datetime.utcnow().strftime("%Y%m%d")}.csv'}
    )


@dashboard_bp.route('/admin/export/orders')
@login_required
def admin_export_orders():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    date_from = request.args.get('from', '')
    date_to   = request.args.get('to', '')
    query = Transaction.query.filter(Transaction.network != 'TOPUP')
    if date_from:
        try:
            query = query.filter(Transaction.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        except ValueError:
            pass
    if date_to:
        try:
            query = query.filter(Transaction.created_at <= datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            pass

    txs = query.order_by(Transaction.created_at.desc()).all()
    user_map = {u.id: u.username for u in User.query.all()}

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Reference', 'User', 'Network', 'Volume', 'Recipient', 'Amount', 'Cost', 'Profit', 'Status', 'Method', 'Date'])
    for tx in txs:
        writer.writerow([
            tx.reference, user_map.get(tx.user_id, ''),
            tx.network, tx.volume, tx.recipient,
            float(tx.amount), float(tx.cost or 0), float(tx.profit or 0),
            tx.status, tx.payment_method,
            tx.created_at.strftime('%Y-%m-%d %H:%M:%S')
        ])

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=all_orders_{datetime.utcnow().strftime("%Y%m%d")}.csv'}
    )


# ── Earnings Chart Data ───────────────────────────────────────────────────────
@dashboard_bp.route('/api/earnings-chart')
@login_required
def earnings_chart_data():
    days = int(request.args.get('days', 7))
    days = min(days, 90)
    since = datetime.utcnow() - timedelta(days=days)

    rows = db.session.query(
        db.func.date(Earning.created_at).label('day'),
        db.func.sum(Earning.amount).label('total')
    ).filter(
        Earning.user_id == current_user.id,
        Earning.created_at >= since
    ).group_by(db.func.date(Earning.created_at)).order_by('day').all()

    # Fill in missing days with 0
    data = {str(r.day): float(r.total) for r in rows}
    labels, values = [], []
    for i in range(days):
        day = (datetime.utcnow() - timedelta(days=days - 1 - i)).strftime('%Y-%m-%d')
        labels.append(day)
        values.append(data.get(day, 0))

    return jsonify({'labels': labels, 'values': values})


# ── Audit Log ─────────────────────────────────────────────────────────────────
@dashboard_bp.route('/admin/audit-log')
@login_required
def admin_audit_log():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import AuditLog
    logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(200).all()
    admin_map = {u.id: u.username for u in User.query.filter_by(role='admin').all()}
    return render_template('dashboard/admin_audit_log.html', logs=logs, admin_map=admin_map,
                           wallet_balance=_resolve_wallet_balance())


# ── Login History (profile) ───────────────────────────────────────────────────
@dashboard_bp.route('/profile/login-history')
@login_required
def login_history():
    from app.models import LoginHistory
    history = LoginHistory.query.filter_by(user_id=current_user.id)\
        .order_by(LoginHistory.created_at.desc()).limit(20).all()
    return jsonify([{
        'ip': h.ip_address,
        'agent': h.user_agent,
        'date': h.created_at.strftime('%d %b %Y %H:%M')
    } for h in history])


# ── Pending Order Auto-Retry ──────────────────────────────────────────────────
@dashboard_bp.route('/admin/retry-pending', methods=['POST'])
@login_required
def retry_pending_orders():
    """Admin: retry orders stuck in pending/processing for more than 5 minutes."""
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    from app.routes.webhook import map_elsbee_status, _send_delivery_emails

    cutoff = datetime.utcnow() - timedelta(minutes=5)
    stuck = Transaction.query.filter(
        Transaction.status.in_(['pending', 'processing']),
        Transaction.network != 'TOPUP',
        db.or_(Transaction.price_type.is_(None), Transaction.price_type != 'pmu'),
        Transaction.created_at <= cutoff
    ).all()

    retried, recovered, failed_again = 0, 0, 0
    for tx in stuck:
        # First try to sync live status from provider
        if tx.datawax_order:
            try:
                r = data_provider.get_order_status(tx.datawax_order, tx.provider or 'elsbee')
                live = map_elsbee_status((r.get('data') or {}).get('status', ''))
                if live == 'completed':
                    tx.status = 'completed'
                    recovered += 1
                    try:
                        _send_delivery_emails(tx)
                    except Exception:
                        pass
                    continue
                elif live == 'failed':
                    _refund_failed_order(tx)
                    tx.status = 'failed'
                    failed_again += 1
                    continue
                elif live in ('pending', 'processing'):
                    # Still in flight — leave it, don't re-place
                    continue
            except Exception:
                pass

        # Re-place the order
        result = place_order(tx.network, tx.volume, tx.recipient, tx.reference)
        retried += 1
        if result.get('status') == 1:
            tx.status = 'pending'
            tx.datawax_order = str(result.get('order_id', tx.datawax_order or ''))
            tx.provider = result.get('provider', tx.provider or 'elsbee')
            recovered += 1
        else:
            _refund_failed_order(tx)
            tx.status = 'failed'
            failed_again += 1

    db.session.commit()
    audit('retry_pending_orders', detail=f'stuck={len(stuck)}, recovered={recovered}, failed={failed_again}')
    db.session.commit()
    return jsonify({'stuck': len(stuck), 'retried': retried, 'recovered': recovered, 'failed': failed_again})


# ── 2FA Toggle ────────────────────────────────────────────────────────────────
@dashboard_bp.route('/profile/toggle-2fa', methods=['POST'])
@login_required
def toggle_2fa():
    current_user.two_fa_enabled = not current_user.two_fa_enabled
    db.session.commit()
    status = 'enabled' if current_user.two_fa_enabled else 'disabled'
    flash(f'Two-factor authentication {status}', 'completed')
    return redirect(url_for('dashboard.profile'))


# ── Admin Revenue Analytics API ───────────────────────────────────────────────
@dashboard_bp.route('/admin/analytics/chart')
@login_required
def analytics_chart_data():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    days = min(int(request.args.get('days', 30)), 90)
    since = datetime.utcnow() - timedelta(days=days)
    rows = db.session.query(
        db.func.date(Transaction.created_at).label('day'),
        db.func.sum(Transaction.amount).label('rev'),
        db.func.sum(Transaction.cost).label('cost')
    ).filter(
        Transaction.status == 'completed',
        Transaction.network != 'TOPUP',
        Transaction.created_at >= since
    ).group_by(db.func.date(Transaction.created_at)).order_by('day').all()

    data = {str(r.day): {'rev': float(r.rev or 0), 'cost': float(r.cost or 0)} for r in rows}
    labels, revenues, costs = [], [], []
    for i in range(days):
        day = (datetime.utcnow() - timedelta(days=days - 1 - i)).strftime('%Y-%m-%d')
        labels.append(day)
        revenues.append(data.get(day, {}).get('rev', 0))
        costs.append(data.get(day, {}).get('cost', 0))
    return jsonify({'labels': labels, 'revenues': revenues, 'costs': costs})


# ── Beneficiary Management ───────────────────────────────────────────────────
@dashboard_bp.route('/beneficiaries')
@login_required
def beneficiaries():
    """List saved beneficiaries for current user."""
    beneficiaries = Beneficiary.query.filter_by(user_id=current_user.id).order_by(Beneficiary.is_favorite.desc(), Beneficiary.name).all()
    return render_template('dashboard/beneficiaries.html', 
                           beneficiaries=beneficiaries,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/beneficiaries/add', methods=['GET', 'POST'])
@login_required
def add_beneficiary():
    """Add a new beneficiary."""
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        phone = request.form.get('phone', '').strip()
        network = request.form.get('network', '').strip().upper() or None
        is_favorite = request.form.get('is_favorite') == 'on'
        
        if not name or not phone:
            flash('Name and phone number are required', 'error')
            return redirect(url_for('dashboard.add_beneficiary'))
        
        # Check if beneficiary already exists for this user
        existing = Beneficiary.query.filter_by(user_id=current_user.id, phone=phone).first()
        if existing:
            flash('This beneficiary already exists', 'error')
            return redirect(url_for('dashboard.add_beneficiary'))
        
        beneficiary = Beneficiary(
            user_id=current_user.id,
            name=name,
            phone=phone,
            network=network,
            is_favorite=is_favorite
        )
        db.session.add(beneficiary)
        db.session.commit()
        flash('✅ Beneficiary added successfully', 'completed')
        return redirect(url_for('dashboard.beneficiaries'))
    
    return render_template('dashboard/add_edit_beneficiary.html', 
                           beneficiary=None,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/beneficiaries/<int:beneficiary_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_beneficiary(beneficiary_id):
    """Edit an existing beneficiary."""
    beneficiary = Beneficiary.query.filter_by(id=beneficiary_id, user_id=current_user.id).first_or_404()
    
    if request.method == 'POST':
        beneficiary.name = request.form.get('name', '').strip()
        beneficiary.phone = request.form.get('phone', '').strip()
        beneficiary.network = request.form.get('network', '').strip().upper() or None
        beneficiary.is_favorite = request.form.get('is_favorite') == 'on'
        
        if not beneficiary.name or not beneficiary.phone:
            flash('Name and phone number are required', 'error')
            return redirect(url_for('dashboard.edit_beneficiary', beneficiary_id=beneficiary_id))
        
        # Check if another beneficiary with same phone exists (excluding current)
        existing = Beneficiary.query.filter(
            Beneficiary.user_id == current_user.id,
            Beneficiary.phone == beneficiary.phone,
            Beneficiary.id != beneficiary_id
        ).first()
        if existing:
            flash('A beneficiary with this phone number already exists', 'error')
            return redirect(url_for('dashboard.edit_beneficiary', beneficiary_id=beneficiary_id))
        
        db.session.commit()
        flash('✅ Beneficiary updated successfully', 'completed')
        return redirect(url_for('dashboard.beneficiaries'))
    
    return render_template('dashboard/add_edit_beneficiary.html', 
                           beneficiary=beneficiary,
                           wallet_balance=_resolve_wallet_balance())


@dashboard_bp.route('/beneficiaries/<int:beneficiary_id>/toggle-favorite', methods=['POST'])
@login_required
def toggle_beneficiary_favorite(beneficiary_id):
    """Toggle favorite status of a beneficiary."""
    beneficiary = Beneficiary.query.filter_by(id=beneficiary_id, user_id=current_user.id).first_or_404()
    beneficiary.is_favorite = not beneficiary.is_favorite
    db.session.commit()
    return redirect(url_for('dashboard.beneficiaries'))


@dashboard_bp.route('/beneficiaries/<int:beneficiary_id>/delete', methods=['POST'])
@login_required
def delete_beneficiary(beneficiary_id):
    """Delete a beneficiary."""
    beneficiary = Beneficiary.query.filter_by(id=beneficiary_id, user_id=current_user.id).first_or_404()
    db.session.delete(beneficiary)
    db.session.commit()
    flash('✅ Beneficiary deleted successfully', 'completed')
    return redirect(url_for('dashboard.beneficiaries'))


# ── Clear All Prices ──────────────────────────────────────────────────────────
@dashboard_bp.route('/prices/clear-all', methods=['POST'])
@login_required
def clear_all_prices():
    """Admin: delete ALL saved prices to start fresh."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.my_prices'))
    first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
    owner_id = first_admin.id if first_admin else current_user.id
    deleted = BundlePrice.query.filter_by(owner_id=owner_id).delete()
    db.session.commit()
    audit('clear_all_prices', detail=f'Deleted {deleted} prices')
    db.session.commit()
    flash(f'✅ Cleared {deleted} prices. Now sync from ElsBee to reload.', 'completed')
    return redirect(url_for('dashboard.my_prices'))


# ── Broadcast Email ───────────────────────────────────────────────────────────
_broadcast_results = {}


def _send_broadcast_email(subject, body, users, target, admin_id):
    """Send broadcast emails in a background thread to avoid request timeout."""
    from app import mail, db, create_app
    from flask_mail import Message
    from datetime import datetime

    app = create_app()
    with app.app_context():
        sent = 0
        failed = 0
        for user in users:
            try:
                mail.send(Message(
                    subject=subject,
                    recipients=[user.email],
                    html=f'''
                    <div style="font-family:sans-serif;max-width:560px;margin:auto;padding:24px">
                        <div style="background:#2563eb;padding:20px 24px;border-radius:12px 12px 0 0">
                            <h2 style="color:white;margin:0;font-size:18px">Best Data Offer Zone</h2>
                        </div>
                        <div style="background:#ffffff;padding:24px;border:1px solid #e2e8f0;border-top:none;border-radius:0 0 12px 12px">
                            <p style="color:#1e293b;font-size:15px;line-height:1.6;white-space:pre-line">{body}</p>
                            <hr style="border:none;border-top:1px solid #e2e8f0;margin:20px 0">
                            <p style="color:#94a3b8;font-size:12px">
                                This message was sent to you as a registered {user.role} on Best Data Offer Zone.<br>
                                <a href="https://bestdataofferzone.shop" style="color:#2563eb">bestdataofferzone.shop</a>
                            </p>
                        </div>
                    </div>'''
                ))
                sent += 1
            except Exception as e:
                print(f'Broadcast email failed for {user.email}: {e}')
                failed += 1

        try:
            from app.models import AuditLog
            db.session.add(AuditLog(
                user_id=admin_id,
                action='broadcast_email',
                detail=f'Subject: {subject[:80]} | Sent: {sent} | Failed: {failed} | Target: {target}',
                created_at=datetime.utcnow()
            ))
            db.session.commit()
        except Exception as e:
            print(f'Failed to log audit for broadcast: {e}')
            try:
                db.session.rollback()
            except Exception:
                pass

        _broadcast_results[admin_id] = {
            'sent': sent,
            'failed': failed,
            'total': len(users),
            'target': target,
            'subject': subject,
        }


@dashboard_bp.route('/admin/broadcast', methods=['GET', 'POST'])
@login_required
def admin_broadcast():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    agent_count    = User.query.filter_by(role='agent', is_active=True, is_approved=True).count()
    subagent_count = User.query.filter_by(role='subagent', is_active=True, is_approved=True).count()
    preview_users = []
    preview_target = ''
    dry_run = request.form.get('dry_run') == '1'

    if request.method == 'POST':
        subject   = request.form.get('subject', '').strip()
        body      = request.form.get('body', '').strip()
        target    = request.form.get('target', 'all')

        if not subject or not body:
            flash('Subject and message are required', 'error')
            return redirect(url_for('dashboard.admin_broadcast'))

        if not os.environ.get('MAIL_USERNAME') or not os.environ.get('MAIL_PASSWORD'):
            flash('❌ Email is not configured on this server. Set MAIL_USERNAME and MAIL_PASSWORD.', 'error')
            return redirect(url_for('dashboard.admin_broadcast'))

        if target == 'agent':
            users = User.query.filter_by(role='agent', is_active=True, is_approved=True).all()
        elif target == 'subagent':
            users = User.query.filter_by(role='subagent', is_active=True, is_approved=True).all()
        else:
            users = User.query.filter(
                User.role.in_(['agent', 'subagent']),
                User.is_active == True,
                User.is_approved == True
            ).all()

        if not users:
            flash('No users found for the selected group', 'error')
            return redirect(url_for('dashboard.admin_broadcast'))

        preview_users = [{'username': u.username, 'email': u.email, 'role': u.role} for u in users]
        preview_target = target

        if dry_run:
            flash(f'🔍 Dry run: {len(users)} user(s) would receive this email. Target: {target}. No emails sent.', 'completed')
            return render_template('dashboard/admin_broadcast.html',
                                   agent_count=agent_count, subagent_count=subagent_count,
                                   wallet_balance=_resolve_wallet_balance(),
                                   preview_users=preview_users, preview_target=preview_target,
                                   preview_subject=subject, preview_body=body)

        import threading
        user_count = len(users)
        admin_id = current_user.id
        t = threading.Thread(
            target=_send_broadcast_email,
            args=(subject, body, users, target, admin_id),
            daemon=True
        )
        t.start()
        flash('✅ Email broadcast started. Results will appear below after completion.', 'completed')
        return redirect(url_for('dashboard.admin_broadcast'))

    return render_template('dashboard/admin_broadcast.html',
        agent_count=agent_count, subagent_count=subagent_count,
        wallet_balance=_resolve_wallet_balance(),
        broadcast_result=_broadcast_results.pop(current_user.id, None))


# ── Broadcast SMS ─────────────────────────────────────────────────────────────
def _data_customer_numbers():
    from app.models import MomoReminderOrder, StorefrontOrder
    from app.services.paystack import normalize_local_phone

    inspector = db.inspect(db.session.connection())
    for table in ('storefront_orders', 'momo_reminder_orders'):
        if not inspector.has_table(table):
            raise RuntimeError(f'The {table} table is missing; complete the database repair first.')

    queries = (
        db.session.query(Transaction.recipient).filter(Transaction.network.in_(NETWORKS)).distinct(),
        db.session.query(StorefrontOrder.recipient).filter(StorefrontOrder.network.in_(NETWORKS)).distinct(),
        db.session.query(MomoReminderOrder.payer_phone)
        .join(Transaction, MomoReminderOrder.transaction_id == Transaction.id)
        .filter(Transaction.network.in_(NETWORKS)).distinct(),
        db.session.query(MomoReminderOrder.payer_phone)
        .join(StorefrontOrder, MomoReminderOrder.storefront_order_id == StorefrontOrder.id)
        .filter(StorefrontOrder.network.in_(NETWORKS)).distinct(),
    )
    numbers = set()
    invalid = set()
    for query in queries:
        for (raw,) in query.yield_per(1000):
            raw = str(raw or '').strip()
            normalized = normalize_local_phone(raw)
            if _re.fullmatch(r'\+?[\d ()-]+', raw) and _re.fullmatch(r'0\d{9}', normalized):
                numbers.add(normalized)
            elif raw:
                invalid.add(raw)
    return numbers, len(invalid)


@dashboard_bp.route('/admin/export/data-customer-contacts')
@login_required
def admin_export_data_customer_contacts():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    from openpyxl import Workbook
    from sqlalchemy.exc import SQLAlchemyError

    try:
        numbers, _ = _data_customer_numbers()
    except (RuntimeError, SQLAlchemyError):
        current_app.logger.exception('Could not load data customer contacts for export')
        flash('Could not load customer numbers. Check the database repair and application logs.', 'error')
        return redirect(url_for('dashboard.admin_broadcast_sms'))

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'SampleSheet'
    sheet.append(['Name', 'Email', 'Mobile', 'Date', 'Custom1', 'Custom2'])
    for phone in sorted(numbers):
        sheet.append(['', '', '233' + phone[1:], '', '', ''])
        sheet.cell(row=sheet.max_row, column=3).number_format = '@'
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    response = send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='data_customer_contacts.xlsx',
    )
    response.headers['Cache-Control'] = 'no-store'
    return response


@dashboard_bp.route('/admin/broadcast-sms', methods=['GET', 'POST'])
@login_required
def admin_broadcast_sms():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    from app.models import SmsBroadcast, SmsBroadcastRecipient
    from app.services.sms_broadcast import sms_broadcast_tables_available
    from sqlalchemy.exc import SQLAlchemyError

    agent_count    = User.query.filter_by(role='agent', is_active=True, is_approved=True).count()
    subagent_count = User.query.filter_by(role='subagent', is_active=True, is_approved=True).count()
    queue_available = sms_broadcast_tables_available()
    preview_users = []
    preview_target = ''
    dry_run = request.form.get('dry_run') == '1'

    if request.method == 'POST':
        message = request.form.get('message', '').strip()
        target  = request.form.get('target', 'all')
        provider = request.form.get('provider', 'arkesel').strip().lower()
        extra_numbers_raw = request.form.get('extra_numbers', '')
        extra_numbers = [n.strip() for n in extra_numbers_raw.replace(',', '\n').split('\n') if n.strip()]

        if provider not in ('arkesel', 'wigal', 'mnotify') or target not in ('all', 'agent', 'subagent', 'data_customers'):
            flash('Choose a valid recipient group and SMS provider.', 'error')
            return redirect(url_for('dashboard.admin_broadcast_sms'))

        if not message:
            flash('Message is required', 'error')
            return redirect(url_for('dashboard.admin_broadcast_sms'))

        invalid_count = 0
        if target == 'data_customers':
            from app.services.paystack import normalize_local_phone
            try:
                customer_numbers, invalid_count = _data_customer_numbers()
            except (RuntimeError, SQLAlchemyError):
                current_app.logger.exception('Could not load data customer SMS recipients')
                flash('Could not load customer numbers. Check the database repair and application logs.', 'error')
                return redirect(url_for('dashboard.admin_broadcast_sms'))
            for number in extra_numbers:
                normalized = normalize_local_phone(number)
                if not _re.fullmatch(r'\+?[\d ()-]+', number) or not _re.fullmatch(r'0\d{9}', normalized):
                    flash('Enter valid Ghanaian phone numbers in Additional Numbers.', 'error')
                    return redirect(url_for('dashboard.admin_broadcast_sms'))
                customer_numbers.add(normalized)
            recipient_phones = sorted(customer_numbers)
            preview_users = [
                {'username': '-', 'phone': phone, 'role': 'data customer'}
                for phone in recipient_phones[:100]
            ]
        elif target == 'agent':
            users = User.query.filter(
                User.role == 'agent',
                User.is_active == True,
                User.is_approved == True,
                User.phone != None,
                User.phone != ''
            ).all()
        elif target == 'subagent':
            users = User.query.filter(
                User.role == 'subagent',
                User.is_active == True,
                User.is_approved == True,
                User.phone != None,
                User.phone != ''
            ).all()
        else:
            users = User.query.filter(
                User.role.in_(['agent', 'subagent']),
                User.is_active == True,
                User.is_approved == True,
                User.phone != None,
                User.phone != ''
            ).all()

        if target != 'data_customers':
            if not users:
                flash('No users with phone numbers found for the selected group', 'error')
                return redirect(url_for('dashboard.admin_broadcast_sms'))
            preview_users = [{'username': u.username, 'phone': u.phone, 'role': u.role} for u in users]
            recipient_phones = [u.phone for u in users] + extra_numbers

        if not recipient_phones:
            flash('No valid phone numbers found for the selected group', 'error')
            return redirect(url_for('dashboard.admin_broadcast_sms'))

        preview_target = target

        if dry_run:
            flash(f'🔍 Dry run: {len(recipient_phones)} recipient(s) would receive this SMS. Provider: {provider}. Target: {target}. No SMS sent.', 'completed')
            return render_template('dashboard/admin_broadcast_sms.html',
                                   agent_count=agent_count, subagent_count=subagent_count,
                                   wallet_balance=_resolve_wallet_balance(),
                                   preview_users=preview_users, preview_target=preview_target,
                                   preview_total=len(recipient_phones), invalid_count=invalid_count,
                                   dry_run=True, selected_target=target,
                                   preview_message=message, extra_numbers=extra_numbers,
                                   selected_provider=provider, queue_available=queue_available)

        if not queue_available:
            flash('SMS broadcast queue tables are missing. Run the database repair before sending.', 'error')
            return redirect(url_for('dashboard.admin_broadcast_sms'))
        if any(len(phone) > 30 for phone in recipient_phones):
            flash('A recipient number is too long. Check profile and additional numbers.', 'error')
            return redirect(url_for('dashboard.admin_broadcast_sms'))
        try:
            broadcast = SmsBroadcast(
                admin_id=current_user.id, target=target, provider=provider, message=message
            )
            db.session.add(broadcast)
            db.session.flush()
            db.session.add_all([
                SmsBroadcastRecipient(broadcast_id=broadcast.id, phone=phone, status='pending')
                for phone in recipient_phones
            ])
            db.session.add(AuditLog(
                admin_id=current_user.id, action='broadcast_sms',
                target=f'sms_broadcast:{broadcast.id}',
                detail=f'Queued {len(recipient_phones)} recipients | Target: {target} | Provider: {provider}',
                ip_address=(request.remote_addr or '')[:45],
            ))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception('Could not queue SMS broadcast')
            flash('Could not queue the SMS broadcast; no messages were queued.', 'error')
            return redirect(url_for('dashboard.admin_broadcast_sms'))
        if invalid_count:
            flash(f'{invalid_count} invalid historical phone number(s) were skipped.', 'error')
        flash(f'✅ SMS broadcast queued for {len(recipient_phones)} recipient(s). The scheduled poll will send it in batches.', 'completed')
        return redirect(url_for('dashboard.admin_broadcast_sms'))

    broadcasts = []
    broadcast_pagination = None
    if queue_available:
        broadcast_pagination = SmsBroadcast.query.order_by(SmsBroadcast.id.desc()).paginate(
            page=max(1, request.args.get('page', 1, type=int)), per_page=20, error_out=False
        )
        ids = [broadcast.id for broadcast in broadcast_pagination.items]
        counts_by_id = {broadcast_id: {} for broadcast_id in ids}
        unknown_by_id = {broadcast_id: [] for broadcast_id in ids}
        if ids:
            for broadcast_id, status, count in db.session.query(
                SmsBroadcastRecipient.broadcast_id, SmsBroadcastRecipient.status,
                db.func.count(SmsBroadcastRecipient.id),
            ).filter(SmsBroadcastRecipient.broadcast_id.in_(ids)).group_by(
                SmsBroadcastRecipient.broadcast_id, SmsBroadcastRecipient.status
            ).all():
                counts_by_id[broadcast_id][status] = count
            for broadcast_id, phone in db.session.query(
                SmsBroadcastRecipient.broadcast_id, SmsBroadcastRecipient.phone
            ).filter(
                SmsBroadcastRecipient.broadcast_id.in_(ids),
                SmsBroadcastRecipient.status == 'unknown',
            ).order_by(SmsBroadcastRecipient.id).all():
                unknown_by_id[broadcast_id].append(phone)
        for broadcast in broadcast_pagination.items:
            counts = counts_by_id[broadcast.id]
            broadcasts.append({
                'id': broadcast.id, 'target': broadcast.target, 'provider': broadcast.provider,
                'message': broadcast.message, 'created_at': broadcast.created_at,
                'total': sum(counts.values()), 'pending': counts.get('pending', 0),
                'sending': counts.get('sending', 0), 'sent': counts.get('sent', 0),
                'unknown': counts.get('unknown', 0), 'cancelled': counts.get('cancelled', 0),
                'unknown_phones': unknown_by_id[broadcast.id],
            })
    if 'sms_broadcast_cancel_token' not in session:
        session['sms_broadcast_cancel_token'] = secrets.token_urlsafe(32)
    return render_template('dashboard/admin_broadcast_sms.html',
        agent_count=agent_count, subagent_count=subagent_count,
        wallet_balance=_resolve_wallet_balance(),
        sms_broadcasts=broadcasts, broadcast_pagination=broadcast_pagination,
        cancel_token=session['sms_broadcast_cancel_token'], queue_available=queue_available,
        selected_provider='arkesel')


@dashboard_bp.route('/admin/broadcast-sms/<int:broadcast_id>/cancel', methods=['POST'])
@login_required
def cancel_sms_broadcast(broadcast_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    token = session.get('sms_broadcast_cancel_token', '')
    if not token or not secrets.compare_digest(
        token.encode('utf-8'), request.form.get('cancel_token', '').encode('utf-8')
    ):
        flash('This form expired. Reload the page and try again.', 'error')
        return redirect(url_for('dashboard.admin_broadcast_sms'))

    from app.models import SmsBroadcast, SmsBroadcastRecipient
    from app.services.sms_broadcast import sms_broadcast_tables_available
    from sqlalchemy.exc import SQLAlchemyError

    if not sms_broadcast_tables_available():
        flash('SMS broadcast queue tables are missing.', 'error')
        return redirect(url_for('dashboard.admin_broadcast_sms'))
    if not db.session.get(SmsBroadcast, broadcast_id):
        flash('SMS broadcast not found.', 'error')
        return redirect(url_for('dashboard.admin_broadcast_sms'))

    try:
        cancelled = SmsBroadcastRecipient.query.filter_by(
            broadcast_id=broadcast_id, status='pending'
        ).update(
            {'status': 'cancelled', 'finished_at': datetime.utcnow()},
            synchronize_session=False,
        )
        if cancelled:
            db.session.add(AuditLog(
                admin_id=current_user.id, action='cancel_broadcast_sms',
                target=f'sms_broadcast:{broadcast_id}',
                detail=f'Cancelled {cancelled} pending recipients',
                ip_address=(request.remote_addr or '')[:45],
            ))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Could not cancel SMS broadcast %s', broadcast_id)
        flash('Could not cancel the SMS broadcast. Check the application logs.', 'error')
        return redirect(url_for('dashboard.admin_broadcast_sms'))

    if cancelled:
        flash(f'Cancelled {cancelled} pending message(s). Messages already sending cannot be recalled.', 'completed')
    else:
        flash('No pending messages remain to cancel.', 'error')
    return redirect(url_for('dashboard.admin_broadcast_sms'))


# ── Promo Codes (Admin) ───────────────────────────────────────────────────────
@dashboard_bp.route('/admin/promo-codes', methods=['GET', 'POST'])
@login_required
def admin_promo_codes():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'create':
            network   = request.form.get('network', '').upper()
            volume    = request.form.get('volume', '').strip()
            max_uses  = int(request.form.get('max_uses', 1))
            expires   = request.form.get('expires_at', '').strip()
            count     = int(request.form.get('count', 1))  # how many codes to generate

            from datetime import datetime as dt
            expires_at = None
            if expires:
                try:
                    expires_at = dt.strptime(expires, '%Y-%m-%d')
                except ValueError:
                    pass

            import random, string
            created = 0
            for _ in range(min(count, 50)):  # max 50 at once
                chars = string.ascii_uppercase + string.digits
                code = ''.join(random.choices(chars, k=16))
                # ensure unique
                while PromoCode.query.filter_by(code=code).first():
                    code = ''.join(random.choices(chars, k=16))
                db.session.add(PromoCode(
                    code=code, network=network, volume=volume,
                    max_uses=max_uses, created_by=current_user.id,
                    expires_at=expires_at
                ))
                created += 1
            db.session.commit()
            audit('promo_codes_created', detail=f'{created} codes for {network} {volume}')
            db.session.commit()
            flash(f'✅ {created} promo code(s) generated', 'completed')

        elif action == 'deactivate':
            code_id = request.form.get('code_id')
            promo = PromoCode.query.get(code_id)
            if promo:
                promo.is_active = False
                db.session.commit()
                flash('Promo code deactivated', 'completed')

        elif action == 'delete':
            code_id = request.form.get('code_id')
            promo = PromoCode.query.get(code_id)
            if promo:
                db.session.delete(promo)
                db.session.commit()
                flash('Promo code deleted', 'completed')

        return redirect(url_for('dashboard.admin_promo_codes'))

    codes = PromoCode.query.order_by(PromoCode.created_at.desc()).all()
    # Leaderboard data for reward section — filterable by month/year
    from datetime import datetime as _dt
    from sqlalchemy import func as _func
    import calendar as _cal

    now = _dt.utcnow()
    filter_month = request.args.get('reward_month', now.month, type=int)
    filter_year  = request.args.get('reward_year',  now.year,  type=int)
    filter_month = max(1, min(12, filter_month))

    period_start = _dt(filter_year, filter_month, 1)
    last_day     = _cal.monthrange(filter_year, filter_month)[1]
    period_end   = _dt(filter_year, filter_month, last_day, 23, 59, 59)

    leaderboard = db.session.query(
        User,
        _func.coalesce(_func.sum(Transaction.amount), 0).label('total_sales'),
        _func.count(Transaction.id).label('total_orders')
    ).outerjoin(
        Transaction,
        db.and_(
            db.or_(Transaction.user_id == User.id, Transaction.sold_by == User.id),
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP',
            Transaction.created_at >= period_start,
            Transaction.created_at <= period_end
        )
    ).filter(
        User.role.in_(['agent', 'subagent']),
        User.is_active == True,
        User.is_approved == True
    ).group_by(User.id).order_by(db.text('total_sales DESC')).all()

    return render_template('dashboard/admin_promo_codes.html',
                           codes=codes, networks=NETWORKS,
                           leaderboard=leaderboard,
                           filter_month=filter_month,
                           filter_year=filter_year,
                           now_month=now.month,
                           now_year=now.year,
                           wallet_balance=_resolve_wallet_balance())


# ── Reward Agents with Promo Codes ────────────────────────────────────────────
@dashboard_bp.route('/admin/promo-codes/reward', methods=['POST'])
@login_required
def admin_reward_agents():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403

    import random, string
    network    = request.form.get('reward_network', '').upper()
    volume     = request.form.get('reward_volume', '').strip()
    expires_at = request.form.get('reward_expires_at', '').strip()
    agent_ids  = request.form.getlist('reward_agents')  # list of user_id strings

    if not network or not volume or not agent_ids:
        flash('Please select a network, volume, and at least one agent.', 'error')
        return redirect(url_for('dashboard.admin_promo_codes'))

    expires_dt = None
    if expires_at:
        try:
            from datetime import datetime as _dt
            expires_dt = _dt.strptime(expires_at, '%Y-%m-%d')
        except ValueError:
            pass

    chars = string.ascii_uppercase + string.digits
    sent = 0
    failed = 0

    for uid in agent_ids:
        agent = User.query.get(int(uid))
        if not agent:
            continue

        # Generate unique code for this agent
        code = ''.join(random.choices(chars, k=16))
        while PromoCode.query.filter_by(code=code).first():
            code = ''.join(random.choices(chars, k=16))

        promo = PromoCode(
            code=code, network=network, volume=volume,
            max_uses=1, created_by=current_user.id,
            expires_at=expires_dt
        )
        db.session.add(promo)
        db.session.flush()  # get promo.id

        # Pre-assign to agent (phone null until they claim)
        claim = PromoCodeClaim(
            promo_id=promo.id,
            user_id=agent.id,
            phone=None,
            is_reward=True,
            claimed_at=None
        )
        db.session.add(claim)

        # Send personalised email
        try:
            from app import mail
            from flask_mail import Message
            expiry_text = expires_dt.strftime('%d %b %Y') if expires_dt else 'No expiry'
            mail.send(Message(
                subject=f'🎁 You\'ve been rewarded! Your free {network} {volume} bundle',
                recipients=[agent.email],
                html=f'''
                <div style="font-family:sans-serif;max-width:520px;margin:auto;padding:24px">
                    <div style="background:#2563eb;padding:20px 24px;border-radius:12px 12px 0 0">
                        <h2 style="color:white;margin:0;font-size:18px">🏆 Best Agent Reward</h2>
                    </div>
                    <div style="background:#ffffff;padding:24px;border:1px solid #e2e8f0;border-top:none;border-radius:0 0 12px 12px">
                        <p style="color:#1e293b;font-size:15px">Hi <strong>{agent.username}</strong>,</p>
                        <p style="color:#64748b;font-size:14px;line-height:1.6">
                            Congratulations! You've been selected as a top-performing agent on Best Data Offer Zone.
                            As a reward, here is your exclusive free data bundle promo code:
                        </p>
                        <div style="background:#f0f9ff;border:2px dashed #2563eb;border-radius:12px;padding:20px;text-align:center;margin:20px 0">
                            <p style="color:#64748b;font-size:12px;margin:0 0 8px 0;text-transform:uppercase;letter-spacing:1px">Your Promo Code</p>
                            <p style="font-family:monospace;font-size:28px;font-weight:900;color:#1e40af;letter-spacing:4px;margin:0">{code}</p>
                            <p style="color:#64748b;font-size:12px;margin:8px 0 0 0">{network} {volume} • Expires: {expiry_text}</p>
                        </div>
                        <p style="color:#64748b;font-size:13px;line-height:1.6">
                            To claim your bundle, log in to your dashboard, go to <strong>Claim Promo</strong>,
                            and enter this code along with the phone number to receive the data.
                        </p>
                        <a href="https://bestdataofferzone.shop/promo"
                            style="display:inline-block;background:#2563eb;color:white;font-weight:700;padding:12px 24px;border-radius:10px;text-decoration:none;margin-top:12px">
                            Claim Your Bundle →
                        </a>
                        <hr style="border:none;border-top:1px solid #e2e8f0;margin:20px 0">
                        <p style="color:#94a3b8;font-size:12px">Best Data Offer Zone — Thank you for your hard work! 🙌</p>
                    </div>
                </div>'''
            ))
            sent += 1
        except Exception as e:
            print(f'Reward email failed for {agent.email}: {e}')
            failed += 1

        # Push in-app notification
        try:
            from app.routes.notifications import push_notification
            push_notification(
                agent.id,
                f'🎁 You\'ve been rewarded! Check your email for a free {network} {volume} promo code.',
                type='completed',
                link='/promo'
            )
        except Exception:
            pass

    try:
        db.session.expire_all()
        audit('reward_agents', detail=f'{network} {volume} → {len(agent_ids)} agents | Sent: {sent} | Failed: {failed}')
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass

    if sent == 0:
        flash('❌ No emails sent. Check mail configuration.', 'error')
    else:
        flash(f'🎉 Rewarded {sent} agent(s) with unique {network} {volume} promo codes!{f" ({failed} email(s) failed)" if failed else ""}', 'completed')
    return redirect(url_for('dashboard.admin_promo_codes'))


# ── Claim Promo Code (Agent/Subagent) ─────────────────────────────────────────
@dashboard_bp.route('/promo', methods=['GET', 'POST'])
@login_required
def claim_promo():
    if current_user.role not in ('agent', 'subagent'):
        return redirect(url_for('dashboard.index'))

    if request.method == 'POST':
        code_str = request.form.get('code', '').strip()
        phone    = request.form.get('phone', '').strip() or current_user.phone

        if not phone:
            flash('Please enter your phone number to receive the bundle.', 'error')
            return redirect(url_for('dashboard.claim_promo'))

        promo = PromoCode.query.filter_by(code=code_str).first()

        if not promo or not promo.is_valid:
            flash('❌ Invalid or expired promo code.', 'error')
            return redirect(url_for('dashboard.claim_promo'))

        # Validate phone number matches the promo network
        mtn_prefixes   = ('024','054','055','059','025')
        at_prefixes    = ('026','056','027','057')
        tel_prefixes   = ('020','050')

        p = phone.strip()
        if p.startswith('233'):
            p = '0' + p[3:]
        prefix = p[:3]

        network_map = {
            'MTN': mtn_prefixes,
            'AT':  at_prefixes,
            'TEL': tel_prefixes,
        }
        allowed = network_map.get(promo.network.upper(), ())
        if allowed and prefix not in allowed:
            flash(f'❌ This promo is for {promo.network} numbers only. Please enter a valid {promo.network} number.', 'error')
            return redirect(url_for('dashboard.claim_promo'))

        # Check if user already claimed this code
        already = PromoCodeClaim.query.filter_by(
            promo_id=promo.id, user_id=current_user.id
        ).first()
        try:
            already_claimed = already and already.claimed_at is not None
        except Exception:
            already_claimed = already is not None  # fallback: treat any existing record as claimed
        if already_claimed:
            flash('❌ You have already claimed this promo code.', 'error')
            return redirect(url_for('dashboard.claim_promo'))

        # Place the order
        reference = f'PROMO_{secrets.token_hex(6).upper()}'
        result = place_order(promo.network, promo.volume, phone, reference)

        if result.get('status') == 1:
            # Update existing pre-assigned claim or create new one
            if already:
                already.phone = phone
                already.reference = reference
                try:
                    already.claimed_at = datetime.utcnow()
                except Exception:
                    pass
            else:
                try:
                    claim = PromoCodeClaim(
                        promo_id=promo.id, user_id=current_user.id,
                        phone=phone, reference=reference,
                        claimed_at=datetime.utcnow()
                    )
                except Exception:
                    claim = PromoCodeClaim(
                        promo_id=promo.id, user_id=current_user.id,
                        phone=phone, reference=reference
                    )
                db.session.add(claim)
            promo.uses += 1

            # Record as a transaction (zero cost)
            tx = Transaction(
                user_id=current_user.id, reference=reference,
                network=promo.network, volume=promo.volume, recipient=phone,
                amount=Decimal('0'), cost=Decimal('0'), profit=Decimal('0'),
                status='pending', payment_method='promo', price_type='promo',
                datawax_order=str(result.get('order_id', '')),
                provider=result.get('provider', 'elsbee')
            )
            db.session.add(tx)
            db.session.commit()
            flash(f'🎉 {promo.network} {promo.volume} is on its way to {phone}!', 'completed')
        else:
            flash(f'❌ Order failed: {result.get("message", "Unknown error")}', 'error')

        return redirect(url_for('dashboard.claim_promo'))

    # Find any pre-assigned reward codes for this agent (unclaimed)
    try:
        pending_rewards = PromoCodeClaim.query.filter_by(
            user_id=current_user.id, is_reward=True, claimed_at=None
        ).join(PromoCode).filter(PromoCode.is_active == True).all()
    except Exception:
        pending_rewards = []

    return render_template('dashboard/claim_promo.html',
                           wallet_balance=_resolve_wallet_balance(),
                           phone=current_user.phone or '',
                           pending_rewards=pending_rewards)
