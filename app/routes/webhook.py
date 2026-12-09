from flask import Blueprint, request, jsonify
from app.models import DeliveryStatusEvent, Transaction, AuditLog, User, WebhookLog
from app import db, mail
from flask_mail import Message
from decimal import Decimal
import hmac, hashlib, os, json, requests as _requests, threading

_poll_lock = threading.Lock()
_poll_running = False


def _fire_user_webhook(user, event: str, data: dict):
    """
    Send an outgoing webhook POST to the user's configured webhook_url.
    Signed with HMAC-SHA256 using their webhook_secret.
    Runs in a background thread so it never blocks the main request.
    """
    if not user or not user.webhook_url:
        return

    def _send():
        try:
            payload = json.dumps({'event': event, 'data': data}, default=str).encode()
            sig = ''
            if user.webhook_secret:
                sig = hmac.new(
                    user.webhook_secret.encode(),
                    payload,
                    hashlib.sha256,
                ).hexdigest()
            _requests.post(
                user.webhook_url,
                data=payload,
                headers={
                    'Content-Type': 'application/json',
                    'X-BDOZ-Signature': sig,
                    'X-BDOZ-Event': event,
                },
                timeout=10,
            )
        except Exception:
            pass  # never crash the main flow

    threading.Thread(target=_send, daemon=True).start()


# ── ElsBee status → internal status ──────────────────────────────────────────
# ElsBee lifecycle: pending → processing → completed/failed
# We mirror this exactly so users see the real progression.
ELSBEE_STATUS_MAP = {
    # Order accepted, waiting to be processed
    'pending':     'pending',
    'queued':      'pending',
    'initiated':   'pending',
    # Order is being processed / sent to network
    'processing':  'processing',
    'in_progress': 'processing',
    'sending':     'processing',
    'on_hold':     'on_hold',
    'on-hold':     'on_hold',
    'on hold':     'on_hold',
    # Successfully delivered
    'completed':   'completed',
    'delivered':   'completed',
    'successful':  'completed',
    'success':     'completed',
    # Terminal failure
    'failed':      'failed',
    'cancelled':   'failed',
    'rejected':    'failed',
    'error':       'failed',
}

# Status progression order — only allow forward movement
STATUS_ORDER = {'awaiting_payment': -1, 'pending': 0, 'processing': 1, 'completed': 2, 'failed': 3, 'refunded': 3}

def map_elsbee_status(raw):
    """Normalise an ElsBee order status string to our internal value."""
    return ELSBEE_STATUS_MAP.get((raw or '').lower().strip())


def _find_transaction_by_reference(reference):
    if not reference:
        return None
    return Transaction.query.filter(
        db.or_(
            db.and_(
                Transaction.reference == reference,
                db.or_(Transaction.price_type.is_(None), Transaction.price_type != 'pmu',
                       Transaction.retry_count == 0),
            ),
            db.and_(Transaction.price_type == 'pmu', Transaction.provider_ref == reference),
        )
    ).first()


def _sync_storefront_from_provider_webhook(provider, external_reference, provider_reference):
    """Use a webhook as a notification; confirm status with the configured provider."""
    from flask import current_app
    from app.models import StorefrontOrder
    from app.routes.storefront import _sync_storefront_order

    external_reference = str(external_reference or '').strip()
    provider_reference = str(provider_reference or '').strip()
    query = StorefrontOrder.query.filter(
        StorefrontOrder.provider == provider,
        StorefrontOrder.status.in_(('pending', 'processing', 'on_hold')),
        StorefrontOrder.provider_ref.isnot(None),
        StorefrontOrder.provider_ref != '',
    )
    order = query.filter_by(reference=external_reference).first() if external_reference else None
    if not order:
        references = {ref for ref in (external_reference, provider_reference) if ref}
        if not references:
            return False
        matches = query.filter(StorefrontOrder.provider_ref.in_(references)).limit(2).all()
        if len(matches) > 1:
            current_app.logger.error(
                'Ambiguous %s webhook provider reference; storefront status was not updated',
                provider,
            )
            return False
        order = matches[0] if matches else None
    if not order:
        return False
    _sync_storefront_order(order)
    return True


def _is_forward_move(old_status, new_status):
    """Return True if new_status is a valid forward progression from old_status."""
    if new_status is None:
        return False
    if old_status == new_status:
        return False
    if old_status == 'on_hold':
        return new_status in ('pending', 'processing', 'completed', 'failed', 'refunded')
    if new_status == 'on_hold':
        return old_status in ('pending', 'processing')
    # Always allow moving to failed or refunded (refund needed)
    if new_status in ('failed', 'refunded'):
        return old_status not in ('failed', 'refunded', 'awaiting_payment')
    # Never go backwards
    return STATUS_ORDER.get(new_status, 0) > STATUS_ORDER.get(old_status, -1)


def _record_delivery_event(tx, status, source, message):
    latest = DeliveryStatusEvent.query.filter_by(
        transaction_id=tx.id
    ).order_by(DeliveryStatusEvent.created_at.desc()).first()
    if latest and latest.status == status:
        return
    db.session.add(DeliveryStatusEvent(
        transaction_id=tx.id,
        status=status,
        message=message[:240],
        source=source[:24],
    ))


webhook_bp = Blueprint('webhook', __name__)

SUPPORT_EMAIL = os.environ.get('SUPPORT_EMAIL', 'bestdataofferzone01@gmail.com')


def _log_webhook(source, event=None, payload=None, status='received', note=None):
    """Persist an incoming webhook payload for debugging."""
    try:
        body = payload if isinstance(payload, str) else json.dumps(payload, default=str)
        db.session.add(WebhookLog(
            source=source, event=event,
            payload=body[:4000],  # cap at 4KB
            status=status, note=note
        ))
        # Don't commit here — caller commits with the transaction update
    except Exception as e:
        print(f'WebhookLog error: {e}')


