from flask import Blueprint, jsonify, request, render_template, redirect, url_for, flash, Response
from flask_login import login_required, current_user
from app.models import Notification, Announcement, User, Transaction, Earning, Wallet
from app import db
from datetime import datetime, timedelta

notif_bp = Blueprint('notif', __name__)


def _get_admin_wallet_balance():
    """Return the shared admin wallet balance (first admin's wallet)."""
    from decimal import Decimal
    try:
        first_admin = User.query.filter_by(role='admin').order_by(User.id).first()
        if first_admin and first_admin.wallet:
            return first_admin.wallet.balance
    except Exception:
        pass
    return Decimal('0.00')


def push_notification(user_id, message, type='info', link=None):
    """Helper to create a notification for a user."""
    try:
        db.session.add(Notification(
            user_id=user_id, message=message, type=type, link=link
        ))
    except Exception as e:
        print(f'Notification error: {e}')


# ── Notification API ──────────────────────────────────────────────────────────
@notif_bp.route('/api/notifications')
@login_required
def get_notifications():
    notifs = Notification.query.filter_by(user_id=current_user.id)\
        .order_by(Notification.created_at.desc()).limit(20).all()
    unread = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()
    return jsonify({
        'unread': unread,
        'notifications': [{
            'id': n.id,
            'message': n.message,
            'type': n.type,
            'link': n.link,
            'is_read': n.is_read,
            'date': n.created_at.strftime('%d %b %H:%M')
        } for n in notifs]
    })


@notif_bp.route('/api/notifications/read', methods=['POST'])
@login_required
def mark_read():
    notif_id = request.json.get('id') if request.is_json else None
    if notif_id:
        n = Notification.query.filter_by(id=notif_id, user_id=current_user.id).first()
        if n:
            n.is_read = True
    else:
        Notification.query.filter_by(user_id=current_user.id, is_read=False)\
            .update({'is_read': True})
    db.session.commit()
    return jsonify({'status': 'ok'})


# ── Announcements ─────────────────────────────────────────────────────────────
@notif_bp.route('/api/announcements')
def get_announcements():
    now = datetime.utcnow()
    active = Announcement.query.filter(
        Announcement.is_active == True,
        db.or_(Announcement.expires_at == None, Announcement.expires_at > now)
    ).order_by(Announcement.created_at.desc()).all()
    return jsonify([{
        'id': a.id, 'message': a.message, 'type': a.type
    } for a in active])


@notif_bp.route('/admin/announcements', methods=['GET', 'POST'])
@login_required
def admin_announcements():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    if request.method == 'POST':
        msg     = request.form.get('message', '').strip()
        atype   = request.form.get('type', 'info')
        expires = request.form.get('expires', '').strip()
        if msg:
            exp_dt = None
            if expires:
                try:
                    exp_dt = datetime.strptime(expires, '%Y-%m-%dT%H:%M')
                except ValueError:
                    pass
            db.session.add(Announcement(message=msg, type=atype, expires_at=exp_dt))
            db.session.commit()
            flash('Announcement posted', 'completed')
        return redirect(url_for('notif.admin_announcements'))
    announcements = Announcement.query.order_by(Announcement.created_at.desc()).limit(50).all()
    return render_template('dashboard/admin_announcements.html', announcements=announcements,
                           wallet_balance=_get_admin_wallet_balance())


