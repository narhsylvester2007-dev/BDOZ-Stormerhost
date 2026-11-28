"""
SMM Services route — handles YoyoMedia social media marketing orders
(Instagram followers/likes, YouTube views, TikTok likes, etc.) paid via Paystack.

Also keeps the /subscriptions page (Netflix, Spotify, etc.) which uses WhatsApp.
"""
from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash
from app.models import SubscriptionOrder, SiteConfig
from app import db
from decimal import Decimal
import secrets, os

subscriptions_bp = Blueprint('subscriptions', __name__)

PAYSTACK_PUBLIC = os.environ.get('PAYSTACK_PUBLIC_KEY', '')

# ── Platform definitions (display only — services come from YoyoMedia API) ───
PLATFORMS = [
    {'slug': 'instagram', 'name': 'Instagram', 'color': '#E1306C',
     'icon': 'instagram', 'keywords': ['instagram', 'ig']},
    {'slug': 'youtube',   'name': 'YouTube',   'color': '#FF0000',
     'icon': 'youtube',   'keywords': ['youtube', 'yt']},
    {'slug': 'tiktok',    'name': 'TikTok',    'color': '#010101',
     'icon': 'tiktok',    'keywords': ['tiktok', 'tik tok']},
    {'slug': 'facebook',  'name': 'Facebook',  'color': '#1877F2',
     'icon': 'facebook',  'keywords': ['facebook', 'fb']},
    {'slug': 'twitter',   'name': 'X / Twitter', 'color': '#000000',
     'icon': 'twitter',   'keywords': ['twitter', 'x ']},
    {'slug': 'telegram',  'name': 'Telegram',  'color': '#2CA5E0',
     'icon': 'telegram',  'keywords': ['telegram']},
    {'slug': 'snapchat',  'name': 'Snapchat',  'color': '#FFFC00',
     'icon': 'snapchat',  'keywords': ['snapchat']},
    {'slug': 'spotify',   'name': 'Spotify',   'color': '#1DB954',
     'icon': 'spotify',   'keywords': ['spotify']},
]


def _get_platform_slug(service_name: str) -> str:
    """Guess platform from service name."""
    name_lower = service_name.lower()
    for p in PLATFORMS:
        if any(kw in name_lower for kw in p['keywords']):
            return p['slug']
    return 'other'


def _load_smm_services() -> list:
    """
    Load admin-configured SMM services from SiteConfig.
    SiteConfig key: smm_service_<id>  →  "<yoyo_id>|<ghs_price>|<name>|<platform_slug>"
    Returns list of dicts ready for the template.
    """
    services = []
    # Scan all SiteConfig keys with smm_service_ prefix
    from app.models import SiteConfig as SC
    rows = SC.query.filter(SC.key.like('smm_service_%')).all()
    for row in rows:
        parts = row.value.split('|')
        if len(parts) < 2:
            continue
        service_id = parts[0].strip()
        try:
            price_ghs = float(parts[1])
        except ValueError:
            continue
        name     = parts[2].strip() if len(parts) > 2 else service_id
        platform = parts[3].strip() if len(parts) > 3 else 'other'
        min_qty  = int(parts[4]) if len(parts) > 4 else 10
        max_qty  = int(parts[5]) if len(parts) > 5 else 10000
        services.append({
            'service_id': service_id,
            'name':       name,
            'price_ghs':  price_ghs,
            'platform':   platform,
            'min_qty':    min_qty,
            'max_qty':    max_qty,
        })
    return services


# ── Subscription service definitions ─────────────────────────────────────────
SUBSCRIPTION_SERVICES = [
    {'slug': 'netflix',      'name': 'Netflix',        'tagline': 'Stream movies & series',   'bg': '#000000',                              'text_color': '#E50914'},
    {'slug': 'snapchat_plus','name': 'Snapchat Plus',  'tagline': 'Exclusive Snap features',  'bg': '#FFFC00',                              'text_color': '#000000'},
    {'slug': 'apple_music',  'name': 'Apple Music',    'tagline': '100M+ songs, ad-free',     'bg': 'linear-gradient(135deg,#fc5c7d,#6a3093)', 'text_color': '#ffffff'},
    {'slug': 'spotify',      'name': 'Spotify',        'tagline': 'Music & podcasts',         'bg': '#191414',                              'text_color': '#1DB954'},
    {'slug': 'icloud',       'name': 'iCloud Storage', 'tagline': 'Secure cloud backup',      'bg': '#0ea5e9',                              'text_color': '#ffffff'},
    {'slug': 'apple_tv',     'name': 'Apple TV',       'tagline': 'Original shows & films',   'bg': '#1c1c1e',                              'text_color': '#ffffff'},
]