# ── Paystack webhook ──────────────────────────────────────────────────────────
def settle_public_paystack_purchase(ref, paid=None):
    """
    Idempotent settlement after Paystack reports success.
    Places the data order once; credits seller profit once.
    Returns {status: success|failed|pending|error, tx_status, reference, message}.
    """
    from decimal import Decimal as _Dec
    tx = Transaction.query.filter_by(paystack_ref=ref).with_for_update().first()
    if not tx:
        tx = Transaction.query.filter_by(reference=ref).with_for_update().first()
    if not tx:
        return {'status': 'error', 'message': 'Transaction not found'}
    if tx.price_type == 'pmu':
        return {'status': 'error', 'message': 'PMU purchases require verified settlement'}

    if tx.status in ('pending', 'processing', 'completed'):
        _credit_seller_profit(tx)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return {
            'status': 'success',
            'tx_status': tx.status,
            'reference': tx.reference,
            'message': 'Payment confirmed',
        }

    if tx.status in ('failed', 'refunded'):
        return {
            'status': 'failed',
            'tx_status': tx.status,
            'reference': tx.reference,
            'message': 'Order failed',
        }

    if tx.status != 'awaiting_payment':
        return {
            'status': 'pending',
            'tx_status': tx.status,
            'reference': tx.reference,
        }

    if paid is not None:
        try:
            paid_f = float(paid)
            expected = float(tx.amount or 0)
            if paid_f + 0.50 < expected:
                print(f'Paystack settle: amount mismatch {ref} paid={paid_f} expected>={expected}')
                return {'status': 'error', 'message': 'amount_mismatch'}
        except Exception:
            pass

    from app.services.provider import _duplicate_order_exists
    dup_tx = _duplicate_order_exists(tx.recipient, tx.network, exclude_tx_id=tx.id)
    if dup_tx:
        tx.status = 'failed'
        _record_delivery_event(
            tx, 'failed', 'system', 'Order submission stopped because another order is still in progress.'
        )
        db.session.commit()
        print(f'Paystack settle: blocked {tx.reference} — duplicate {dup_tx.reference}')
        try:
            _send_failure_email(tx)
        except Exception as e:
            print(f'Failure email error: {e}')
        return {
            'status': 'failed',
            'tx_status': 'failed',
            'reference': tx.reference,
            'message': 'Duplicate in-flight order for this number today',
        }

    from app.services.provider import place_order as provider_place_order
    result = provider_place_order(tx.network, tx.volume, tx.recipient, tx.reference)
    if result.get('status') == 1:
        tx.status = 'pending'
        tx.datawax_order = str(result.get('order_id', ''))
        tx.provider = result.get('provider', 'elsbee')
        _record_delivery_event(
            tx, 'pending', 'provider', 'Payment confirmed. Your order is queued for delivery.'
        )
        _credit_seller_profit(tx)
        db.session.commit()
        try:
            from app.routes.dashboard import _send_order_confirmation
            _send_order_confirmation(tx.recipient, tx.network, tx.volume, tx.reference)
        except Exception as e:
            print(f'Order confirmation email error: {e}')
        return {
            'status': 'success',
            'tx_status': 'pending',
            'reference': tx.reference,
            'message': 'Payment confirmed. Order submitted.',
        }

    tx.status = 'failed'
    _record_delivery_event(
        tx, 'failed', 'provider', 'Provider could not accept this order.'
    )
    db.session.commit()
    try:
        _send_failure_email(tx)
    except Exception as e:
        print(f'Failure email error: {e}')
    return {
        'status': 'failed',
        'tx_status': 'failed',
        'reference': tx.reference,
        'message': result.get('message') or 'Provider rejected the order',
    }


@webhook_bp.route('/paystack', methods=['POST'])
def paystack_webhook():
    secret = os.environ.get('PAYSTACK_SECRET_KEY', '')
    if not secret:
        return jsonify({'error': 'Paystack webhook is not configured'}), 503
    sig    = request.headers.get('x-paystack-signature', '')
    body   = request.get_data()

    expected = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return jsonify({'error': 'Invalid signature'}), 400

    event = request.get_json(silent=True) or {}
    _log_webhook('paystack', event=event.get('event', ''), payload=event)
    if event.get('event') in ('charge.success', 'transaction.successful'):
        data  = event.get('data') or {}
        ref   = data.get('reference', '')
        email = (data.get('customer') or {}).get('email', '')
        if isinstance(ref, str) and ref.startswith('PMUB_'):
            if data.get('status') != 'success':
                return jsonify({'status': 'error', 'message': 'Invalid payment status'}), 400
            from app.services.pmu_settlement import settle_pmu_purchase
            result = settle_pmu_purchase(ref, data.get('amount'), data.get('currency'))
            if result.get('status') == 'error':
                db.session.rollback()
                return jsonify({'status': 'error', 'message': result['message']}), 503
            return jsonify({'status': 'ok'})
        paid  = data.get('amount', 0) / 100

        if ref.startswith('TOPUP_') or ref.startswith('TOPUP-'):
            from app.routes.topup import settle_topup
            settle_topup(ref, paid)
            return jsonify({'status': 'ok'})

        if ref.startswith(('SFO', 'SFP')):
            from app.models import StorefrontOrder
            storefront_order = StorefrontOrder.query.filter_by(paystack_ref=ref).first()
        else:
            storefront_order = None
        if storefront_order:
            from app.routes.storefront import _settle_storefront_order
            result = _settle_storefront_order(
                ref,
                data.get('amount'),
                data.get('currency') or '',
            )
            if result.get('status') == 'error':
                _log_webhook(
                    'paystack', event=event.get('event', ''), payload=event,
                    status='settlement_error', note=result.get('message', ''),
                )
                db.session.commit()
            return jsonify({'status': 'ok'})

        from app.models import Transaction as _Tx
        existing_tx = _Tx.query.filter_by(paystack_ref=ref).first() or _Tx.query.filter_by(reference=ref).first()
        if existing_tx and existing_tx.network == 'TOPUP':
            from app.routes.topup import settle_topup
            settle_topup(ref, paid)
            return jsonify({'status': 'ok'})

        if ref.startswith('SMM') or ref.startswith('CHK_'):
            if ref.startswith('SMM'):
                from app.routes.subscriptions import settle_smm_order
                settle_smm_order(ref)
            else:
                from app.routes.checker import settle_checker_order
                settle_checker_order(ref)
            return jsonify({'status': 'ok'})

        from app.models import SubscriptionOrder as _SO
        smm = _SO.query.filter_by(paystack_ref=ref).first() or _SO.query.filter_by(reference=ref).first()
        if smm:
            from app.routes.subscriptions import settle_smm_order
            settle_smm_order(ref)
            return jsonify({'status': 'ok'})

        from app.models import CheckerTransaction as _CT
        chk = _CT.query.filter_by(paystack_ref=ref).first() or _CT.query.filter_by(reference=ref).first()
        if chk:
            from app.routes.checker import settle_checker_order
            settle_checker_order(ref)
            return jsonify({'status': 'ok'})

        settle_public_paystack_purchase(ref, paid)
    elif event.get('event') in ('charge.failed', 'transaction.failed'):
        data = event.get('data') or {}
        ref = data.get('reference', '')
        if ref.startswith(('SFO', 'SFP')):
            from app.models import StorefrontOrder
            order = StorefrontOrder.query.filter_by(paystack_ref=ref).with_for_update().first()
            if order and order.payment_status == 'awaiting_payment':
                order.status = 'failed'
                order.payment_status = 'failed'
                db.session.commit()

    return jsonify({'status': 'ok'})