@notif_bp.route('/admin/announcements/<int:ann_id>/toggle', methods=['POST'])
@login_required
def toggle_announcement(ann_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    ann = Announcement.query.get_or_404(ann_id)
    ann.is_active = not ann.is_active
    db.session.commit()
    return redirect(url_for('notif.admin_announcements'))


@notif_bp.route('/admin/announcements/<int:ann_id>/delete', methods=['POST'])
@login_required
def delete_announcement(ann_id):
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    ann = Announcement.query.get_or_404(ann_id)
    db.session.delete(ann)
    db.session.commit()
    flash('Announcement deleted', 'completed')
    return redirect(url_for('notif.admin_announcements'))


# ── Admin Revenue Analytics ───────────────────────────────────────────────────
@notif_bp.route('/admin/analytics')
@login_required
def admin_analytics():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    now = datetime.utcnow()
    week_ago  = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    def rev(since):
        r = db.session.query(db.func.sum(Transaction.amount)).filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP',
            Transaction.created_at >= since
        ).scalar() or 0
        return float(r)

    def cost(since):
        r = db.session.query(db.func.sum(Transaction.cost)).filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP',
            Transaction.created_at >= since
        ).scalar() or 0
        return float(r)

    # Top agents by total sales (wallet purchases + purchase link sales combined)
    top_agents = db.session.query(
        User.username,
        db.func.sum(Transaction.amount).label('total'),
        db.func.sum(Transaction.amount - db.func.coalesce(Transaction.cost, 0)).label('earnings'),
        db.func.count(Transaction.id).label('orders')
    ).join(
        Transaction,
        db.or_(Transaction.user_id == User.id, Transaction.sold_by == User.id)
    ).filter(
         User.role == 'agent',
         Transaction.status == 'completed',
         Transaction.network != 'TOPUP'
     )\
     .group_by(User.id)\
     .order_by(db.desc('total')).limit(10).all()

    # Top networks
    top_networks = db.session.query(
        Transaction.network,
        db.func.count(Transaction.id).label('cnt'),
        db.func.sum(Transaction.amount).label('rev')
    ).filter(
        Transaction.status == 'completed',
        Transaction.network != 'TOPUP'
    ).group_by(Transaction.network).all()

    # Daily revenue last 30 days
    daily = db.session.query(
        db.func.date(Transaction.created_at).label('day'),
        db.func.sum(Transaction.amount).label('rev'),
        db.func.sum(Transaction.cost).label('cost')
    ).filter(
        Transaction.status == 'completed',
        Transaction.network != 'TOPUP',
        Transaction.created_at >= month_ago
    ).group_by(db.func.date(Transaction.created_at)).order_by('day').all()

    return render_template('dashboard/admin_analytics.html',
        rev_week=rev(week_ago), cost_week=cost(week_ago),
        rev_month=rev(month_ago), cost_month=cost(month_ago),
        top_agents=top_agents, top_networks=top_networks,
        daily=daily,
        now_month=now.month, now_year=now.year,
        wallet_balance=_get_admin_wallet_balance()
    )


# ── Admin Order Status Dashboard ─────────────────────────────────────────────
@notif_bp.route('/admin/order-status-dashboard')
@login_required
def admin_order_status_dashboard():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))

    # Date range — default last 14 days, allow override via ?days=
    try:
        days = max(1, min(int(request.args.get('days', 14)), 90))
    except (ValueError, TypeError):
        days = 14

    now   = datetime.utcnow()
    since = now - timedelta(days=days)

    STATUSES = ['awaiting_payment', 'on_hold', 'pending', 'processing', 'completed', 'failed', 'refunded']

    # One query: count per (date, status) for bundle orders only
    rows = db.session.query(
        db.func.date(Transaction.created_at).label('day'),
        Transaction.status,
        db.func.count(Transaction.id).label('cnt')
    ).filter(
        Transaction.network != 'TOPUP',
        Transaction.created_at >= since
    ).group_by(
        db.func.date(Transaction.created_at),
        Transaction.status
    ).order_by('day').all()

    # Build a dict: { 'YYYY-MM-DD': { status: count } }
    from collections import defaultdict
    day_map = defaultdict(lambda: {s: 0 for s in STATUSES})
    for row in rows:
        day_str = str(row.day)
        if row.status in STATUSES:
            day_map[day_str][row.status] = row.cnt

    # Fill every day in range (so gaps show as zeros)
    date_list = []
    d = since.date()
    while d <= now.date():
        date_list.append(str(d))
        d += timedelta(days=1)

    # Build ordered list for template
    daily_status = []
    for day_str in date_list:
        counts = day_map[day_str]
        total  = sum(counts.values())
        daily_status.append({
            'day':              day_str,
            'awaiting_payment': counts['awaiting_payment'],
            'on_hold':          counts['on_hold'],
            'pending':          counts['pending'],
            'processing':       counts['processing'],
            'completed':        counts['completed'],
            'failed':           counts['failed'],
            'refunded':         counts['refunded'],
            'total':            total,
        })

    # Overall totals across the period
    totals = {s: sum(d[s] for d in daily_status) for s in STATUSES}
    totals['total'] = sum(totals.values())

    return render_template('dashboard/admin_order_status.html',
        daily_status=daily_status,
        totals=totals,
        days=days,
        wallet_balance=_get_admin_wallet_balance()
    )