def _load_subscription_prices():
    """Load admin-set prices for subscription services from SiteConfig."""
    result = []
    for svc in SUBSCRIPTION_SERVICES:
        s = dict(svc)
        raw = SiteConfig.get(f'sub_price_{svc["slug"]}', '')
        try:
            s['price'] = float(raw) if raw else None
        except ValueError:
            s['price'] = None
        result.append(s)
    return result


# ── Public: subscriptions page (WhatsApp only) ────────────────────────────────
@subscriptions_bp.route('/subscriptions')
def index():
    services = _load_subscription_prices()
    return render_template('public/subscriptions.html', services=services)


# ── Admin: set subscription prices ───────────────────────────────────────────
@subscriptions_bp.route('/admin/subscription-prices', methods=['GET', 'POST'])
def admin_subscription_prices():
    from flask_login import current_user as cu
    if not cu.is_authenticated or cu.role != 'admin':
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        for svc in SUBSCRIPTION_SERVICES:
            val = request.form.get(f'price_{svc["slug"]}', '').strip()
            if val:
                try:
                    float(val)
                    SiteConfig.set(f'sub_price_{svc["slug"]}', val)
                except ValueError:
                    pass
            else:
                # Clear the price
                SiteConfig.set(f'sub_price_{svc["slug"]}', '')
        db.session.commit()
        flash('✅ Subscription prices updated', 'completed')
        return redirect(url_for('subscriptions.admin_subscription_prices'))

    services = _load_subscription_prices()
    from app.routes.dashboard import _resolve_wallet_balance
    return render_template(
        'dashboard/admin_subscription_prices.html',
        services=services,
        wallet_balance=_resolve_wallet_balance(),
    )


# ── Public: SMM services page ─────────────────────────────────────────────────
@subscriptions_bp.route('/smm')
def smm_index():
    services = _load_smm_services()
    # Group by platform
    grouped = {}
    for svc in services:
        p = svc['platform']
        grouped.setdefault(p, []).append(svc)

    # Build ordered platform list (only those with services)
    active_platforms = []
    for plat in PLATFORMS:
        if plat['slug'] in grouped:
            active_platforms.append({**plat, 'services': grouped[plat['slug']]})
    # Append any uncategorised
    if 'other' in grouped:
        active_platforms.append({
            'slug': 'other', 'name': 'Other', 'color': '#64748b',
            'icon': 'other', 'services': grouped['other']
        })

    return render_template(
        'public/smm.html',
        platforms=active_platforms,
        paystack_key=PAYSTACK_PUBLIC,
    )


# ── AJAX: init SMM order before Paystack opens ────────────────────────────────
@subscriptions_bp.route('/smm/init', methods=['POST'])
def smm_init_order():
    data       = request.get_json(silent=True) or {}
    service_id = data.get('service_id', '').strip()
    quantity   = data.get('quantity', 0)
    link       = data.get('link', '').strip()
    email      = data.get('email', '').strip()
    phone      = data.get('phone', '').strip()

    if not service_id or not link or not email:
        return jsonify({'error': 'Service, link, and email are required'}), 400

    try:
        quantity = int(quantity)
        if quantity < 1:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid quantity'}), 400

    # Look up the service
    services = _load_smm_services()
    svc = next((s for s in services if s['service_id'] == service_id), None)
    if not svc:
        return jsonify({'error': 'Service not available'}), 400

    if quantity < svc['min_qty'] or quantity > svc['max_qty']:
        return jsonify({
            'error': f'Quantity must be between {svc["min_qty"]} and {svc["max_qty"]}'
        }), 400

    # Price = price_ghs per 1000 units (standard SMM pricing) + GH₵3.00 service fee
    unit_price   = Decimal(str(svc['price_ghs']))
    amount       = (unit_price * quantity / 1000).quantize(Decimal('0.01'))
    if amount < Decimal('0.01'):
        amount = Decimal('0.01')
    amount += Decimal('3.00')  # flat GH₵3.00 service fee

    reference = f'SMM{secrets.token_hex(8).upper()}'[:20]

    order = SubscriptionOrder(
        reference=reference,
        service_id=service_id,
        service_name=svc['name'],
        quantity=quantity,
        link=link,
        amount=amount,
        status='awaiting_payment',
        payment_method='paystack',
        paystack_ref=reference,
        customer_email=email,
        customer_phone=phone or None,
    )
    db.session.add(order)
    db.session.commit()

    from app.services.commission import add_paystack_fee
    charge = add_paystack_fee(amount)

    return jsonify({
        'reference': reference,
        'amount':    float(charge),
        'subtotal':  float(amount),
    })


