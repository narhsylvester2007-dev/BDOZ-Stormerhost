"""Private PMU-to-BDOZ purchase API; never expose its bearer key to browsers."""
import hmac
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from functools import wraps

import requests
from flask import Blueprint, current_app, flash, get_flashed_messages, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import AuditLog, DeliveryStatusEvent, PmuPurchase, Transaction
from app.services.commission import get_admin_user
from app.services.pmu_catalog import get_pmu_bundle, list_pmu_bundles
from app.services.pmu_membership import MembershipVerificationError, verify_pmu_member


pmu_bp = Blueprint('pmu', __name__)


def schema_ready():
    inspector = inspect(db.session.connection())
    if not inspector.has_table('pmu_purchases'):
        return False
    columns = {column['name'] for column in inspector.get_columns('pmu_purchases')}
    required = {'transaction_id', 'member_id', 'charge_pesewas', 'payment_state', 'request_id',
                'method', 'access_code', 'gateway_status', 'refund_reference', 'created_at'}
    unique_keys = [item.get('column_names') for item in inspector.get_unique_constraints('pmu_purchases')]
    unique_keys.extend(item.get('column_names') for item in inspector.get_indexes('pmu_purchases')
                       if item.get('unique'))
    return required <= columns and ['request_id'] in unique_keys and ['transaction_id'] in unique_keys


@pmu_bp.route('/buy/pmu')
def pmu_link():
    return redirect('https://primemechatronunit.site/dashboard?bundles=1', code=302)


def partner_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        key = os.environ.get('PMU_CHECKOUT_PARTNER_KEY', '').strip()
        if len(key) < 32 or key.startswith('REPLACE_WITH'):
            current_app.logger.error('PMU checkout partner key is not configured.')
            return jsonify({'error': 'PMU checkout is not configured.'}), 503
        provided = request.headers.get('Authorization', '')
        if not hmac.compare_digest(provided, 'Bearer ' + key):
            return jsonify({'error': 'Unauthorized'}), 401
        if not schema_ready():
            current_app.logger.error('PMU checkout database table or columns are missing.')
            return jsonify({'error': 'PMU checkout database setup is incomplete.'}), 503
        response = current_app.make_response(fn(*args, **kwargs))
        response.headers['Cache-Control'] = 'no-store'
        return response
    return wrapped


def member_from_body():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None, None
    member = body.get('memberId')
    if not isinstance(member, str):
        return None, None
    member = member.strip().upper()
    if not re.fullmatch(r'[A-Z0-9-]{1,24}', member):
        return None, None
    return member, body


def eligible(member):
    try:
        return verify_pmu_member(member)
    except MembershipVerificationError:
        return None


def json_purchase(purchase):
    tx = purchase.transaction
    return {
        'reference': tx.reference,
        'requestId': purchase.request_id,
        'network': tx.network,
        'volume': tx.volume,
        'recipient': tx.recipient,
        'price': str(tx.amount),
        'total': str(Decimal(purchase.charge_pesewas) / 100),
        'paymentStatus': purchase.payment_state,
        'orderStatus': tx.status,
        'method': purchase.method,
        'gatewayStatus': purchase.gateway_status,
        'accessCode': purchase.access_code if purchase.payment_state == 'awaiting_payment' else None,
    }


@pmu_bp.route('/api/partners/pmu/catalog', methods=['POST'])
@partner_required
def catalog():
    member, _ = member_from_body()
    if not member:
        return jsonify({'error': 'Invalid member ID.'}), 400
    return jsonify({'bundles': [
        {'network': b['network'], 'volume': b['volume'], 'price': str(b['price']),
         'fee': str(b['fee']), 'total': str(b['charge'])}
        for b in list_pmu_bundles()
    ]})


@pmu_bp.route('/api/partners/pmu/orders', methods=['POST'])
@partner_required
def orders():
    member, body = member_from_body()
    if not member:
        return jsonify({'error': 'Invalid member ID.'}), 400
    purchases = (PmuPurchase.query.filter_by(member_id=member)
                 .order_by(PmuPurchase.id.desc()).limit(30).all())
    return jsonify({'orders': [json_purchase(p) for p in purchases]})