# ── PWA Manifest ──────────────────────────────────────────────────────────────
@notif_bp.route('/manifest.json')
def pwa_manifest():
    manifest = {
        "name": "Best Data Offer Zone",
        "short_name": "BDOZ",
        "description": "Buy and sell data bundles easily",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0f172a",
        "theme_color": "#2563eb",
        "icons": [
            {"src": "/static/logo.png", "sizes": "48x48",   "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "72x72",   "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "96x96",   "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "128x128", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "144x144", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "152x152", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "167x167", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "180x180", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/logo.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}
        ]
    }
    import json
    return Response(json.dumps(manifest), mimetype='application/manifest+json')


# ── Health Check ──────────────────────────────────────────────────────────────
@notif_bp.route('/health')
def health():
    try:
        db.session.execute(db.text('SELECT 1'))
        return jsonify({'status': 'ok', 'db': 'connected'}), 200
    except Exception as e:
        return jsonify({'status': 'error', 'db': str(e)}), 500


# ── Agent Leaderboard ─────────────────────────────────────────────────────────
@notif_bp.route('/leaderboard')
@login_required
def leaderboard():
    import calendar as _cal
    now = datetime.utcnow()
    week_start  = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    # Custom month/year filter
    filter_month = request.args.get('month', type=int)
    filter_year  = request.args.get('year',  type=int)
    custom_start = custom_end = None
    if filter_month and filter_year:
        filter_month = max(1, min(12, filter_month))
        custom_start = datetime(filter_year, filter_month, 1)
        last_day     = _cal.monthrange(filter_year, filter_month)[1]
        custom_end   = datetime(filter_year, filter_month, last_day, 23, 59, 59)

    def get_board(since=None, until=None):
        """Rank agents by total sales (wallet + purchase link combined)."""
        date_filters = []
        if since:
            date_filters.append(Transaction.created_at >= since)
        if until:
            date_filters.append(Transaction.created_at <= until)

        # Combine wallet purchases (user_id) and purchase link sales (sold_by)
        sales_sq = db.session.query(
            User.id.label('user_id'),
            db.func.sum(Transaction.amount).label('sales'),
            db.func.count(Transaction.id).label('orders')
        ).join(
            Transaction,
            db.or_(Transaction.user_id == User.id, Transaction.sold_by == User.id)
        ).filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP',
            *date_filters
        ).group_by(User.id).subquery()

        earn_filters = []
        if since:
            earn_filters.append(Earning.created_at >= since)
        if until:
            earn_filters.append(Earning.created_at <= until)

        earnings_sq = db.session.query(
            Earning.user_id.label('user_id'),
            db.func.sum(Earning.amount).label('earnings')
        ).filter(*earn_filters).group_by(Earning.user_id).subquery()

        return db.session.query(
            User.username,
            User.role,
            db.func.coalesce(sales_sq.c.sales, 0).label('sales'),
            db.func.coalesce(sales_sq.c.orders, 0).label('orders'),
            db.func.coalesce(earnings_sq.c.earnings, 0).label('earnings')
        ).join(sales_sq, sales_sq.c.user_id == User.id)\
         .outerjoin(earnings_sq, earnings_sq.c.user_id == User.id)\
         .filter(User.role == 'agent')\
         .order_by(db.desc('sales')).limit(20).all()

    board_week    = get_board(since=week_start)
    board_month   = get_board(since=month_start)
    board_alltime = get_board()
    board_custom  = get_board(since=custom_start, until=custom_end) if custom_start else None

    from app.routes.dashboard import _resolve_wallet_balance
    return render_template('dashboard/leaderboard.html',
        board_week=board_week, board_month=board_month,
        board_alltime=board_alltime, board_custom=board_custom,
        filter_month=filter_month, filter_year=filter_year,
        now_month=now.month, now_year=now.year,
        show_earnings=(current_user.role == 'admin'),
        wallet_balance=_resolve_wallet_balance())


