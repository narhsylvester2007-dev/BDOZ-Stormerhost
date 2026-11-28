from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app.models import CheckerPrice, CheckerTransaction, Wallet
from app.services.datamart import purchase_checker, get_products, get_order_status
from app import db
from decimal import Decimal
import secrets

checker_bp = Blueprint('checker', __name__)

@checker_bp.route('/checker')
@login_required
def index():
    prices = {p.checker_type: p for p in CheckerPrice.query.filter_by(is_active=True).all()}
    recent = CheckerTransaction.query.filter_by(user_id=current_user.id)\
        .order_by(CheckerTransaction.created_at.desc()).limit(10).all()
    # Resolve wallet balance — admins share the first admin's wallet
    from decimal import Decimal
    if current_user.role == 'admin':
        from app.models import User as _User
        first_admin = _User.query.filter_by(role='admin').order_by(_User.id).first()
        wallet_user = first_admin if first_admin else current_user
        wallet_balance = wallet_user.wallet.balance if wallet_user.wallet else Decimal('0.00')
    else:
        wallet_balance = current_user.wallet.balance if current_user.wallet else Decimal('0.00')
    return render_template('dashboard/checker.html', prices=prices, recent=recent,
                           wallet_balance=wallet_balance)

@checker_bp.route('/checker/buy', methods=['POST'])
@login_required
def buy():
    checker_type = request.form.get('checker_type', '').upper()
    phone        = request.form.get('phone', '').strip()

    price_obj = CheckerPrice.query.filter_by(checker_type=checker_type, is_active=True).first()
    if not price_obj:
        flash('Checker type not available', 'error')
        return redirect(url_for('checker.index'))

    amount = Decimal(str(price_obj.price))

    # Admins share the first admin's wallet
    if current_user.role == 'admin':
        from app.models import User as _User
        first_admin = _User.query.filter_by(role='admin').order_by(_User.id).first()
        wallet_uid = first_admin.id if first_admin else current_user.id
    else:
        wallet_uid = current_user.id
    wallet = Wallet.query.filter_by(user_id=wallet_uid).with_for_update().first()
    if not wallet or wallet.balance < amount:
        flash('Insufficient wallet balance. Please top up.', 'error')
        return redirect(url_for('checker.index'))

    wallet.balance -= amount
    reference = f'CHK_{secrets.token_hex(8).upper()}'
    # Guard against duplicate submissions within 15 seconds
    from datetime import datetime, timedelta
    recent_dup = CheckerTransaction.query.filter_by(
        user_id=current_user.id, checker_type=checker_type, phone_number=phone
    ).filter(
        CheckerTransaction.created_at >= datetime.utcnow() - timedelta(seconds=15)
    ).first()
    if recent_dup:
        flash('Duplicate request detected. Please wait before trying again.', 'error')
        wallet.balance += amount
        db.session.commit()
        return redirect(url_for('checker.index'))
    tx = CheckerTransaction(
        user_id=current_user.id, reference=reference,
        checker_type=checker_type, phone_number=phone,
        amount=amount, status='pending', payment_method='wallet'
    )
    db.session.add(tx)
    db.session.commit()

    result = purchase_checker(checker_type, phone, reference, skip_sms=False)

    if result.get('status') == 'success':
        data = result.get('data', {})
        tx.status = 'completed'
        tx.serial_number = data.get('serialNumber', '') or data.get('serial', '')
        tx.pin = data.get('pin', '') or data.get('Pin', '')
        # Store DataMart's own reference for order-status lookups
        tx.datamart_ref = data.get('reference', '') or data.get('purchaseId', '') or reference
        db.session.commit()
        flash(f'✅ {checker_type} checker purchased! Serial: {tx.serial_number} | PIN: {tx.pin}', 'completed')
    else:
        tx.status = 'failed'
        wallet.balance += amount  # refund
        db.session.commit()
        flash(f"Purchase failed: {result.get('message', 'Unknown error')}", 'error')

    return redirect(url_for('checker.index'))

@checker_bp.route('/checker/status/<reference>')
@login_required
def status(reference):
    tx = CheckerTransaction.query.filter_by(
        reference=reference, user_id=current_user.id
    ).first_or_404()
    result = get_order_status(tx.datamart_ref or reference)
    return jsonify({'transaction': {
        'reference': tx.reference,
        'checker_type': tx.checker_type,
        'status': tx.status,
        'serial_number': tx.serial_number,
        'pin': tx.pin,
        'datamart': result
    }})

