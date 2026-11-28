"""Strict, single-submission settlement for PMU Paystack purchases."""
from flask import current_app

from app import db
from app.models import PmuPurchase, Transaction


def settle_pmu_purchase(reference, amount, currency):
    initial = Transaction.query.filter_by(reference=reference).first()
    if not initial or initial.price_type != 'pmu':
        return {'status': 'error', 'message': 'Purchase not found.'}
    tx = Transaction.query.filter_by(id=initial.id).populate_existing().with_for_update().first()
    if not tx or tx.price_type != 'pmu' or tx.paystack_ref != reference:
        return {'status': 'error', 'message': 'Purchase not found.'}
    purchase = (PmuPurchase.query.filter_by(transaction_id=tx.id)
                .populate_existing().with_for_update().first())
    if not purchase:
        current_app.logger.error('PMU purchase attribution missing for %s', reference)
        return {'status': 'error', 'message': 'Purchase requires support review.'}
    if (type(amount) is not int or amount != purchase.charge_pesewas
            or currency != 'GHS' or amount <= 0):
        current_app.logger.error('PMU payment amount or currency mismatch for %s', reference)
        return {'status': 'error', 'message': 'Payment requires support review.'}
    if purchase.payment_state != 'awaiting_payment':
        return {'status': 'paid', 'order_status': tx.status, 'reference': tx.reference}

    from app.routes.webhook import _record_delivery_event
    from app.services.provider import place_order

    purchase.payment_state = 'paid'
    tx.status = 'on_hold'
    _record_delivery_event(tx, 'on_hold', 'system',
                           'Payment confirmed; provider submission is being checked.')
    db.session.commit()
    try:
        result = place_order(tx.network, tx.volume, tx.recipient, tx.reference)
    except Exception:
        current_app.logger.exception('PMU provider submission failed for %s', reference)
        result = {'status': 0, 'outcome_unknown': True}

    if isinstance(result, dict) and result.get('status') == 1 and result.get('order_id'):
        tx.status = 'pending'
        tx.datawax_order = str(result['order_id'])
        tx.provider = result.get('provider', tx.provider)
        message = 'Payment confirmed. Your order is queued for delivery.'
    elif (isinstance(result, dict) and result.get('status') == 0
          and result.get('outcome_unknown') is False):
        tx.status = 'failed'
        current_app.logger.warning('PMU provider explicitly rejected order %s; refund review required', reference)
        message = 'Provider rejected the order. Contact support about your payment and refund.'
    else:
        tx.status = 'on_hold'
        current_app.logger.warning('PMU provider submission outcome uncertain for %s; support review required', reference)
        message = 'Payment received; provider submission needs support review before retrying.'
    _record_delivery_event(tx, tx.status, 'provider', message)
    db.session.commit()
    return {'status': 'paid', 'order_status': tx.status, 'reference': tx.reference}
