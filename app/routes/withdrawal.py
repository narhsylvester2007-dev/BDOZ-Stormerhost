from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app.models import WithdrawalRequest, Wallet, User
from app import db
from decimal import Decimal
import os, requests as req, secrets as _sec

withdrawal_bp = Blueprint('withdrawal', __name__)

MIN_WITHDRAWAL_DEFAULT = Decimal('20.00')
WITHDRAWAL_FEE_PERCENT = Decimal('0.025')


def _calc_withdrawal_fee(amount):
    return (amount * WITHDRAWAL_FEE_PERCENT).quantize(Decimal('0.01'))


def get_min_withdrawal():
    """Get the admin-configured minimum withdrawal amount."""
    from app.models import SiteConfig
    try:
        val = Decimal(SiteConfig.get('withdrawal_min', str(MIN_WITHDRAWAL_DEFAULT)))
        return val if val > 0 else MIN_WITHDRAWAL_DEFAULT
    except Exception:
        return MIN_WITHDRAWAL_DEFAULT
SUPPORT_EMAIL = os.environ.get('SUPPORT_EMAIL', 'bestdataofferzone01@gmail.com')

# Paystack MoMo bank codes for Ghana
PAYSTACK_MOMO_BANKS = {
    'MTN': 'MTN', 'AIRTELTIGO': 'ATM', 'AT': 'ATM',
    'TELECEL': 'VDF', 'TEL': 'VDF', 'VODAFONE': 'VDF',
}


def _ps_headers():
    return {
        'Authorization': f'Bearer {os.environ.get("PAYSTACK_SECRET_KEY", "")}',
        'Content-Type': 'application/json'
    }


def _create_recipient(name, account_number, bank_code):
    r = req.post('https://api.paystack.co/transferrecipient', json={
        'type': 'mobile_money', 'name': name,
        'account_number': account_number, 'bank_code': bank_code, 'currency': 'GHS'
    }, headers=_ps_headers(), timeout=30)
    d = r.json()
    return (d['data']['recipient_code'], None) if d.get('status') else (None, d.get('message', 'Failed'))


def _send_transfer(amount_ghs, recipient_code, ref, reason):
    r = req.post('https://api.paystack.co/transfer', json={
        'source': 'balance', 'amount': int(float(amount_ghs) * 100),
        'recipient': recipient_code, 'reason': reason, 'reference': ref
    }, headers=_ps_headers(), timeout=30)
    d = r.json()
    return (d['data'], None) if d.get('status') else (None, d.get('message', 'Transfer failed'))


