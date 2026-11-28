from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app.models import SupportTicket, TicketReply, User
from app import db
import os
from datetime import datetime

support_bp = Blueprint('support', __name__)

ADMIN_EMAIL = os.environ.get('MAIL_USERNAME', '')


def _send_ticket_notification(to_email, subject, html):
    try:
        from app import mail
        from flask_mail import Mail as _Mail, Message
        import os
        from flask import current_app
        # Use Gmail for better deliverability to agents/users
        gmail_user = os.environ.get('GMAIL_USERNAME', os.environ.get('MAIL_USERNAME', ''))
        gmail_pass = os.environ.get('GMAIL_PASSWORD', os.environ.get('MAIL_PASSWORD', ''))
        if gmail_user and gmail_pass:
            app = current_app._get_current_object()
            gmail = _Mail()
            old = {k: app.config.get(k) for k in ['MAIL_SERVER','MAIL_PORT','MAIL_USERNAME','MAIL_PASSWORD','MAIL_DEFAULT_SENDER']}
            app.config['MAIL_SERVER']   = 'smtp.gmail.com'
            app.config['MAIL_PORT']     = 587
            app.config['MAIL_USE_TLS']  = True
            app.config['MAIL_USERNAME'] = gmail_user
            app.config['MAIL_PASSWORD'] = gmail_pass
            app.config['MAIL_DEFAULT_SENDER'] = ('Best Data Offer Zone', gmail_user)
            gmail.init_app(app)
            gmail.send(Message(subject=subject, recipients=[to_email], html=html))
            # Restore original config
            for k, v in old.items():
                if v is not None:
                    app.config[k] = v
            mail.init_app(app)
        else:
            mail.send(Message(subject=subject, recipients=[to_email], html=html))
    except Exception as e:
        print(f'Support email error: {e}')


# ── Agent/Subagent: submit & view tickets ────────────────────────────────────

@support_bp.route('/support')
@login_required
def index():
    tickets = SupportTicket.query.filter_by(user_id=current_user.id)\
        .order_by(SupportTicket.updated_at.desc()).all()
    from app.routes.dashboard import _resolve_wallet_balance
    return render_template('dashboard/support.html', tickets=tickets,
                           wallet_balance=_resolve_wallet_balance())


@support_bp.route('/support/new', methods=['POST'])
@login_required
def new_ticket():
    subject = request.form.get('subject', '').strip()
    message = request.form.get('message', '').strip()
    if not subject or not message:
        flash('Subject and message are required.', 'error')
        return redirect(url_for('support.index'))

    ticket = SupportTicket(user_id=current_user.id, subject=subject)
    db.session.add(ticket)
    db.session.flush()

    reply = TicketReply(ticket_id=ticket.id, sender_id=current_user.id, message=message)
    db.session.add(reply)
    db.session.commit()

    # Notify admin
    _send_ticket_notification(ADMIN_EMAIL,
        f'🎫 New Support Ticket — {subject}',
        f'''<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
            <h2 style="color:#2563eb">🎫 New Support Ticket</h2>
            <p><strong>{current_user.username}</strong> ({current_user.email}) opened a ticket:</p>
            <p style="background:#f8fafc;padding:12px;border-radius:8px;border-left:3px solid #2563eb">{message}</p>
            <a href="{os.environ.get("APP_URL","https://bestdataofferzone.shop")}/admin/support/{ticket.id}"
               style="display:inline-block;margin-top:16px;background:#2563eb;color:white;padding:10px 20px;border-radius:8px;text-decoration:none">
               View & Reply →
            </a>
        </div>'''
    )

    flash('✅ Support ticket submitted. We\'ll get back to you shortly.', 'completed')
    return redirect(url_for('support.view_ticket', ticket_id=ticket.id))


@support_bp.route('/support/<int:ticket_id>')
@login_required
def view_ticket(ticket_id):
    ticket = SupportTicket.query.filter_by(id=ticket_id, user_id=current_user.id).first_or_404()
    from app.routes.dashboard import _resolve_wallet_balance
    return render_template('dashboard/support_ticket.html', ticket=ticket,
                           wallet_balance=_resolve_wallet_balance())


