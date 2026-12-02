from app import db
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.dialects.mysql import MEDIUMTEXT, TEXT as MySQLText, VARCHAR as MySQLVarchar
from datetime import datetime
import secrets

def _generate_ussd_code():
    """Generate a unique 4-digit USSD code for an agent."""
    import random
    while True:
        code = str(random.randint(1000, 9999))
        if not User.query.filter_by(ussd_code=code).first():
            return code


class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id            = db.Column(db.Integer, primary_key=True)
    username      = db.Column(db.String(80), unique=True, nullable=False)
    email         = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role          = db.Column(db.String(20), nullable=False, default='subagent')
    parent_id     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    api_key       = db.Column(db.String(64), unique=True, default=lambda: secrets.token_hex(32))
    purchase_slug = db.Column(db.String(32), unique=True, default=lambda: secrets.token_hex(16))
    ussd_code     = db.Column(db.String(4), unique=True, nullable=True)   # 4-digit USSD vendor code
    link_active   = db.Column(db.Boolean, default=True)
    link_open_from = db.Column(db.String(5), nullable=True)
    link_open_to   = db.Column(db.String(5), nullable=True)
    is_active     = db.Column(db.Boolean, default=True)
    is_approved   = db.Column(db.Boolean, default=False)
    phone         = db.Column(db.String(20), nullable=True)
    two_fa_enabled = db.Column(db.Boolean, nullable=True, default=False)
    referral_bonus_paid = db.Column(db.Boolean, nullable=True, default=False)
    webhook_url    = db.Column(db.String(300), nullable=True)    # outgoing webhook endpoint
    webhook_secret = db.Column(db.String(64), nullable=True)     # HMAC-SHA256 signing secret
    webhook_events = db.Column(db.String(200), nullable=True, default='order.created,order.processing,order.completed,order.failed')  # comma-separated
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    wallet        = db.relationship('Wallet', backref='user', uselist=False, cascade='all, delete-orphan')
    transactions  = db.relationship('Transaction', backref='user', lazy='dynamic',
                                    foreign_keys='Transaction.user_id')
    children      = db.relationship('User', backref=db.backref('parent', remote_side=[id]), lazy='dynamic')
    bundle_prices = db.relationship('BundlePrice', backref='owner', lazy='dynamic', cascade='all, delete-orphan')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def __repr__(self):
        return f'<User {self.username} ({self.role})>'


class StorefrontApplication(db.Model):
    __tablename__ = 'storefront_applications'
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    shop_name = db.Column(db.String(120), nullable=False)
    requested_subdomain = db.Column(db.String(63), nullable=False)
    custom_domain = db.Column(db.String(253), nullable=True)
    business_name = db.Column(db.String(160), nullable=False)
    business_description = db.Column(db.Text, nullable=True)
    contact_name = db.Column(db.String(120), nullable=False)
    contact_email = db.Column(db.String(120), nullable=False)
    contact_phone = db.Column(db.String(30), nullable=False)
    payment_mode = db.Column(db.String(20), nullable=False)
    paystack_account_name = db.Column(db.String(120), nullable=True)
    paystack_account_email = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    review_reason = db.Column(db.String(500), nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    owner = db.relationship('User', foreign_keys=[owner_id], backref='storefront_applications')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])

    __table_args__ = (
        db.Index('ix_storefront_app_subdomain_status', 'requested_subdomain', 'status'),
        db.Index('ix_storefront_app_custom_domain_status', 'custom_domain', 'status'),
    )