# ── POST: verify SMM payment and place YoyoMedia order ───────────────────────
@subscriptions_bp.route('/smm/verify', methods=['POST'])
def smm_verify_order():
    reference = request.form.get('reference', '').strip()
    if not reference:
        flash('Invalid payment reference', 'error')
        return redirect(url_for('subscriptions.smm_index'))

    order = SubscriptionOrder.query.filter_by(paystack_ref=reference).first()
    if not order:
        flash('Order not found', 'error')
        return redirect(url_for('subscriptions.smm_index'))

    if order.status not in ('awaiting_payment',):
        flash(f'✅ Order already processed!', 'completed')
        return redirect(url_for('subscriptions.smm_order_status', reference=order.reference))

    from app.services.yoyomedia import place_order as yoyo_place
    result = yoyo_place(
        service_id=order.service_id,
        quantity=order.quantity,
        link=order.link or '',
    )

    if result['status'] == 'success':
        order.yoyomedia_order = result['order_id']
        order.status = 'processing'
        db.session.commit()
        _send_smm_confirmation_email(order)
        flash(f'✅ {order.service_name} order placed! Delivery starts shortly.', 'completed')
    else:
        order.status = 'failed'
        try:
            order.error_message = result.get('message', 'Unknown error')[:300]
        except Exception:
            pass
        db.session.commit()
        flash(
            f'Payment received but order failed: {result.get("message", "Unknown error")}. '
            f'Contact support with ref: {order.reference}',
            'error'
        )

    return redirect(url_for('subscriptions.smm_order_status', reference=order.reference))


# ── GET: SMM order status page ────────────────────────────────────────────────
@subscriptions_bp.route('/smm/order/<reference>')
def smm_order_status(reference):
    order = SubscriptionOrder.query.filter_by(reference=reference).first_or_404()

    if order.status == 'processing' and order.yoyomedia_order:
        try:
            from app.services.yoyomedia import get_order_status
            result = get_order_status(order.yoyomedia_order)
            if result['status'] == 'success':
                new_status = result['data']['status']
                if new_status in ('completed', 'failed') and new_status != order.status:
                    order.status = new_status
                    db.session.commit()
        except Exception:
            pass

    return render_template('public/smm_order_status.html', order=order)


# ── AJAX: poll SMM order status ───────────────────────────────────────────────
@subscriptions_bp.route('/smm/order/<reference>/poll')
def smm_poll_order(reference):
    order = SubscriptionOrder.query.filter_by(reference=reference).first_or_404()

    if order.status == 'processing' and order.yoyomedia_order:
        try:
            from app.services.yoyomedia import get_order_status
            result = get_order_status(order.yoyomedia_order)
            if result['status'] == 'success':
                new_status = result['data']['status']
                if new_status != order.status:
                    order.status = new_status
                    db.session.commit()
        except Exception:
            pass

    return jsonify({'status': order.status, 'reference': order.reference})