def _notify_user_withdrawal(wr, extra_row=''):
    try:
        from app import mail
        from flask_mail import Message
        mail.send(Message(
            subject=f'✅ Withdrawal Approved — GH₵{wr.amount}',
            recipients=[wr.user.email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#16a34a">✅ Withdrawal Approved</h2>
                <p style="color:#64748b">Your withdrawal has been approved and payment is on its way.</p>
                <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
                    <tr><td style="padding:8px 0;color:#64748b">Amount</td><td style="font-weight:700;color:#16a34a;font-size:18px">GH₵{wr.amount}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">MoMo Number</td><td style="font-weight:600">{wr.momo_number}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">Network</td><td style="font-weight:600">{wr.momo_network}</td></tr>
                    {extra_row}
                </table>
                <p style="color:#94a3b8;font-size:12px">Best Data Offer Zone</p>
            </div>'''
        ))
    except Exception as e:
        print(f'Withdrawal email error: {e}')


def send_withdrawal_email(wr):
    try:
        from app import mail
        from flask_mail import Message
        mail.send(Message(
            subject=f'New Withdrawal Request #{wr.id} — GH₵{wr.amount}',
            recipients=[SUPPORT_EMAIL],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#1e293b">New Withdrawal Request</h2>
                <table style="width:100%;border-collapse:collapse;font-size:14px">
                    <tr><td style="padding:8px 0;color:#64748b">User</td><td style="font-weight:600">{wr.user.username} ({wr.user.email})</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">Amount</td><td style="font-weight:600;color:#16a34a">GH₵{wr.amount}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">Network</td><td style="font-weight:600">{wr.momo_network}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">MoMo Number</td><td style="font-weight:600">{wr.momo_number}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">Request ID</td><td style="font-weight:600">#{wr.id}</td></tr>
                </table>
                <p style="margin-top:16px;color:#64748b;font-size:13px">Log in to the admin dashboard to approve or reject.</p>
            </div>'''
        ))
    except Exception as e:
        print(f'Email send failed: {e}')


@withdrawal_bp.route('/withdraw')
@login_required
def index():
    requests_ = WithdrawalRequest.query.filter_by(user_id=current_user.id)\
        .order_by(WithdrawalRequest.created_at.desc()).all()
    from flask import session
    from datetime import datetime
    session['visited_withdrawals'] = datetime.utcnow().isoformat()
    
    # Agents/subagents withdraw from commission_balance only
    # Admins withdraw from their shared wallet balance
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        wallet_user = first_admin if first_admin else current_user
        wallet_balance = wallet_user.wallet.balance if wallet_user.wallet else Decimal('0.00')
        commission_balance = Decimal('0.00')
    else:
        wallet_balance = current_user.wallet.balance if current_user.wallet else Decimal('0.00')
        commission_balance = current_user.wallet.safe_commission_balance if current_user.wallet else Decimal('0.00')
    
    from app.models import SiteConfig
    withdrawal_notice = SiteConfig.get('withdrawal_notice', '')
    withdrawal_limit  = SiteConfig.get('withdrawal_limit', '0')
    min_withdrawal = get_min_withdrawal()
    commission_transfer_limit = SiteConfig.get('commission_transfer_limit', '0')
    return render_template('dashboard/withdrawal.html', requests=requests_, min=min_withdrawal,
                           wallet_balance=wallet_balance,
                           commission_balance=commission_balance,
                           withdrawal_notice=withdrawal_notice,
                           withdrawal_limit=withdrawal_limit,
                           commission_transfer_limit=commission_transfer_limit)


@withdrawal_bp.route('/withdraw/request', methods=['POST'])
@login_required
def request_withdrawal():
    amount       = request.form.get('amount', '0').strip()
    momo_number  = request.form.get('momo_number', '').strip()
    momo_network = request.form.get('momo_network', '').strip()

    try:
        amount = Decimal(amount)
    except Exception:
        flash('Invalid amount', 'error')
        return redirect(url_for('withdrawal.index'))

    if amount < get_min_withdrawal():
        flash(f'Minimum withdrawal is GH₵{get_min_withdrawal()}', 'error')
        return redirect(url_for('withdrawal.index'))

    # Check admin-set withdrawal limit
    from app.models import SiteConfig
    limit_str = SiteConfig.get('withdrawal_limit', '0')
    try:
        withdrawal_limit = Decimal(limit_str)
    except Exception:
        withdrawal_limit = Decimal('0')
    if withdrawal_limit > 0 and amount > withdrawal_limit:
        flash(f'Maximum withdrawal is GH₵{withdrawal_limit:.2f}', 'error')
        return redirect(url_for('withdrawal.index'))

    if not momo_number or len(momo_number) < 10:
        flash('Enter a valid mobile money number', 'error')
        return redirect(url_for('withdrawal.index'))

    # Store withdrawal details in session and send OTP for 2FA
    from flask import session as flask_session
    import secrets as _secrets
    otp_code = str(_secrets.randbelow(900000) + 100000)  # 6-digit OTP
    flask_session['withdrawal_otp'] = otp_code
    flask_session['withdrawal_data'] = {
        'amount': str(amount),
        'momo_number': momo_number,
        'momo_network': momo_network
    }
    # Send OTP email
    try:
        from app import mail
        from flask_mail import Message
        mail.send(Message(
            subject='🔐 Withdrawal OTP — Best Data Offer Zone',
            recipients=[current_user.email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#2563eb">🔐 Withdrawal Verification</h2>
                <p style="color:#64748b">Your OTP for withdrawing <strong>GH₵{amount}</strong> to {momo_number}:</p>
                <div style="font-size:36px;font-weight:900;letter-spacing:8px;color:#1e293b;text-align:center;padding:20px;background:#f8fafc;border-radius:12px;margin:16px 0">
                    {otp_code}
                </div>
                <p style="color:#94a3b8;font-size:12px">This code expires in 10 minutes. Do not share it.</p>
                <p style="color:#94a3b8;font-size:12px;margin-top:8px">Platform fee: GH₵{_calc_withdrawal_fee(amount):.2f} (2.5%) will be charged separately.</p>
            </div>'''
        ))
    except Exception as e:
        print(f'Withdrawal OTP email error: {e}')

    flash('📧 An OTP has been sent to your email. Enter it to confirm your withdrawal.', 'info')
    return redirect(url_for('withdrawal.verify_withdrawal_otp'))


@withdrawal_bp.route('/withdraw/verify-otp', methods=['GET', 'POST'])
@login_required
def verify_withdrawal_otp():
    from flask import session as flask_session
    if 'withdrawal_otp' not in flask_session:
        flash('No pending withdrawal. Please start again.', 'error')
        return redirect(url_for('withdrawal.index'))

    if request.method == 'POST':
        entered = request.form.get('otp', '').strip()
        if entered != flask_session.get('withdrawal_otp'):
            flash('❌ Invalid OTP. Please try again.', 'error')
            return render_template('dashboard/withdrawal_otp.html',
                                   wallet_balance=_get_wallet_balance())

        # OTP correct — process the withdrawal
        data = flask_session.pop('withdrawal_data', {})
        flask_session.pop('withdrawal_otp', None)
        amount       = Decimal(data.get('amount', '0'))
        momo_number  = data.get('momo_number', '')
        momo_network = data.get('momo_network', '')
        return _process_withdrawal(amount, momo_number, momo_network)

    return render_template('dashboard/withdrawal_otp.html',
                           wallet_balance=_get_wallet_balance())


def _get_wallet_balance():
    if current_user.role == 'admin':
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        wallet_user = first_admin if first_admin else current_user
        return wallet_user.wallet.balance if wallet_user.wallet else Decimal('0.00')
    # Agents/subagents: withdrawable amount is commission_balance
    return current_user.wallet.safe_commission_balance if current_user.wallet else Decimal('0.00')


def _process_withdrawal(amount, momo_number, momo_network):
    fee = _calc_withdrawal_fee(amount)
    total_charge = amount + fee
    if current_user.role == 'admin':
        from app.models import User as _User
        first_admin = _User.query.filter_by(role='admin').order_by(_User.id).first()
        wallet_uid = first_admin.id if first_admin else current_user.id
        wallet = Wallet.query.filter_by(user_id=wallet_uid).with_for_update().first()
        if not wallet or wallet.balance < total_charge:
            flash(f'Insufficient wallet balance. Required: GH₵{total_charge:.2f} (includes GH₵{fee:.2f} fee)', 'error')
            return redirect(url_for('withdrawal.index'))
        wallet.balance -= total_charge
    else:
        wallet = Wallet.query.filter_by(user_id=current_user.id).with_for_update().first()
        commission = (wallet.commission_balance if wallet and wallet.commission_balance is not None else Decimal('0.00'))
        if not wallet or commission < total_charge:
            flash(f'Insufficient commission balance. Required: GH₵{total_charge:.2f} (includes GH₵{fee:.2f} fee)', 'error')
            return redirect(url_for('withdrawal.index'))
        wallet.commission_balance = commission - total_charge
    wr = WithdrawalRequest(
        user_id=current_user.id, amount=amount,
        momo_number=momo_number, momo_network=momo_network, status='pending'
    )
    db.session.add(wr)
    db.session.commit()
    send_withdrawal_email(wr)
    flash(f'✅ Withdrawal request of GH₵{amount} submitted — GH₵{fee:.2f} fee charged. Admin will process shortly.', 'completed')
    return redirect(url_for('withdrawal.index'))


@withdrawal_bp.route('/withdraw/commission-to-wallet', methods=['POST'])
@login_required
def commission_to_wallet():
    """Instantly move commission balance into top-up (spendable) wallet balance."""
    if current_user.role not in ('agent', 'subagent'):
        flash('Not available for your account type.', 'error')
        return redirect(url_for('withdrawal.index'))

    try:
        amount = Decimal(request.form.get('amount', '0').strip())
    except Exception:
        flash('Invalid amount.', 'error')
        return redirect(url_for('withdrawal.index'))

    if amount <= 0:
        flash('Amount must be greater than zero.', 'error')
        return redirect(url_for('withdrawal.index'))

    # Enforce the commission transfer limit set by admin
    from app.models import SiteConfig
    limit_str = SiteConfig.get('commission_transfer_limit', '0')
    try:
        withdrawal_limit = Decimal(limit_str)
    except Exception:
        withdrawal_limit = Decimal('0')
    if withdrawal_limit > 0 and amount > withdrawal_limit:
        flash(f'Maximum transfer is GH₵{withdrawal_limit:.2f} per request.', 'error')
        return redirect(url_for('withdrawal.index'))

    wallet = Wallet.query.filter_by(user_id=current_user.id).with_for_update().first()
    if not wallet:
        flash('Wallet not found.', 'error')
        return redirect(url_for('withdrawal.index'))

    commission = wallet.commission_balance if wallet.commission_balance is not None else Decimal('0.00')

    if commission < amount:
        flash('Insufficient commission balance.', 'error')
        return redirect(url_for('withdrawal.index'))

    wallet.commission_balance = commission - amount
    wallet.balance += amount
    db.session.commit()

    flash(f'✅ GH₵{amount:.2f} moved from Commission to your Top-up Wallet.', 'completed')
    return redirect(url_for('withdrawal.index'))


@withdrawal_bp.route('/admin/withdrawals')
@login_required
def admin_withdrawals():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from flask import session
    from datetime import datetime
    session['visited_withdrawals'] = datetime.utcnow().isoformat()
    pending = WithdrawalRequest.query.filter_by(status='pending').order_by(WithdrawalRequest.created_at).all()
    history = WithdrawalRequest.query.filter(WithdrawalRequest.status != 'pending')\
        .order_by(WithdrawalRequest.created_at.desc()).limit(50).all()
    from app.models import SiteConfig
    withdrawal_notice = SiteConfig.get('withdrawal_notice', '')
    withdrawal_limit  = SiteConfig.get('withdrawal_limit', '0')  # 0 = no limit
    withdrawal_min    = SiteConfig.get('withdrawal_min', '20')
    commission_transfer_limit = SiteConfig.get('commission_transfer_limit', '0')
    return render_template('dashboard/admin_withdrawals.html', pending=pending, history=history,
                           withdrawal_notice=withdrawal_notice,
                           withdrawal_limit=withdrawal_limit,
                           withdrawal_min=withdrawal_min,
                           commission_transfer_limit=commission_transfer_limit,
                           withdrawal_method=SiteConfig.get('withdrawal_method', 'manual'))


@withdrawal_bp.route('/admin/withdrawals/notice', methods=['POST'])
@login_required
def set_withdrawal_notice():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig
    notice = request.form.get('notice', '').strip()
    SiteConfig.set('withdrawal_notice', notice)
    db.session.commit()
    flash('✅ Withdrawal notice updated', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/limit', methods=['POST'])
def set_withdrawal_limit():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig
    try:
        limit = Decimal(request.form.get('limit', '0').strip())
        if limit < 0:
            limit = Decimal('0')
    except Exception:
        flash('Invalid limit amount', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))
    SiteConfig.set('withdrawal_limit', str(limit))
    db.session.commit()
    if limit == 0:
        flash('✅ Withdrawal limit cleared (no limit)', 'completed')
    else:
        flash(f'✅ Withdrawal limit set to GH₵{limit:.2f}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/min', methods=['POST'])
@login_required
def set_withdrawal_min():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig
    try:
        min_val = Decimal(request.form.get('min', '20').strip())
        if min_val <= 0:
            min_val = Decimal('20')
    except Exception:
        flash('Invalid minimum amount', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))
    SiteConfig.set('withdrawal_min', str(min_val))
    db.session.commit()
    flash(f'✅ Minimum withdrawal set to GH₵{min_val:.2f}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/commission-transfer-limit', methods=['POST'])
@login_required
def set_commission_transfer_limit():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig
    try:
        limit = Decimal(request.form.get('limit', '0').strip())
        if limit < 0:
            limit = Decimal('0')
    except Exception:
        flash('Invalid limit amount', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))
    SiteConfig.set('commission_transfer_limit', str(limit))
    db.session.commit()
    if limit == 0:
        flash('✅ Commission transfer limit cleared (no limit)', 'completed')
    else:
        flash(f'✅ Commission transfer limit set to GH₵{limit:.2f}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/<int:wr_id>/approve', methods=['POST'])
@login_required
def approve_withdrawal(wr_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    wr = WithdrawalRequest.query.get_or_404(wr_id)
    if wr.status != 'pending':
        flash('Already processed', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))
    wr.status = 'approved'
    wr.note = request.form.get('note', 'Payment sent manually via mobile money')
    db.session.commit()
    fee = _calc_withdrawal_fee(wr.amount)
    _notify_user_withdrawal(wr, f'<tr><td style="padding:8px 0;color:#64748b">Note</td><td>{wr.note}</td></tr><tr><td style="padding:8px 0;color:#64748b">Platform Fee</td><td>GH₵{fee:.2f} (2.5%)</td></tr>')
    flash(f'✅ Withdrawal #{wr.id} approved — GH₵{wr.amount} to {wr.momo_number} ({wr.momo_network})', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/<int:wr_id>/approve-paystack', methods=['POST'])
@login_required
def approve_paystack(wr_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    wr = WithdrawalRequest.query.get_or_404(wr_id)
    if wr.status != 'pending':
        flash('Already processed', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))

    bank_code = PAYSTACK_MOMO_BANKS.get(wr.momo_network.upper().strip())
    if not bank_code:
        flash(f'Unsupported network for Paystack: {wr.momo_network}', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))

    recipient_code, err = _create_recipient(wr.user.username, wr.momo_number, bank_code)
    if err:
        flash(f'❌ Paystack recipient error: {err}', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))

    ref = f'WD_{wr.id}_{_sec.token_hex(4).upper()}'
    transfer, err = _send_transfer(wr.amount, recipient_code, ref, f'BDOZ Withdrawal #{wr.id}')
    if err:
        flash(f'❌ Paystack transfer error: {err}', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))

    transfer_ref = transfer.get('transfer_code', ref)
    wr.status = 'approved'
    wr.note = f'Sent via Paystack — {transfer_ref} ({transfer.get("status", "pending")})'
    db.session.commit()
    fee = _calc_withdrawal_fee(wr.amount)
    _notify_user_withdrawal(wr, f'<tr><td style="padding:8px 0;color:#64748b">Transfer Ref</td><td style="font-family:monospace;font-size:12px">{transfer_ref}</td></tr><tr><td style="padding:8px 0;color:#64748b">Platform Fee</td><td>GH₵{fee:.2f} (2.5%)</td></tr>')
    flash(f'✅ GH₵{wr.amount} sent to {wr.momo_number} via Paystack — {transfer_ref}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/<int:wr_id>/approve-datamart', methods=['POST'])
@login_required
def approve_datamart(wr_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    wr = WithdrawalRequest.query.get_or_404(wr_id)
    if wr.status != 'pending':
        flash('Already processed', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))

    network_map = {
        'MTN': 'MTN', 'AT': 'AIRTELTIGO', 'TEL': 'TELECEL',
        'AIRTELTIGO': 'AIRTELTIGO', 'TELECEL': 'TELECEL',
    }
    dm_network = network_map.get(wr.momo_network.upper().strip(), wr.momo_network.upper().strip())
    from app.services.datamart import send_withdrawal
    result = send_withdrawal(
        amount=float(wr.amount),
        phone_number=wr.momo_number,
        network=dm_network,
        client_ref=f'WD_{wr.id}',
        recipient_name=wr.user.username,
    )
    if result.get('status') != 'success':
        msg = result.get('message', 'DataMart withdrawal failed')
        flash(f'❌ DataMart error: {msg}', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))

    data = result.get('data', {})
    wr.status = 'approved'
    wr.note = f'Sent via DataMart — {data.get("reference", "")}'
    db.session.commit()
    fee = _calc_withdrawal_fee(wr.amount)
    _notify_user_withdrawal(wr, f'<tr><td style="padding:8px 0;color:#64748b">Transfer Ref</td><td style="font-family:monospace;font-size:12px">{data.get("reference", "")}</td></tr><tr><td style="padding:8px 0;color:#64748b">Platform Fee</td><td>GH₵{fee:.2f} (2.5%)</td></tr>')
    flash(f'✅ DataMart withdrawal created: GH₵{wr.amount} to {wr.momo_number}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/method', methods=['POST'])
@login_required
def set_withdrawal_method():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from app.models import SiteConfig
    method = request.form.get('withdrawal_method', 'manual').strip().lower()
    if method not in ('manual', 'paystack', 'datamart'):
        method = 'manual'
    SiteConfig.set('withdrawal_method', method)
    db.session.commit()
    flash(f'✅ Default withdrawal method set to {method}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))


@withdrawal_bp.route('/admin/withdrawals/<int:wr_id>/reject', methods=['POST'])
@login_required
def reject_withdrawal(wr_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    wr = WithdrawalRequest.query.get_or_404(wr_id)
    if wr.status != 'pending':
        flash('Already processed', 'error')
        return redirect(url_for('withdrawal.admin_withdrawals'))
    wallet = Wallet.query.filter_by(user_id=wr.user_id).first()
    if wallet:
        # Admins share the first admin's wallet — refund there
        wr_user = User.query.get(wr.user_id)
        if wr_user and wr_user.role == 'admin':
            first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
            wallet = Wallet.query.filter_by(user_id=first_admin.id if first_admin else wr.user_id).first()
            wallet.balance += wr.amount
        else:
            # Agents/subagents: refund back to commission_balance
            wallet = Wallet.query.filter_by(user_id=wr.user_id).first()
            wallet.commission_balance += wr.amount
    wr.status = 'rejected'
    wr.note = request.form.get('note', 'Rejected by admin')
    db.session.commit()
    try:
        from app import mail
        from flask_mail import Message
        new_balance = float(wallet.commission_balance) if wallet and wr_user and wr_user.role != 'admin' else float(wallet.balance) if wallet else 0
        mail.send(Message(
            subject=f'❌ Withdrawal Rejected — GH₵{wr.amount} Refunded',
            recipients=[wr.user.email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#dc2626">❌ Withdrawal Rejected</h2>
                <p style="color:#64748b">Your withdrawal was rejected and the amount has been refunded to your wallet.</p>
                <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
                    <tr><td style="padding:8px 0;color:#64748b">Amount Refunded</td><td style="font-weight:700;color:#16a34a;font-size:18px">GH₵{wr.amount}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">Reason</td><td>{wr.note}</td></tr>
                    <tr><td style="padding:8px 0;color:#64748b">New Balance</td><td style="font-weight:600">GH₵{new_balance:.2f}</td></tr>
                </table>
                <p style="color:#94a3b8;font-size:12px">Best Data Offer Zone</p>
            </div>'''
        ))
    except Exception as e:
        print(f'Rejection email error: {e}')
    flash(f'Withdrawal #{wr.id} rejected — GH₵{wr.amount} refunded to {wr.user.username}', 'completed')
    return redirect(url_for('withdrawal.admin_withdrawals'))
