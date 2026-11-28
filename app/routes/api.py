from flask import Blueprint, request, jsonify
from app.models import User, Wallet, Transaction, WithdrawalRequest
from app.services.elsbee import place_order
from app import db
from decimal import Decimal
from functools import wraps
from datetime import datetime
import secrets
import re as _re

api_bp = Blueprint('api', __name__)

@api_bp.route('/', methods=['GET'], strict_slashes=False)
def api_index():
    return jsonify({
        'status': 1,
        'message': 'Best Data Offer Zone API v1 is active',
        'version': '1.0.0'
    })

_rate_cache = {}

def _check_rate_limit(user_id, limit=60, window=60):
    now = datetime.utcnow()
    key = f'api_{user_id}'
    hits = _rate_cache.get(key, [])
    hits = [t for t in hits if (now - t).total_seconds() < window]
    if len(hits) >= limit:
        return False
    hits.append(now)
    _rate_cache[key] = hits
    return True

def require_api_key(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        key = request.headers.get('X-API-KEY') or request.args.get('api_key')
        user = User.query.filter_by(api_key=key).first()
        if not user:
            return jsonify({'status': 0, 'message': 'Invalid API key'}), 401
        request.api_user = user
        return f(*args, **kwargs)
    return decorated

@api_bp.route('/balance', methods=['GET'])
@api_bp.route('/balance/<msisdn>', methods=['GET'])
@require_api_key
def api_balance(msisdn=None):
    if msisdn:
        # If msisdn is provided, find that specific user
        from app.routes.ussd import _get_user_by_phone
        target_user = _get_user_by_phone(msisdn)
        if not target_user:
            return jsonify({'status': 0, 'message': 'User not found'}), 404
        wallet_user_id = target_user.id
    else:
        # Default to the authenticated API user
        user = request.api_user
        if user.role == 'admin':
            from app.models import User as UserModel
            first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
            wallet_user_id = first_admin.id if first_admin else user.id
        else:
            wallet_user_id = user.id

    wallet = Wallet.query.filter_by(user_id=wallet_user_id).first()
    topup = float(wallet.balance) if wallet else 0
    commission = float(wallet.safe_commission_balance) if wallet else 0
    return jsonify({
        'status': 1,
        'top_up_balance': topup,
        'commission_balance': commission,
        'balance': topup  # backwards compatibility
    })

@api_bp.route('/order', methods=['POST'])
@require_api_key
def api_order_alias():
    """
    Alias for POST /buy to match specific USSD gateway requirements.
    Payload: { msisdn, operator, bundleCode, amount, agentCode }
    """
    data = request.get_json()
    # Map requested fields to existing logic
    mapped_data = {
        'customer_number': data.get('msisdn'),
        'network': data.get('operator'),
        'volume': data.get('bundleCode'),
        'amount': data.get('amount'),
        'agent_code': data.get('agentCode')
    }
    return api_buy_logic(mapped_data)

def api_buy_logic(data):
    user = request.api_user
    if not _check_rate_limit(user.id):
        return jsonify({'status': 0, 'message': 'Rate limit exceeded. Max 60 requests per minute.'}), 429

    network    = str(data.get('network', '')).upper()
    volume     = str(data.get('volume', ''))
    recipient  = str(data.get('customer_number', '')).strip()
    agent_code = str(data.get('agent_code', '')).strip()

    if not all([network, volume, recipient]):
        return jsonify({'status': 0, 'message': 'Missing required fields'}), 400

    # Validate phone number format - must be exactly 10 digits starting with 0 (e.g., 0241899321)
    if not _re.match(r'^0[0-9]{9}$', recipient):
        return jsonify({'status': 0, 'message': 'Invalid phone number format. Use format like 0241899321 (10 digits, starting with 0)'}), 400

    # Resolve agent/vendor if code is provided
    sold_by_id = None
    if agent_code and agent_code != '1':
        from app.routes.ussd import _get_vendor
        vendor = _get_vendor(agent_code)
        if vendor:
            sold_by_id = vendor.id

    from app.routes.dashboard import _network_mismatch_error
    mismatch = _network_mismatch_error(network, recipient)
    if mismatch:
        return jsonify({'status': 0, 'message': mismatch}), 400

    from app.services.provider import _duplicate_order_exists
    dup_tx = _duplicate_order_exists(recipient, network)
    if dup_tx:
        return jsonify({
            'status': 0,
            'message': f'Active order exists today (ref: {dup_tx.reference}).'
        }), 400

    wallet = Wallet.query.filter_by(user_id=user.id).with_for_update().first()

    from app.services.commission import get_admin_user, get_price
    admin = get_admin_user()
    if not admin:
        return jsonify({'status': 0, 'message': 'Service unavailable'}), 503
    
    bundle_price = get_price(admin.id, network, volume, 'api')
    if not bundle_price:
        return jsonify({'status': 0, 'message': 'Package not available'}), 400
    amount = Decimal(str(bundle_price))

    if not wallet or wallet.balance < amount:
        return jsonify({'status': 0, 'message': 'Insufficient balance'}), 402

    wallet.balance -= amount
    reference = f'API_{secrets.token_hex(8).upper()}'
    tx = Transaction(
        user_id=user.id, reference=reference, network=network,
        volume=volume, recipient=recipient, amount=amount,
        status='pending', payment_method='api',
        sold_by=sold_by_id
    )
    db.session.add(tx)
    db.session.flush()

    from app.services.provider import place_order
    result = place_order(network, volume, recipient, reference)
    if result.get('status') == 1:
        tx.status = 'pending'
        tx.datawax_order = str(result.get('order_id', ''))
        tx.provider = result.get('provider', tx.provider or 'elsbee')
        from app.services.commission import maybe_pay_referral_bonus
        maybe_pay_referral_bonus(user)
        db.session.commit()
        return jsonify({'status': 1, 'message': 'Order placed', 'reference': reference, 'order_id': tx.datawax_order})
    else:
        tx.status = 'failed'
        wallet.balance += amount
        tx.wallet_refunded = True
        db.session.commit()
        return jsonify({'status': 0, 'message': result.get('message', 'Order failed')}), 400

@api_bp.route('/buy', methods=['POST'])
@require_api_key
def api_buy():
    return api_buy_logic(request.get_json())

@api_bp.route('/order/<id>', methods=['GET'])
@require_api_key
def api_order_status_alias(id):
    """Alias for GET /order-status?ref={id}"""
    # Look up transaction in DB first
    tx = Transaction.query.filter_by(reference=id).first() or \
         Transaction.query.filter_by(datawax_order=id).first()

    if tx and tx.price_type == 'pmu':
        return jsonify({'status': 0, 'message': 'Order not found'}), 404
    if tx:
        from app.services.provider import get_order_status as provider_get_status
        from app.routes.webhook import _apply_status_update
        provider_ref = tx.datawax_order or tx.reference
        result = provider_get_status(provider_ref, tx.provider or 'elsbee')
        if result.get('status') == 'success':
            raw = (result.get('data') or {}).get('status', '')
            _apply_status_update(tx, raw)
        return jsonify({
            'status': 1,
            'order_status': tx.status,
            'reference': tx.reference,
            'network': tx.network,
            'volume': tx.volume,
            'recipient': tx.recipient
        })

    return jsonify({'status': 0, 'message': 'Order not found'}), 404

@api_bp.route('/networks', methods=['GET'])
@require_api_key
def api_networks():
    from app.models import SiteConfig
    mtn = SiteConfig.get('provider_MTN', 'elsbee')
    at = SiteConfig.get('provider_AT', 'elsbee')
    tel = SiteConfig.get('provider_TEL', 'elsbee')
    return jsonify({
        'status': 1,
        'networks': [
            {'name': 'MTN', 'slug': 'MTN', 'provider': mtn},
            {'name': 'AirtelTigo', 'slug': 'AT', 'provider': at},
            {'name': 'Telecel', 'slug': 'TEL', 'provider': tel}
        ]
    })

@api_bp.route('/user', methods=['GET'])
@require_api_key
def api_user():
    user = request.api_user
    if user.role == 'admin':
        from app.models import User as UserModel
        first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
        wallet_user = first_admin if first_admin else user
    else:
        wallet_user = user
        
    wallet = wallet_user.wallet
    return jsonify({
        'status': 1,
        'username': user.username,
        'email': user.email,
        'role': user.role,
        'balance': float(wallet.balance) if wallet else 0,
        'commission_balance': float(wallet.safe_commission_balance) if wallet else 0
    })

@api_bp.route('/checker/prices', methods=['GET'])
@require_api_key
def api_checker_prices():
    from app.models import CheckerPrice
    prices = CheckerPrice.query.filter_by(is_active=True).all()
    return jsonify({
        'status': 1,
        'prices': [{'type': p.checker_type, 'price': float(p.price)} for p in prices]
    })

@api_bp.route('/checker/buy', methods=['POST'])
@require_api_key
def api_checker_buy():
    user = request.api_user
    data = request.get_json()
    checker_type = data.get('type', '').upper()
    phone = data.get('phone', '').strip()

    if not all([checker_type, phone]):
        return jsonify({'status': 0, 'message': 'Missing required fields'}), 400

    from app.models import CheckerPrice, CheckerTransaction, Wallet
    price_obj = CheckerPrice.query.filter_by(checker_type=checker_type, is_active=True).first()
    if not price_obj:
        return jsonify({'status': 0, 'message': 'Checker type not available'}), 400

    amount = price_obj.price
    if user.role == 'admin':
        from app.models import User as UserModel
        first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
        wallet_uid = first_admin.id if first_admin else user.id
    else:
        wallet_uid = user.id
        
    wallet = Wallet.query.filter_by(user_id=wallet_uid).with_for_update().first()
    if not wallet or wallet.balance < amount:
        return jsonify({'status': 0, 'message': 'Insufficient balance'}), 402

    wallet.balance -= amount
    reference = f'API_CHK_{secrets.token_hex(8).upper()}'
    tx = CheckerTransaction(
        user_id=user.id, reference=reference,
        checker_type=checker_type, phone_number=phone,
        amount=amount, status='pending', payment_method='api'
    )
    db.session.add(tx)
    db.session.commit()

    from app.services.datamart import purchase_checker
    result = purchase_checker(checker_type, phone, reference, skip_sms=False)

    if result.get('status') == 'success':
        res_data = result.get('data', {})
        tx.status = 'completed'
        tx.serial_number = res_data.get('serialNumber', '') or res_data.get('serial', '')
        tx.pin = res_data.get('pin', '') or res_data.get('Pin', '')
        tx.datamart_ref = res_data.get('reference', '') or res_data.get('purchaseId', '')
        db.session.commit()
        return jsonify({
            'status': 1,
            'message': 'Purchase successful',
            'serial': tx.serial_number,
            'pin': tx.pin,
            'reference': reference
        })
    else:
        tx.status = 'failed'
        wallet.balance += amount
        db.session.commit()
        return jsonify({'status': 0, 'message': result.get('message', 'Purchase failed')}), 400

@api_bp.route('/checker/status', methods=['GET'])
@require_api_key
def api_checker_status():
    ref = request.args.get('ref', '').strip()
    if not ref:
        return jsonify({'status': 0, 'message': 'Missing ref'}), 400
        
    from app.models import CheckerTransaction
    tx = CheckerTransaction.query.filter_by(reference=ref).first()
    if not tx:
        return jsonify({'status': 0, 'message': 'Transaction not found'}), 404
        
    return jsonify({
        'status': 1,
        'order_status': tx.status,
        'serial': tx.serial_number,
        'pin': tx.pin,
        'type': tx.checker_type,
        'phone': tx.phone_number
    })

@api_bp.route('/smm/services', methods=['GET'])
@require_api_key
def api_smm_services():
    from app.routes.subscriptions import _load_smm_services
    services = _load_smm_services()
    return jsonify({
        'status': 1,
        'services': services
    })

@api_bp.route('/smm/buy', methods=['POST'])
@require_api_key
def api_smm_buy():
    user = request.api_user
    data = request.get_json()
    service_id = str(data.get('service_id', '')).strip()
    quantity = data.get('quantity', 0)
    link = data.get('link', '').strip()

    if not all([service_id, quantity, link]):
        return jsonify({'status': 0, 'message': 'Missing required fields'}), 400

    try:
        quantity = int(quantity)
        if quantity < 1: raise ValueError
    except:
        return jsonify({'status': 0, 'message': 'Invalid quantity'}), 400

    from app.routes.subscriptions import _load_smm_services
    services = _load_smm_services()
    svc = next((s for s in services if str(s['service_id']) == service_id), None)
    if not svc:
        return jsonify({'status': 0, 'message': 'Service not available'}), 400

    if quantity < svc['min_qty'] or quantity > svc['max_qty']:
        return jsonify({'status': 0, 'message': f"Quantity must be {svc['min_qty']}-{svc['max_qty']}"}), 400

    amount = (Decimal(str(svc['price_ghs'])) * quantity / 1000).quantize(Decimal('0.01')) + Decimal('3.00')
    
    if user.role == 'admin':
        from app.models import User as UserModel
        first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
        wallet_uid = first_admin.id if first_admin else user.id
    else:
        wallet_uid = user.id

    from app.models import Wallet, SubscriptionOrder
    wallet = Wallet.query.filter_by(user_id=wallet_uid).with_for_update().first()
    if not wallet or wallet.balance < amount:
        return jsonify({'status': 0, 'message': 'Insufficient balance'}), 402

    wallet.balance -= amount
    reference = f'API_SMM_{secrets.token_hex(8).upper()}'
    order = SubscriptionOrder(
        reference=reference,
        service_id=service_id,
        service_name=svc['name'],
        quantity=quantity,
        link=link,
        amount=amount,
        status='pending',
        payment_method='api',
        customer_email=user.email
    )
    db.session.add(order)
    db.session.commit()

    from app.services.yoyomedia import place_order as yoyo_place
    result = yoyo_place(service_id=service_id, quantity=quantity, link=link)

    if result['status'] == 'success':
        order.yoyomedia_order = result['order_id']
        order.status = 'processing'
        db.session.commit()
        return jsonify({'status': 1, 'message': 'Order placed', 'reference': reference, 'order_id': order.yoyomedia_order})
    else:
        order.status = 'failed'
        wallet.balance += amount
        db.session.commit()
        return jsonify({'status': 0, 'message': result.get('message', 'Order failed')}), 400

@api_bp.route('/smm/status', methods=['GET'])
@require_api_key
def api_smm_status():
    ref = request.args.get('ref', '').strip()
    if not ref:
        return jsonify({'status': 0, 'message': 'Missing ref'}), 400
        
    from app.models import SubscriptionOrder
    order = SubscriptionOrder.query.filter_by(reference=ref).first()
    if not order:
        return jsonify({'status': 0, 'message': 'Order not found'}), 404
        
    if order.status == 'processing' and order.yoyomedia_order:
        from app.services.yoyomedia import get_order_status
        res = get_order_status(order.yoyomedia_order)
        if res['status'] == 'success':
            new_status = res['data']['status']
            if new_status != order.status:
                order.status = new_status
                db.session.commit()
                
    return jsonify({
        'status': 1,
        'order_status': order.status,
        'service': order.service_name,
        'quantity': order.quantity,
        'link': order.link
    })



@api_bp.route('/bundles', methods=['GET'])
@require_api_key
def api_bundles():
    from app.models import BundlePrice
    from app.services.commission import get_admin_user
    admin = get_admin_user()
    if not admin:
        return jsonify({'status': 0, 'message': 'Service unavailable'}), 503
    
    # Get all active 'api' tier prices
    prices = BundlePrice.query.filter_by(
        owner_id=admin.id, 
        price_type='api', 
        is_active=True
    ).all()
    
    bundles = []
    for p in prices:
        bundles.append({
            'network': p.network,
            'volume': p.volume,
            'price': float(p.price)
        })
    
    return jsonify({
        'status': 1, 
        'bundles': bundles
    })

@api_bp.route('/transactions', methods=['GET'])
@require_api_key
def api_transactions():
    txs = Transaction.query.filter_by(user_id=request.api_user.id).order_by(Transaction.created_at.desc()).limit(20).all()
    return jsonify({'status': 1, 'transactions': [
        {'reference': t.reference, 'network': t.network, 'volume': t.volume,
         'recipient': t.recipient, 'amount': float(t.amount), 'status': t.status,
         'date': t.created_at.isoformat()} for t in txs
    ]})


@api_bp.route('/order-status', methods=['GET'])
@require_api_key
def api_order_status():
    ref = request.args.get('ref', '').strip()
    if not ref:
        return jsonify({'status': 'error', 'message': 'Missing ref'}), 400

    # Look up transaction in DB first (by reference or datawax_order)
    tx = Transaction.query.filter(
        db.or_(Transaction.reference == ref, Transaction.original_reference == ref)
    ).first() or \
         Transaction.query.filter_by(datawax_order=ref).first()

    if tx:
        from app.services.provider import get_order_status as provider_get_status
        from app.routes.webhook import _apply_status_update
        provider_ref = tx.datawax_order or tx.reference
        result = provider_get_status(provider_ref, tx.provider or 'elsbee')
        if result.get('status') == 'success':
            raw = (result.get('data') or {}).get('status', '')
            _apply_status_update(tx, raw)
        return jsonify({'status': tx.status, 'reference': tx.reference})

    # No DB record — query ElsBee directly
    from app.services.elsbee import get_order_status
    result = get_order_status(ref)
    if result.get('status') == 'success':
        order_status = (result.get('data') or {}).get('status', 'unknown')
    else:
        order_status = 'unknown'
    return jsonify({'status': order_status, 'raw': result})


def _api_wallet_balances(user):
    if user.role == 'admin':
        from app.models import User as UserModel
        first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
        wallet_user = first_admin if first_admin else user
    else:
        wallet_user = user
    wallet = Wallet.query.filter_by(user_id=wallet_user.id).first()
    topup = float(wallet.balance) if wallet else 0
    commission = float(wallet.safe_commission_balance) if wallet else 0
    return topup, commission


def _api_withdrawal_min():
    from app.models import SiteConfig
    try:
        val = Decimal(SiteConfig.get('withdrawal_min', '20'))
        return val if val > 0 else Decimal('20.00')
    except Exception:
        return Decimal('20.00')


def _api_withdrawal_limit():
    from app.models import SiteConfig
    try:
        val = Decimal(SiteConfig.get('withdrawal_limit', '0'))
        return val if val > 0 else Decimal('0.00')
    except Exception:
        return Decimal('0.00')


@api_bp.route('/withdrawals', methods=['POST'])
@require_api_key
def api_create_withdrawal():
    user = request.api_user
    data = request.get_json(silent=True) or {}

    amount = data.get('amount')
    phone_number = str(data.get('phoneNumber', '')).strip()
    network = str(data.get('network', '')).upper()
    recipient_name = str(data.get('recipientName', '')).strip()
    client_ref = str(data.get('clientRef', '')).strip()

    if not amount or not phone_number or not network:
        return jsonify({'status': 0, 'message': 'Missing required fields: amount, phoneNumber, network'}), 400

    try:
        amount = Decimal(str(amount))
    except Exception:
        return jsonify({'status': 0, 'message': 'Invalid amount'}), 400

    if amount < _api_withdrawal_min():
        return jsonify({'status': 0, 'message': f'Minimum withdrawal is GH₵{_api_withdrawal_min()}'}), 400

    limit = _api_withdrawal_limit()
    if limit > 0 and amount > limit:
        return jsonify({'status': 0, 'message': f'Maximum withdrawal is GH₵{limit}'}), 400

    if len(phone_number) < 10:
        return jsonify({'status': 0, 'message': 'Enter a valid mobile money number'}), 400

    fee = (amount * Decimal('0.025')).quantize(Decimal('0.01'))
    total_charge = amount + fee

    if user.role == 'admin':
        from app.models import User as UserModel
        first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
        wallet_uid = first_admin.id if first_admin else user.id
    else:
        wallet_uid = user.id

    wallet = Wallet.query.filter_by(user_id=wallet_uid).with_for_update().first()
    if not wallet:
        return jsonify({'status': 0, 'message': 'Wallet not found'}), 400

    if user.role == 'admin':
        if wallet.balance < total_charge:
            return jsonify({'status': 0, 'message': f'Insufficient wallet balance. Required: GH₵{total_charge:.2f} (includes GH₵{fee:.2f} fee)'}), 400
        wallet.balance -= total_charge
    else:
        commission = wallet.commission_balance if wallet.commission_balance is not None else Decimal('0.00')
        if commission < total_charge:
            return jsonify({'status': 0, 'message': f'Insufficient commission balance. Required: GH₵{total_charge:.2f} (includes GH₵{fee:.2f} fee)'}), 400
        wallet.commission_balance = commission - total_charge

    wr = WithdrawalRequest(
        user_id=user.id,
        amount=amount,
        momo_number=phone_number,
        momo_network=network,
        status='pending'
    )
    db.session.add(wr)
    db.session.commit()

    try:
        from app.routes.withdrawal import send_withdrawal_email
        send_withdrawal_email(wr)
    except Exception:
        pass

    return jsonify({
        'status': 'success',
        'data': {
            'reference': f'WD_{wr.id}',
            'clientRef': client_ref,
            'status': 'pending',
            'amount': float(amount),
            'fee': float(fee),
            'feePercent': 2.5,
            'totalCharged': float(total_charge),
            'recipient': {
                'phone': phone_number,
                'network': network,
                'name': recipient_name or user.username
            },
            'createdAt': wr.created_at.isoformat()
        }
    }), 201


@api_bp.route('/withdrawals', methods=['GET'])
@require_api_key
def api_list_withdrawals():
    user = request.api_user
    status = request.args.get('status', '').strip()
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    page = int(request.args.get('page', 1))
    limit = min(int(request.args.get('limit', 20)), 100)

    q = WithdrawalRequest.query.filter_by(user_id=user.id)
    if status:
        q = q.filter_by(status=status)

    if date_from:
        try:
            from_date = datetime.fromisoformat(date_from)
            q = q.filter(WithdrawalRequest.created_at >= from_date)
        except Exception:
            pass

    if date_to:
        try:
            to_date = datetime.fromisoformat(date_to)
            q = q.filter(WithdrawalRequest.created_at <= to_date)
        except Exception:
            pass

    total = q.count()
    withdrawals = q.order_by(WithdrawalRequest.created_at.desc()).paginate(page=page, per_page=limit, error_out=False)

    return jsonify({
        'status': 'success',
        'data': {
            'withdrawals': [
                {
                    'reference': f'WD_{w.id}',
                    'amount': float(w.amount),
                    'fee': float((Decimal(str(w.amount)) * Decimal('0.025')).quantize(Decimal('0.01'))),
                    'status': w.status,
                    'network': w.momo_network,
                    'phone': w.momo_number,
                    'note': w.note,
                    'createdAt': w.created_at.isoformat()
                }
                for w in withdrawals.items
            ],
            'summary': {
                'count': total,
                'totalAmount': float(sum(w.amount for w in withdrawals.items if w.status == 'approved')),
                'completedCount': sum(1 for w in withdrawals.items if w.status == 'approved'),
                'completedAmount': float(sum(w.amount for w in withdrawals.items if w.status == 'approved'))
            },
            'filters': {
                'status': status,
                'from': date_from,
                'to': date_to
            },
            'pagination': {
                'page': page,
                'limit': limit,
                'total': total,
                'pages': withdrawals.pages
            }
        }
    })


@api_bp.route('/withdrawals/<reference>', methods=['GET'])
@require_api_key
def api_get_withdrawal(reference):
    user = request.api_user
    wr_id = reference.replace('WD_', '')
    try:
        wr_id = int(wr_id)
    except Exception:
        return jsonify({'status': 0, 'message': 'Invalid reference format'}), 400

    wr = WithdrawalRequest.query.filter_by(id=wr_id, user_id=user.id).first()
    if not wr:
        return jsonify({'status': 0, 'message': 'Withdrawal not found'}), 404

    fee = (Decimal(str(wr.amount)) * Decimal('0.025')).quantize(Decimal('0.01'))
    return jsonify({
        'status': 'success',
        'data': {
            'reference': f'WD_{wr.id}',
            'status': wr.status,
            'amount': float(wr.amount),
            'fee': float(fee),
            'feePercent': 2.5,
            'totalCharged': float(wr.amount + fee),
            'recipient': {
                'phone': wr.momo_number,
                'network': wr.momo_network,
                'name': wr.user.username
            },
            'note': wr.note,
            'createdAt': wr.created_at.isoformat()
        }
    })


@api_bp.route('/withdrawals/meta/limits', methods=['GET'])
@require_api_key
def api_withdrawal_limits():
    user = request.api_user
    topup, commission = _api_wallet_balances(user)
    min_wd = _api_withdrawal_min()
    max_wd = _api_withdrawal_limit()

    return jsonify({
        'status': 'success',
        'data': {
            'walletBalance': topup,
            'commissionBalance': commission,
            'feePercent': 2.5,
            'singleTxnLimit': float(max_wd) if max_wd > 0 else None,
            'dailyLimit': float(max_wd) if max_wd > 0 else None,
            'minWithdrawal': float(min_wd),
            'maxWithdrawal': float(max_wd) if max_wd > 0 else None
        }
    })