# ── Admin: manage SMM services ────────────────────────────────────────────────
@subscriptions_bp.route('/admin/smm', methods=['GET', 'POST'])
def admin_smm():
    from flask_login import current_user as cu
    if not cu.is_authenticated or cu.role != 'admin':
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        action = request.form.get('action', '')

        # Save USD→GHS rate
        usd_rate = request.form.get('usd_to_ghs', '15').strip()
        try:
            float(usd_rate)
            SiteConfig.set('smm_usd_to_ghs', usd_rate)
        except ValueError:
            pass

        if action == 'save_service':
            # Add or update a single service
            yoyo_id  = request.form.get('yoyo_id', '').strip()
            name     = request.form.get('name', '').strip()
            price    = request.form.get('price', '0').strip()
            platform = request.form.get('platform', 'other').strip()
            min_qty  = request.form.get('min_qty', '10').strip()
            max_qty  = request.form.get('max_qty', '10000').strip()

            if not yoyo_id or not name:
                flash('Service ID and name are required', 'error')
            else:
                try:
                    float(price)
                    int(min_qty)
                    int(max_qty)
                    SiteConfig.set(
                        f'smm_service_{yoyo_id}',
                        f'{yoyo_id}|{price}|{name}|{platform}|{min_qty}|{max_qty}'
                    )
                    db.session.commit()
                    flash(f'✅ Service "{name}" saved', 'completed')
                except ValueError:
                    flash('Invalid price or quantity values', 'error')

        elif action == 'delete_service':
            yoyo_id = request.form.get('yoyo_id', '').strip()
            if yoyo_id:
                from app.models import SiteConfig as SC
                row = SC.query.filter_by(key=f'smm_service_{yoyo_id}').first()
                if row:
                    db.session.delete(row)
                    db.session.commit()
                    flash('Service removed', 'completed')

        return redirect(url_for('subscriptions.admin_smm'))

    # Load configured services
    configured = _load_smm_services()

    # Fetch full YoyoMedia catalogue
    yoyo_services = []
    try:
        from app.services.yoyomedia import get_services
        result = get_services()
        if result['status'] == 'success':
            yoyo_services = result['data']
    except Exception:
        pass

    usd_to_ghs = float(SiteConfig.get('smm_usd_to_ghs', '15'))

    # Build rate lookup for cost display
    rate_lookup = {}
    for s in yoyo_services:
        sid = str(s.get('services') or s.get('service') or s.get('id') or '')
        try:
            rate_lookup[sid] = float(s.get('rate', 0))
        except (ValueError, TypeError):
            rate_lookup[sid] = 0.0

    from app.routes.dashboard import _resolve_wallet_balance
    return render_template(
        'dashboard/admin_smm.html',
        configured=configured,
        yoyo_services=yoyo_services,
        platforms=PLATFORMS,
        usd_to_ghs=usd_to_ghs,
        rate_lookup=rate_lookup,
        wallet_balance=_resolve_wallet_balance(),
    )


# ── Admin: view all SMM orders ────────────────────────────────────────────────
@subscriptions_bp.route('/admin/smm-orders')
def admin_smm_orders():
    from flask_login import current_user as cu
    if not cu.is_authenticated or cu.role != 'admin':
        return redirect(url_for('auth.login'))

    orders = SubscriptionOrder.query.filter(
        SubscriptionOrder.reference.like('SMM%')
    ).order_by(SubscriptionOrder.created_at.desc()).limit(200).all()

    from app.routes.dashboard import _resolve_wallet_balance
    return render_template(
        'dashboard/admin_smm_orders.html',
        orders=orders,
        wallet_balance=_resolve_wallet_balance(),
    )


# ── Helpers ───────────────────────────────────────────────────────────────────
def _send_smm_confirmation_email(order: SubscriptionOrder):
    try:
        from app import mail
        from flask_mail import Message
        if not order.customer_email:
            return
        mail.send(Message(
            subject=f'✅ SMM Order Confirmed — {order.reference}',
            recipients=[order.customer_email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#16a34a">✅ Order Confirmed</h2>
                <p style="color:#64748b;font-size:14px">
                    Your <strong>{order.service_name}</strong> order has been placed.
                    Delivery will start within a few minutes.
                </p>
                <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
                    <tr><td style="padding:6px 0;color:#64748b;width:120px">Service</td>
                        <td style="font-weight:600">{order.service_name}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Quantity</td>
                        <td style="font-weight:600">{order.quantity:,}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Link / Profile</td>
                        <td style="font-weight:600">{order.link or '—'}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Amount Paid</td>
                        <td style="font-weight:600">GH₵{float(order.amount):.2f}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Reference</td>
                        <td style="font-family:monospace;font-size:12px">{order.reference}</td></tr>
                </table>
                <p style="color:#64748b;font-size:13px">
                    Track your order:
                    <a href="https://bestdataofferzone.shop/smm/order/{order.reference}"
                       style="color:#2563eb">View Order Status</a>
                </p>
                <p style="color:#94a3b8;font-size:12px">Best Data Offer Zone</p>
            </div>'''
        ))
    except Exception as e:
        print(f'SMM confirmation email error: {e}')