@pmu_bp.route('/api/partners/pmu/init', methods=['POST'])
@partner_required
def initialize():
    from app.routes.dashboard import _network_mismatch_error, _validate_phone_format
    from app.services.provider import get_provider_for_network
    from app.services.paystack import charge_mobile_money, detect_momo_provider, initialize_card

    member, body = member_from_body()
    if not member:
        return jsonify({'error': 'Invalid member ID.'}), 400
    request_id = body.get('requestId')
    try:
        if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
            raise ValueError()
    except ValueError:
        return jsonify({'error': 'Invalid purchase request.'}), 400
    existing = PmuPurchase.query.filter_by(request_id=request_id).first()
    if existing:
        if existing.member_id != member:
            return jsonify({'error': 'Purchase not found.'}), 404
        return jsonify(json_purchase(existing))
    network, volume, recipient = (body.get(key) for key in ('network', 'volume', 'recipient'))
    method, payer = body.get('method'), body.get('payer', '')
    if (not all(isinstance(v, str) for v in (network, volume, recipient, method, payer))
            or method not in ('card', 'mobile_money')
            or not _validate_phone_format(recipient) or _network_mismatch_error(network, recipient)):
        return jsonify({'error': 'Check the network and recipient number.'}), 400
    if method == 'mobile_money' and (not _validate_phone_format(payer) or not detect_momo_provider(payer)):
        return jsonify({'error': 'Enter a valid Ghana mobile money number.'}), 400
    if not os.environ.get('PAYSTACK_SECRET_KEY', '').strip():
        return jsonify({'error': 'BDOZ payment service is not configured.'}), 503
    verification = eligible(member)
    if verification is None:
        return jsonify({'error': 'Membership verification is temporarily unavailable.'}), 503
    if not verification:
        return jsonify({'error': 'This membership is not eligible for bundle purchases.'}), 403
    bundle = get_pmu_bundle(network, volume)
    admin = get_admin_user()
    if not bundle or not admin:
        return jsonify({'error': 'This bundle is no longer available.'}), 400
    expected_total = body.get('expectedTotal')
    if not isinstance(expected_total, str) or expected_total != str(bundle['charge']):
        return jsonify({'error': 'The price changed. Refresh bundles before paying.'}), 409
    reference = 'PMUB_' + secrets.token_hex(12).upper()
    tx = Transaction(
        user_id=admin.id, reference=reference, paystack_ref=reference,
        network=network, volume=volume, recipient=recipient, amount=bundle['price'],
        cost=bundle['cost'], profit=bundle['price'] - bundle['cost'],
        status='awaiting_payment', payment_method='paystack', price_type='pmu',
        provider=get_provider_for_network(network), skip_provider=False,
    )
    db.session.add(tx)
    db.session.flush()
    purchase = PmuPurchase(transaction_id=tx.id, member_id=member,
                           charge_pesewas=int(bundle['charge'] * 100),
                           request_id=request_id, method=method, gateway_status='initializing')
    db.session.add(purchase)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = PmuPurchase.query.filter_by(request_id=request_id, member_id=member).first()
        if existing:
            return jsonify(json_purchase(existing))
        return jsonify({'error': 'Purchase request conflicts with another order.'}), 409
    email = f'customer-{recipient}@bestdataofferzone.shop'
    try:
        if method == 'card':
            result = initialize_card(email, purchase.charge_pesewas, reference)
        else:
            result = charge_mobile_money(email, purchase.charge_pesewas, reference, payer,
                                         detect_momo_provider(payer))
    except requests.RequestException:
        current_app.logger.warning('PMU payment initialization outcome unknown for %s', reference)
        purchase.gateway_status = 'unknown'
        db.session.commit()
        return jsonify(json_purchase(purchase)), 202
    inner = result.get('data') if isinstance(result, dict) else None
    if not isinstance(inner, dict) or result.get('status') is not True:
        current_app.logger.warning('PMU payment initialization not confirmed for %s', reference)
        purchase.gateway_status = 'unknown'
    elif method == 'card':
        code = inner.get('access_code')
        purchase.access_code = code if isinstance(code, str) and 0 < len(code) <= 255 else None
        purchase.gateway_status = 'ready' if purchase.access_code else 'unknown'
    else:
        status = inner.get('status')
        purchase.gateway_status = status if status in ('pending', 'pay_offline', 'send_otp', 'success') else 'unknown'
    db.session.commit()
    return jsonify(json_purchase(purchase))