# ── Weekly Revenue Summary Email ──────────────────────────────────────────────
def send_weekly_report(app_ctx=None):
    """Send weekly revenue summary to admin. Call manually or via scheduler."""
    try:
        from app import mail
        from flask_mail import Message
        import os

        now = datetime.utcnow()
        week_ago = now - timedelta(days=7)

        rev = float(db.session.query(db.func.sum(Transaction.amount)).filter(
            Transaction.status == 'completed', Transaction.network != 'TOPUP',
            Transaction.created_at >= week_ago
        ).scalar() or 0)

        cost = float(db.session.query(db.func.sum(Transaction.cost)).filter(
            Transaction.status == 'completed', Transaction.network != 'TOPUP',
            Transaction.created_at >= week_ago
        ).scalar() or 0)

        orders = Transaction.query.filter(
            Transaction.status == 'completed', Transaction.network != 'TOPUP',
            Transaction.created_at >= week_ago
        ).count()

        top_agents = db.session.query(
            User.username,
            db.func.sum(Earning.amount).label('total')
        ).join(Earning, Earning.user_id == User.id)\
         .filter(Earning.created_at >= week_ago)\
         .group_by(User.id).order_by(db.desc('total')).limit(5).all()

        agent_rows = ''.join([
            f'<tr><td style="padding:6px 8px">{i+1}. {a.username}</td>'
            f'<td style="padding:6px 8px;font-weight:600;color:#16a34a">GH₵{float(a.total):.2f}</td></tr>'
            for i, a in enumerate(top_agents)
        ])

        admin_email = os.environ.get('MAIL_USERNAME', '')
        if not admin_email:
            return False, 'MAIL_USERNAME not set'

        from app.services.mailer import send_email
        ok, err = send_email(
            admin_email,
            f'Weekly Report — {now.strftime("%d %b %Y")}',
            f'''
            <div style="font-family:sans-serif;max-width:520px;margin:auto;padding:24px">
                <h2 style="color:#1e293b">Weekly Revenue Summary</h2>
                <p style="color:#64748b;font-size:13px">{(now - timedelta(days=7)).strftime("%d %b")} – {now.strftime("%d %b %Y")}</p>
                <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin:20px 0">
                    <div style="background:#eff6ff;border-radius:12px;padding:16px;text-align:center">
                        <p style="margin:0;font-size:11px;color:#3b82f6;font-weight:700;text-transform:uppercase">Revenue</p>
                        <p style="margin:4px 0 0;font-size:22px;font-weight:900;color:#1e40af">GH₵{rev:.2f}</p>
                    </div>
                    <div style="background:#f0fdf4;border-radius:12px;padding:16px;text-align:center">
                        <p style="margin:0;font-size:11px;color:#16a34a;font-weight:700;text-transform:uppercase">Profit</p>
                        <p style="margin:4px 0 0;font-size:22px;font-weight:900;color:#166534">GH₵{rev-cost:.2f}</p>
                    </div>
                    <div style="background:#faf5ff;border-radius:12px;padding:16px;text-align:center">
                        <p style="margin:0;font-size:11px;color:#7c3aed;font-weight:700;text-transform:uppercase">Orders</p>
                        <p style="margin:4px 0 0;font-size:22px;font-weight:900;color:#5b21b6">{orders}</p>
                    </div>
                </div>
                {'<h3 style="color:#1e293b;margin-top:24px">Top Agents</h3><table style="width:100%;border-collapse:collapse;font-size:14px">' + agent_rows + '</table>' if top_agents else ''}
                <p style="margin-top:24px;font-size:12px;color:#94a3b8">Best Data Offer Zone — Auto Report</p>
            </div>
            '''
        )
        if ok:
            print('Weekly report sent')
            return True, 'Weekly report sent'
        print('Weekly report error: %s' % err)
        return False, err
    except Exception as e:
        print(f'Weekly report error: {e}')
        return False, str(e)


@notif_bp.route('/admin/send-weekly-report', methods=['POST'])
@login_required
def trigger_weekly_report():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    ok, msg = send_weekly_report()
    flash(('Weekly report sent' if ok else msg), 'completed' if ok else 'error')
    return redirect(url_for('notif.admin_analytics'))


