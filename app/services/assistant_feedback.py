import hashlib
import secrets
from datetime import datetime, timedelta

from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import AssistantFeedback


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='assistant-feedback')


def feedback_token(question, scope, unanswered):
    return _serializer().dumps({
        'question': question, 'scope': scope, 'unanswered': unanswered,
        'nonce': secrets.token_urlsafe(24),
    })


def purge_expired_feedback():
    cutoff = datetime.utcnow() - timedelta(days=30)
    return AssistantFeedback.query.filter(AssistantFeedback.created_at <= cutoff).delete(
        synchronize_session=False
    )


def save_feedback(data, scope):
    if not isinstance(data, dict):
        raise ValueError('Invalid feedback.')
    rating = data.get('rating')
    share = data.get('share_question')
    token = data.get('token')
    if (rating not in ('helpful', 'unhelpful') or type(share) is not bool
            or not isinstance(token, str) or len(token) > 40000):
        raise ValueError('Invalid feedback.')
    try:
        payload = _serializer().loads(token, max_age=3600)
    except (BadSignature, SignatureExpired):
        raise ValueError('Feedback expired or is invalid. Ask again to submit feedback.')
    if not isinstance(payload, dict) or payload.get('scope') != scope:
        raise ValueError('Feedback does not belong to this session.')
    question = payload.get('question')
    nonce = payload.get('nonce')
    if not isinstance(question, str) or not question or len(question) > 2000 or not isinstance(nonce, str):
        raise ValueError('Invalid feedback.')
    token_hash = hashlib.sha256(nonce.encode('utf-8')).hexdigest()
    if AssistantFeedback.query.filter_by(token_hash=token_hash).first():
        raise ValueError('Feedback was already submitted for this answer.')
    purge_expired_feedback()
    db.session.add(AssistantFeedback(
        token_hash=token_hash, rating=rating, unanswered=payload.get('unanswered') is True,
        question=question if share else None,
    ))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if AssistantFeedback.query.filter_by(token_hash=token_hash).first():
            raise ValueError('Feedback was already submitted for this answer.')
        raise