# Admin: all checker purchase history
@checker_bp.route('/admin/checker-history')
@login_required
def admin_checker_history():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import User as _User
    from app.routes.dashboard import _resolve_wallet_balance

    search        = request.args.get('q', '').strip()
    status_filter = request.args.get('status', '').strip()
    type_filter   = request.args.get('type', '').strip()
    page          = request.args.get('page', 1, type=int)

    query = CheckerTransaction.query
    if status_filter:
        query = query.filter_by(status=status_filter)
    if type_filter:
        query = query.filter_by(checker_type=type_filter)
    if search:
        user_ids = [u.id for u in _User.query.filter(_User.username.ilike(f'%{search}%')).all()]
        query = query.filter(db.or_(
            CheckerTransaction.reference.ilike(f'%{search}%'),
            CheckerTransaction.phone_number.ilike(f'%{search}%'),
            CheckerTransaction.user_id.in_(user_ids)
        ))

    pagination = query.order_by(CheckerTransaction.created_at.desc()).paginate(
        page=page, per_page=25, error_out=False)
    purchases = pagination.items
    total = pagination.total
    
    # Revenue: only completed purchases
    total_revenue = float(db.session.query(db.func.sum(CheckerTransaction.amount))
        .filter(CheckerTransaction.status == 'completed').scalar() or 0)
    
    user_ids_needed = list({tx.user_id for tx in purchases})
    user_map = {u.id: u.username for u in _User.query.filter(_User.id.in_(user_ids_needed)).all()}

    return render_template('dashboard/admin_checker_history.html',
                           purchases=purchases, pagination=pagination,
                           total=total, total_revenue=total_revenue,
                           user_map=user_map, search=search,
                           status_filter=status_filter, type_filter=type_filter,
                           wallet_balance=_resolve_wallet_balance())


# Admin: manage checker prices
@checker_bp.route('/admin/checker-prices')
@login_required
def admin_checker_prices():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    prices = CheckerPrice.query.all()
    from app.models import User as _User
    from app.routes.dashboard import _resolve_wallet_balance
    return render_template('dashboard/admin_checker_prices.html', prices=prices,
                           wallet_balance=_resolve_wallet_balance())


@checker_bp.route('/admin/checker-status', methods=['POST'])
@login_required
def admin_set_checker_status():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    data      = request.get_json(silent=True) or {}
    tx_id     = data.get('tx_id')
    new_status = data.get('status', '').strip()
    if new_status not in ('completed', 'pending', 'failed'):
        return jsonify({'error': 'Invalid status'}), 400
    tx = CheckerTransaction.query.get(tx_id)
    if not tx:
        return jsonify({'error': 'Not found'}), 404
    tx.status = new_status
    db.session.commit()
    return jsonify({'success': True})


@checker_bp.route('/admin/checker-fetch-pin', methods=['POST'])
@login_required
def admin_fetch_pin():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    data = request.get_json(silent=True) or {}
    tx = CheckerTransaction.query.get(data.get('tx_id'))
    if not tx:
        return jsonify({'error': 'Not found'}), 404

    # Try using datamart_ref first, fall back to our reference
    ref = tx.datamart_ref or tx.reference
    result = get_order_status(ref)

    if result.get('status') != 'success':
        return jsonify({'error': result.get('message', 'DataMart error')}), 400

    order_data = result.get('data', {})
    serial = order_data.get('serialNumber', '') or order_data.get('serial', '')
    pin    = order_data.get('pin', '') or order_data.get('Pin', '')

    if not serial and not pin:
        return jsonify({'error': 'No serial/PIN in DataMart response'}), 400

    tx.serial_number = serial
    tx.pin = pin
    tx.status = 'completed'
    db.session.commit()
    return jsonify({'success': True, 'serial': serial, 'pin': pin})


@checker_bp.route('/admin/checker-stock', methods=['POST'])
@login_required
def toggle_checker_stock():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    data = request.get_json(silent=True) or {}
    price_obj = CheckerPrice.query.get(data.get('price_id'))
    if not price_obj:
        return jsonify({'error': 'Not found'}), 404
    price_obj.is_active = bool(data.get('is_active', True))
    db.session.commit()
    return jsonify({'success': True})


@checker_bp.route('/admin/checker-prices/save', methods=['POST'])
@login_required
def save_checker_price():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    checker_type = request.form.get('checker_type', '').upper()
    price_val    = request.form.get('price', '0')
    existing = CheckerPrice.query.filter_by(checker_type=checker_type).first()
    if existing:
        existing.price = Decimal(price_val)
        existing.is_active = True
    else:
        db.session.add(CheckerPrice(checker_type=checker_type, price=Decimal(price_val)))
    db.session.commit()
    flash(f'{checker_type} price set to GH₵{price_val}', 'completed')
    return redirect(url_for('checker.admin_checker_prices'))