# ── Moolre webhook ────────────────────────────────────────────────────────────
@webhook_bp.route('/moolre', methods=['POST'])
def moolre_webhook():
    secret = os.environ.get('MOOLRE_PRIVATE_API_KEY', '')
    sig    = request.headers.get('X-Moolre-Signature', '')
    body   = request.get_data()

    # Verify signature if available
    if secret and sig:
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return jsonify({'error': 'Invalid signature'}), 400

    event = request.get_json(silent=True) or {}
    _log_webhook('moolre', event=event.get('event', ''), payload=event)
    
    # Check if transaction is successful
    if event.get('status') == 1 and event.get('transaction', {}).get('transaction_status') == 'success':
        ref = event.get('transaction', {}).get('reference', '')
        
        # Handle wallet top-ups (reference starts with TOPUP- or TOPUP_)
        if ref.startswith('TOPUP-') or ref.startswith('TOPUP_'):
            from app.models import User as _User
            from app.routes.topup import _do_topup
            from decimal import Decimal
            paid = event.get('transaction', {}).get('amount', 0)
            # The topup reference is stored in Transaction.reference, not User.reference.
            # Look up the existing topup transaction first, then resolve the user from it.
            # Fall back to the email provided in the event payload.
            from app.models import Transaction as _Tx
            topup_tx = _Tx.query.filter_by(reference=ref).first()
            if topup_tx:
                _do_topup(topup_tx.user_id, Decimal(str(paid)), ref, topup_tx.recipient)
            else:
                user = _User.query.filter_by(email=event.get('transaction', {}).get('email', '')).first()
                if user:
                    _do_topup(user.id, Decimal(str(paid)), ref, event.get('transaction', {}).get('email', ''))
            return jsonify({'status': 'ok'})
        
        tx = Transaction.query.filter_by(reference=ref).first()
        if tx and tx.status not in ('failed', 'completed'):
            # Check if provider should be skipped (invalid phone format)
            if getattr(tx, 'skip_provider', False):
                tx.status = 'failed'
                tx.provider_ref = event.get('transaction', {}).get('transaction_ref', '')
                db.session.commit()
                try:
                    _send_failure_email(tx)
                except Exception as e:
                    print(f'Failure email error: {e}')
                return jsonify({'status': 'ok', 'note': 'skipped provider due to invalid format'})
            
            # Payment confirmed — now place the order
            if tx.status == 'awaiting_payment':
                # Guard against duplicate in-flight orders for the same recipient + network today
                from app.services.provider import _duplicate_order_exists
                dup_tx = _duplicate_order_exists(tx.recipient, tx.network, exclude_tx_id=tx.id)
                if dup_tx:
                    tx.status = 'failed'
                    tx.provider_ref = event.get('transaction', {}).get('transaction_ref', '')
                    db.session.commit()
                    print(f'Moolre webhook: blocked {tx.reference} — active '
                          f'{dup_tx.status} order {dup_tx.reference} already exists '
                          f'for {tx.recipient} today')
                    try:
                        _send_failure_email(tx)
                    except Exception as e:
                        print(f'Failure email error: {e}')
                    return jsonify({'status': 'ok', 'note': f'duplicate of {dup_tx.reference}'})
                
                from app.services.provider import place_order as provider_place_order
                result = provider_place_order(tx.network, tx.volume, tx.recipient, tx.reference)
                if result.get('status') == 1:
                    tx.status = 'pending'
                    tx.datawax_order = str(result.get('order_id', ''))
                    tx.provider = result.get('provider', 'elsbee')
                    tx.provider_ref = event.get('transaction', {}).get('transaction_ref', '')
                    _credit_seller_profit(tx)
                    db.session.commit()
                    # Send order confirmation email
                    try:
                        from app.routes.dashboard import _send_order_confirmation
                        _send_order_confirmation(tx.recipient, tx.network, tx.volume, tx.reference)
                    except Exception as e:
                        print(f'Order confirmation email error: {e}')
                else:
                    # Provider rejected — mark failed, notify admin
                    tx.status = 'failed'
                    tx.provider_ref = event.get('transaction', {}).get('transaction_ref', '')
                    db.session.commit()
                    try:
                        _send_failure_email(tx)
                    except Exception as e:
                        print(f'Failure email error: {e}')
            else:
                # Order already placed — just credit profit
                tx.provider_ref = event.get('transaction', {}).get('transaction_ref', '')
                _credit_seller_profit(tx)
                db.session.commit()
    
    return jsonify({'status': 'ok'})


# ── Rezolv support ticket webhook ─────────────────────────────────────────────
@webhook_bp.route('/rezolv', methods=['POST'])
def rezolv_webhook():
    secret = os.environ.get('REZOLV_WEBHOOK_SECRET', '')
    sig    = request.headers.get('x-rezolv-signature', '')
    body   = request.get_data()

    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return jsonify({'error': 'Invalid signature'}), 400

    event      = request.get_json(silent=True) or {}
    event_type = event.get('event', '')
    ticket     = event.get('data', {})
    ticket_id  = ticket.get('id', '')
    subject    = ticket.get('subject', 'No subject')
    customer   = ticket.get('customer', {})
    cust_name  = customer.get('name', 'Unknown')
    cust_email = customer.get('email', '')
    message    = ticket.get('message', ticket.get('body', ''))
    status     = ticket.get('status', '')

    try:
        admin = User.query.filter_by(role='admin').order_by(User.id).first()
        if admin:
            db.session.add(AuditLog(
                admin_id=admin.id,
                action=f'rezolv_{event_type}',
                target=f'ticket:{ticket_id}',
                detail=f'{cust_name} ({cust_email}) — {subject[:100]}'
            ))
            db.session.commit()
    except Exception as e:
        print(f'Rezolv audit log error: {e}')

    try:
        _send_ticket_email(event_type, ticket_id, subject, cust_name, cust_email, message, status)
    except Exception as e:
        print(f'Rezolv email error: {e}')

    return jsonify({'status': 'ok'})