@support_bp.route('/support/<int:ticket_id>/reply', methods=['POST'])
@login_required
def reply_ticket(ticket_id):
    ticket = SupportTicket.query.filter_by(id=ticket_id, user_id=current_user.id).first_or_404()
    message = request.form.get('message', '').strip()
    if not message:
        flash('Message cannot be empty.', 'error')
        return redirect(url_for('support.view_ticket', ticket_id=ticket_id))

    reply = TicketReply(ticket_id=ticket.id, sender_id=current_user.id, message=message)
    db.session.add(reply)
    ticket.status = 'open'
    db.session.commit()

    _send_ticket_notification(ADMIN_EMAIL,
        f'💬 Ticket Reply — {ticket.subject}',
        f'''<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
            <h2 style="color:#7c3aed">💬 New Reply on Ticket #{ticket.id}</h2>
            <p><strong>{current_user.username}</strong> replied:</p>
            <p style="background:#f8fafc;padding:12px;border-radius:8px;border-left:3px solid #7c3aed">{message}</p>
            <a href="{os.environ.get("APP_URL","https://bestdataofferzone.shop")}/admin/support/{ticket.id}"
               style="display:inline-block;margin-top:16px;background:#7c3aed;color:white;padding:10px 20px;border-radius:8px;text-decoration:none">
               View & Reply →
            </a>
        </div>'''
    )
    flash('✅ Reply sent.', 'completed')
    return redirect(url_for('support.view_ticket', ticket_id=ticket_id))


# ── Admin: manage all tickets ─────────────────────────────────────────────────

@support_bp.route('/admin/support')
@login_required
def admin_tickets():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    from flask import session
    from datetime import datetime
    session['visited_support'] = datetime.utcnow().isoformat()
    tickets = SupportTicket.query.order_by(SupportTicket.updated_at.desc()).all()
    from app.routes.dashboard import _resolve_wallet_balance
    return render_template('dashboard/admin_support.html', tickets=tickets,
                           wallet_balance=_resolve_wallet_balance())