class Storefront(db.Model):
    __tablename__ = 'storefronts'
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey('storefront_applications.id'), unique=True, nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    subdomain = db.Column(db.String(63), nullable=False, unique=True)
    custom_domain = db.Column(db.String(253), nullable=True, unique=True)
    payment_mode = db.Column(db.String(20), nullable=False)
    paystack_account_name = db.Column(db.String(120), nullable=True)
    paystack_account_email = db.Column(db.String(120), nullable=True)
    tagline = db.Column(db.String(160), nullable=True)
    description = db.Column(db.Text, nullable=True)
    landing_title = db.Column(db.String(160), nullable=True)
    landing_subtitle = db.Column(db.String(240), nullable=True)
    logo_data = db.Column(
        db.Text().with_variant(MEDIUMTEXT(), 'mysql'), nullable=True
    )
    logo_mime = db.Column(db.String(40), nullable=True)
    theme_style = db.Column(db.String(12), nullable=False, default='dark')
    primary_color = db.Column(db.String(7), nullable=False, default='#2563eb')
    accent_color = db.Column(db.String(7), nullable=False, default='#0f172a')
    background_color = db.Column(db.String(7), nullable=True)
    sidebar_color = db.Column(db.String(7), nullable=True)
    sidebar_text_color = db.Column(db.String(7), nullable=True)
    sidebar_brand_color = db.Column(db.String(7), nullable=True)
    sidebar_contact_color = db.Column(db.String(7), nullable=True)
    landing_design = db.Column(db.String(20), nullable=False, default='aurora')
    dashboard_design = db.Column(db.String(20), nullable=False, default='aurora')
    contact_email = db.Column(db.String(254), nullable=True)
    whatsapp_number = db.Column(db.String(20), nullable=True)
    mtn_available = db.Column(db.Boolean, nullable=False, default=True)
    at_available = db.Column(db.Boolean, nullable=False, default=True)
    tel_available = db.Column(db.Boolean, nullable=False, default=True)
    agent_payout_handler = db.Column(db.String(12), nullable=False, default='owner')
    custom_domain_status = db.Column(db.String(20), nullable=False, default='not_configured')
    status = db.Column(db.String(20), nullable=False, default='pending_setup', index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    application = db.relationship('StorefrontApplication', backref=db.backref('storefront', uselist=False))
    owner = db.relationship('User', backref=db.backref('storefront', uselist=False))


class StorefrontAdvertisement(db.Model):
    __tablename__ = 'storefront_advertisements'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    note = db.Column(db.String(240), nullable=False)
    social_url = db.Column(db.String(500), nullable=False)
    image_data = db.Column(db.Text().with_variant(MEDIUMTEXT(), 'mysql'), nullable=False)
    image_mime = db.Column(db.String(40), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    storefront = db.relationship('Storefront', backref='advertisements')


class StorefrontAgent(db.Model):
    __tablename__ = 'storefront_agents'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    display_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), nullable=False, unique=True, index=True)
    phone = db.Column(db.String(30), nullable=True)
    path_slug = db.Column(db.String(40), nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    landing_design = db.Column(db.String(20), nullable=False, default='classic')
    review_reason = db.Column(db.String(500), nullable=True)
    approved_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    storefront = db.relationship('Storefront', backref='agents')
    approver = db.relationship('User', foreign_keys=[approved_by])

    __table_args__ = (
        db.UniqueConstraint('storefront_id', 'path_slug', name='uq_storefront_agent_path'),
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class StorefrontBundle(db.Model):
    __tablename__ = 'storefront_bundles'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    network = db.Column(db.String(20), nullable=False)
    volume = db.Column(db.String(20), nullable=False)
    owner_margin = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    agent_price = db.Column(db.Numeric(12, 2), nullable=True)
    customer_price = db.Column(db.Numeric(12, 2), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('storefront_id', 'network', 'volume', name='uq_storefront_bundle'),
    )


class StorefrontAgentPrice(db.Model):
    __tablename__ = 'storefront_agent_prices'
    id = db.Column(db.Integer, primary_key=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    network = db.Column(db.String(20), nullable=False)
    volume = db.Column(db.String(20), nullable=False)
    price = db.Column(db.Numeric(12, 2), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint(
            'storefront_agent_id', 'network', 'volume',
            name='uq_storefront_agent_bundle_price',
        ),
    )


class StorefrontAgentWallet(db.Model):
    __tablename__ = 'storefront_agent_wallets'
    id = db.Column(db.Integer, primary_key=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, unique=True
    )
    prepaid_balance = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    earnings_balance = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    agent = db.relationship(
        'StorefrontAgent',
        backref=db.backref('wallet', uselist=False),
    )


class StorefrontAgentTopup(db.Model):
    __tablename__ = 'storefront_agent_topups'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(40), nullable=False, unique=True, index=True)
    paystack_ref = db.Column(db.String(40), nullable=False, unique=True, index=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    charge_amount = db.Column(db.Numeric(12, 2), nullable=False)
    status = db.Column(db.String(24), nullable=False, default='awaiting_payment', index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    agent = db.relationship('StorefrontAgent', backref='topups')


class StorefrontAgentWalletEntry(db.Model):
    __tablename__ = 'storefront_agent_wallet_entries'
    id = db.Column(db.Integer, primary_key=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    source_reference = db.Column(db.String(40), nullable=False)
    balance_type = db.Column(db.String(12), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    balance_after = db.Column(db.Numeric(12, 2), nullable=False)
    entry_type = db.Column(db.String(24), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    agent = db.relationship('StorefrontAgent', backref='wallet_entries')

    __table_args__ = (
        db.UniqueConstraint(
            'source_reference', 'balance_type', 'entry_type',
            name='uq_storefront_agent_wallet_source',
        ),
    )


class StorefrontAgentPayoutRequest(db.Model):
    __tablename__ = 'storefront_agent_payout_requests'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(40), nullable=False, unique=True, index=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    momo_number = db.Column(db.String(20), nullable=False)
    momo_network = db.Column(db.String(20), nullable=False)
    handler = db.Column(db.String(12), nullable=False, default='owner')
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    payment_reference = db.Column(db.String(100), nullable=True)
    review_note = db.Column(db.String(500), nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    storefront = db.relationship('Storefront', backref='agent_payout_requests')
    agent = db.relationship('StorefrontAgent', backref='payout_requests')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])


class StorefrontAuditEvent(db.Model):
    __tablename__ = 'storefront_audit_events'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    actor_type = db.Column(db.String(12), nullable=False)
    actor_id = db.Column(db.Integer, nullable=True)
    action = db.Column(db.String(64), nullable=False)
    details = db.Column(
        db.String(500).with_variant(MySQLVarchar(500, charset='utf8mb4', collation='utf8mb4_unicode_ci'), 'mysql'),
        nullable=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    storefront = db.relationship('Storefront', backref='audit_events')


class StorefrontSupportTicket(db.Model):
    __tablename__ = 'storefront_support_tickets'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    subject = db.Column(db.String(160), nullable=False)
    message = db.Column(db.Text().with_variant(
        MySQLText(charset='utf8mb4', collation='utf8mb4_unicode_ci'), 'mysql'
    ), nullable=False)
    status = db.Column(db.String(16), nullable=False, default='open', index=True)
    owner_response = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    storefront = db.relationship('Storefront', backref='support_tickets')
    agent = db.relationship('StorefrontAgent', backref='support_tickets')


class StorefrontAnnouncement(db.Model):
    __tablename__ = 'storefront_announcements'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    body = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    storefront = db.relationship('Storefront', backref='announcements')
    owner = db.relationship('User')


class StorefrontPromoCode(db.Model):
    __tablename__ = 'storefront_promo_codes'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    code = db.Column(db.String(32), nullable=False)
    description = db.Column(db.String(200), nullable=True)
    bonus_amount = db.Column(db.Numeric(12, 2), nullable=False)
    max_claims = db.Column(db.Integer, nullable=True)
    claimed_count = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    storefront = db.relationship('Storefront', backref='promo_codes')
    claims = db.relationship('StorefrontPromoClaim', backref='promo_code')

    __table_args__ = (
        db.UniqueConstraint('storefront_id', 'code', name='uq_storefront_promo_code'),
    )


class StorefrontPromoClaim(db.Model):
    __tablename__ = 'storefront_promo_claims'
    id = db.Column(db.Integer, primary_key=True)
    promo_code_id = db.Column(db.Integer, db.ForeignKey('storefront_promo_codes.id'), nullable=False, index=True)
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    agent = db.relationship('StorefrontAgent', backref='promo_claims')

    __table_args__ = (
        db.UniqueConstraint(
            'promo_code_id', 'storefront_agent_id',
            name='uq_storefront_promo_agent_claim',
        ),
    )


class StorefrontBundlePromoCode(db.Model):
    __tablename__ = 'storefront_bundle_promo_codes'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(
        db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True
    )
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    code = db.Column(db.String(32), nullable=False)
    network = db.Column(db.String(20), nullable=False)
    volume = db.Column(db.String(20), nullable=False)
    max_uses = db.Column(db.Integer, nullable=False, default=1)
    uses = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    storefront = db.relationship('Storefront', backref='bundle_promo_codes')
    creator = db.relationship('User')
    claims = db.relationship('StorefrontBundlePromoClaim', backref='promo_code')

    __table_args__ = (
        db.UniqueConstraint('storefront_id', 'code', name='uq_storefront_bundle_promo_code'),
    )

    @property
    def is_valid(self):
        return bool(
            self.is_active
            and self.uses < self.max_uses
            and (self.expires_at is None or self.expires_at > datetime.utcnow())
        )


class StorefrontBundlePromoClaim(db.Model):
    __tablename__ = 'storefront_bundle_promo_claims'
    id = db.Column(db.Integer, primary_key=True)
    promo_code_id = db.Column(
        db.Integer, db.ForeignKey('storefront_bundle_promo_codes.id'), nullable=False, index=True
    )
    storefront_agent_id = db.Column(
        db.Integer, db.ForeignKey('storefront_agents.id'), nullable=False, index=True
    )
    storefront_order_id = db.Column(
        db.Integer, db.ForeignKey('storefront_orders.id'), nullable=False, unique=True
    )
    phone = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(16), nullable=False, default='processing', index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    agent = db.relationship('StorefrontAgent', backref='bundle_promo_claims')
    order = db.relationship('StorefrontOrder', backref=db.backref('bundle_promo_claim', uselist=False))


class StorefrontOrder(db.Model):
    __tablename__ = 'storefront_orders'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(40), unique=True, nullable=False, index=True)
    paystack_ref = db.Column(db.String(40), unique=True, nullable=False, index=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    storefront_agent_id = db.Column(db.Integer, db.ForeignKey('storefront_agents.id'), nullable=True, index=True)
    network = db.Column(db.String(20), nullable=False)
    volume = db.Column(db.String(20), nullable=False)
    recipient = db.Column(db.String(20), nullable=False)
    customer_email = db.Column(db.String(120), nullable=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    charge_amount = db.Column(db.Numeric(12, 2), nullable=False)
    cost = db.Column(db.Numeric(12, 2), nullable=False)
    shop_earning = db.Column(db.Numeric(12, 2), nullable=False)
    owner_earning = db.Column(db.Numeric(12, 2), nullable=True)
    agent_earning = db.Column(db.Numeric(12, 2), nullable=True)
    payment_mode = db.Column(db.String(20), nullable=False, default='bdoz')
    payment_status = db.Column(db.String(24), nullable=False, default='awaiting_payment')
    status = db.Column(db.String(20), nullable=False, default='awaiting_payment', index=True)
    provider = db.Column(db.String(20), nullable=True)
    provider_ref = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    storefront = db.relationship('Storefront', backref='orders')
    agent = db.relationship('StorefrontAgent', backref='orders')


class StorefrontRefundRequest(db.Model):
    __tablename__ = 'storefront_refund_requests'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(
        db.Integer, db.ForeignKey('storefront_orders.id'), nullable=False, unique=True
    )
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    momo_number = db.Column(db.String(20), nullable=False)
    momo_network = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='requested', index=True)
    refund_reference = db.Column(db.String(100), nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    order = db.relationship('StorefrontOrder', backref=db.backref('refund_request', uselist=False))
    storefront = db.relationship('Storefront', backref='refund_requests')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])


class StorefrontWallet(db.Model):
    __tablename__ = 'storefront_wallets'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(
        db.Integer, db.ForeignKey('storefronts.id'), nullable=False, unique=True
    )
    balance = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    storefront = db.relationship('Storefront', backref=db.backref('wallet', uselist=False))


class StorefrontWalletEntry(db.Model):
    __tablename__ = 'storefront_wallet_entries'
    id = db.Column(db.Integer, primary_key=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    order_id = db.Column(
        db.Integer, db.ForeignKey('storefront_orders.id'), nullable=False, index=True
    )
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    balance_after = db.Column(db.Numeric(12, 2), nullable=False)
    entry_type = db.Column(db.String(20), nullable=False, default='sale_margin')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    storefront = db.relationship('Storefront', backref='wallet_entries')
    order = db.relationship('StorefrontOrder', backref='wallet_entries')

    __table_args__ = (
        db.UniqueConstraint('order_id', 'entry_type', name='uq_storefront_wallet_order_entry'),
    )


class StorefrontWalletAdjustment(db.Model):
    __tablename__ = 'storefront_wallet_adjustments'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(40), nullable=False, unique=True, index=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    balance_after = db.Column(db.Numeric(12, 2), nullable=False)
    entry_type = db.Column(db.String(24), nullable=False)
    details = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    storefront = db.relationship('Storefront', backref='wallet_adjustments')


class StorefrontPayoutRequest(db.Model):
    __tablename__ = 'storefront_payout_requests'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(40), unique=True, nullable=False, index=True)
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    momo_number = db.Column(db.String(20), nullable=False)
    momo_network = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    payment_reference = db.Column(db.String(100), nullable=True)
    review_note = db.Column(db.String(500), nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    storefront = db.relationship('Storefront', backref='payout_requests')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])


class StorefrontPayoutLedger(db.Model):
    __tablename__ = 'storefront_payout_ledger'
    id = db.Column(db.Integer, primary_key=True)
    payout_request_id = db.Column(
        db.Integer, db.ForeignKey('storefront_payout_requests.id'), nullable=False, index=True
    )
    storefront_id = db.Column(db.Integer, db.ForeignKey('storefronts.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    balance_after = db.Column(db.Numeric(12, 2), nullable=False)
    entry_type = db.Column(db.String(20), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    payout_request = db.relationship(
        'StorefrontPayoutRequest', backref='ledger_entries'
    )
    storefront = db.relationship('Storefront', backref='payout_ledger_entries')

    __table_args__ = (
        db.UniqueConstraint(
            'payout_request_id', 'entry_type', name='uq_storefront_payout_ledger_entry'
        ),
    )


class Wallet(db.Model):
    __tablename__ = 'wallets'
    id                 = db.Column(db.Integer, primary_key=True)
    user_id            = db.Column(db.Integer, db.ForeignKey('users.id'), unique=True, nullable=False)
    balance            = db.Column(db.Numeric(12, 2), nullable=False, default=0.00)   # top-up funds (spendable)
    commission_balance = db.Column(db.Numeric(12, 2), nullable=True, default=0.00)    # commission/earnings (withdraw only) — added migrate10
    updated_at         = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def safe_commission_balance(self):
        """Returns commission_balance, falling back to 0 if column doesn't exist yet."""
        try:
            val = self.commission_balance
            return val if val is not None else Decimal('0.00')
        except Exception:
            return Decimal('0.00')


class BundlePrice(db.Model):
    __tablename__ = 'bundle_prices'
    id         = db.Column(db.Integer, primary_key=True)
    owner_id   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    network    = db.Column(db.String(20), nullable=False)
    volume     = db.Column(db.String(20), nullable=False)
    price_type = db.Column(db.String(20), nullable=False)
    price      = db.Column(db.Numeric(12, 2), nullable=False)
    is_active  = db.Column(db.Boolean, default=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('owner_id', 'network', 'volume', 'price_type', name='uq_owner_bundle_type'),
        db.Index('ix_bp_owner_type_active', 'owner_id', 'price_type', 'is_active'),
    )

    def to_dict(self):
        return {'id': self.id, 'network': self.network, 'volume': self.volume,
                'price_type': self.price_type, 'price': float(self.price), 'is_active': self.is_active}


class CheckerPrice(db.Model):
    """Admin-only fixed prices for result checkers."""
    __tablename__ = 'checker_prices'
    id           = db.Column(db.Integer, primary_key=True)
    checker_type = db.Column(db.String(20), unique=True, nullable=False)  # WAEC | BECE
    price        = db.Column(db.Numeric(12, 2), nullable=False)
    is_active    = db.Column(db.Boolean, default=True)
    updated_at   = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Transaction(db.Model):
    __tablename__ = 'transactions'
    id              = db.Column(db.Integer, primary_key=True)
    user_id         = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    reference       = db.Column(db.String(100), unique=True, nullable=False)
    network         = db.Column(db.String(20), nullable=False)
    volume          = db.Column(db.String(20), nullable=False)
    recipient       = db.Column(db.String(20), nullable=False)
    amount          = db.Column(db.Numeric(12, 2), nullable=False)
    cost            = db.Column(db.Numeric(12, 2), nullable=True)
    profit          = db.Column(db.Numeric(12, 2), nullable=True)
    status          = db.Column(db.String(20), nullable=False, default='pending')
    payment_method  = db.Column(db.String(20), default='wallet')
    price_type      = db.Column(db.String(20), nullable=True)
    sold_by         = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    paystack_ref    = db.Column(db.String(100), nullable=True)
    datawax_order   = db.Column(db.String(100), nullable=True)
    provider_ref    = db.Column(db.String(100), nullable=True)
    provider        = db.Column(db.String(20), nullable=True, default='elsbee')
    skip_provider   = db.Column(db.Boolean, nullable=True, default=False)
    wallet_refunded = db.Column(db.Boolean, nullable=False, default=False)
    retry_count     = db.Column(db.Integer, nullable=False, default=0)
    original_reference = db.Column(db.String(100), nullable=True)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_tx_user_status', 'user_id', 'status', 'network'),
        db.Index('ix_tx_sold_by_status', 'sold_by', 'status', 'network'),
        db.Index('ix_tx_status_network', 'status', 'network'),
        db.Index('ix_tx_created_at', 'created_at'),
        db.Index('ix_tx_paystack_ref', 'paystack_ref'),
        db.Index('ix_tx_datawax_order', 'datawax_order'),
        db.Index('ix_tx_provider_ref', 'provider_ref'),
    )


class MomoReminderPayer(db.Model):
    __tablename__ = 'momo_reminder_payers'
    phone = db.Column(db.String(20), primary_key=True)
    last_reminder_at = db.Column(db.DateTime, nullable=True)


class MomoReminderOrder(db.Model):
    __tablename__ = 'momo_reminder_orders'
    id = db.Column(db.Integer, primary_key=True)
    payer_phone = db.Column(
        db.String(20), db.ForeignKey('momo_reminder_payers.phone'), nullable=False, index=True
    )
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=True, unique=True)
    storefront_order_id = db.Column(
        db.Integer, db.ForeignKey('storefront_orders.id'), nullable=True, unique=True
    )


class SmsBroadcast(db.Model):
    __tablename__ = 'sms_broadcasts'
    id = db.Column(db.Integer, primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    target = db.Column(db.String(30), nullable=False)
    provider = db.Column(db.String(20), nullable=False)
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SmsBroadcastRecipient(db.Model):
    __tablename__ = 'sms_broadcast_recipients'
    id = db.Column(db.Integer, primary_key=True)
    broadcast_id = db.Column(db.Integer, db.ForeignKey('sms_broadcasts.id'), nullable=False, index=True)
    phone = db.Column(db.String(30), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    broadcast = db.relationship('SmsBroadcast', backref='recipients')


class PmuPurchase(db.Model):
    __tablename__ = 'pmu_purchases'
    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(
        db.Integer, db.ForeignKey('transactions.id'), nullable=False, unique=True
    )
    member_id = db.Column(db.String(24), nullable=False, index=True)
    charge_pesewas = db.Column(db.Integer, nullable=False)
    payment_state = db.Column(db.String(24), nullable=False, default='awaiting_payment')
    request_id = db.Column(db.String(36), nullable=False, unique=True)
    method = db.Column(db.String(16), nullable=False)
    access_code = db.Column(db.String(255), nullable=True)
    gateway_status = db.Column(db.String(32), nullable=True)
    refund_reference = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    transaction = db.relationship('Transaction', backref=db.backref('pmu_purchase', uselist=False))


class DeliveryStatusEvent(db.Model):
    __tablename__ = 'delivery_status_events'
    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=True, index=True)
    storefront_order_id = db.Column(db.Integer, db.ForeignKey('storefront_orders.id'), nullable=True, index=True)
    status = db.Column(db.String(20), nullable=False)
    message = db.Column(db.String(240), nullable=False)
    source = db.Column(db.String(24), nullable=False, default='system')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    transaction = db.relationship('Transaction', backref='delivery_status_events')
    storefront_order = db.relationship('StorefrontOrder', backref='delivery_status_events')


class StorefrontOrderEmail(db.Model):
    __tablename__ = 'storefront_order_emails'
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey('delivery_status_events.id'), nullable=False, index=True)
    recipient = db.Column(db.String(120), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(500), nullable=True)
    event = db.relationship('DeliveryStatusEvent', backref='email_notifications')
    __table_args__ = (
        db.UniqueConstraint('event_id', 'recipient', name='uq_storefront_order_email_recipient'),
    )


class CheckerTransaction(db.Model):
    """Tracks result checker purchases."""
    __tablename__ = 'checker_transactions'
    id              = db.Column(db.Integer, primary_key=True)
    user_id         = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    reference       = db.Column(db.String(100), unique=True, nullable=False)
    checker_type    = db.Column(db.String(20), nullable=False)   # WAEC | BECE
    phone_number    = db.Column(db.String(20), nullable=False)
    amount          = db.Column(db.Numeric(12, 2), nullable=False)
    status          = db.Column(db.String(20), nullable=False, default='pending')
    serial_number   = db.Column(db.String(100), nullable=True)
    pin             = db.Column(db.String(100), nullable=True)
    datamart_ref    = db.Column(db.String(100), nullable=True)
    payment_method  = db.Column(db.String(20), default='wallet')
    paystack_ref    = db.Column(db.String(100), nullable=True)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='checker_transactions')


class Earning(db.Model):
    __tablename__ = 'earnings'
    id             = db.Column(db.Integer, primary_key=True)
    user_id        = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    transaction_id = db.Column(db.Integer, db.ForeignKey('transactions.id'), nullable=False)
    amount         = db.Column(db.Numeric(12, 2), nullable=False)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)

    user        = db.relationship('User', backref='earnings')
    transaction = db.relationship('Transaction', backref='earnings')


class WithdrawalRequest(db.Model):
    __tablename__ = 'withdrawal_requests'
    id           = db.Column(db.Integer, primary_key=True)
    user_id      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    amount       = db.Column(db.Numeric(12, 2), nullable=False)
    momo_number  = db.Column(db.String(20), nullable=False)
    momo_network = db.Column(db.String(20), nullable=False)
    status       = db.Column(db.String(20), default='pending')  # pending | approved | rejected
    note         = db.Column(db.String(200), nullable=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at   = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship('User', backref='withdrawals')

    __table_args__ = (
        db.Index('ix_wr_user_status', 'user_id', 'status'),
        db.Index('ix_wr_status_created', 'status', 'created_at'),
    )


class Beneficiary(db.Model):
    """Saved beneficiary phone numbers for quick purchases."""
    __tablename__ = 'beneficiaries'
    id          = db.Column(db.Integer, primary_key=True)
    user_id     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    name        = db.Column(db.String(100), nullable=False)  # e.g., "Mom"
    phone       = db.Column(db.String(20), nullable=False)   # e.g., "0241234567"
    network     = db.Column(db.String(20), nullable=True)   # e.g., "MTN" (optional, auto-detect)
    is_favorite = db.Column(db.Boolean, default=False)      # Mark as favorite
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship('User', backref='beneficiaries')

    __table_args__ = (
        db.Index('ix_beneficiary_user', 'user_id'),
        db.Index('ix_beneficiary_user_favorite', 'user_id', 'is_favorite'),
        db.UniqueConstraint('user_id', 'phone', name='unique_beneficiary_per_user'),
    )


class SiteConfig(db.Model):
    """Key-value store for site-wide settings."""
    __tablename__ = 'site_config'
    id    = db.Column(db.Integer, primary_key=True)
    key   = db.Column(db.String(100), unique=True, nullable=False)  # widened for smm_service_ keys
    value = db.Column(db.String(200), nullable=False, default='')

    @staticmethod
    def get(key, default=''):
        row = SiteConfig.query.filter_by(key=key).first()
        return row.value if row else default

    @staticmethod
    def set(key, value):
        row = SiteConfig.query.filter_by(key=key).first()
        if row:
            row.value = str(value)
        else:
            from app import db as _db
            _db.session.add(SiteConfig(key=key, value=str(value)))


class AssistantFeedback(db.Model):
    __tablename__ = 'assistant_feedback'
    __table_args__ = {'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}

    id = db.Column(db.Integer, primary_key=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    rating = db.Column(db.String(10), nullable=False)
    unanswered = db.Column(db.Boolean, nullable=False, default=False)
    question = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class KnowledgeBase(db.Model):
    """Admin-managed knowledge base for AI assistant RAG."""
    __tablename__ = 'knowledge_base'
    id          = db.Column(db.Integer, primary_key=True)
    category    = db.Column(db.String(50), nullable=False, default='general')  # faq | order | withdrawal | api | guide
    title       = db.Column(db.String(200), nullable=False)
    content     = db.Column(db.Text, nullable=False)
    keywords    = db.Column(db.String(300), nullable=True)  # comma-separated search terms
    is_active   = db.Column(db.Boolean, default=True)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_kb_category_active', 'category', 'is_active'),
    )


class AuditLog(db.Model):
    """Tracks admin actions for accountability."""
    __tablename__ = 'audit_logs'
    id         = db.Column(db.Integer, primary_key=True)
    admin_id   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    action     = db.Column(db.String(100), nullable=False)
    target     = db.Column(db.String(200), nullable=True)   # e.g. "user:5" or "price:MTN/1GB"
    detail     = db.Column(db.String(500), nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    admin = db.relationship('User', foreign_keys=[admin_id], backref='audit_logs')


class LoginHistory(db.Model):
    """Tracks user login events."""
    __tablename__ = 'login_history'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    ip_address = db.Column(db.String(45), nullable=True)
    user_agent = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='login_history')


class Notification(db.Model):
    """In-app notifications for users."""
    __tablename__ = 'notifications'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    message    = db.Column(db.String(500), nullable=False)
    type       = db.Column(db.String(30), default='info')   # info | success | warning | error
    link       = db.Column(db.String(200), nullable=True)
    is_read    = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='notifications')


class OTPCode(db.Model):
    """Email OTP for 2FA login."""
    __tablename__ = 'otp_codes'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    code       = db.Column(db.String(6), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used       = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='otp_codes')


class Announcement(db.Model):
    """Site-wide admin announcements shown as banners."""
    __tablename__ = 'announcements'
    id         = db.Column(db.Integer, primary_key=True)
    message    = db.Column(db.String(500), nullable=False)
    type       = db.Column(db.String(20), default='info')   # info | warning | success | error
    is_active  = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=True)


class WebhookLog(db.Model):
    """Stores incoming webhook payloads for debugging."""
    __tablename__ = 'webhook_logs'
    id         = db.Column(db.Integer, primary_key=True)
    source     = db.Column(db.String(30), nullable=False)   # paystack | elsbee | datamart
    event      = db.Column(db.String(50), nullable=True)
    payload    = db.Column(db.Text, nullable=True)
    status     = db.Column(db.String(20), default='received')  # received | processed | error
    note       = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_wl_source_created', 'source', 'created_at'),
    )


class SupportTicket(db.Model):
    """Support tickets submitted by agents/subagents."""
    __tablename__ = 'support_tickets'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    subject    = db.Column(db.String(200), nullable=False)
    status     = db.Column(db.String(20), default='open')  # open | in_progress | resolved | closed
    priority   = db.Column(db.String(20), default='medium', nullable=True)  # low | medium | high
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user    = db.relationship('User', backref='support_tickets')
    replies = db.relationship('TicketReply', backref='ticket', lazy='dynamic',
                              cascade='all, delete-orphan', order_by='TicketReply.created_at')
                              
    __table_args__ = (
        db.Index('ix_ticket_user', 'user_id'),
        db.Index('ix_ticket_status', 'status'),
        db.Index('ix_ticket_created', 'created_at'),
    )


class TicketReply(db.Model):
    """A message in a support ticket thread."""
    __tablename__ = 'ticket_replies'
    id         = db.Column(db.Integer, primary_key=True)
    ticket_id  = db.Column(db.Integer, db.ForeignKey('support_tickets.id'), nullable=False)
    sender_id  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    message    = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    sender = db.relationship('User', backref='ticket_replies')



class PromoCode(db.Model):
    """Admin-generated promo codes that give agents/subagents a free data bundle."""
    __tablename__ = 'promo_codes'
    id          = db.Column(db.Integer, primary_key=True)
    code        = db.Column(db.String(32), unique=True, nullable=False)
    network     = db.Column(db.String(20), nullable=False)
    volume      = db.Column(db.String(20), nullable=False)
    max_uses    = db.Column(db.Integer, nullable=False, default=1)
    uses        = db.Column(db.Integer, nullable=False, default=0)
    is_active   = db.Column(db.Boolean, default=True)
    created_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at  = db.Column(db.DateTime, nullable=True)

    creator     = db.relationship('User', foreign_keys=[created_by], backref='promo_codes')
    claims      = db.relationship('PromoCodeClaim', backref='promo', lazy='dynamic',
                                  cascade='all, delete-orphan')

    @property
    def is_valid(self):
        if not self.is_active:
            return False
        if self.uses >= self.max_uses:
            return False
        if self.expires_at and datetime.utcnow() > self.expires_at:
            return False
        return True


class SubscriptionOrder(db.Model):
    """Tracks subscription orders placed via YoyoMedia SMM panel."""
    __tablename__ = 'subscription_orders'
    id              = db.Column(db.Integer, primary_key=True)
    reference       = db.Column(db.String(100), unique=True, nullable=False)
    service_id      = db.Column(db.String(20), nullable=False)   # YoyoMedia service ID
    service_name    = db.Column(db.String(100), nullable=False)  # e.g. "Netflix 1 Month"
    quantity        = db.Column(db.Integer, nullable=False, default=1)
    link            = db.Column(db.String(300), nullable=True)   # target account/URL
    amount          = db.Column(db.Numeric(12, 2), nullable=False)  # GHS price charged
    status          = db.Column(db.String(20), nullable=False, default='awaiting_payment')
    payment_method  = db.Column(db.String(20), default='paystack')
    paystack_ref    = db.Column(db.String(100), nullable=True)
    yoyomedia_order = db.Column(db.String(50), nullable=True)    # YoyoMedia order ID
    customer_email  = db.Column(db.String(120), nullable=True)
    customer_phone  = db.Column(db.String(20), nullable=True)
    error_message   = db.Column(db.String(300), nullable=True)  # YoyoMedia error reason (out of stock, etc.)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_so_status', 'status'),
        db.Index('ix_so_paystack_ref', 'paystack_ref'),
    )

    @property
    def safe_error_message(self):
        try:
            return self.error_message
        except Exception:
            return None


class PromoCodeClaim(db.Model):
    """Tracks who claimed a promo code."""
    __tablename__ = 'promo_code_claims'
    id           = db.Column(db.Integer, primary_key=True)
    promo_id     = db.Column(db.Integer, db.ForeignKey('promo_codes.id'), nullable=False)
    user_id      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    phone        = db.Column(db.String(20), nullable=True)   # nullable until agent claims it
    reference    = db.Column(db.String(100), nullable=True)
    is_reward    = db.Column(db.Boolean, default=False)      # True = admin-assigned reward
    claimed_at   = db.Column(db.DateTime, nullable=True)     # null until actually claimed
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='promo_claims')

    __table_args__ = (
        db.UniqueConstraint('promo_id', 'user_id', name='uq_promo_user'),
    )