# ── Monthly Revenue Report Email ──────────────────────────────────────────────
def send_monthly_report(year, month):
    """Generate and email a monthly report for the given year/month."""
    try:
        from app import mail
        from flask_mail import Message
        import os, calendar

        month_start = datetime(year, month, 1)
        last_day    = calendar.monthrange(year, month)[1]
        month_end   = datetime(year, month, last_day, 23, 59, 59)
        month_label = month_start.strftime('%B %Y')

        def _q(col):
            return float(db.session.query(db.func.sum(col)).filter(
                Transaction.status == 'completed',
                Transaction.network != 'TOPUP',
                Transaction.created_at >= month_start,
                Transaction.created_at <= month_end
            ).scalar() or 0)

        rev    = _q(Transaction.amount)
        cost   = _q(Transaction.cost)
        profit = rev - cost

        orders = Transaction.query.filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP',
            Transaction.created_at >= month_start,
            Transaction.created_at <= month_end
        ).count()

        # Top 10 agents by sales (wallet purchases + purchase link sales combined)
        top_agents = db.session.query(
            User.username,
            User.role,
            db.func.sum(Transaction.amount).label('sales'),
            db.func.count(Transaction.id).label('orders'),
            db.func.sum(db.func.coalesce(Transaction.amount - Transaction.cost, 0)).label('earnings')
        ).join(
            Transaction,
            db.or_(Transaction.user_id == User.id, Transaction.sold_by == User.id)
        ).filter(
             User.role.in_(['agent', 'subagent']),
             Transaction.status == 'completed',
             Transaction.network != 'TOPUP',
             Transaction.created_at >= month_start,
             Transaction.created_at <= month_end
         )\
         .group_by(User.id)\
         .order_by(db.desc('sales')).limit(10).all()

        # Top networks
        top_networks = db.session.query(
            Transaction.network,
            db.func.count(Transaction.id).label('cnt'),
            db.func.sum(Transaction.amount).label('rev')
        ).filter(
            Transaction.status == 'completed',
            Transaction.network != 'TOPUP',
            Transaction.created_at >= month_start,
            Transaction.created_at <= month_end
        ).group_by(Transaction.network).order_by(db.desc('rev')).all()

        # Build agent rows
        medal = ['🥇', '🥈', '🥉']
        agent_rows = ''.join([
            f'<tr style="border-bottom:1px solid #f1f5f9">'
            f'<td style="padding:10px 8px;font-weight:700;color:#64748b">{medal[i] if i < 3 else str(i+1)}</td>'
            f'<td style="padding:10px 8px;font-weight:600;color:#1e293b">{a.username}</td>'
            f'<td style="padding:10px 8px;font-weight:700;color:#1e40af">GH₵{float(a.sales):.2f}</td>'
            f'<td style="padding:10px 8px;color:#16a34a;font-weight:600">GH₵{float(a.earnings):.2f}</td>'
            f'<td style="padding:10px 8px;color:#64748b">{a.orders}</td>'
            f'</tr>'
            for i, a in enumerate(top_agents)
        ]) if top_agents else '<tr><td colspan="5" style="padding:16px;text-align:center;color:#94a3b8">No sales this month</td></tr>'

        network_rows = ''.join([
            f'<tr style="border-bottom:1px solid #f1f5f9">'
            f'<td style="padding:8px;font-weight:700">{n.network}</td>'
            f'<td style="padding:8px;color:#64748b">{n.cnt} orders</td>'
            f'<td style="padding:8px;font-weight:600;color:#1e40af">GH₵{float(n.rev):.2f}</td>'
            f'</tr>'
            for n in top_networks
        ]) if top_networks else ''

        admin_email = os.environ.get('MAIL_USERNAME', '')
        if not admin_email:
            return False, 'Admin email not configured'

        from app.services.mailer import send_email
        ok, err = send_email(
            admin_email,
            f'Monthly Report — {month_label}',
            f'''
            <div style="font-family:sans-serif;max-width:600px;margin:auto;padding:24px">
                <div style="background:#1e40af;padding:20px 24px;border-radius:12px 12px 0 0">
                    <h2 style="color:white;margin:0;font-size:20px">📊 Monthly Report</h2>
                    <p style="color:#bfdbfe;margin:4px 0 0;font-size:14px">{month_label}</p>
                </div>
                <div style="background:#ffffff;padding:24px;border:1px solid #e2e8f0;border-top:none;border-radius:0 0 12px 12px">

                    <!-- Summary cards -->
                    <div style="display:grid;grid-template-columns:1fr 1fr 1fr 1fr;gap:12px;margin-bottom:24px">
                        <div style="background:#eff6ff;border-radius:10px;padding:14px;text-align:center">
                            <p style="margin:0;font-size:10px;color:#3b82f6;font-weight:700;text-transform:uppercase">Revenue</p>
                            <p style="margin:4px 0 0;font-size:18px;font-weight:900;color:#1e40af">GH₵{rev:.2f}</p>
                        </div>
                        <div style="background:#fef9c3;border-radius:10px;padding:14px;text-align:center">
                            <p style="margin:0;font-size:10px;color:#ca8a04;font-weight:700;text-transform:uppercase">Cost</p>
                            <p style="margin:4px 0 0;font-size:18px;font-weight:900;color:#92400e">GH₵{cost:.2f}</p>
                        </div>
                        <div style="background:#f0fdf4;border-radius:10px;padding:14px;text-align:center">
                            <p style="margin:0;font-size:10px;color:#16a34a;font-weight:700;text-transform:uppercase">Profit</p>
                            <p style="margin:4px 0 0;font-size:18px;font-weight:900;color:#166534">GH₵{profit:.2f}</p>
                        </div>
                        <div style="background:#faf5ff;border-radius:10px;padding:14px;text-align:center">
                            <p style="margin:0;font-size:10px;color:#7c3aed;font-weight:700;text-transform:uppercase">Orders</p>
                            <p style="margin:4px 0 0;font-size:18px;font-weight:900;color:#5b21b6">{orders}</p>
                        </div>
                    </div>

                    <!-- Top agents -->
                    <h3 style="color:#1e293b;margin:0 0 12px 0;font-size:15px">🏆 Top Agents by Sales</h3>
                    <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:24px">
                        <thead>
                            <tr style="background:#f8fafc">
                                <th style="padding:8px;text-align:left;color:#64748b;font-weight:600">#</th>
                                <th style="padding:8px;text-align:left;color:#64748b;font-weight:600">Agent</th>
                                <th style="padding:8px;text-align:left;color:#64748b;font-weight:600">Sales</th>
                                <th style="padding:8px;text-align:left;color:#64748b;font-weight:600">Earnings</th>
                                <th style="padding:8px;text-align:left;color:#64748b;font-weight:600">Orders</th>
                            </tr>
                        </thead>
                        <tbody>{agent_rows}</tbody>
                    </table>

                    <!-- Top networks -->
                    {'<h3 style="color:#1e293b;margin:0 0 12px 0;font-size:15px">📶 Top Networks</h3><table style="width:100%;border-collapse:collapse;font-size:13px"><thead><tr style="background:#f8fafc"><th style="padding:8px;text-align:left;color:#64748b">Network</th><th style="padding:8px;text-align:left;color:#64748b">Orders</th><th style="padding:8px;text-align:left;color:#64748b">Revenue</th></tr></thead><tbody>' + network_rows + '</tbody></table>' if network_rows else ''}

                    <p style="margin-top:24px;font-size:12px;color:#94a3b8;border-top:1px solid #f1f5f9;padding-top:16px">
                        Best Data Offer Zone — Monthly Report · Generated {datetime.utcnow().strftime("%d %b %Y %H:%M")} UTC
                    </p>
                </div>
            </div>
            '''
        )
        if ok:
            return True, f'Monthly report for {month_label} sent successfully'
        return False, err
    except Exception as e:
        print(f'Monthly report error: {e}')
        return False, str(e)


