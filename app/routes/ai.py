"""Local, read-only BDOZ assistant."""
import logging
import re
from datetime import datetime
from decimal import Decimal

from flask import Blueprint, jsonify, render_template, request, session
from flask_login import current_user, login_required

from app.models import (
    BundlePrice, Storefront, StorefrontOrder, StorefrontWallet, SupportTicket,
    Transaction, User, Wallet, WithdrawalRequest,
)
from app.services.knowledge_base import search

logger = logging.getLogger(__name__)
ai_bp = Blueprint('ai', __name__)
_ai_rate_cache = {}


def _check_rate_limit(user_id, limit=10, window=60):
    now = datetime.utcnow()
    key = f'ai_{user_id}'
    hits = [t for t in _ai_rate_cache.get(key, []) if (now - t).total_seconds() < window]
    if len(hits) >= limit:
        return False
    hits.append(now)
    _ai_rate_cache[key] = hits
    return True


def _own_orders(user_id):
    # Seller-link and PMU transactions may belong to other customers.
    return Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.sold_by.is_(None),
        Transaction.price_type.in_(('direct', 'api', 'promo')),
        Transaction.network != 'TOPUP',
    )


def _order_line(order):
    date = order.created_at.strftime('%Y-%m-%d %H:%M UTC') if order.created_at else 'date unavailable'
    return (f'{order.reference}: {order.network} {order.volume}, recipient {order.recipient}, '
            f'GH₵{order.amount:.2f}, {order.status.replace("_", " ")} ({date}).')


def _database_answer(message, user):
    text = message.lower()
    personal = re.search(r'\b(my|mine|our|me|recent|latest|show|list)\b', text)
    shop_reference = re.search(r'\b(?:SFO|SFB)[A-Z0-9]{6,}\b', message, re.IGNORECASE)

    if (shop_reference or (re.search(r'\b(storefront|shop)\b', text) and personal
            and not re.search(r'\b(apply|create|set up)\b', text))):
        shop = None
        if user.role == 'agent' and user.is_active and user.is_approved:
            shop = Storefront.query.filter_by(owner_id=user.id).first()
        if not shop:
            return ('No storefront owned by your BDOZ account was found. '
                    'Storefront agents use a separate shop login.')
        if shop_reference or re.search(r'\b(order|orders|sales|delivery)\b', text):
            query = StorefrontOrder.query.filter_by(storefront_id=shop.id)
            if shop_reference:
                query = query.filter_by(reference=shop_reference.group().upper())
            orders = query.order_by(
                StorefrontOrder.created_at.desc(), StorefrontOrder.id.desc()
            ).limit(5).all()
            if not orders:
                return 'No orders were found for your storefront.'
            return ('Your storefront’s latest orders (up to 5; stored statuses):\n'
                    + '\n'.join(f'{order.reference}: {order.network} {order.volume}, '
                                f'{order.status.replace("_", " ")}' for order in orders))
        if re.search(r'\b(balance|wallet|earnings|money|funds)\b', text):
            wallet = StorefrontWallet.query.filter_by(storefront_id=shop.id).first()
            if not wallet:
                return 'No storefront earnings wallet was found for your shop.'
            return (f'Your storefront earnings wallet: GH₵{wallet.balance:.2f}. '
                    'This is separate from your personal BDOZ wallet.')
        if re.search(r'\b(status|application|shop|storefront)\b', text):
            return f'Your storefront {shop.name}: {shop.status.replace("_", " ")}.'

    if (personal and re.search(r'\b(ticket|tickets)\b', text)
            and not re.search(r'\b(create|submit|open|how)\b', text)):
        tickets = SupportTicket.query.filter_by(user_id=user.id).order_by(
            SupportTicket.created_at.desc(), SupportTicket.id.desc()
        ).limit(5).all()
        if not tickets:
            return 'No support tickets were found for your account.'
        return ('Your latest support tickets (up to 5):\n'
                + '\n'.join(f'#{ticket.id}: {ticket.subject} — {ticket.status.replace("_", " ")}'
                            for ticket in tickets))

    if personal and re.search(r'\b(withdrawal|withdrawals|withdraw)\b', text) and re.search(
        r'\b(status|history|recent|latest|show|list|my)\b', text
    ) and not re.search(r'\b(how|fee|fees|minimum|maximum|limit)\b', text):
        withdrawals = WithdrawalRequest.query.filter_by(user_id=user.id).order_by(
            WithdrawalRequest.created_at.desc(), WithdrawalRequest.id.desc()
        ).limit(5).all()
        if not withdrawals:
            return 'No withdrawal requests were found for your account.'
        return ('Your latest withdrawal requests (up to 5; stored statuses):\n'
                + '\n'.join(f'#{item.id}: GH₵{item.amount:.2f}, {item.status.replace("_", " ")}'
                            for item in withdrawals))

    if personal and re.search(r'\b(top.?ups?|deposits?|payments?)\b', text) and re.search(
        r'\b(history|status|recent|latest|show|list)\b', text
    ) and not re.search(r'\b(order|orders)\b', text):
        if user.role == 'admin':
            return ('Admin top-ups may use a shared wallet and cannot be reliably attributed '
                    'to your personal account. Check the wallet dashboard.')
        topups = Transaction.query.filter_by(user_id=user.id, network='TOPUP').order_by(
            Transaction.created_at.desc(), Transaction.id.desc()
        ).limit(5).all()
        if not topups:
            return 'No BDOZ wallet top-ups were found for your account.'
        return ('Your latest BDOZ wallet top-ups (up to 5; stored statuses):\n'
                + '\n'.join(f'{item.reference}: GH₵{item.amount:.2f}, {item.status.replace("_", " ")}'
                            for item in topups)
                + '\nThis does not include other payment types.')

    network = None
    if re.search(r'\bmtn\b', text):
        network = 'MTN'
    elif re.search(r'\b(telecel|vodafone|tel)\b', text):
        network = 'TEL'
    elif re.search(r'\b(airteltigo|airtig[o]?|tigo)\b', text) or re.search(r'\bAT\b', message):
        network = 'AT'
    volume = re.search(r'\b(\d+(?:\.\d+)?)\s*(?:gb|gigabytes?|gigs?)\b', text)
    if ((re.search(r'\b(price|prices|cost|costs)\b', text)
            or (re.search(r'\bhow much\b', text) and (network or volume)))
            and (network or volume or (
                re.search(r'\b(data|bundle|network)\b', text)
                and not re.search(r'\b(how|set|change|manage)\b', text)))):
        if not network:
            return 'Please specify a network (MTN, AT or Telecel) for your BDOZ wallet price.'
        if not volume:
            return f'Please specify a bundle size, for example {network} 1GB.'
        from app.routes.dashboard import _is_network_disabled
        from app.services.commission import get_cost_for_user

        if _is_network_disabled(network):
            return f'{network} is currently disabled for BDOZ data purchases.'
        requested = volume.group(1)
        admin = User.query.filter_by(role='admin').order_by(User.id).first()
        owner_ids = [admin.id] if admin else []
        if user.parent_id:
            owner_ids.append(user.parent_id)
        candidates = BundlePrice.query.filter(
            BundlePrice.owner_id.in_(owner_ids), BundlePrice.network == network,
            BundlePrice.is_active.is_(True)
        ).with_entities(BundlePrice.volume).distinct().all()
        matching = []
        for row in candidates:
            size = re.fullmatch(r'(\d+(?:\.\d+)?)\s*GB', row.volume, re.IGNORECASE)
            if size and Decimal(size.group(1)) == Decimal(requested):
                matching.append(row.volume)
        for size in matching:
            price = get_cost_for_user(user, network, size)
            if price:
                return (f'Your current BDOZ wallet purchase price for {network} {size} '
                        f'is GH₵{price:.2f}. Customer-link and storefront prices may differ.')
        return f'No active BDOZ wallet purchase price was found for {network} {requested}GB.'
    return None


