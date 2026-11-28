from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app.models import Wallet, Transaction, SiteConfig
from app import db
from decimal import Decimal
import secrets, os

topup_bp = Blueprint('topup', __name__)

PAYSTACK_PUBLIC = os.environ.get('PAYSTACK_PUBLIC_KEY', '')
MOOLRE_PUBLIC_KEY = os.environ.get('MOOLRE_PUBLIC_API_KEY', '')
MOOLRE_ACCOUNT_NUMBER = os.environ.get('MOOLRE_ACCOUNT_NUMBER', '')


@topup_bp.route('/wallet/topup')
@login_required
def topup_page():
    from app.models import User
    from decimal import Decimal
    
    # Resolve wallet balance — admins share the first admin's wallet
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        wallet_user = first_admin if first_admin else current_user
        wallet_balance = wallet_user.wallet.balance if wallet_user.wallet else Decimal('0.00')
    else:
        wallet_balance = current_user.wallet.balance if current_user.wallet else Decimal('0.00')
    
    payment_provider = SiteConfig.get('payment_provider', 'paystack')
    return render_template('dashboard/topup.html', 
                           paystack_key=PAYSTACK_PUBLIC,
                           moolre_public_key=MOOLRE_PUBLIC_KEY,
                           moolre_account_number=MOOLRE_ACCOUNT_NUMBER,
                           payment_provider=payment_provider,
                           wallet_balance=wallet_balance)


def _do_topup(user_id, paid_amount, payment_ref, email, payment_provider='paystack'):
    """Core topup logic — shared by real and test topup."""
    try:
        db.session.rollback()
    except Exception:
        pass

    # Check duplicate
    if payment_provider == 'paystack':
        existing = Transaction.query.filter_by(paystack_ref=payment_ref).first()
    else:
        existing = Transaction.query.filter_by(reference=payment_ref).first()
    if existing and existing.status == 'completed':
        return True, float(existing.amount), 'duplicate'

    # Pending top-up created before STK/Moolre — credit the intended amount (not the fee-inclusive paid)
    if existing and existing.status == 'awaiting_payment':
        wallet = Wallet.query.filter_by(user_id=existing.user_id).first()
        if not wallet:
            wallet = Wallet(user_id=existing.user_id, balance=Decimal('0.00'))
            db.session.add(wallet)
            db.session.flush()
        credit = Decimal(str(existing.amount or paid_amount))
        wallet.balance = wallet.balance + credit
        existing.status = 'completed'
        existing.payment_method = payment_provider
        db.session.commit()
        return True, float(wallet.balance), 'ok'

    wallet = Wallet.query.filter_by(user_id=user_id).first()
    if not wallet:
        wallet = Wallet(user_id=user_id, balance=Decimal('0.00'))
        db.session.add(wallet)
        db.session.flush()

    wallet.balance = wallet.balance + paid_amount

    # Keep reference short to fit VARCHAR(20) until migration widens it
    ref = f'TP{secrets.token_hex(8).upper()}'[:20]
    ps_ref = payment_ref[:20] if len(payment_ref) > 20 else payment_ref
    recip = email[:20] if len(email) > 20 else email

    tx = Transaction(
        user_id=user_id,
        reference=ref,
        network='TOPUP',
        volume='0',
        recipient=recip,
        amount=paid_amount,
        cost=paid_amount,
        profit=Decimal('0'),
        status='completed',
        payment_method=payment_provider,
        price_type='topup'
    )
    if payment_provider == 'paystack':
        tx.paystack_ref = ps_ref
    db.session.add(tx)
    db.session.commit()
    return True, float(wallet.balance), 'ok'


def _topup_user_id():
    if current_user.role == 'admin':
        from app.models import User as UserModel
        first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
        return first_admin.id if first_admin else current_user.id
    return current_user.id


def settle_topup(ref, paid=None):
    """Idempotent wallet credit after Paystack success. Credits tx.amount (no fee)."""
    tx = Transaction.query.filter_by(paystack_ref=ref).with_for_update().first()
    if not tx:
        tx = Transaction.query.filter_by(reference=ref).with_for_update().first()
    if not tx or tx.network != 'TOPUP':
        return {'status': 'error', 'message': 'Top-up not found'}
    if tx.status == 'completed':
        return {
            'status': 'success',
            'reference': tx.reference,
            'amount': float(tx.amount),
            'message': 'already credited',
        }
    ok, balance, st = _do_topup(tx.user_id, Decimal(str(tx.amount)), ref, tx.recipient or '', payment_provider='paystack')
    return {
        'status': 'success' if ok else 'failed',
        'reference': tx.reference,
        'amount': float(tx.amount),
        'balance': balance if st != 'duplicate' else None,
        'message': 'already credited' if st == 'duplicate' else 'Wallet credited',
    }


