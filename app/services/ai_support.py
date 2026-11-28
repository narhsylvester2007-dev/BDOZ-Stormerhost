"""Support ticket creation from AI chat order issue detection."""
import re
import logging
from flask import session
from app.services.openai_service import get_history, reset_history
from app import db
from app.models import SupportTicket, TicketReply

logger = logging.getLogger(__name__)


ORDER_ISSUE_KEYWORDS = [
    'not received', 'not delivered', 'failed order', 'order failed',
    'completed but', 'no data', 'unable', 'not working',
    'order issue', 'payment made', 'paid but', 'transaction failed'
]


def _is_order_issue_text(text: str) -> bool:
    lowered = text.lower()
    return any(k in lowered for k in ORDER_ISSUE_KEYWORDS)


def _normalize_phone(text: str) -> str | None:
    digits = re.sub(r'\D', '', text)
    if len(digits) == 10 and digits.startswith('0'):
        return digits
    if len(digits) == 12 and digits.startswith('233'):
        return '0' + digits[3:]
    if len(digits) == 9 and not digits.startswith('0'):
        return '0' + digits
    return None


def _extract_phone(text: str):
    match = re.search(r'0\d{9}', text.replace(' ', '').replace('-', ''))
    if match:
        return match.group(0)
    match = re.search(r'233\d{9}', text.replace(' ', '').replace('-', ''))
    if match:
        return '0' + match.group(0)[3:]
    return None


def _extract_gb(text: str):
    lowered = text.lower()
    match = re.search(r'(\d+(?:\.\d+)?)\s*(?:gb|gigabytes?|gigs?|gig)', lowered)
    if match:
        return match.group(1)
    match = re.search(r'\b(\d+(?:\.\d+)?)\s*gb\b', lowered)
    if match:
        return match.group(1)
    return None


def _extract_order_ref(text: str):
    patterns = [
        r'\b(BDOZ_[A-Z0-9]+)\b',
        r'\b(PB[A-Z0-9]{6,})\b',
        r'\b(BULK_[A-Z0-9]+)\b',
        r'\b(PROMO_[A-Z0-9]+)\b',
        r'\b(API_[A-Z0-9]+)\b',
        r'\b(TOPUP[A-Z0-9-]{4,})\b',
        r'\b(SMM[A-Z0-9]{6,})\b',
        r'\b(USSD_[A-Z0-9]+)\b',
        r'\b(CHK_[A-Z0-9]+)\b',
        r'\b(WD_[A-Z0-9_]+)\b',
        r'\b(RSW-\d+-[A-Z0-9]+)\b',
        r'\b(TP[A-Z0-9]{6,})\b',
        r'\b(TST[A-Z0-9]{6,})\b',
    ]
    for pat in patterns:
        match = re.search(pat, text, re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return None


def _get_collected_order_info():
    history = get_history()
    found_ref = None
    found_phone = None
    found_gb = None
    recent_messages = [m['content'] for m in history[-10:]]
    combined = '\n'.join(recent_messages)
    found_ref = _extract_order_ref(combined)
    found_phone = _extract_phone(combined)
    found_gb = _extract_gb(combined)
    return found_ref, found_phone, found_gb


def has_all_order_info() -> bool:
    ref, phone, gb = _get_collected_order_info()
    return bool(ref and phone and gb)


def create_ticket_from_ai(user_id: int) -> dict:
    ref, phone, gb = _get_collected_order_info()
    if not ref or not phone or not gb:
        logger.info('AI ticket skipped: missing info ref=%s phone=%s gb=%s', ref, phone, gb)
        return {'created': False, 'reason': 'missing_info'}
    try:
        subject = f"AI Order Issue - Ref {ref}"
        ticket = SupportTicket(
            user_id=user_id,
            subject=subject,
            status='open',
            priority='high',
        )
        db.session.add(ticket)
        db.session.flush()

        message = f"""Order Issue reported via AI assistant.

Order Reference: {ref}
Phone Number: {phone}
Data Volume: {gb} GB
Reported At: By user in AI chat

Please investigate delivery status and take necessary action."""
        reply = TicketReply(
            ticket_id=ticket.id,
            sender_id=user_id,
            message=message,
        )
        db.session.add(reply)
        db.session.commit()
        reset_history()
        logger.info('AI ticket created ticket_id=%s ref=%s phone=%s gb=%s', ticket.id, ref, phone, gb)
        return {'created': True, 'ticket_id': ticket.id, 'ref': ref, 'phone': phone, 'gb': gb}
    except Exception as exc:
        db.session.rollback()
        logger.exception('AI ticket creation failed user_id=%s ref=%s phone=%s gb=%s error=%s', user_id, ref, phone, gb, exc)
        return {'created': False, 'reason': str(exc)}


def get_admin_replies_for_user(user_id: int, since=None):
    from datetime import datetime
    from app.models import TicketReply, SupportTicket, User

    query = TicketReply.query.join(SupportTicket).join(User, TicketReply.sender_id == User.id).filter(
        SupportTicket.user_id == user_id,
        User.role == 'admin',
    )
    if since:
        if isinstance(since, str):
            since = datetime.fromisoformat(since)
        query = query.filter(TicketReply.created_at > since)
    return query.order_by(TicketReply.created_at.asc()).all()