def _send_ticket_email(event_type, ticket_id, subject, cust_name, cust_email, message, status):
    labels = {
        'ticket.created': ('🎫 New Support Ticket', '#2563eb', 'A new support ticket has been opened.'),
        'ticket.replied': ('💬 Ticket Reply Received', '#7c3aed', 'A customer replied to a support ticket.'),
        'ticket.closed':  ('✅ Ticket Closed', '#16a34a', 'A support ticket has been closed.'),
    }
    emoji, color, intro = labels.get(event_type, ('📩 Ticket Event', '#64748b', f'Event: {event_type}'))
    html = f'''
    <div style="font-family:sans-serif;max-width:520px;margin:auto;padding:24px">
        <h2 style="color:{color};margin-bottom:4px">{emoji} {subject}</h2>
        <p style="color:#64748b;font-size:13px;margin-top:0">{intro}</p>
        <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
            <tr><td style="padding:6px 0;color:#94a3b8;width:110px">Ticket ID</td><td style="font-weight:600;font-family:monospace">#{ticket_id}</td></tr>
            <tr><td style="padding:6px 0;color:#94a3b8">Customer</td><td style="font-weight:600">{cust_name}</td></tr>
            <tr><td style="padding:6px 0;color:#94a3b8">Email</td><td>{cust_email or '—'}</td></tr>
            {'<tr><td style="padding:6px 0;color:#94a3b8">Status</td><td style="font-weight:600;text-transform:capitalize">' + status + '</td></tr>' if status else ''}
        </table>
        {f'<div style="background:#f8fafc;border-left:3px solid {color};padding:12px 16px;border-radius:0 8px 8px 0;font-size:13px;color:#334155;margin-top:8px"><strong>Message:</strong><br>{message}</div>' if message else ''}
        <p style="margin-top:20px;font-size:12px;color:#94a3b8">
            Log in to <a href="https://rezolv.dev" style="color:{color}">rezolv.dev</a> to respond.
        </p>
    </div>'''
    mail.send(Message(
        subject=f'{emoji} [{event_type.replace(".", " ").title()}] {subject}',
        recipients=[SUPPORT_EMAIL],
        html=html
    ))


