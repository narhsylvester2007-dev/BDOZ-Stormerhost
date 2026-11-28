"""Persist and process broadcast SMS recipients without automatic retries."""

import os
from datetime import datetime, timedelta

from flask import current_app

from app import db
from app.models import SmsBroadcastRecipient
from app.services.sms import send_sms_by_provider


def sms_broadcast_tables_available():
    inspector = db.inspect(db.session.connection())
    return all(inspector.has_table(name) for name in ('sms_broadcasts', 'sms_broadcast_recipients'))


def process_sms_broadcasts():
    if not sms_broadcast_tables_available():
        current_app.logger.warning('SMS broadcast tables are missing; run the database repair.')
        return

    try:
        limit = int(os.environ.get('SMS_BROADCAST_BATCH', '25'))
    except ValueError:
        current_app.logger.error('SMS_BROADCAST_BATCH must be an integer between 1 and 100.')
        return
    if not 1 <= limit <= 100:
        current_app.logger.error('SMS_BROADCAST_BATCH must be between 1 and 100.')
        return

    cutoff = datetime.utcnow() - timedelta(minutes=3)
    SmsBroadcastRecipient.query.filter(
        SmsBroadcastRecipient.status == 'sending',
        SmsBroadcastRecipient.started_at < cutoff,
    ).update({'status': 'unknown', 'finished_at': datetime.utcnow()}, synchronize_session=False)
    db.session.commit()

    for _ in range(limit):
        candidate = db.session.query(SmsBroadcastRecipient.id).filter_by(
            status='pending'
        ).order_by(SmsBroadcastRecipient.id).first()
        if not candidate:
            return
        recipient_id = candidate[0]
        claimed = SmsBroadcastRecipient.query.filter_by(
            id=recipient_id, status='pending'
        ).update(
            {'status': 'sending', 'started_at': datetime.utcnow()},
            synchronize_session=False,
        )
        db.session.commit()
        if not claimed:
            continue

        recipient = db.session.get(SmsBroadcastRecipient, recipient_id)
        phone = recipient.phone
        message = recipient.broadcast.message
        provider = recipient.broadcast.provider
        try:
            result = send_sms_by_provider(phone, message, provider)
            status = 'sent' if result.get('status') == 'success' else 'unknown'
        except Exception:
            current_app.logger.error('SMS broadcast recipient %s has an unconfirmed outcome.', recipient_id)
            status = 'unknown'
        if status == 'unknown':
            current_app.logger.warning('SMS provider did not confirm broadcast recipient %s.', recipient_id)
        SmsBroadcastRecipient.query.filter(
            SmsBroadcastRecipient.id == recipient_id,
            SmsBroadcastRecipient.status.in_(('sending', 'unknown')),
        ).update(
            {'status': status, 'finished_at': datetime.utcnow()},
            synchronize_session=False,
        )
        db.session.commit()
