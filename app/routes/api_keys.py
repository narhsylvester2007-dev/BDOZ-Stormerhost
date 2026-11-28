import secrets
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app import db
from app.models import User

api_keys_bp = Blueprint('api_keys', __name__)


@api_keys_bp.route('/api-docs')
@login_required
def api_docs():
    base_url = request.host_url.rstrip('/')
    return render_template('dashboard/api_docs.html', base_url=base_url)


@api_keys_bp.route('/api-key/regenerate', methods=['POST'])
@login_required
def regenerate_api_key():
    """Generate a fresh unique API key for the current user."""
    while True:
        new_key = secrets.token_hex(32)
        if not User.query.filter_by(api_key=new_key).first():
            break
    current_user.api_key = new_key
    db.session.commit()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'status': 1, 'api_key': new_key})
    flash('API key regenerated successfully.', 'success')
    return redirect(request.referrer or url_for('api_keys.api_docs'))


@api_keys_bp.route('/api-key/webhook', methods=['POST'])
@login_required
def save_webhook():
    """Save or clear the user's webhook URL and selected events."""
    webhook_url = request.form.get('webhook_url', '').strip()
    if webhook_url and not (webhook_url.startswith('http://') or webhook_url.startswith('https://')):
        flash('Webhook URL must start with http:// or https://', 'error')
        return redirect(url_for('api_keys.api_docs') + '#webhooks')

    # Collect selected events
    all_events = ['order.created', 'order.processing', 'order.completed', 'order.failed', 'order.refunded']
    selected = [e for e in all_events if request.form.get(e)]
    webhook_events = ','.join(selected) if selected else 'order.completed'

    current_user.webhook_url = webhook_url or None
    current_user.webhook_events = webhook_events
    if webhook_url and not current_user.webhook_secret:
        current_user.webhook_secret = secrets.token_hex(32)
    db.session.commit()
    flash('Webhook saved.' if webhook_url else 'Webhook URL removed.', 'success')
    return redirect(url_for('api_keys.api_docs') + '#webhooks')


@api_keys_bp.route('/api-key/webhook-secret/regenerate', methods=['POST'])
@login_required
def regenerate_webhook_secret():
    """Regenerate the webhook signing secret."""
    current_user.webhook_secret = secrets.token_hex(32)
    db.session.commit()
    flash('Webhook secret regenerated.', 'success')
    return redirect(url_for('api_keys.api_docs') + '#webhooks')