@topup_bp.route('/wallet/topup/init', methods=['POST'])
@login_required
def init_topup_order():
    data = request.get_json(silent=True) or {}
    try:
        amount = Decimal(str(data.get('amount') or '0'))
    except Exception:
        return jsonify({'error': 'Invalid amount'}), 400
    if amount < Decimal('1'):
        return jsonify({'error': 'Minimum top-up amount is GH₵1'}), 400

    from app.services.commission import add_paystack_fee
    uid = _topup_user_id()
    reference = ('TOPUP_' + secrets.token_hex(8).upper())[:32]
    try:
        db.session.rollback()
    except Exception:
        pass
    tx = Transaction(
        user_id=uid,
        reference=reference,
        network='TOPUP',
        volume='0',
        recipient=(current_user.email or '')[:20],
        amount=amount,
        cost=amount,
        profit=Decimal('0'),
        status='awaiting_payment',
        payment_method='paystack',
        price_type='topup',
        paystack_ref=reference,
    )
    db.session.add(tx)
    db.session.commit()
    charge = add_paystack_fee(amount)
    return jsonify({
        'reference': reference,
        'amount': float(amount),
        'charge_amount': float(charge),
    })


@topup_bp.route('/wallet/topup/charge-momo', methods=['POST'])
@login_required
def charge_topup_momo():
    data = request.get_json(silent=True) or {}
    reference = str(data.get('reference') or '').strip()
    payer = str(data.get('payer') or data.get('phone') or current_user.phone or '').strip()
    if not reference:
        return jsonify({'error': 'Missing reference'}), 400
    tx = Transaction.query.filter_by(reference=reference, network='TOPUP', status='awaiting_payment').first()
    if not tx:
        return jsonify({'error': 'Transaction not found'}), 404

    from app.services.commission import add_paystack_fee
    from app.services.paystack import charge_mobile_money, detect_momo_provider, normalize_local_phone
    payer = normalize_local_phone(payer)
    if len(payer) != 10 or not payer.startswith('0'):
        return jsonify({'error': 'Enter a valid 10-digit MoMo number to pay from'}), 400
    provider = detect_momo_provider(payer)
    if not provider:
        return jsonify({'error': 'Could not detect the MoMo network for that number'}), 400

    pesewas = int(round(float(add_paystack_fee(tx.amount)) * 100))
    try:
        result = charge_mobile_money(current_user.email, pesewas, tx.paystack_ref or tx.reference, payer, provider)
    except Exception as e:
        return jsonify({'error': 'Paystack charge failed: %s' % e}), 502

    gateway = ((result.get('data') or {}).get('status') or '').lower()
    if result.get('status') is True or gateway in ('pending', 'pay_offline', 'send_otp', 'open_url', 'success'):
        if gateway == 'success':
            settle_topup(tx.paystack_ref or tx.reference)
        return jsonify({
            'status': 'pending' if gateway != 'success' else 'success',
            'reference': tx.reference,
            'display_text': (result.get('data') or {}).get('display_text')
                or 'Dial the prompt on your phone and enter your MoMo PIN.',
        })
    msg = result.get('message') or (result.get('data') or {}).get('message') or 'Could not send MoMo prompt'
    return jsonify({'error': msg}), 400


@topup_bp.route('/wallet/topup/init-card', methods=['POST'])
@login_required
def init_topup_card():
    data = request.get_json(silent=True) or {}
    reference = str(data.get('reference') or '').strip()
    tx = Transaction.query.filter_by(reference=reference, network='TOPUP', status='awaiting_payment').first()
    if not tx:
        return jsonify({'error': 'Transaction not found'}), 404
    from app.services.commission import add_paystack_fee
    from app.services.paystack import initialize_card
    pesewas = int(round(float(add_paystack_fee(tx.amount)) * 100))
    callback_url = url_for('dashboard.wallet', _external=True)
    result = initialize_card(current_user.email, pesewas, tx.paystack_ref or tx.reference, callback_url)
    inner = result.get('data') or {}
    if result.get('status') is True and inner.get('access_code'):
        return jsonify({'access_code': inner.get('access_code'), 'reference': tx.reference})
    return jsonify({'error': result.get('message') or 'Could not start card checkout'}), 400