@support_bp.route('/admin/support/<int:ticket_id>')
@login_required
def admin_view_ticket(ticket_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    ticket = SupportTicket.query.get_or_404(ticket_id)
    from app.routes.dashboard import _resolve_wallet_balance
    return render_template('dashboard/admin_support_ticket.html', ticket=ticket,
                           wallet_balance=_resolve_wallet_balance())


@support_bp.route('/admin/support/<int:ticket_id>/reply', methods=['POST'])
@login_required
def admin_reply_ticket(ticket_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    ticket = SupportTicket.query.get_or_404(ticket_id)
    message = request.form.get('message', '').strip()
    status  = request.form.get('status', ticket.status)
    if not message:
        flash('Message cannot be empty.', 'error')
        return redirect(url_for('support.admin_view_ticket', ticket_id=ticket_id))

    reply = TicketReply(ticket_id=ticket.id, sender_id=current_user.id, message=message)
    db.session.add(reply)
    ticket.status = status
    db.session.commit()

    # Notify the agent
    _send_ticket_notification(ticket.user.email,
        f'💬 Reply on your ticket — {ticket.subject}',
        f'''<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
            <h2 style="color:#16a34a">💬 Support Reply</h2>
            <p>Hi <strong>{ticket.user.username}</strong>, the support team replied to your ticket:</p>
            <p style="background:#f0fdf4;padding:12px;border-radius:8px;border-left:3px solid #16a34a">{message}</p>
            <p style="color:#64748b;font-size:13px">Ticket status: <strong>{status}</strong></p>
            <a href="{os.environ.get("APP_URL","https://bestdataofferzone.shop")}/support/{ticket.id}"
               style="display:inline-block;margin-top:16px;background:#16a34a;color:white;padding:10px 20px;border-radius:8px;text-decoration:none">
               View Ticket →
            </a>
        </div>'''
    )

    # Push in-app notification to agent
    try:
        from app.routes.notifications import push_notification
        push_notification(ticket.user_id,
            f'💬 Support reply on: {ticket.subject}',
            type='info', link=f'/support/{ticket.id}')
        db.session.commit()
    except Exception:
        pass

    flash('✅ Reply sent to agent.', 'completed')
    return redirect(url_for('support.admin_view_ticket', ticket_id=ticket_id))


# ── Widget JSON API ───────────────────────────────────────────────────────────

@support_bp.route('/api/widget/tickets')
@login_required
def widget_tickets():
    """Return the current user's tickets as JSON for the support widget."""
    tickets = SupportTicket.query.filter_by(user_id=current_user.id)\
        .order_by(SupportTicket.updated_at.desc()).limit(20).all()
    
    return jsonify([{
        'id':          t.id,
        'subject':     t.subject,
        'status':      t.status,
        'updated_at':  t.updated_at.strftime('%d %b %Y %H:%M'),
        'reply_count': t.replies.count(),
        # Return the latest reply timestamp so client can detect new messages
        'last_reply_at': t.replies.order_by(TicketReply.created_at.desc()).first().created_at.isoformat()
                         if t.replies.count() > 0 else None,
        # Flag if latest reply is from support (not the user themselves)
        'has_support_reply': t.replies.order_by(TicketReply.created_at.desc()).first().sender_id != current_user.id
                             if t.replies.count() > 0 else False,
    } for t in tickets])


@support_bp.route('/api/widget/tickets/<int:ticket_id>')
@login_required
def widget_ticket_detail(ticket_id):
    """Return a single ticket with its full message thread."""
    ticket = SupportTicket.query.filter_by(id=ticket_id, user_id=current_user.id).first_or_404()
    
    # Mark ticket as read (no DB column needed - client handles this via localStorage)
    
    
    replies = [{
        'id':         r.id,
        'message':    r.message,
        'is_mine':    r.sender_id == current_user.id,
        'created_at': r.created_at.strftime('%d %b %H:%M'),
    } for r in ticket.replies.order_by(TicketReply.created_at.asc()).all()]
    return jsonify({
        'id':      ticket.id,
        'subject': ticket.subject,
        'status':  ticket.status,
        'replies': replies,
    })


@support_bp.route('/api/widget/tickets/new', methods=['POST'])
@login_required
def widget_new_ticket():
    """Create a new ticket from the widget."""
    data    = request.get_json(silent=True) or {}
    subject = (data.get('subject') or '').strip()
    message = (data.get('message') or '').strip()
    if not subject or not message:
        return jsonify({'error': 'Subject and message are required.'}), 400

    ticket = SupportTicket(user_id=current_user.id, subject=subject)
    db.session.add(ticket)
    db.session.flush()

    reply = TicketReply(ticket_id=ticket.id, sender_id=current_user.id, message=message)
    db.session.add(reply)
    db.session.commit()

    # Notify admin
    _send_ticket_notification(ADMIN_EMAIL,
        f'🎫 New Support Ticket — {subject}',
        f'''<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
            <h2 style="color:#2563eb">🎫 New Support Ticket</h2>
            <p><strong>{current_user.username}</strong> ({current_user.email}) opened a ticket:</p>
            <p style="background:#f8fafc;padding:12px;border-radius:8px;border-left:3px solid #2563eb">{message}</p>
            <a href="{os.environ.get("APP_URL","https://bestdataofferzone.shop")}/admin/support/{ticket.id}"
               style="display:inline-block;margin-top:16px;background:#2563eb;color:white;padding:10px 20px;border-radius:8px;text-decoration:none">
               View &amp; Reply →
            </a>
        </div>'''
    )

    return jsonify({'id': ticket.id, 'subject': ticket.subject, 'status': ticket.status}), 201


@support_bp.route('/api/widget/tickets/<int:ticket_id>/reply', methods=['POST'])
@login_required
def widget_reply_ticket(ticket_id):
    """Add a reply to an existing ticket from the widget."""
    ticket  = SupportTicket.query.filter_by(id=ticket_id, user_id=current_user.id).first_or_404()
    data    = request.get_json(silent=True) or {}
    message = (data.get('message') or '').strip()
    if not message:
        return jsonify({'error': 'Message cannot be empty.'}), 400
    if ticket.status == 'resolved':
        return jsonify({'error': 'This ticket is already resolved.'}), 400

    reply = TicketReply(ticket_id=ticket.id, sender_id=current_user.id, message=message)
    db.session.add(reply)
    ticket.status = 'open'
    db.session.commit()

    _send_ticket_notification(ADMIN_EMAIL,
        f'💬 Ticket Reply — {ticket.subject}',
        f'''<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
            <h2 style="color:#7c3aed">💬 New Reply on Ticket #{ticket.id}</h2>
            <p><strong>{current_user.username}</strong> replied:</p>
            <p style="background:#f8fafc;padding:12px;border-radius:8px;border-left:3px solid #7c3aed">{message}</p>
            <a href="{os.environ.get("APP_URL","https://bestdataofferzone.shop")}/admin/support/{ticket.id}"
               style="display:inline-block;margin-top:16px;background:#7c3aed;color:white;padding:10px 20px;border-radius:8px;text-decoration:none">
               View &amp; Reply →
            </a>
        </div>'''
    )

    return jsonify({
        'id':         reply.id,
        'message':    reply.message,
        'is_mine':    True,
        'created_at': reply.created_at.strftime('%d %b %H:%M'),
    }), 201


# ── Guest Contact Form ────────────────────────────────────────────────────────

@support_bp.route('/api/widget/guest-contact', methods=['POST'])
def guest_contact():
    """Handle contact form submissions from non-authenticated users."""
    data    = request.get_json(silent=True) or {}
    name    = (data.get('name') or '').strip()
    email   = (data.get('email') or '').strip()
    message = (data.get('message') or '').strip()
    
    if not name or not email or not message:
        return jsonify({'error': 'All fields are required.'}), 400
    
    # Basic email validation
    if '@' not in email or '.' not in email:
        return jsonify({'error': 'Please enter a valid email address.'}), 400
    
    # Send email to admin
    _send_ticket_notification(ADMIN_EMAIL,
        f'💬 Guest Contact — {name}',
        f'''<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
            <h2 style="color:#2563eb">💬 Guest Contact Form</h2>
            <p><strong>{name}</strong> ({email}) sent a message:</p>
            <p style="background:#f8fafc;padding:12px;border-radius:8px;border-left:3px solid #2563eb">{message}</p>
            <p style="color:#64748b;font-size:13px;margin-top:16px">
                Reply directly to: <a href="mailto:{email}" style="color:#2563eb">{email}</a>
            </p>
        </div>'''
    )
    
    return jsonify({'success': True, 'message': 'Message sent! We\'ll get back to you shortly.'}), 200


# ── Admin API for polling ─────────────────────────────────────────────────────

@support_bp.route('/api/admin/tickets/<int:ticket_id>')
@login_required
def admin_ticket_detail(ticket_id):
    """Return a single ticket with its full message thread for admin."""
    if current_user.role != 'admin':
        return jsonify({'error': 'Unauthorized'}), 403
    
    ticket = SupportTicket.query.get_or_404(ticket_id)
    replies = [{
        'id':         r.id,
        'message':    r.message,
        'is_admin':   r.sender.role == 'admin',
        'sender':     r.sender.username,
        'created_at': r.created_at.strftime('%d %b %H:%M'),
    } for r in ticket.replies.order_by(TicketReply.created_at.asc()).all()]
    return jsonify({
        'id':      ticket.id,
        'subject': ticket.subject,
        'status':  ticket.status,
        'replies': replies,
    })