@notif_bp.route('/admin/send-monthly-report', methods=['POST'])
@login_required
def trigger_monthly_report():
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    try:
        year  = int(request.form.get('year',  datetime.utcnow().year))
        month = int(request.form.get('month', datetime.utcnow().month))
        if not (1 <= month <= 12) or year < 2020:
            flash('Invalid month or year.', 'error')
            return redirect(url_for('notif.admin_analytics'))
    except (ValueError, TypeError):
        flash('Invalid month or year.', 'error')
        return redirect(url_for('notif.admin_analytics'))

    ok, msg = send_monthly_report(year, month)
    flash(f'✅ {msg}' if ok else f'❌ {msg}', 'completed' if ok else 'error')
    return redirect(url_for('notif.admin_analytics'))


# ── Provider Balance Alert (ElsBee + DataMart) ───────────────────────────────
DEFAULT_BALANCE_THRESHOLD = 50.0  # GH₵

def _get_balance_threshold():
    try:
        from app.models import SiteConfig
        return float(SiteConfig.get('balance_alert_threshold', str(DEFAULT_BALANCE_THRESHOLD)))
    except Exception:
        return DEFAULT_BALANCE_THRESHOLD


def check_provider_balance_alert():
    """Check both ElsBee and DataMart balances. Email admin if either is low."""
    threshold = _get_balance_threshold()
    alerts = []

    try:
        from app.services.elsbee import get_balance as eb_balance
        r = eb_balance()
        if r.get('status') == 'success':
            bal = float(r.get('data', {}).get('balance', 999))
            if bal < threshold:
                alerts.append(('ElsBee', bal, 'https://databosshub.org'))
    except Exception as e:
        print(f'ElsBee balance check error: {e}')

    try:
        from app.services.datamart import get_balance_data
        r = get_balance_data()
        if r.get('status') == 'success':
            bal = float(r.get('data', {}).get('balance', 999))
            if bal < threshold:
                alerts.append(('DataMart', bal, 'https://datamartgh.shop'))
    except Exception as e:
        print(f'DataMart balance check error: {e}')

    if not alerts:
        return

    try:
        from app import mail
        from flask_mail import Message
        import os
        admin_email = os.environ.get('MAIL_USERNAME', '')
        if not admin_email:
            return

        rows = ''.join([
            f'<tr>'
            f'<td style="padding:8px 12px;font-weight:600">{name}</td>'
            f'<td style="padding:8px 12px;color:#dc2626;font-weight:700">GH₵{bal:.2f}</td>'
            f'<td style="padding:8px 12px"><a href="{url}" style="color:#2563eb">Top Up →</a></td>'
            f'</tr>'
            for name, bal, url in alerts
        ])

        mail.send(Message(
            subject=f'⚠️ Low Provider Balance Alert — {len(alerts)} provider(s)',
            recipients=[admin_email],
            html=f'''
            <div style="font-family:sans-serif;max-width:520px;margin:auto;padding:24px">
                <h2 style="color:#dc2626">⚠️ Low Provider Balance</h2>
                <p style="color:#64748b">The following provider wallet(s) are below the
                <strong>GH₵{threshold:.0f}</strong> alert threshold. Orders may fail if not topped up.</p>
                <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0;
                              border:1px solid #e2e8f0;border-radius:8px;overflow:hidden">
                    <thead>
                        <tr style="background:#f8fafc">
                            <th style="padding:8px 12px;text-align:left;color:#64748b">Provider</th>
                            <th style="padding:8px 12px;text-align:left;color:#64748b">Balance</th>
                            <th style="padding:8px 12px;text-align:left;color:#64748b">Action</th>
                        </tr>
                    </thead>
                    <tbody>{rows}</tbody>
                </table>
                <p style="color:#94a3b8;font-size:12px">
                    You can adjust the alert threshold in Admin → Provider Settings.
                </p>
            </div>
            '''
        ))
        print(f'⚠️ Low balance alert sent for: {[a[0] for a in alerts]}')
    except Exception as e:
        print(f'Balance alert email error: {e}')