@topup_bp.route('/wallet/topup/check-status', methods=['GET'])
@login_required
def check_topup_status():
    import re as _re2
    reference = str(request.args.get('reference') or '').strip()
    if not _re2.match(r'^[A-Z0-9_\-]{8,48}$', reference, _re2.I):
        return jsonify({'status': 'error', 'message': 'Invalid reference'}), 400
    tx = Transaction.query.filter_by(reference=reference, network='TOPUP').first()
    if not tx:
        tx = Transaction.query.filter_by(paystack_ref=reference, network='TOPUP').first()
    if not tx:
        return jsonify({'status': 'error', 'message': 'Transaction not found'}), 404
    if tx.status == 'completed':
        return jsonify({'status': 'success', 'reference': tx.reference, 'amount': float(tx.amount)})
    if tx.status in ('failed', 'refunded'):
        return jsonify({'status': 'failed', 'message': 'Payment failed'})

    from app.services.paystack import verify_transaction
    try:
        verified = verify_transaction(tx.paystack_ref or tx.reference, timeout=5)
    except Exception:
        return jsonify({'status': 'pending', 'message': 'Waiting for confirmation...'})
    gateway = ((verified.get('data') or {}).get('status') or '').lower()
    if verified.get('status') is True and gateway == 'success':
        return jsonify(settle_topup(tx.paystack_ref or tx.reference))
    if gateway in ('failed', 'abandoned'):
        return jsonify({'status': 'failed', 'message': (verified.get('data') or {}).get('gateway_response') or 'Payment was cancelled'})
    return jsonify({'status': 'pending', 'message': 'Waiting for confirmation...'})


@topup_bp.route('/wallet/topup/moolre', methods=['POST'])
@login_required
def create_moolre_payment():
    from app.services.moolre import create_payment_link
    data = request.get_json(silent=True) or {}
    amount = data.get('amount')
    reference = str(data.get('reference', '')).strip() or f'TOPUP-{secrets.token_hex(4).upper()}'
    payer = str(data.get('payer') or data.get('phone') or current_user.phone or current_user.email or '').strip()

    # Validate amount
    try:
        amount_dec = Decimal(str(amount))
        if amount_dec < Decimal('1'):
            return jsonify({'error': 'Minimum top-up amount is GH₵1'})
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid amount'})

    # Record a pending top-up transaction so the webhook can resolve the user
    # and avoid double-crediting. The wallet is credited only on webhook/verify.
    try:
        db.session.rollback()
    except Exception:
        pass
    existing = Transaction.query.filter_by(reference=reference).first()
    if not existing:
        tx = Transaction(
            user_id=current_user.id,
            reference=reference,
            network='TOPUP',
            volume='0',
            recipient=current_user.email[:20],
            amount=amount_dec,
            cost=amount_dec,
            profit=Decimal('0'),
            status='awaiting_payment',
            payment_method='moolre',
            price_type='topup'
        )
        db.session.add(tx)
        db.session.commit()

    callback_url = url_for('topup.verify_moolre_topup', _external=True)
    result = create_payment_link(
        amount=amount,
        reference=reference,
        email=current_user.email,
        callback_url=callback_url,
        payer=payer,
    )

    if result.get('status') == 1:
        return jsonify({'payment_url': result.get('payment_url'), 'reference': reference})
    else:
        return jsonify({'error': result.get('message', 'Failed to create payment')})


@topup_bp.route('/wallet/topup/moolre/verify')
@login_required
def verify_moolre_topup():
    from app.services.moolre import verify_transaction
    reference = request.args.get('reference')

    if not reference:
        flash('Invalid payment data', 'error')
        return redirect(url_for('topup.topup_page'))

    result = verify_transaction(reference)
    if result.get('status') == 1:
        # Payment successful, credit wallet. Resolve the user and amount from the
        # pending top-up transaction we created earlier (most reliable source).
        topup_tx = Transaction.query.filter_by(reference=reference).first()
        if topup_tx:
            topup_user_id = topup_tx.user_id
            amount = topup_tx.amount
        else:
            if current_user.role == 'admin':
                from app.models import User as UserModel
                first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
                topup_user_id = first_admin.id if first_admin else current_user.id
            else:
                topup_user_id = current_user.id
            amount = Decimal(str(result.get('data', {}).get('amount', 0) or 0))

        ok, balance_or_amount, status = _do_topup(
            topup_user_id, Decimal(str(amount)), reference, topup_user_id, payment_provider='moolre'
        )
        if status == 'duplicate':
            flash(f'✅ GH₵{balance_or_amount:.2f} was already added to your wallet.', 'completed')
        else:
            flash(f'✅ GH₵{amount:.2f} added to your wallet!', 'completed')
        return redirect(url_for('dashboard.wallet'))
    else:
        flash('Payment verification failed. Please try again.', 'error')
        return redirect(url_for('topup.topup_page'))


