from app import db
from app.models import BundlePrice, Wallet, Earning, Transaction
from decimal import Decimal


def get_price(owner_id, network, volume, price_type):
    """Fetch a specific price tier for a user."""
    bp = BundlePrice.query.filter_by(
        owner_id=owner_id, network=network, volume=volume,
        price_type=price_type, is_active=True
    ).first()
    return Decimal(str(bp.price)) if bp else None


def get_admin_user():
    from app.models import User
    return User.query.filter_by(role='admin').order_by(User.id).first()


def resolve_purchase_price(seller, network, volume, price_type='customer'):
    """
    Resolve the price a customer pays when buying from a seller's link.
    Falls back up the hierarchy if seller hasn't set a price.
    """
    price = get_price(seller.id, network, volume, price_type)
    if price:
        return price
    # Fallback: use parent's customer price
    if seller.parent_id:
        return resolve_purchase_price(seller.parent, network, volume, price_type)
    return None


def get_cost_for_user(user, network, volume):
    """
    What does this user pay per bundle (their cost/buy price)?
    - agent:    admin's 'agent' price → fallback 'base' → fallback 'customer'
    - subagent: parent agent's 'subagent' price → fallback admin's 'agent' → 'base' → 'customer'
    - admin:    admin's 'base' price → fallback 'agent' → 'customer'
    - other:    same as agent

    NOTE: Subagents set their own 'customer' prices separately.
          The margin (customer_price - cost) is their per-order commission.
    """
    from app.models import User
    admin = get_admin_user()
    if not admin:
        return None

    if user.role == 'agent':
        price = get_price(admin.id, network, volume, 'agent')
        if not price:
            price = get_price(admin.id, network, volume, 'base')
        if not price:
            price = get_price(admin.id, network, volume, 'customer')
        return price
    elif user.role == 'subagent':
        if user.parent_id:
            price = get_price(user.parent_id, network, volume, 'subagent')
            if price:
                return price
        price = get_price(admin.id, network, volume, 'agent')
        if not price:
            price = get_price(admin.id, network, volume, 'base')
        if not price:
            price = get_price(admin.id, network, volume, 'customer')
        return price
    elif user.role == 'admin':
        price = get_price(admin.id, network, volume, 'base')
        if not price:
            price = get_price(admin.id, network, volume, 'agent')
        if not price:
            price = get_price(admin.id, network, volume, 'customer')
        return price
    else:
        # Fallback for any other role — treat like agent
        price = get_price(admin.id, network, volume, 'agent')
        if not price:
            price = get_price(admin.id, network, volume, 'base')
        if not price:
            price = get_price(admin.id, network, volume, 'customer')
        return price


def distribute_commissions(transaction, buyer, seller=None):
    """
    Distribute earnings for direct wallet purchases only.
    Purchase link (Paystack) commissions are handled in the Paystack webhook.

    Commission rules:
    - Agent earns the margin between their customer price (amount) and their cost.
    - Subagent earns the margin between their customer price (amount) and their cost.
    - Agent also earns the one-time GH₵5 referral bonus when their subagent makes
      their first purchase (handled by maybe_pay_referral_bonus).
    """
    amount = Decimal(str(transaction.amount))
    cost   = Decimal(str(transaction.cost)) if transaction.cost else amount

    # Agents and subagents both earn the margin on their own purchases
    if buyer.role in ('agent', 'subagent'):
        profit = amount - cost
        if profit > 0:
            _credit_earning(buyer, transaction, profit)


def _credit_earning(user, transaction, amount):
    earning = Earning(
        user_id=user.id,
        transaction_id=transaction.id,
        amount=amount
    )
    wallet = Wallet.query.filter_by(user_id=user.id).first()
    if wallet:
        # Commission goes to commission_balance (withdraw-only), not spendable top-up balance
        wallet.commission_balance += amount
    db.session.add(earning)


REFERRAL_BONUS = Decimal('5.00')   # GH₵5 bonus when a referred subagent makes their first purchase


def add_paystack_fee(amount):
    """
    Add Paystack Ghana processing fee on top of the amount so the merchant
    receives the full amount and the customer absorbs the fee.

    Fee: 3% of the transaction amount.
    Example: GH₵10.00 → customer pays GH₵10.30
    """
    amount = Decimal(str(amount))
    fee = (amount * Decimal('0.03')).quantize(Decimal('0.01'))
    return amount + fee

def maybe_pay_referral_bonus(subagent):
    """
    Credit the referrer (parent) a one-time bonus when their referred
    subagent makes their first successful purchase.
    Bonus goes to commission_balance (withdraw-only).
    """
    if subagent.referral_bonus_paid or not subagent.parent_id:
        return
    parent = subagent.parent
    if not parent:
        return
    wallet = Wallet.query.filter_by(user_id=parent.id).first()
    if wallet:
        wallet.commission_balance += REFERRAL_BONUS
    subagent.referral_bonus_paid = True
    # Push a notification to the parent
    try:
        from app.routes.notifications import push_notification
        push_notification(
            parent.id,
            f'🎉 Referral bonus! {subagent.username} made their first purchase. GH₵{REFERRAL_BONUS} added to your wallet.',
            type='completed',
            link='/wallet'
        )
    except Exception:
        pass