# ── ElsBee order status webhook ───────────────────────────────────────────────
@webhook_bp.route('', methods=['POST'])
@webhook_bp.route('/', methods=['POST'])
def elsbee_webhook():
    """
    ElsBee pushes order status updates here.
    Register this URL in your ElsBee dashboard:
      https://bestdataofferzone.shop/webhook
    """
    api_key = os.environ.get('ELSBEE_API_KEY', '')
    sig     = request.headers.get('X-Signature', '')
    body    = request.get_data()

    # Check DataMart signature first (X-DataMart-Signature header)
    dm_sig    = request.headers.get('X-DataMart-Signature', '')
    dm_secret = os.environ.get('DATAMART_WEBHOOK_SECRET', '')
    if dm_sig and dm_secret:
        expected_dm = hmac.new(dm_secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(dm_sig, expected_dm):
            return jsonify({'error': 'Invalid DataMart signature'}), 400
    elif api_key and sig:
        # ElsBee signature verification
        expected = hmac.new(api_key.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return jsonify({'error': 'Invalid signature'}), 400

    event = request.get_json(silent=True) or {}
    print(f'Webhook received: {event}')
    event_name = event.get('event', '')

    # ── DataMart payload detection ─────────────────────────────────────────
    # DataMart sends event names like 'order.completed', 'order.failed', etc.
    datamart_events = {'order.completed', 'order.delivered', 'order.failed',
                       'order.refunded', 'order.processing', 'order.created'}
    # Only route to DataMart handler if event name explicitly matches DataMart events
    if event_name.lower() in datamart_events:
        _log_webhook('datamart', event=event_name, payload=event)
        data       = event.get('data', {})
        ext_ref    = data.get('ref', '') or data.get('reference', '')
        order_ref  = data.get('orderReference', '') or data.get('trackId', '') or str(data.get('id', ''))
        raw_status = data.get('status', '')

        # Map event name to status if status field missing
        if not raw_status:
            event_status_map = {
                'order.completed':  'completed',
                'order.delivered':  'completed',
                'order.failed':     'failed',
                'order.refunded':   'refunded',
                'order.processing': 'processing',
                'order.created':    'pending',
            }
            raw_status = event_status_map.get(event_name.lower(), '')

        dm_status_map = {
            'pending': 'pending', 'waiting': 'pending',
            'processing': 'processing',
            'completed': 'completed', 'delivered': 'completed',
            'success': 'completed', 'successful': 'completed',
            'failed': 'failed', 'refunded': 'refunded', 'cancelled': 'failed',
        }
        mapped = dm_status_map.get(raw_status.lower(), '')

        tx = None
        if ext_ref:
            tx = _find_transaction_by_reference(ext_ref)
        if not tx and order_ref:
            tx = Transaction.query.filter_by(datawax_order=order_ref).first()
        if not tx and ext_ref:
            tx = Transaction.query.filter_by(datawax_order=ext_ref).first()

        if not tx:
            if _sync_storefront_from_provider_webhook('datamart', ext_ref, order_ref):
                return jsonify({'status': 'ok'})
            print(f'DataMart webhook: tx not found (ext_ref={ext_ref}, order_ref={order_ref})')
            return jsonify({'status': 'ok', 'note': 'transaction not found'})

        if mapped:
            if mapped == 'failed' and tx.status in ('processing', 'pending'):
                print(f'DataMart webhook: ignoring false failed for {tx.status} order {ext_ref}')
            else:
                _apply_status_update(tx, mapped, source_provider='datamart')
        return jsonify({'status': 'ok'})

    # ── ElsBee payload ─────────────────────────────────────────────────────
    _log_webhook('elsbee', event=event_name, payload=event)

    # ElsBee payload: {"event": "order.status_changed", "order": {...}}
    order_data = event.get('order', event.get('data', event))
    ext_ref    = (order_data.get('external_reference') or
                  order_data.get('reference') or '').strip()
    order_id   = str(order_data.get('id') or
                     order_data.get('order_id') or '').strip()
    raw_status = (order_data.get('status') or '').strip()

    print(f'ElsBee webhook: ext_ref={ext_ref} order_id={order_id} status={raw_status}')

    # Find transaction
    tx = None
    if ext_ref:
        tx = _find_transaction_by_reference(ext_ref)
    if not tx and order_id:
        tx = Transaction.query.filter_by(datawax_order=order_id).first()

    if not tx:
        if _sync_storefront_from_provider_webhook('elsbee', ext_ref, order_id):
            return jsonify({'status': 'ok'})
        print(f'ElsBee webhook: transaction not found (ref={ext_ref}, order_id={order_id})')
        return jsonify({'status': 'ok', 'note': 'transaction not found'})

    _apply_status_update(tx, raw_status, source_provider='elsbee')
    return jsonify({'status': 'ok'})
@webhook_bp.route('/datamart', methods=['POST'])
def datamart_webhook():
    """
    DataMart pushes order status updates here.
    Register this URL in your DataMart dashboard:
      https://bestdataofferzone.shop/webhook/datamart

    DataMart webhook payload example:
      {"data": {"orderReference": "1667046", "status": "delivered", "ref": "BDOZ_XXX"}}
    """
    secret = os.environ.get('DATAMART_WEBHOOK_SECRET', '')
    sig    = request.headers.get('X-DataMart-Signature', '')
    body   = request.get_data()

    if secret and sig:
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return jsonify({'error': 'Invalid DataMart signature'}), 400

    event = request.get_json(silent=True) or {}
    data  = event.get('data', {})

    # DataMart sends event name like 'order.completed', 'order.failed'
    event_name = event.get('event', '')
    # Extract ref — DataMart may use 'ref' (your BDOZ_ ref) or 'orderReference' (track ID)
    ext_ref    = data.get('ref', '') or data.get('reference', '')
    order_ref  = data.get('orderReference', '') or data.get('trackId', '') or str(data.get('id', ''))
    raw_status = data.get('status', '')

    # Map event name to status if status field is missing
    if not raw_status and event_name:
        event_status_map = {
            'order.completed': 'completed',
            'order.delivered': 'completed',
            'order.failed':    'failed',
            'order.refunded':  'refunded',
            'order.processing':'processing',
            'order.created':   'pending',
        }
        raw_status = event_status_map.get(event_name.lower(), '')

    print(f'DataMart webhook: event={event_name} ext_ref={ext_ref} order_ref={order_ref} status={raw_status}')
    _log_webhook('datamart', event=event_name or raw_status, payload=event)

    # DataMart status → internal status
    dm_status_map = {
        'pending':    'pending',
        'waiting':    'pending',
        'processing': 'processing',
        'completed':  'completed',
        'delivered':  'completed',
        'success':    'completed',
        'successful': 'completed',
        'failed':     'failed',
        'refunded':   'refunded',
        'cancelled':  'failed',
    }
    mapped = dm_status_map.get(raw_status.lower(), '')

    # Find transaction — try external ref first (BDOZ_/PB ref), then track ID
    tx = None
    if ext_ref:
        tx = _find_transaction_by_reference(ext_ref)
    if not tx and order_ref:
        tx = Transaction.query.filter_by(datawax_order=order_ref).first()
    if not tx and ext_ref:
        tx = Transaction.query.filter_by(datawax_order=ext_ref).first()

    if not tx:
        if _sync_storefront_from_provider_webhook('datamart', ext_ref, order_ref):
            return jsonify({'status': 'ok'})
        print(f'DataMart webhook: transaction not found (ext_ref={ext_ref}, order_ref={order_ref})')
        return jsonify({'status': 'ok', 'note': 'transaction not found'})

    if mapped:
        # Don't mark failed via webhook if order is already processing/pending
        # (DataMart sometimes sends false failures)
        if mapped == 'failed' and tx.status in ('processing', 'pending'):
            print(f'DataMart webhook: ignoring false failed for {tx.status} order {ext_ref or order_ref}')
        else:
            _apply_status_update(tx, mapped, source_provider='datamart')

    return jsonify({'status': 'ok'})


@webhook_bp.route('/browndatahub', methods=['POST'])
def browndatahub_webhook():
    """
    BrownDataHub pushes order status updates here.
    Register this URL in your BrownDataHub dashboard:
      https://bestdataofferzone.shop/webhook/browndatahub
    """
    secret = os.environ.get('BROWNDATAHUB_WEBHOOK_SECRET', '')
    sig    = request.headers.get('X-BrownDataHub-Signature', '')
    body   = request.get_data()

    if secret and sig:
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return jsonify({'error': 'Invalid BrownDataHub signature'}), 400

    event      = request.get_json(silent=True) or {}
    event_name = event.get('event', '')
    data       = event.get('data', {})

    ext_ref    = data.get('reference', '') or data.get('ref', '') or data.get('orderReference', '')
    order_ref  = data.get('order_id', '') or data.get('orderId', '') or data.get('trackId', '')
    raw_status = data.get('status', '')

    print(f'BrownDataHub webhook: event={event_name} ext_ref={ext_ref} order_ref={order_ref} status={raw_status}')
    _log_webhook('browndatahub', event=event_name or raw_status, payload=event)

    bdh_status_map = {
        'pending':     'pending',
        'queued':      'pending',
        'initiated':   'pending',
        'processing':  'processing',
        'in_progress': 'processing',
        'sending':     'processing',
        'completed':   'completed',
        'delivered':   'completed',
        'successful':  'completed',
        'success':     'completed',
        'failed':      'failed',
        'cancelled':   'failed',
        'rejected':    'failed',
        'error':       'failed',
    }
    mapped = bdh_status_map.get((raw_status or '').lower().strip(), '')

    tx = None
    if ext_ref:
        tx = _find_transaction_by_reference(ext_ref)
    if not tx and order_ref:
        tx = Transaction.query.filter_by(datawax_order=order_ref).first()
    if not tx and ext_ref:
        tx = Transaction.query.filter_by(datawax_order=ext_ref).first()

    if not tx:
        if _sync_storefront_from_provider_webhook('browndatahub', ext_ref, order_ref):
            return jsonify({'status': 'ok'})
        print(f'BrownDataHub webhook: transaction not found (ext_ref={ext_ref}, order_ref={order_ref})')
        return jsonify({'status': 'ok', 'note': 'transaction not found'})

    if mapped:
        _apply_status_update(tx, mapped, source_provider='browndatahub')

    return jsonify({'status': 'ok'})


# ── Background poll endpoint ──────────────────────────────────────────────────
@webhook_bp.route('/poll', methods=['GET', 'POST'])
def poll_pending_orders():
    """
    Polls providers for all pending/processing/on-hold orders and updates their status.
    Called by cPanel cron. One URL does keep-alive + status sync.
    Requires POLL_SECRET (or the legacy ELSBEE_API_KEY).
    """
    allowed = {
        (os.environ.get('POLL_SECRET') or '').strip(),
        (os.environ.get('ELSBEE_API_KEY') or '').strip(),
    }
    allowed.discard('')
    provided = (request.args.get('secret') or
                request.headers.get('X-Poll-Secret') or '').strip()
    if not allowed:
        return jsonify({'error': 'Polling is not configured'}), 503
    if not provided or not any(hmac.compare_digest(provided, secret) for secret in allowed):
        return jsonify({'error': 'Unauthorized'}), 401

    import time
    from app.models import SiteConfig

    # Cron may fire every minute (keep-alive). Provider APIs are only called
    # once per cooldown, and only a small batch per run, so we stay under limits.
    cooldown = int(os.environ.get('POLL_COOLDOWN_SECONDS', '240'))
    batch_size = int(os.environ.get('POLL_BATCH', '8'))
    pause = float(os.environ.get('POLL_PAUSE_SECONDS', '0.5'))
    now_ts = int(time.time())
    force = request.args.get('force') == '1' and provided in allowed

    try:
        last = int(SiteConfig.get('poll_last_run', '0') or 0)
    except Exception:
        last = 0
    if not force and last and (now_ts - last) < cooldown:
        return jsonify({
            'skipped': True,
            'reason': 'cooldown',
            'next_in': cooldown - (now_ts - last),
            'checked': 0,
            'updated': [],
            'errors': [],
        })

    SiteConfig.set('poll_last_run', str(now_ts))
    db.session.commit()

    global _poll_running
    with _poll_lock:
        if _poll_running:
            return jsonify({'status': 'ok', 'keepalive': True, 'skipped': True, 'reason': 'already_running'})
        _poll_running = True

    from flask import current_app
    app = current_app._get_current_object()
    threading.Thread(
        target=_run_provider_poll,
        args=(app, batch_size, pause),
        daemon=True,
        name='bdoz-poll',
    ).start()
    # Return immediately so this request never holds the only Passenger worker.
    return jsonify({'status': 'ok', 'keepalive': True, 'started': True})


def _run_provider_poll(app, batch_size, pause):
    """Provider status checks off the web request so visitors are not queued."""
    global _poll_running
    import time
    with app.app_context():
        try:
            _run_provider_poll_inner(batch_size, pause)
        except Exception as e:
            print('Poll thread error: %s' % e)
            try:
                db.session.rollback()
            except Exception:
                pass
        finally:
            try:
                db.session.remove()
            except Exception:
                pass
            with _poll_lock:
                _poll_running = False


def _run_provider_poll_inner(batch_size, pause):
    import time
    from flask import current_app
    from app.models import SiteConfig
    from app.services.provider import get_order_status as provider_get_status

    _poll_storefront_orders(pause)
    from app.services.storefront_order_email import send_pending_storefront_order_emails
    send_pending_storefront_order_emails()

    pending_q = Transaction.query.filter(
        Transaction.status.in_(['pending', 'processing', 'on_hold']),
        Transaction.network != 'TOPUP',
        Transaction.datawax_order.isnot(None),
        Transaction.datawax_order != '',
    ).order_by(Transaction.id.asc())

    try:
        total = pending_q.count()
    except Exception as _e:
        msg = str(_e)
        if 'SSL' in msg and ('bad record mac' in msg or 'decryption failed' in msg):
            db.engine.dispose()
            total = pending_q.count()
        else:
            raise

    updated = []
    errors = []
    if total == 0:
        print('Poll: no pending provider orders')
        batch = []
    else:
        try:
            cursor = int(SiteConfig.get('poll_cursor', '0') or 0)
        except Exception:
            cursor = 0
        if cursor >= total:
            cursor = 0

        batch = pending_q.offset(cursor).limit(batch_size).all()
        if len(batch) < batch_size and cursor:
            seen = {t.id for t in batch}
            for extra in pending_q.limit(batch_size - len(batch)).all():
                if extra.id not in seen:
                    batch.append(extra)

        SiteConfig.set('poll_cursor', str((cursor + len(batch)) % total))
        db.session.commit()

    for i, tx in enumerate(batch):
        if i and pause > 0:
            time.sleep(pause)
        try:
            ref = tx.datawax_order or tx.reference
            provider = tx.provider or (
                'datamart' if (ref and str(ref).startswith('GN-')) else 'elsbee'
            )
            if not tx.provider:
                tx.provider = provider

            result = provider_get_status(ref, provider)
            if result.get('status') != 'success':
                errors.append({'ref': tx.reference, 'provider': provider,
                               'stored_ref': ref, 'error': result.get('message', '')})
                current_app.logger.warning('Poll status check failed for order %s using %s.',
                                           tx.reference, provider)
                continue
            raw = (result.get('data') or {}).get('status', '')
            changed = _apply_status_update(tx, raw, source_provider=provider)
            if changed:
                updated.append({'ref': tx.reference, 'new': tx.status, 'provider': provider})
        except Exception as e:
            db.session.rollback()
            print('Poll error for %s: %s' % (tx.reference, e))
            errors.append({'ref': tx.reference, 'error': str(e)})

    try:
        from app.models import SubscriptionOrder
        smm_cursor = int(SiteConfig.get('poll_smm_cursor', '0') or 0)
        smm_q = SubscriptionOrder.query.filter(
            SubscriptionOrder.status == 'processing',
            SubscriptionOrder.yoyomedia_order.isnot(None)
        ).order_by(SubscriptionOrder.id.asc())
        smm_total = smm_q.count()
        if smm_total:
            if smm_cursor >= smm_total:
                smm_cursor = 0
            smm_batch = smm_q.offset(smm_cursor).limit(3).all()
            SiteConfig.set('poll_smm_cursor', str((smm_cursor + len(smm_batch)) % smm_total))
            db.session.commit()
            from app.services.yoyomedia import get_order_status as yoyo_status
            for order in smm_batch:
                time.sleep(pause)
                try:
                    result = yoyo_status(order.yoyomedia_order)
                    if result.get('status') == 'success':
                        new_status = (result.get('data') or {}).get('status', '')
                        if new_status in ('completed', 'failed', 'processing') and new_status != order.status:
                            order.status = new_status
                            db.session.commit()
                            updated.append({'ref': order.reference, 'new': new_status, 'provider': 'yoyomedia'})
                except Exception as e:
                    db.session.rollback()
                    current_app.logger.exception('Poll status check failed for SMM order %s.',
                                                 getattr(order, 'reference', '?'))
                    errors.append({'ref': getattr(order, 'reference', '?'), 'error': str(e)})
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('SMM poll failed.')
        errors.append({'ref': 'smm-poll', 'error': str(e)})

    print('Poll: pending=%s checked=%s updated=%s errors=%s' % (
        total, len(batch), len(updated), len(errors)))
    from app.services.sms_broadcast import process_sms_broadcasts
    process_sms_broadcasts()


def _poll_storefront_orders(pause):
    """Sync a rotating batch of active shop orders during the existing cron poll."""
    import time
    from app.models import SiteConfig, StorefrontOrder
    from app.routes.storefront import _sync_storefront_order

    try:
        batch_size = min(max(int(os.environ.get('STOREFRONT_POLL_BATCH', '3')), 1), 10)
        active_q = StorefrontOrder.query.filter(
            StorefrontOrder.status.in_(['pending', 'processing', 'on_hold']),
            StorefrontOrder.provider_ref.isnot(None),
            StorefrontOrder.provider_ref != '',
        ).order_by(StorefrontOrder.id.asc())
        total = active_q.count()
        if not total:
            return

        try:
            cursor = int(SiteConfig.get('storefront_poll_cursor', '0') or 0)
        except (TypeError, ValueError):
            cursor = 0
        if cursor >= total:
            cursor = 0
        batch = active_q.offset(cursor).limit(batch_size).all()
        SiteConfig.set('storefront_poll_cursor', str((cursor + len(batch)) % total))
        db.session.commit()

        updated = 0
        for index, order in enumerate(batch):
            if index and pause > 0:
                time.sleep(pause)
            try:
                updated += bool(_sync_storefront_order(order))
            except Exception:
                db.session.rollback()
                from flask import current_app
                current_app.logger.exception(
                    'Scheduled storefront status sync failed for order %s',
                    order.reference,
                )

        from flask import current_app
        current_app.logger.info(
            'Scheduled storefront status sync checked %s orders; updated %s.',
            len(batch), updated,
        )
    except Exception:
        db.session.rollback()
        from flask import current_app
        current_app.logger.exception('Scheduled storefront status sync failed.')


# ── Debug: check a single order's raw ElsBee status ──────────────────────────
@webhook_bp.route('/debug-order', methods=['GET'])
def debug_order_status():
    """
    Admin debug tool — see exactly what ElsBee returns for an order.
    Usage: GET /webhook/debug-order?ref=BDOZ_XXXX&secret=<ELSBEE_API_KEY>
    """
    api_key  = os.environ.get('ELSBEE_API_KEY', '')
    provided = request.args.get('secret', '')
    if api_key and provided != api_key:
        return jsonify({'error': 'Unauthorized'}), 401

    ref = request.args.get('ref', '').strip()
    if not ref:
        return jsonify({'error': 'Pass ?ref=<reference_or_order_id>'}), 400

    from app.services.elsbee import get_order_status
    tx = _find_transaction_by_reference(ref) or \
         Transaction.query.filter_by(datawax_order=ref).first()

    result = get_order_status(ref)
    return jsonify({
        'queried_ref': ref,
        'tx_found': bool(tx),
        'tx_status': tx.status if tx else None,
        'tx_datawax_order': tx.datawax_order if tx else None,
        'elsbee_response': result
    })


# ── Debug: check a single DataMart order's raw status ────────────────────────
@webhook_bp.route('/debug-datamart', methods=['GET'])
def debug_datamart_order():
    """
    Admin debug tool — see exactly what DataMart returns for an order.
    Usage: GET /webhook/debug-datamart?ref=BDOZ_XXXX&secret=<ELSBEE_API_KEY>
           GET /webhook/debug-datamart?track=1667046&secret=<ELSBEE_API_KEY>
    """
    api_key  = os.environ.get('ELSBEE_API_KEY', '')
    provided = request.args.get('secret', '')
    if api_key and provided != api_key:
        return jsonify({'error': 'Unauthorized'}), 401

    ref   = request.args.get('ref', '').strip()
    track = request.args.get('track', '').strip()
    query = track or ref
    if not query:
        return jsonify({'error': 'Pass ?ref=<BDOZ_ref> or ?track=<numeric_id>'}), 400

    from app.services.datamart import get_order_status_data
    tx = _find_transaction_by_reference(ref) or \
         Transaction.query.filter_by(datawax_order=query).first()

    result = get_order_status_data(query)
    return jsonify({
        'queried_ref': query,
        'tx_found': bool(tx),
        'tx_status': tx.status if tx else None,
        'tx_provider': tx.provider if tx else None,
        'tx_datawax_order': tx.datawax_order if tx else None,
        'datamart_response': result
    })


# ── Shared status update logic ────────────────────────────────────────────────
def _credit_seller_profit(tx):
    """
    Credit the seller's profit for a completed Paystack/Moolre purchase link order.
    Idempotent — checks for existing Earning record to prevent double-crediting.
    """
    if not tx.sold_by or tx.payment_method not in ('paystack', 'moolre'):
        return
    from app.models import Earning, Wallet
    # Already credited — skip
    if Earning.query.filter_by(user_id=tx.sold_by, transaction_id=tx.id).first():
        return
    seller = User.query.get(tx.sold_by)
    if not seller or seller.role not in ('agent', 'subagent'):
        return
    profit = Decimal(str(tx.amount or 0)) - Decimal(str(tx.cost or 0))
    if profit <= 0:
        return
    wallet = Wallet.query.filter_by(user_id=seller.id).first()
    if wallet:
        wallet.commission_balance += profit
    db.session.add(Earning(
        user_id=seller.id,
        transaction_id=tx.id,
        amount=profit
    ))
    from app.services.commission import maybe_pay_referral_bonus
    maybe_pay_referral_bonus(seller)


def _apply_status_update(tx, raw_status, source_provider=None):
    """
    Apply a status string to a transaction.
    Accepts both raw ElsBee strings and already-normalized internal statuses.
    Handles refunds on failure and delivery emails on completion.
    source_provider: if set, corrects tx.provider to this value (fixes old rows).
    Returns True if the status changed.
    """
    # Try ElsBee mapping first, fall back to using the value directly if it's already internal
    new_status = map_elsbee_status(raw_status)
    if tx.price_type == 'pmu' and new_status == 'refunded':
        new_status = 'failed'
    if new_status is None:
        # Already an internal status (e.g. from DataMart normalization)
        internal_values = {'on_hold', 'pending', 'processing', 'completed', 'failed', 'awaiting_payment', 'refunded'}
        if (raw_status or '').lower() in internal_values:
            new_status = raw_status.lower()
    old_status = tx.status

    # Correct provider if the webhook tells us who actually processed it
    if source_provider and tx.provider != source_provider:
        tx.provider = source_provider

    if not _is_forward_move(old_status, new_status):
        return False

    tx.status = new_status
    status_messages = {
        'pending': 'Order accepted and queued for delivery.',
        'processing': 'Your bundle is being delivered to the recipient.',
        'on_hold': 'Delivery is temporarily on hold while the provider reviews it.',
        'completed': 'Your bundle was delivered successfully.',
        'failed': 'Delivery failed. Check your wallet or contact support.',
        'refunded': 'A refund has been issued for this order.',
    }
    _record_delivery_event(
        tx,
        new_status,
        source_provider or 'provider',
        status_messages.get(new_status, 'Order status updated.'),
    )
    try:
        print('Status update: %s %s -> %s' % (tx.reference, old_status, new_status))
    except Exception:
        pass

    # Refund on failure or refund
    if new_status in ('failed', 'refunded'):
        from app.routes.dashboard import _refund_failed_order
        _refund_failed_order(tx)
        try:
            from app.routes.notifications import push_notification
            from app.models import User as _User
            seller = User.query.get(tx.user_id)
            seller_name = seller.username if seller else 'Unknown'
            for _adm in _User.query.filter_by(role='admin', is_active=True).all():
                push_notification(_adm.id, f'Order {new_status}: {tx.network} {tx.volume} by {seller_name} -> {tx.recipient}', type='error')
                db.session.commit()
        except Exception as e:
            print(f'Admin {new_status} notification error: {e}')

    # Credit seller profit on completion (Paystack orders)
    if new_status == 'completed':
        _credit_seller_profit(tx)

    db.session.commit()

    # Send delivery email + in-app notification on completion
    if new_status == 'completed':
        try:
            _send_delivery_emails(tx)
        except Exception as e:
            print(f'Delivery email error: {e}')
        try:
            from app.services.sms import send_order_confirmation
            agent_slug = ''
            if tx.sold_by:
                try:
                    from app.models import User as _User
                    seller = _User.query.get(tx.sold_by)
                    if seller and seller.purchase_slug:
                        agent_slug = seller.purchase_slug
                except Exception:
                    pass
            send_order_confirmation(
                phone=tx.recipient,
                network=tx.network,
                volume=tx.volume,
                recipient=tx.recipient,
                reference=tx.reference,
                agent_slug=agent_slug
            )
        except Exception as e:
            print(f'Delivery SMS error: {e}')
        try:
            from app.routes.notifications import push_notification
            push_notification(
                tx.user_id,
                f'✅ {tx.network} {tx.volume} delivered to {tx.recipient}',
                type='completed',
                link='/transactions'
            )
            if tx.sold_by and tx.sold_by != tx.user_id:
                push_notification(
                    tx.sold_by,
                    f'✅ {tx.network} {tx.volume} delivered to {tx.recipient}',
                    type='completed',
                    link='/my-orders'
                )
            db.session.commit()
        except Exception as e:
            print(f'Delivery notification error: {e}')

        try:
            api_user = User.query.get(tx.user_id)
            _fire_user_webhook(api_user, 'order.completed', {
                'reference': tx.reference,
                'network':   tx.network,
                'volume':    tx.volume,
                'recipient': tx.recipient,
                'amount':    float(tx.amount or 0),
                'status':    'completed',
            })
        except Exception as e:
            print(f'Outgoing webhook error: {e}')

    return True


# ── Delivery email ────────────────────────────────────────────────────────────
def _send_delivery_emails(tx):
    """Send data-delivered confirmation to both the admin and the ordering user."""
    admin_email = os.environ.get('MAIL_USERNAME', '')
    user        = User.query.get(tx.user_id)
    user_email  = user.email if user else None

    html = f'''
    <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
        <h2 style="color:#16a34a">✅ Data Delivered Successfully</h2>
        <p style="color:#64748b;font-size:14px">Your data bundle has been delivered to the recipient.</p>
        <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
            <tr><td style="padding:6px 0;color:#64748b;width:110px">Network</td>
                <td style="font-weight:600">{tx.network}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Volume</td>
                <td style="font-weight:600">{tx.volume}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Recipient</td>
                <td style="font-weight:600">{tx.recipient}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Amount</td>
                <td style="font-weight:600">GH₵{float(tx.amount):.2f}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Reference</td>
                <td style="font-family:monospace;font-size:12px">{tx.reference}</td></tr>
        </table>
        <p style="color:#94a3b8;font-size:12px">Best Data Offer Zone</p>
    </div>'''

    subject    = f'✅ Data Delivered — {tx.network} {tx.volume} to {tx.recipient}'
    recipients = []
    if admin_email:
        recipients.append(admin_email)
    if user_email and user_email != admin_email:
        recipients.append(user_email)

    for recipient in recipients:
        try:
            mail.send(Message(subject=subject, recipients=[recipient], html=html))
            print(f'Delivery email submitted to {recipient} for {tx.reference}')
        except Exception as e:
            print(f'Delivery email error to {recipient}: {e}')


# ── Failure email ─────────────────────────────────────────────────────────────
def _send_failure_email(tx):
    """Notify admin of failed order with full details and refund info."""
    admin_email = os.environ.get('MAIL_USERNAME', '')
    if not admin_email:
        return

    seller      = User.query.get(tx.sold_by) if tx.sold_by else None
    seller_info = f'{seller.username} ({seller.email})' if seller else 'Direct / Dashboard'
    profit      = Decimal(str(tx.amount or 0)) - Decimal(str(tx.cost or 0))
    if tx.payment_method == 'paystack':
        refund_note = f'''
            <tr><td style="padding:6px 0;color:#64748b">Cost Absorbed By</td><td style="font-weight:600;color:#f59e0b">ElsBee wallet (order was already processed)</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Agent Commission</td><td style="font-weight:600;color:#16a34a">GH₵{float(profit):.2f} retained by {seller.username if seller else "seller"}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Customer Paid</td><td style="font-weight:600;color:#64748b">GH₵{float(tx.amount or 0):.2f} stays in Paystack — issue manual refund if needed</td></tr>
        '''
    else:
        refund_note = f'<tr><td style="padding:6px 0;color:#64748b">Refund</td><td style="font-weight:600;color:#16a34a">GH₵{float(tx.amount or 0):.2f} refunded to buyer wallet</td></tr>'

    html = f'''
    <div style="font-family:sans-serif;max-width:520px;margin:auto;padding:24px">
        <h2 style="color:#dc2626">❌ Order Failed</h2>
        <p style="color:#64748b;font-size:14px">An order has failed. The cost has been refunded automatically.</p>
        <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
            <tr><td style="padding:6px 0;color:#64748b;width:130px">Reference</td>
                <td style="font-weight:600;font-family:monospace">{tx.reference}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Network</td>
                <td style="font-weight:600">{tx.network}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Volume</td>
                <td style="font-weight:600">{tx.volume}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Recipient</td>
                <td style="font-weight:600">{tx.recipient}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Amount Paid</td>
                <td style="font-weight:600">GH₵{float(tx.amount or 0):.2f}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Cost</td>
                <td style="font-weight:600">GH₵{float(tx.cost or 0):.2f}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Method</td>
                <td style="font-weight:600;text-transform:capitalize">{tx.payment_method}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Sold By</td>
                <td style="font-weight:600">{seller_info}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b">Date</td>
                <td style="font-weight:600">{tx.created_at.strftime('%d %b %Y %H:%M')} UTC</td></tr>
            {refund_note}
        </table>
        <p style="color:#94a3b8;font-size:12px">Log in to your dashboard to review this order.</p>
    </div>'''

    try:
        mail.send(Message(
            subject=f'❌ Order Failed — {tx.network} {tx.volume} to {tx.recipient} [{tx.reference}]',
            recipients=[admin_email],
            html=html
        ))
    except Exception as e:
        print(f'Failure email error: {e}')


# ── Wigal SMS delivery callback ───────────────────────────────────────────────
@webhook_bp.route('/wigal-sms', methods=['POST'])
def wigal_sms_callback():
    """
    Wigal pushes SMS delivery status updates here.
    Registered in Wigal dashboard as API Callback URL.
    Just logs the payload — no action needed for one-way SMS notifications.
    """
    payload = request.get_json(silent=True) or request.form.to_dict()
    print(f'Wigal SMS callback: {payload}')
    _log_webhook('wigal_sms', event='delivery_status', payload=payload, status='received')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
    return jsonify({'status': 'ok'})