@topup_bp.route('/wallet/topup/verify', methods=['POST'])
@login_required
def verify_topup():
    reference  = request.form.get('reference', '').strip()
    amount_str = request.form.get('amount', '0').strip()
    payment_provider = request.form.get('payment_provider', 'paystack').strip().lower()

    if not reference or not amount_str:
        flash('Invalid payment data', 'error')
        return redirect(url_for('topup.topup_page'))

    try:
        paid_amount = Decimal(str(float(amount_str)))
    except Exception:
        flash('Invalid amount', 'error')
        return redirect(url_for('topup.topup_page'))

    if paid_amount <= 0:
        flash('Invalid amount', 'error')
        return redirect(url_for('topup.topup_page'))

    try:
        # Admins share the first admin's wallet
        if current_user.role == 'admin':
            from app.models import User as UserModel
            first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
            topup_user_id = first_admin.id if first_admin else current_user.id
        else:
            topup_user_id = current_user.id
        ok, balance_or_amount, status = _do_topup(
            topup_user_id, paid_amount, reference, current_user.email, payment_provider=payment_provider
        )
        if status == 'duplicate':
            flash(f'✅ GH₵{balance_or_amount:.2f} was already added to your wallet.', 'completed')
        else:
            # Send confirmation email
            try:
                from app import mail
                from flask_mail import Message
                mail.send(Message(
                    subject=f'✅ Wallet Top-Up Successful — GH₵{paid_amount:.2f}',
                    recipients=[current_user.email],
                    html=f'''
                    <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                        <h2 style="color:#16a34a">✅ Top-Up Successful</h2>
                        <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
                            <tr><td style="padding:8px 0;color:#64748b">Amount Added</td>
                                <td style="font-weight:700;color:#16a34a">GH₵{paid_amount:.2f}</td></tr>
                            <tr><td style="padding:8px 0;color:#64748b">Reference</td>
                                <td style="font-family:monospace;font-size:12px">{reference}</td></tr>
                        </table>
                        <p style="color:#94a3b8;font-size:12px">Best Data Offer Zone</p>
                    </div>'''
                ))
            except Exception as e:
                print(f'Topup email error: {e}')
            flash(f'✅ GH₵{paid_amount:.2f} added to your wallet!', 'completed')
            # Send SMS confirmation if user has a phone number
            try:
                from app.services.sms import send_topup_confirmation
                from app.models import User as _User
                user = _User.query.get(topup_user_id)
                if user and user.phone:
                    send_topup_confirmation(
                        phone=user.phone,
                        amount=float(paid_amount),
                        new_balance=balance_or_amount,
                        reference=reference
                    )
            except Exception as e:
                print(f'Topup SMS error: {e}')
        return redirect(url_for('dashboard.wallet'))
    except Exception as e:
        print(f'TOPUP ERROR: {type(e).__name__}: {e}')
        db.session.rollback()
        flash('Payment processing error. Please contact support.', 'error')
        return redirect(url_for('topup.topup_page'))


@topup_bp.route('/wallet/topup/test', methods=['POST'])
@login_required
def test_topup():
    """Admin-only test topup to verify the flow without real payment."""
    if current_user.role != 'admin':
        flash('Unauthorized', 'error')
        return redirect(url_for('dashboard.index'))

    amount_str = request.form.get('amount', '1').strip()
    try:
        paid_amount = Decimal(str(float(amount_str)))
    except Exception:
        paid_amount = Decimal('1.00')

    test_ref = f'TST{secrets.token_hex(7).upper()}'[:20]

    try:
        # Admins share the first admin's wallet
        from app.models import User as UserModel
        if current_user.role == 'admin':
            first_admin = UserModel.query.filter_by(role='admin').order_by(UserModel.id).first()
            topup_user_id = first_admin.id if first_admin else current_user.id
        else:
            topup_user_id = current_user.id
        ok, new_balance, status = _do_topup(
            topup_user_id, paid_amount, test_ref, current_user.email, payment_provider='test'
        )
        flash(f'✅ Test topup of GH₵{paid_amount:.2f} successful!', 'completed')
    except Exception as e:
        db.session.rollback()
        print(f'TEST TOPUP ERROR: {type(e).__name__}: {e}')
        flash(f'Test topup failed: {type(e).__name__}: {e}', 'error')

    return redirect(url_for('dashboard.wallet'))