def check_sms_balance_alert():
    """Check Arkesel and Wigal SMS balances. Email admin if either is low."""
    try:
        from app.models import SiteConfig
        sms_threshold = int(SiteConfig.get('sms_balance_alert_threshold', '50'))
    except Exception:
        sms_threshold = 50

    alerts = []

    try:
        from app.services.arkesel import get_balance as ark_balance
        r = ark_balance()
        if r.get('status') == 'success':
            bal = int(str(r.get('sms_balance', '999')).replace(',', '') or 999)
            if bal < sms_threshold:
                alerts.append(('Arkesel', f'{bal} SMS credits', 'https://sms.arkesel.com'))
    except Exception as e:
        print(f'Arkesel SMS balance check error: {e}')

    try:
        from app.services.wigal import get_balance as wig_balance
        r = wig_balance()
        if r.get('status') == 'success':
            bal = int(r.get('sms_balance', 999) or 999)
            if bal < sms_threshold:
                alerts.append(('Wigal', f'{bal} SMS credits', 'https://frog.wigal.com.gh'))
    except Exception as e:
        print(f'Wigal SMS balance check error: {e}')

    if not alerts:
        return

    try:
        from app import mail
        from flask_mail import Message
        import os
        admin_email = os.environ.get('MAIL_USERNAME', '')
        if not admin_email:
            return

        rows = ''.join([
            f'<tr>'
            f'<td style="padding:8px 12px;font-weight:600">{name}</td>'
            f'<td style="padding:8px 12px;color:#dc2626;font-weight:700">{bal}</td>'
            f'<td style="padding:8px 12px"><a href="{url}" style="color:#2563eb">Top Up →</a></td>'
            f'</tr>'
            for name, bal, url in alerts
        ])

        mail.send(Message(
            subject=f'⚠️ Low SMS Balance Alert — {len(alerts)} provider(s)',
            recipients=[admin_email],
            html=f'''
            <div style="font-family:sans-serif;max-width:520px;margin:auto;padding:24px">
                <h2 style="color:#dc2626">⚠️ Low SMS Balance</h2>
                <p style="color:#64748b">The following SMS provider(s) are below
                <strong>{sms_threshold} credits</strong>. SMS notifications may stop working.</p>
                <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0;
                              border:1px solid #e2e8f0;border-radius:8px;overflow:hidden">
                    <thead>
                        <tr style="background:#f8fafc">
                            <th style="padding:8px 12px;text-align:left;color:#64748b">Provider</th>
                            <th style="padding:8px 12px;text-align:left;color:#64748b">Balance</th>
                            <th style="padding:8px 12px;text-align:left;color:#64748b">Action</th>
                        </tr>
                    </thead>
                    <tbody>{rows}</tbody>
                </table>
            </div>
            '''
        ))
        print(f'⚠️ Low SMS balance alert sent for: {[a[0] for a in alerts]}')
    except Exception as e:
        print(f'SMS balance alert email error: {e}')