def _account_answer(message, action, user):
    text = message.lower()
    reference = re.search(r'\b(?:BDOZ_[A-Z0-9]+|PB[A-Z0-9]{6,}|BULK_[A-Z0-9]+|'
                          r'PROMO_[A-Z0-9]+|API_[A-Z0-9]+|USSD_[A-Z0-9]+|'
                          r'PMUB_[A-Z0-9]+)\b', message, re.IGNORECASE)
    if reference:
        if user.role == 'admin':
            return ('Personal order lookup is unavailable for administrator accounts because '
                    'some administrator transactions use a shared account. Use the orders dashboard.')
        order = _own_orders(user.id).filter(Transaction.reference == reference.group().upper()).first()
        if not order:
            return 'That order was not found in your personal BDOZ orders. Check the reference or contact support.'
        return 'Your recorded order:\n' + _order_line(order) + '\nThis is the stored status, not a live provider check.'

    if not action and (
        (re.search(r'\b(withdraw|withdrawal|cashout)\b', text)
         and re.search(r'\b(how|fee|fees|minimum|maximum|limit|request)\b', text))
        or (re.search(r'\b(what does|what is|meaning of|explain)\b', text)
            and re.search(r'\b(order|payment)\b', text)
            and re.search(r'\b(status|pending|processing|failed|completed|refunded|on.hold)\b', text))
        or (re.search(r'\b(change|update|enable|disable)\b', text)
            and re.search(r'\b(profile|email|username|password|2fa)\b', text))
        or (re.search(r'\b(wallet|top.?up|deposit|payment)\b', text)
            and re.search(r'\b(not credited|missing|deducted|debited)\b', text))
        or (re.search(r'\b(order|data|bundle)\b', text)
            and re.search(r'\b(not received|not delivered|delayed|no data)\b', text))
        or (re.search(r'\b(earnings|commission)\b', text)
            and re.search(r'\b(history|earn|earned)\b', text))
    ):
        return None

    if re.search(r'\b(balance|balances|how much (?:money|credit|funds|commission)|'
                 r'(?:my|our) (?:wallet|earnings|commission))\b', text):
        wallet = Wallet.query.filter_by(user_id=user.id).first()
        if not wallet:
            return 'No personal BDOZ wallet was found. Contact support if you expected one.'
        reply = f'Your personal BDOZ top-up wallet: GH₵{wallet.balance:.2f}.'
        if wallet.commission_balance is None:
            reply += '\nYour commission balance is unavailable.'
        else:
            reply += f'\nYour commission balance: GH₵{wallet.commission_balance:.2f}.'
        if user.role == 'admin':
            reply += '\nAdmin purchases may use the shared first-admin wallet; this shows only your personal wallet.'
        return reply + '\nStorefront prepaid funds and earnings are separate.'

    order_intent = (action in ('check_failed_orders', 'check_pending_orders') or (
        re.search(r'\b(order|orders|transaction|transactions|delivery|deliveries)\b', text)
        and re.search(r'\b(my|mine|recent|latest|show|list|pending|active|failed|processing|'
                      r'completed|delivered|on.hold|status)\b', text)
    ))
    if order_intent:
        if user.role == 'admin':
            return ('Personal order lookup is unavailable for administrator accounts because '
                    'some administrator transactions use a shared account. Use the orders dashboard.')
        query = _own_orders(user.id)
        if action == 'check_failed_orders' or re.search(r'\b(failed|failure)\b', text):
            query = query.filter(Transaction.status == 'failed')
            label = 'failed'
        elif action == 'check_pending_orders' or re.search(r'\b(pending|active|processing|on.hold)\b', text):
            query = query.filter(Transaction.status.in_(('pending', 'processing', 'on_hold')))
            label = 'active'
        elif re.search(r'\b(completed|delivered)\b', text):
            query = query.filter(Transaction.status == 'completed')
            label = 'completed'
        else:
            label = 'recent'
        orders = query.order_by(Transaction.created_at.desc(), Transaction.id.desc()).limit(5).all()
        if not orders:
            return f'No {label} personal BDOZ orders were found. Customer-link and PMU orders are not included.'
        return (f'Your latest {label} personal BDOZ orders (up to 5):\n'
                + '\n'.join(_order_line(order) for order in orders)
                + '\nThese are stored statuses, not live provider checks. Customer-link and PMU orders are not included.')

    if re.search(r'\b(my account|my profile|my username|my email|my role|who am i)\b', text):
        return (f'Your BDOZ account: {user.username}\nEmail: {user.email}\nRole: {user.role}.'
                f'\nAccount: {"active" if user.is_active else "inactive"}; '
                f'{"approved" if user.is_approved else "not approved"}.'
                f'\nEmail two-factor authentication: {"enabled" if user.two_fa_enabled else "disabled"}.')
    return None