@pmu_bp.route('/api/partners/pmu/status', methods=['POST'])
@partner_required
def status():
    from app.services.paystack import verify_transaction
    from app.services.pmu_settlement import settle_pmu_purchase

    member, body = member_from_body()
    if not member:
        return jsonify({'error': 'Invalid member ID.'}), 400
    reference = body.get('reference')
    if not isinstance(reference, str) or not re.fullmatch(r'PMUB_[A-F0-9]{24}', reference):
        return jsonify({'error': 'Invalid reference.'}), 400
    purchase = PmuPurchase.query.join(Transaction).filter(
        PmuPurchase.member_id == member, Transaction.reference == reference).first()
    if not purchase:
        return jsonify({'error': 'Purchase not found.'}), 404
    if purchase.payment_state == 'awaiting_payment':
        try:
            result = verify_transaction(reference, timeout=10)
        except requests.RequestException:
            current_app.logger.warning('PMU payment verification unavailable for %s', reference)
            return jsonify(json_purchase(purchase))
        data = result.get('data') if isinstance(result, dict) else None
        if isinstance(data, dict) and result.get('status') is True:
            gateway_status = data.get('status')
            if gateway_status == 'success':
                if data.get('reference') != reference:
                    return jsonify({'error': 'Payment reference requires support review.'}), 502
                settled = settle_pmu_purchase(reference, data.get('amount'), data.get('currency'))
                if settled.get('status') == 'error':
                    return jsonify({'error': settled['message']}), 502
            elif gateway_status in ('failed', 'abandoned'):
                purchase.gateway_status = gateway_status
                db.session.commit()
    return jsonify(json_purchase(purchase))