def check_admin_wallet_alert():
    """Email admin if their own wallet balance is low."""
    try:
        from app.models import SiteConfig, User, Wallet
        threshold = float(SiteConfig.get('admin_wallet_alert_threshold', '20'))
        admin = User.query.filter_by(role='admin').order_by(User.id).first()
        if not admin or not admin.wallet:
            return
        bal = float(admin.wallet.balance)
        if bal >= threshold:
            return

        from app import mail
        from flask_mail import Message
        import os
        admin_email = os.environ.get('MAIL_USERNAME', '')
        if not admin_email:
            return

        mail.send(Message(
            subject=f'⚠️ Low Admin Wallet Alert — GH₵{bal:.2f} remaining',
            recipients=[admin_email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#dc2626">⚠️ Admin Wallet Low</h2>
                <p style="color:#64748b">Your admin wallet balance is
                <strong style="color:#dc2626">GH₵{bal:.2f}</strong>,
                which is below the <strong>GH₵{threshold:.0f}</strong> alert threshold.</p>
                <p style="color:#64748b">Top up your wallet to ensure orders continue processing.</p>
                <a href="https://bestdataofferzone.shop/wallet/topup"
                   style="display:inline-block;margin-top:12px;background:#2563eb;color:white;
                          padding:10px 24px;border-radius:8px;text-decoration:none;font-weight:700">
                    Top Up Now →
                </a>
            </div>
            '''
        ))
        print(f'⚠️ Admin wallet low alert sent: GH₵{bal:.2f}')
    except Exception as e:
        print(f'Admin wallet alert error: {e}')


# ── Consecutive Order Failure Alert ──────────────────────────────────────────
def check_order_failure_alert():
    """Email admin if last 3 orders all failed."""
    try:
        from app import mail
        from flask_mail import Message
        import os

        last_3 = Transaction.query.filter(
            Transaction.network != 'TOPUP'
        ).order_by(Transaction.created_at.desc()).limit(3).all()

        if len(last_3) == 3 and all(t.status == 'failed' for t in last_3):
            admin_email = os.environ.get('MAIL_USERNAME', '')
            if not admin_email:
                return
            msg = Message(
                subject='🚨 Alert: 3 Consecutive Order Failures',
                recipients=[admin_email],
                html=f'''
                <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                    <h2 style="color:#dc2626">🚨 Order Failure Alert</h2>
                    <p style="color:#64748b">The last 3 orders have all failed. There may be an issue with the DataBossHub API or your provider balance.</p>
                    <table style="width:100%;border-collapse:collapse;font-size:13px;margin:16px 0">
                        {''.join([f"<tr><td style='padding:6px 0;color:#64748b'>{t.reference}</td><td style='color:#dc2626;font-weight:600'>{t.network} {t.volume}GB → {t.recipient}</td></tr>" for t in last_3])}
                    </table>
                    <p style="color:#64748b;font-size:13px">Check your ElsBee balance and API status immediately.</p>
                </div>
                '''
            )
            mail.send(msg)
            print('🚨 Order failure alert sent')
    except Exception as e:
        print(f'Failure alert error: {e}')


def send_single_failure_email(tx, buyer=None):
    """Immediately email admin about a single order failure (invalid format or provider rejection)."""
    try:
        from app import mail
        from flask_mail import Message
        import os

        admin_email = os.environ.get('MAIL_USERNAME', '')
        if not admin_email:
            return
        buyer_name = buyer.username if buyer else 'Unknown'
        subject = f'❌ Order Failed — {tx.network} {tx.volume} to {tx.recipient}'
        msg = Message(
            subject=subject,
            recipients=[admin_email],
            html=f'''
            <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                <h2 style="color:#dc2626">❌ Order Failed</h2>
                <p style="color:#64748b">An order has failed and requires your attention.</p>
                <table style="width:100%;border-collapse:collapse;font-size:13px;margin:16px 0">
                    <tr><td style="padding:6px 0;color:#64748b">Reference</td><td style="font-weight:600;font-family:monospace">{tx.reference}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Buyer</td><td style="font-weight:600">{buyer_name}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Network</td><td style="font-weight:600">{tx.network}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Volume</td><td style="font-weight:600">{tx.volume}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Recipient</td><td style="font-weight:600">{tx.recipient}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Amount</td><td style="font-weight:600">GH₵{float(tx.amount or 0):.2f}</td></tr>
                    <tr><td style="padding:6px 0;color:#64748b">Status</td><td style="font-weight:600;color:#dc2626">{tx.status.upper()}</td></tr>
                </table>
                <p style="color:#64748b;font-size:13px">Best Data Offer Zone</p>
            </div>
            '''
        )
        mail.send(msg)
        print(f'Single failure email sent for {tx.reference}')
    except Exception as e:
        print(f'Single failure email error: {e}')
