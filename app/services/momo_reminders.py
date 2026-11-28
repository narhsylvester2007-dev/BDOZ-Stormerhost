"""Remind MTN payers with multiple recent orders awaiting payment."""

from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import db
from app.models import MomoReminderOrder, MomoReminderPayer, StorefrontOrder, Transaction
from app.services.paystack import detect_momo_provider, normalize_local_phone
from app.services.sms import send_sms


def record_momo_order(order, payer):
    payer = normalize_local_phone(payer)
    if detect_momo_provider(payer) != 'mtn':
        return

    is_storefront = isinstance(order, StorefrontOrder)
    order_id = order.id
    reference = order.reference
    try:
        db.session.commit()
        exists = db.session.get(MomoReminderPayer, payer) is not None
        db.session.commit()
        # A payer row serializes the count and cooldown across web workers.
        if not exists:
            try:
                with db.session.begin_nested():
                    db.session.add(MomoReminderPayer(phone=payer))
                    db.session.flush()
            except IntegrityError:
                pass
        payer_row = MomoReminderPayer.query.filter_by(phone=payer).with_for_update().one()
        key = {'storefront_order_id' if is_storefront else 'transaction_id': order_id}
        if MomoReminderOrder.query.filter_by(**key).first():
            db.session.commit()
            return

        now = datetime.utcnow()
        cutoff = now - timedelta(minutes=30)
        current_order = (
            db.session.query(StorefrontOrder if is_storefront else Transaction)
            .filter_by(id=order_id).populate_existing().with_for_update().one()
        )
        if (
            current_order.status != 'awaiting_payment'
            or current_order.created_at < cutoff
            or (is_storefront and current_order.payment_status != 'awaiting_payment')
        ):
            db.session.commit()
            return

        db.session.add(MomoReminderOrder(payer_phone=payer, **key))
        db.session.flush()
        count = (
            db.session.query(MomoReminderOrder)
            .outerjoin(Transaction, MomoReminderOrder.transaction_id == Transaction.id)
            .outerjoin(StorefrontOrder, MomoReminderOrder.storefront_order_id == StorefrontOrder.id)
            .filter(
                MomoReminderOrder.payer_phone == payer,
                or_(
                    (Transaction.status == 'awaiting_payment') & (Transaction.created_at >= cutoff),
                    (StorefrontOrder.status == 'awaiting_payment')
                    & (StorefrontOrder.payment_status == 'awaiting_payment')
                    & (StorefrontOrder.created_at >= cutoff),
                ),
            )
            .count()
        )
        send_reminder = count >= 2 and (
            payer_row.last_reminder_at is None
            or payer_row.last_reminder_at <= now - timedelta(minutes=5)
        )
        if send_reminder:
            payer_row.last_reminder_at = now
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Could not record MoMo reminder for order %s', reference)
        return

    if send_reminder:
        message = (
            'BDOZ: You have multiple payments awaiting confirmation. '
            'To review MTN MoMo approvals, dial *170#, select 6, 3, 1, '
            'enter your MoMo PIN in the menu, then select 1 and 1. '
            'Only approve payments you recognise. Never share your PIN.'
        )
        try:
            result = send_sms(payer, message)
            if result.get('status') != 'success':
                current_app.logger.error('MoMo reminder failed for order %s: %s', reference, result.get('message'))
        except Exception:
            current_app.logger.exception('Could not send MoMo reminder for order %s', reference)
