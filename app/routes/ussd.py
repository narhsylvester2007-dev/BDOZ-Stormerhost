"""
USSD handler for Best Data Offer Zone via Africa's Talking.

Menu flow:
  Level 0: Main menu
  Level 1: Buy Data → Ask for agent/vendor code (or 1 for admin)
  Level 2: Network selection
  Level 3: Bundle selection
  Level 4: Recipient number
  Level 5: Confirmation
  Level 6: Process order
"""
from flask import Blueprint, request
from app.models import User, Wallet, BundlePrice, Transaction, SiteConfig
from app import db
from app.services.provider import place_order
from app.services.commission import get_cost_for_user
from decimal import Decimal
import secrets, os

ussd_bp = Blueprint('ussd', __name__)

NETWORKS = ['MTN', 'AT', 'TEL']
NETWORK_LABELS = {'MTN': 'MTN', 'AT': 'AirtelTigo', 'TEL': 'Telecel'}


def _get_admin():
    return User.query.filter_by(role='admin').order_by(User.id).first()


def _get_vendor(code):
    """Find an agent/vendor by their 4-digit USSD code."""
    code = code.strip()
    # Must be exactly 4 digits
    if not code.isdigit() or len(code) != 4:
        return None
    return User.query.filter(
        User.ussd_code == code,
        User.role.in_(['agent', 'admin', 'subagent']),
        User.is_active == True,
        User.is_approved == True,
    ).first()


def _get_bundles(network, owner_id):
    """Get active bundles for a network from a specific owner's prices."""
    prices = BundlePrice.query.filter_by(
        owner_id=owner_id, network=network,
        price_type='customer', is_active=True
    ).all()
    import re
    def _num(b):
        m = re.search(r'[\d.]+', str(b.volume))
        return float(m.group()) if m else 0
    prices.sort(key=_num)
    return prices[:8]  # max 8 to keep menu short


def _get_user_by_phone(phone):
    """Find a registered user by phone number."""
    p = str(phone).strip()
    if p.startswith('+233'):
        p = '0' + p[4:]
    elif p.startswith('233'):
        p = '0' + p[3:]
    return User.query.filter_by(phone=p).first()


def _wallet_balance(user):
    if user.wallet:
        return float(user.wallet.balance)
    return 0.0


