from datetime import datetime, timedelta
from html import escape

from flask import current_app

from app import db
from app.models import StorefrontOrderEmail
from app.services.mailer import send_email


def order_email_table_available():
    return db.inspect(db.session.connection()).has_table(StorefrontOrderEmail.__tablename__)


def send_pending_storefront_order_emails(limit=5):
    """Deliver queued status emails, retaining failed attempts for the next poll."""
    if not order_email_table_available():
        current_app.logger.error('Storefront order email table is missing; run the storefront database migration.')
        return
    for _ in range(limit):
        queued = StorefrontOrderEmail.query.filter(
            StorefrontOrderEmail.status == 'pending',
            StorefrontOrderEmail.next_attempt_at <= datetime.utcnow(),
        ).order_by(StorefrontOrderEmail.id).with_for_update().first()
        if not queued:
            db.session.rollback()
            return
        event = queued.event
        order = event.storefront_order
        status = event.status.replace('_', ' ').title()
        body = (
            '<p>A storefront order status has changed.</p>'
            f'<p>Reference: {escape(order.reference)}<br>'
            f'Bundle: {escape(order.network)} {escape(order.volume)}<br>'
            f'Status: {escape(status)}</p>'
            '<p>Sign in to your storefront to view the order timeline.</p>'
        )
        ok, message = send_email(queued.recipient, f'Storefront order {status}', body)
        queued.attempts += 1
        if ok:
            queued.status = 'sent'
            queued.sent_at = datetime.utcnow()
            queued.last_error = None
        else:
            queued.last_error = str(message)[:500]
            queued.next_attempt_at = datetime.utcnow() + timedelta(minutes=15)
            current_app.logger.error(
                'Could not send storefront order email for event %s: %s', queued.event_id, message
            )
        db.session.commit()