@ai_bp.route('/ai-chat')
@login_required
def index():
    return render_template('dashboard/ai_chat.html')


@ai_bp.route('/ai-chat/reset', methods=['POST'])
@login_required
def reset():
    session.pop('ai_chat_history', None)
    session.pop('ai_chat_last_active', None)
    session.pop('ai_last_ticket_check', None)
    return jsonify({'status': 'ok'})


@ai_bp.route('/ai-chat/verify-number', methods=['POST'])
@login_required
def verify_number():
    return jsonify({'error': 'BDOZ AI is read-only. Use the dashboard for number verification.'}), 403


@ai_bp.route('/ai-chat/api', methods=['POST'])
@login_required
def api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'A message is required.'}), 400
    message = data.get('message', '')
    action = data.get('action', '')
    if not isinstance(message, str) or not isinstance(action, str):
        return jsonify({'error': 'Invalid message or action.'}), 400
    message, action = message.strip(), action.strip().lower()
    if len(message) > 2000:
        return jsonify({'error': 'Messages must be 2000 characters or fewer.'}), 400
    if not message and not action:
        return jsonify({'error': 'Message or action is required.'}), 400
    if action not in ('', 'check_failed_orders', 'check_pending_orders'):
        return jsonify({'error': 'BDOZ AI is read-only and cannot perform that action.'}), 400
    if not _check_rate_limit(current_user.id):
        return jsonify({'error': 'Too many requests. Please wait a minute.'}), 429
    try:
        answer = _database_answer(message, current_user) if not action else None
        if answer is None:
            answer = _account_answer(message, action, current_user)
        if answer is None:
            guides = search(message, limit=1)
            answer = (f'Related BDOZ guide: {guides[0].title}\n{guides[0].content}' if guides else
                      'I could not find an answer in the local guides. I can help with '
                      'supported BDOZ features and account questions, but I cannot answer '
                      'general knowledge questions. For site help, contact support at /support.')
        response = jsonify({'reply': answer})
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        logger.exception('BDOZ AI local lookup failed for user_id=%s', current_user.id)
        return jsonify({'error': 'Account information is temporarily unavailable. Please try again later.'}), 503