@ussd_bp.route('/ussd/callback', methods=['POST'])
def ussd_callback():
    session_id   = request.form.get('sessionId', '')
    phone_number = request.form.get('phoneNumber', '')
    text         = request.form.get('text', '')

    # Check maintenance mode
    try:
        if SiteConfig.get('maintenance', '0') == '1':
            return 'END Service is temporarily unavailable. Please try again later.', 200, {'Content-Type': 'text/plain'}
    except Exception:
        pass

    # Split accumulated input
    parts = [p.strip() for p in text.split('*')] if text else []
    level = len(parts) if text else 0

    # ── Level 0: Main menu ────────────────────────────────────────────────
    if level == 0:
        return _con(
            'Welcome to Best Data Offer Zone\n'
            '1. Buy Data\n'
            '2. Check Balance\n'
            '3. Track Order'
        )

    choice = parts[0]

    # ── Buy Data ──────────────────────────────────────────────────────────
    if choice == '1':

        # Level 1: Ask for agent/vendor code
        if level == 1:
            return _con(
                'Enter your agent 4-digit code\n'
                'or enter 1 to buy from\n'
                'Best Data Offer Zone directly:'
            )

        # Resolve vendor from parts[1]
        vendor_input = parts[1] if len(parts) > 1 else ''
        if vendor_input == '1':
            # Use admin as vendor
            vendor = _get_admin()
        else:
            vendor = _get_vendor(vendor_input)

        if not vendor:
            return _end(
                f'Agent code "{vendor_input}" not found.\n'
                'Please check the code and try again.'
            )

        # Level 2: Network selection
        if level == 2:
            return _con(
                f'Vendor: {vendor.username}\n\n'
                'Select Network:\n'
                '1. MTN\n'
                '2. AirtelTigo\n'
                '3. Telecel'
            )

        net_choice = parts[2] if len(parts) > 2 else ''
        net_map = {'1': 'MTN', '2': 'AT', '3': 'TEL'}
        network = net_map.get(net_choice)
        if not network:
            return _end('Invalid selection. Please try again.')

        # Level 3: Bundle selection
        if level == 3:
            bundles = _get_bundles(network, vendor.id)
            if not bundles:
                return _end(f'No bundles available for {NETWORK_LABELS[network]}. Contact support.')
            menu = f'Select {NETWORK_LABELS[network]} Bundle:\n'
            for i, b in enumerate(bundles, 1):
                menu += f'{i}. {b.volume} - GH\u20b5{float(b.price):.2f}\n'
            return _con(menu.strip())

        bundle_choice = parts[3] if len(parts) > 3 else ''
        bundles = _get_bundles(network, vendor.id)
        try:
            bundle = bundles[int(bundle_choice) - 1]
        except (ValueError, IndexError):
            return _end('Invalid bundle selection. Please try again.')

        # Level 4: Recipient number
        if level == 4:
            return _con(
                f'You selected: {NETWORK_LABELS[network]} {bundle.volume}\n'
                f'Price: GH\u20b5{float(bundle.price):.2f}\n\n'
                'Enter recipient number:'
            )

        recipient = parts[4] if len(parts) > 4 else ''
        if not recipient or len(recipient) < 10:
            return _end('Invalid phone number. Please try again.')

        # Level 5: Confirmation
        if level == 5:
            user = _get_user_by_phone(phone_number)
            if not user:
                return _end(
                    'Your number is not registered.\n'
                    'Visit bestdataofferzone.shop to create an account.'
                )
            balance = _wallet_balance(user)
            price   = float(bundle.price)
            return _con(
                f'Confirm Order:\n'
                f'Vendor: {vendor.username}\n'
                f'Network: {NETWORK_LABELS[network]}\n'
                f'Bundle: {bundle.volume}\n'
                f'Recipient: {recipient}\n'
                f'Cost: GH\u20b5{price:.2f}\n'
                f'Wallet: GH\u20b5{balance:.2f}\n\n'
                '1. Confirm\n'
                '2. Cancel'
            )

        # Level 6: Process order
        if level == 6:
            confirm = parts[5] if len(parts) > 5 else ''
            if confirm != '1':
                return _end('Order cancelled.')

            user = _get_user_by_phone(phone_number)
            if not user:
                return _end('Account not found. Visit bestdataofferzone.shop to register.')

            cost = get_cost_for_user(user, network, bundle.volume)
            if not cost:
                return _end('Bundle not available. Please contact support.')

            wallet = Wallet.query.filter_by(user_id=user.id).with_for_update().first()
            if not wallet or wallet.balance < cost:
                return _end(
                    f'Insufficient top-up balance.\n'
                    f'Required: GH\u20b5{float(cost):.2f}\n'
                    f'Balance: GH\u20b5{_wallet_balance(user):.2f}\n'
                    'Top up at bestdataofferzone.shop'
                )

            reference = f'USSD_{secrets.token_hex(6).upper()}'
            tx = Transaction(
                user_id=user.id, reference=reference,
                network=network, volume=bundle.volume,
                recipient=recipient, amount=cost, cost=cost,
                profit=Decimal('0'), status='pending',
                payment_method='wallet', price_type='direct'
            )
            db.session.add(tx)
            db.session.flush()

            result = place_order(network, bundle.volume, recipient, reference)
            if result.get('status') == 1:
                wallet.balance -= cost
                tx.status = 'pending'
                tx.datawax_order = str(result.get('order_id', ''))
                tx.provider = result.get('provider', 'elsbee')
                db.session.commit()
                return _end(
                    f'Order placed!\n'
                    f'{NETWORK_LABELS[network]} {bundle.volume} → {recipient}\n'
                    f'Ref: {reference}\n'
                    'Data will be delivered shortly.'
                )
            else:
                tx.status = 'failed'
                if result.get('outcome_unknown') is False:
                    tx.wallet_refunded = True
                db.session.commit()
                return _end(f'Order failed: {result.get("message", "Please try again.")}')

    # ── Check Balance ─────────────────────────────────────────────────────
    elif choice == '2':
        user = _get_user_by_phone(phone_number)
        if not user:
            return _end(
                'Number not registered.\n'
                'Visit bestdataofferzone.shop to create an account.'
            )
        balance = _wallet_balance(user)
        return _end(
            f'Hi {user.username},\n'
            f'Wallet Balance: GH\u20b5{balance:.2f}\n'
            'Top up at bestdataofferzone.shop'
        )

    # ── Track Order ───────────────────────────────────────────────────────
    elif choice == '3':
        if level == 1:
            return _con('Enter your order reference\n(e.g. USSD_XXXXXX):')

        ref = parts[1] if len(parts) > 1 else ''
        if not ref:
            return _end('Invalid reference.')

        tx = Transaction.query.filter_by(reference=ref.upper()).first()
        if not tx:
            return _end(f'Order {ref} not found.')

        status_labels = {
            'pending':    'Processing',
            'processing': 'Processing',
            'completed':  'Delivered',
            'failed':     'Failed',
        }
        status = status_labels.get(tx.status, tx.status.title())
        return _end(
            f'Order: {tx.reference}\n'
            f'{tx.network} {tx.volume} → {tx.recipient}\n'
            f'Status: {status}'
        )

    return _end('Invalid selection. Please try again.')


def _con(text):
    """Continue session response."""
    return f'CON {text}', 200, {'Content-Type': 'text/plain'}


def _end(text):
    """End session response."""
    return f'END {text}', 200, {'Content-Type': 'text/plain'}