@pmu_bp.route('/api/partners/pmu/otp', methods=['POST'])
@partner_required
def otp():
    member, body = member_from_body()
    if not member:
        return jsonify({'error': 'Invalid member ID.'}), 400
    reference, code = body.get('reference'), body.get('otp')
    if (not isinstance(reference, str) or not re.fullmatch(r'PMUB_[A-F0-9]{24}', reference)
            or not isinstance(code, str) or not re.fullmatch(r'[0-9]{4,10}', code)):
        return jsonify({'error': 'Invalid payment reference or code.'}), 400
    purchase = PmuPurchase.query.join(Transaction).filter(
        PmuPurchase.member_id == member, Transaction.reference == reference).first()
    if not purchase or purchase.method != 'mobile_money' or purchase.payment_state != 'awaiting_payment':
        return jsonify({'error': 'Payment not found.'}), 404
    try:
        response = requests.post(
            'https://api.paystack.co/charge/submit_otp',
            headers={'Authorization': 'Bearer ' + os.environ.get('PAYSTACK_SECRET_KEY', '').strip()},
            json={'reference': reference, 'otp': code}, timeout=20, allow_redirects=False,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        current_app.logger.warning('PMU OTP submission outcome unknown for %s', reference)
        return jsonify({'error': 'Code submission could not be confirmed. Check payment status.'}), 502
    if (response.status_code != 200 or not isinstance(data, dict)
            or data.get('status') is not True or not isinstance(data.get('data'), dict)):
        return jsonify({'error': 'Paystack did not accept the code. Check payment status.'}), 400
    state = data['data'].get('status')
    purchase.gateway_status = state if state in ('pending', 'pay_offline', 'send_otp', 'success') else 'unknown'
    db.session.commit()
    return jsonify(json_purchase(purchase))


def _pmu_post_result():
    if request.accept_mimetypes.best != 'application/json':
        return redirect(url_for('pmu.admin_orders'))
    messages = get_flashed_messages(with_categories=True)
    message = ' '.join(text for _, text in messages)
    if messages and all(category == 'success' for category, _ in messages):
        return jsonify({'success': True, 'message': message})
    return jsonify({'error': message or 'This action is not available.'}), 409


@pmu_bp.route('/admin/pmu-orders', methods=['GET', 'POST'])
@login_required
def admin_orders():
    if current_user.role != 'admin' or not current_user.is_active:
        return 'Administrator access required.', 403
    if not schema_ready():
        return 'PMU checkout database setup is incomplete.', 503
    token = session.get('pmu_admin_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['pmu_admin_token'] = token
    if request.method == 'POST':
        if not hmac.compare_digest(token, request.form.get('form_token', '')):
            if request.accept_mimetypes.best == 'application/json':
                return jsonify({'error': 'This form expired. Reload and try again.'}), 400
            return 'This form expired. Reload and try again.', 400
        purchase = db.session.get(PmuPurchase, request.form.get('purchase_id', type=int))
        if not purchase:
            if request.accept_mimetypes.best == 'application/json':
                return jsonify({'error': 'Purchase not found.'}), 404
            return 'Purchase not found.', 404
        tx = Transaction.query.filter_by(id=purchase.transaction_id).populate_existing().with_for_update().first()
        purchase = PmuPurchase.query.filter_by(id=purchase.id).populate_existing().with_for_update().first()
        action = request.form.get('action')
        value = request.form.get('reference', '').strip()
        if action == 'set_status':
            new_status = request.form.get('status', '').strip()
            error = None
            if not tx or purchase.payment_state != 'paid':
                error = 'A paid PMU purchase is required.'
            elif tx.status not in ('pending', 'processing', 'on_hold'):
                error = 'This action is not available for the current purchase status.'
            elif new_status not in ('pending', 'processing', 'on_hold', 'completed', 'failed'):
                error = 'Select a valid delivery status.'
            elif not tx.datawax_order:
                error = 'First reconcile the uncertain provider submission on the PMU management page.'
            elif new_status == tx.status:
                error = 'The order already has that status.'
            if error:
                if request.accept_mimetypes.best == 'application/json':
                    return jsonify({'error': error}), 409
                flash(error, 'error')
            else:
                old_status = tx.status
                tx.status = new_status
                db.session.add(DeliveryStatusEvent(
                    transaction_id=tx.id, status=new_status, source='admin',
                    message='Administrator manually updated the delivery status.',
                ))
                db.session.add(AuditLog(admin_id=current_user.id, action='pmu_status_change',
                                        target=f'tx:{tx.reference}',
                                        detail=f'{old_status} -> {new_status}',
                                        ip_address=(request.remote_addr or '')[:45]))
                db.session.commit()
                if request.accept_mimetypes.best == 'application/json':
                    return jsonify({'success': True, 'status': new_status})
                flash('Delivery status recorded. Payment was not refunded.', 'success')
            return redirect(url_for('pmu.admin_orders'))
        if action == 'refunded':
            if (not tx or purchase.payment_state != 'paid' or tx.status != 'failed'
                    or purchase.refund_reference or len(value) > 100
                    or request.form.get('confirmed') != 'yes'):
                error = 'A failed, paid PMU order and confirmation of an already completed external refund are required.'
                if request.accept_mimetypes.best == 'application/json':
                    return jsonify({'error': error}), 409
                flash(error, 'error')
                return redirect(url_for('pmu.admin_orders'))
        if not tx or purchase.payment_state != 'paid' or (action != 'refunded' and not value) or len(value) > 100:
            flash('A paid PMU purchase and a confirmation reference are required.', 'error')
        elif action == 'accepted' and tx.status == 'on_hold' and not tx.datawax_order:
            if tx.updated_at and tx.updated_at > datetime.utcnow() - timedelta(minutes=5):
                flash('Wait at least five minutes and confirm the provider result before reconciling.', 'error')
            else:
                tx.datawax_order = value
                tx.status = 'pending'
                db.session.add(DeliveryStatusEvent(transaction_id=tx.id, status='pending', source='admin',
                                                  message='Provider acceptance confirmed by administrator.'))
                db.session.add(AuditLog(admin_id=current_user.id, action='pmu_provider_accepted',
                                        target=f'tx:{tx.reference}', detail=f'Provider reference: {value}',
                                        ip_address=(request.remote_addr or '')[:45]))
                db.session.commit()
                flash('Provider acceptance recorded. Delivery tracking can now continue.', 'success')
        elif action == 'rejected' and tx.status == 'on_hold' and not tx.datawax_order:
            if tx.updated_at and tx.updated_at > datetime.utcnow() - timedelta(minutes=5):
                flash('Wait at least five minutes and confirm the provider result before reconciling.', 'error')
            else:
                tx.status = 'failed'
                db.session.add(DeliveryStatusEvent(transaction_id=tx.id, status='failed', source='admin',
                                                  message='Provider rejection confirmed; payment requires refund review.'))
                db.session.add(AuditLog(admin_id=current_user.id, action='pmu_provider_rejected',
                                        target=f'tx:{tx.reference}', detail=f'Confirmation: {value}',
                                        ip_address=(request.remote_addr or '')[:45]))
                db.session.commit()
                flash('Rejection recorded. Refund the customer externally and record the refund.', 'success')
        elif action == 'refunded' and tx.status == 'failed':
            tx.status = 'refunded'
            purchase.payment_state = 'refunded'
            purchase.refund_reference = value or None
            db.session.add(DeliveryStatusEvent(transaction_id=tx.id, status='refunded', source='admin',
                                              message='Administrator recorded an external customer refund.'))
            db.session.add(AuditLog(admin_id=current_user.id, action='pmu_refund_recorded',
                                    target=f'tx:{tx.reference}', detail=(f'External refund reference: {value}' if value else 'External refund confirmed by administrator; no reference provided.'),
                                    ip_address=(request.remote_addr or '')[:45]))
            db.session.commit()
            if request.accept_mimetypes.best == 'application/json':
                return jsonify({'success': True, 'status': 'refunded',
                                'message': 'External refund recorded. No payment was sent by BDOZ.'})
            flash('External refund recorded. This action does not initiate a Paystack refund.', 'success')
        elif action == 'retry' and tx.status == 'failed':
            if request.form.get('confirmed') != 'yes':
                flash('Confirm with the provider that the previous delivery failed before retrying.', 'error')
            elif purchase.refund_reference:
                flash('This payment has a recorded refund and cannot be retried.', 'error')
            else:
                from app.routes.webhook import _record_delivery_event
                from app.services.provider import get_provider_for_network, place_order

                attempt = 'PMUR_' + secrets.token_hex(12).upper()
                tx.provider_ref = attempt
                tx.datawax_order = None
                tx.provider = get_provider_for_network(tx.network)
                tx.retry_count = (tx.retry_count or 0) + 1
                tx.status = 'on_hold'
                _record_delivery_event(tx, 'on_hold', 'admin',
                                       'Administrator submitted a paid order for retry; provider confirmation is pending.')
                db.session.add(AuditLog(admin_id=current_user.id, action='pmu_order_retry',
                                        target=f'tx:{tx.reference}',
                                        detail=f'Provider confirmation: {value}; attempt: {attempt}',
                                        ip_address=(request.remote_addr or '')[:45]))
                db.session.commit()
                try:
                    result = place_order(tx.network, tx.volume, tx.recipient, attempt)
                except Exception:
                    current_app.logger.exception('PMU retry outcome unknown tx_id=%s', tx.id)
                    result = {'outcome_unknown': True}
                tx = Transaction.query.filter_by(id=tx.id).populate_existing().with_for_update().first()
                if not tx or tx.provider_ref != attempt or tx.status != 'on_hold':
                    db.session.rollback()
                    flash('The order changed while retrying. Review its current status.', 'error')
                    return _pmu_post_result()
                if isinstance(result, dict) and result.get('status') == 1 and result.get('order_id'):
                    tx.datawax_order = str(result['order_id'])
                    tx.provider = result.get('provider', tx.provider)
                    tx.status = 'pending'
                    message = 'Retry accepted by provider.'
                elif isinstance(result, dict) and result.get('status') == 0 and result.get('outcome_unknown') is False:
                    tx.status = 'failed'
                    message = 'Provider explicitly rejected the retry; payment remains held.'
                else:
                    tx.status = 'on_hold'
                    message = 'Retry outcome is uncertain; check the provider before taking further action.'
                _record_delivery_event(tx, tx.status, 'provider', message)
                db.session.commit()
                flash(message, 'success' if tx.status == 'pending' else 'error')
        else:
            flash('This action is not available for the current purchase status.', 'error')
        return _pmu_post_result()
    purchases = PmuPurchase.query.order_by(PmuPurchase.id.desc()).limit(100).all()
    selected_id = request.args.get('transaction_id', type=int)
    if selected_id and not any(p.transaction_id == selected_id for p in purchases):
        selected = PmuPurchase.query.filter_by(transaction_id=selected_id).first()
        if selected:
            purchases.insert(0, selected)
    return render_template('dashboard/pmu_orders.html', purchases=purchases, form_token=token)
