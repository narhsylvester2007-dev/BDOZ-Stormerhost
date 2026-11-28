from flask import Blueprint, render_template
from app.models import User, Transaction, Earning
from app import db

profile_bp = Blueprint('profile_public', __name__)


@profile_bp.route('/agent/<username>')
def agent_profile(username):
    """Public agent profile page."""
    agent = User.query.filter(
        db.func.lower(User.username) == username.lower(),
        User.role.in_(['agent', 'subagent']),
        User.is_active == True,
        User.is_approved == True
    ).first_or_404()

    # Stats
    total_orders = Transaction.query.filter(
        Transaction.sold_by == agent.id,
        Transaction.status == 'completed',
        Transaction.network != 'TOPUP'
    ).count()

    networks = db.session.query(
        Transaction.network,
        db.func.count(Transaction.id).label('cnt')
    ).filter(
        Transaction.sold_by == agent.id,
        Transaction.status == 'completed'
    ).group_by(Transaction.network).all()

    purchase_link = f'/buy/{agent.username.replace(" ", "-")}'

    return render_template('public/agent_profile.html',
                           agent=agent,
                           total_orders=total_orders,
                           networks=networks,
                           purchase_link=purchase_link)
