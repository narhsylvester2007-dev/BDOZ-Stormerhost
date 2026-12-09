from flask import Flask, render_template, request
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_mail import Mail
import os
import traceback
from dotenv import load_dotenv

load_dotenv()

db = SQLAlchemy()
login_manager = LoginManager()
mail = Mail()


class BdozFlask(Flask):
    def log_exception(self, exc_info):
        error = ''.join(traceback.format_exception(*exc_info))
        safe_error = error.encode('ascii', errors='backslashreplace').decode('ascii')
        path = request.path.encode('ascii', errors='backslashreplace').decode('ascii')
        self.logger.error('Exception on %s [%s]\n%s', path, request.method, safe_error)

def _checker_available():
    try:
        from app.models import SiteConfig
        return SiteConfig.get('checker_available', '0') == '1'
    except Exception:
        return False

def _run_auto_migrations():
    """Run safe ALTER TABLE migrations on every startup. Idempotent — skips existing columns."""
    from sqlalchemy import text, inspect
    inspector = inspect(db.engine)

    migrations = [
        # (table, column, definition)
        ('subscription_orders', 'error_message', 'VARCHAR(300)'),
        ('subscription_orders', 'updated_at',    'TIMESTAMP'),
        ('users', 'webhook_url',    'VARCHAR(300)'),
        ('users', 'webhook_secret', 'VARCHAR(64)'),
        ('users', 'webhook_events', 'VARCHAR(200)'),
        ('wallets', 'commission_balance', 'NUMERIC(12, 2)'),
        ('transactions', 'provider_ref', 'VARCHAR(100)'),
        ('transactions', 'provider', 'VARCHAR(20)'),
        ('transactions', 'skip_provider', 'BOOLEAN'),
        ('transactions', 'wallet_refunded', 'BOOLEAN DEFAULT FALSE'),
        ('transactions', 'retry_count', 'INTEGER DEFAULT 0'),
        ('transactions', 'original_reference', 'VARCHAR(100)'),
        ('support_tickets', 'priority', 'VARCHAR(20)'),
        ('knowledge_base', 'category', 'VARCHAR(50)'),
        ('knowledge_base', 'title', 'VARCHAR(200)'),
        ('knowledge_base', 'content', 'TEXT'),
        ('knowledge_base', 'keywords', 'VARCHAR(300)'),
        ('knowledge_base', 'is_active', 'BOOLEAN'),
        ('storefronts', 'landing_title', 'VARCHAR(160)'),
        ('storefronts', 'landing_subtitle', 'VARCHAR(240)'),
        ('storefronts', 'logo_data', 'TEXT'),
        ('storefronts', 'logo_mime', 'VARCHAR(40)'),
        ('storefronts', 'theme_style', "VARCHAR(12) NOT NULL DEFAULT 'dark'"),
        ('storefronts', 'background_color', 'VARCHAR(7) NULL'),
        ('storefronts', 'landing_design', "VARCHAR(20) NOT NULL DEFAULT 'aurora'"),
        ('storefronts', 'dashboard_design', "VARCHAR(20) NOT NULL DEFAULT 'aurora'"),
        ('storefronts', 'sidebar_color', 'VARCHAR(7) NULL'),
        ('storefronts', 'sidebar_text_color', 'VARCHAR(7) NULL'),
        ('storefronts', 'sidebar_brand_color', 'VARCHAR(7) NULL'),
        ('storefronts', 'sidebar_contact_color', 'VARCHAR(7) NULL'),
        ('storefronts', 'contact_email', 'VARCHAR(254) NULL'),
        ('storefronts', 'whatsapp_number', 'VARCHAR(20) NULL'),
        ('storefronts', 'mtn_available', 'BOOLEAN NOT NULL DEFAULT TRUE'),
        ('storefronts', 'at_available', 'BOOLEAN NOT NULL DEFAULT TRUE'),
        ('storefronts', 'tel_available', 'BOOLEAN NOT NULL DEFAULT TRUE'),
        ('storefront_agents', 'landing_design', "VARCHAR(20) NOT NULL DEFAULT 'classic'"),
        ('storefronts', 'agent_payout_handler', "VARCHAR(12) NOT NULL DEFAULT 'owner'"),
        ('storefront_bundles', 'owner_margin', 'DECIMAL(12,2) NOT NULL DEFAULT 0.00'),
        ('storefront_bundles', 'agent_price', 'DECIMAL(12,2) NULL'),
        ('storefront_bundles', 'customer_price', 'DECIMAL(12,2) NULL'),
        ('storefront_orders', 'owner_earning', 'DECIMAL(12,2) NULL'),
        ('storefront_orders', 'agent_earning', 'DECIMAL(12,2) NULL'),
    ]

    for table, column, definition in migrations:
        try:
            tables = inspector.get_table_names()
            if table not in tables:
                continue
            cols = [c['name'] for c in inspector.get_columns(table)]
            if column not in cols:
                db.session.execute(text(
                    f'ALTER TABLE {table} ADD COLUMN {column} {definition}'
                ))
                db.session.commit()
                print(f'✅ Auto-migration: added {table}.{column}')
        except Exception as e:
            db.session.rollback()
            print(f'⚠️  Auto-migration {table}.{column}: {e}')

    if db.engine.dialect.name == 'mysql':
        try:
            inspector.clear_cache()
            storefront_columns = {
                column['name']: column
                for column in inspector.get_columns('storefronts')
            } if 'storefronts' in inspector.get_table_names() else {}
            logo_column = storefront_columns.get('logo_data')
            logo_type = str(logo_column['type']).upper() if logo_column else ''
            if logo_column and 'MEDIUMTEXT' not in logo_type and 'LONGTEXT' not in logo_type:
                db.session.execute(text(
                    'ALTER TABLE storefronts MODIFY COLUMN logo_data MEDIUMTEXT NULL'
                ))
                db.session.commit()
                print('✅ Auto-migration: expanded storefronts.logo_data to MEDIUMTEXT')
        except Exception as e:
            db.session.rollback()
            print(f'⚠️  Auto-migration storefronts.logo_data capacity: {e}')
        try:
            inspector.clear_cache()
            storefront_order_columns = {
                column['name']: column
                for column in inspector.get_columns('storefront_orders')
            } if 'storefront_orders' in inspector.get_table_names() else {}
            customer_email_column = storefront_order_columns.get('customer_email')
            if customer_email_column and not customer_email_column.get('nullable', True):
                db.session.execute(text(
                    'ALTER TABLE storefront_orders '
                    'MODIFY COLUMN customer_email VARCHAR(120) NULL'
                ))
                db.session.commit()
                print('✅ Auto-migration: made storefront order receipt email optional')
            storefront_agent_column = storefront_order_columns.get('storefront_agent_id')
            if storefront_agent_column and not storefront_agent_column.get('nullable', True):
                db.session.execute(text(
                    'ALTER TABLE storefront_orders '
                    'MODIFY COLUMN storefront_agent_id INTEGER NULL'
                ))
                db.session.commit()
                print('✅ Auto-migration: enabled owner-direct storefront orders')
        except Exception as e:
            db.session.rollback()
            print(f'⚠️  Auto-migration storefront order optional fields: {e}')

    # Widen site_config.key if needed (PostgreSQL only — SQLite has no enforcement)
    try:
        db.session.execute(text(
            'ALTER TABLE site_config ALTER COLUMN key TYPE VARCHAR(100)'
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()


def create_app():
    app = BdozFlask(__name__, template_folder='../templates', static_folder='../static')

    app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret')
    app.config['STOREFRONT_BASE_DOMAIN'] = os.environ.get(
        'STOREFRONT_BASE_DOMAIN', 'bestdataofferzone.shop'
    ).strip().lower().removeprefix('www.')
    app.config['APP_URL'] = os.environ.get(
        'APP_URL', f"https://{app.config['STOREFRONT_BASE_DOMAIN']}"
    ).strip().rstrip('/')
    db_url = os.environ.get('DATABASE_URL', 'sqlite:///dev.db')
    if db_url.startswith('postgres://'):
        db_url = db_url.replace('postgres://', 'postgresql://', 1)
    app.config['SQLALCHEMY_DATABASE_URI'] = db_url
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    # Shared hosting allows only a few MySQL connections. A big pool
    # (20+30) fills them, then new visits hang until Safari says
    # "server stopped responding".
    _engine = {
        'hide_parameters': True,
        'pool_pre_ping': True,
        'pool_recycle': 240,
        'pool_size': 2,
        'max_overflow': 1,
        'pool_timeout': 8,
    }
    if db_url.startswith('mysql'):
        _engine['connect_args'] = {
            'connect_timeout': 5,
            'read_timeout': 20,
            'write_timeout': 20,
        }
        if db_url.startswith('mysql+pymysql:'):
            _engine['connect_args']['charset'] = 'utf8mb4'
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = _engine

    app.config['MAIL_SERVER']   = os.environ.get('MAIL_SERVER', 'smtp.zoho.com')
    app.config['MAIL_PORT']     = int(os.environ.get('MAIL_PORT', 587))
    app.config['MAIL_USE_TLS']  = True
    app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME', '')
    app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD', '')
    app.config['MAIL_DEFAULT_SENDER'] = (os.environ.get('MAIL_SENDER_NAME', 'Best Data Offer Zone'), os.environ.get('MAIL_USERNAME', ''))

    db.init_app(app)
    login_manager.init_app(app)
    mail.init_app(app)
    try:
        from app.services.mailer import install_https_mail
        install_https_mail()
    except Exception as e:
        print('HTTPS mail install skipped: %s' % e)
    login_manager.login_view = 'auth.login'

    # Redirect unauthenticated visitors hitting protected pages to the landing page
    @login_manager.unauthorized_handler
    def unauthorized():
        from flask import request, redirect, url_for
        # If the request is for the root URL, show the landing page directly
        if request.path == '/':
            return redirect(url_for('public.landing'))
        return redirect(url_for('public.landing'))

    from app.models import User

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    @app.before_request
    def check_maintenance():
        from flask import request
        from flask_login import current_user

        if request.path.startswith('/static'):
            return
        if (request.path == '/health' or request.path.startswith('/webhook')
                or request.path == '/admin/repair-order-retry-columns'):
            return

        try:
            from app.models import SiteConfig
            if SiteConfig.get('maintenance') == '1':
                if current_user.is_authenticated and current_user.role == 'admin':
                    return
                if (request.path.startswith('/login') or
                        request.path.startswith('/logout') or
                        request.path.startswith('/register') or
                        request.path.startswith('/auth')):
                    return
                return render_template('public/maintenance.html'), 503
        except Exception:
            pass

    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.api import api_bp
    from app.routes.webhook import webhook_bp
    from app.routes.api_keys import api_keys_bp
    from app.routes.checker import checker_bp
    from app.routes.topup import topup_bp
    from app.routes.withdrawal import withdrawal_bp
    from app.routes.notifications import notif_bp
    from app.routes.public import public_bp
    from app.routes.support import support_bp
    from app.routes.ai import ai_bp
    from app.routes.admin_ai import admin_ai_bp
    from app.routes.profile_public import profile_bp
    from app.routes.ussd import ussd_bp
    from app.routes.subscriptions import subscriptions_bp
    from app.routes.storefront import storefront_bp
    from app.routes.pmu import pmu_bp
    from app.routes.backup import backup_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(api_bp, url_prefix='/api/v1', strict_slashes=False)
    app.register_blueprint(webhook_bp, url_prefix='/webhook')
    app.register_blueprint(api_keys_bp)
    app.register_blueprint(checker_bp)
    app.register_blueprint(topup_bp)
    app.register_blueprint(withdrawal_bp)
    app.register_blueprint(notif_bp, url_prefix='')
    app.register_blueprint(public_bp)
    app.register_blueprint(support_bp)
    app.register_blueprint(ai_bp)
    app.register_blueprint(admin_ai_bp)
    app.register_blueprint(profile_bp)
    app.register_blueprint(ussd_bp)
    app.register_blueprint(subscriptions_bp)
    app.register_blueprint(storefront_bp)
    app.register_blueprint(pmu_bp)
    app.register_blueprint(backup_bp)

    @app.cli.command('migrate-ai-feedback')
    def migrate_ai_feedback():
        from app.models import AssistantFeedback
        AssistantFeedback.__table__.create(db.engine, checkfirst=True)
        print('Assistant feedback table is ready.')

    @app.cli.command('cleanup-ai-feedback')
    def cleanup_ai_feedback():
        from app.services.assistant_feedback import purge_expired_feedback
        count = purge_expired_feedback()
        db.session.commit()
        print(f'Deleted {count} expired assistant feedback entries.')

    @app.errorhandler(404)
    def not_found(e):
        try:
            return render_template('errors/404.html'), 404
        except Exception:
            return '<h1>404 - Page Not Found</h1>', 404

    @app.errorhandler(500)
    def server_error(e):
        try:
            return render_template('errors/500.html'), 500
        except Exception:
            import sys
            app.log_exception(sys.exc_info())
            return '<h1>500 - Server Error</h1>', 500

    with app.app_context():
        # Do not run db.create_all() or column migrations on boot.
        # On StormerHost those lock MySQL and the first visit hangs
        # until Safari says the server stopped responding.
        try:
            db.session.execute(db.text('SELECT 1'))
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            print('Startup DB ping failed: %s' % e)
        if os.environ.get('RUN_MIGRATIONS') == '1':
            try:
                db.create_all()
                _run_auto_migrations()
            except Exception as e:
                db.session.rollback()
                print('Migrations skipped: %s' % e)

    @app.context_processor
    def inject_globals():
        from flask_login import current_user
        from flask import g, session
        from datetime import datetime
        import secrets
        pending_withdrawals = 0
        pending_users = 0
        pending_orders = 0
        pending_support = 0
        try:
            if current_user.is_authenticated:
                if current_user.role == 'admin':
                    from app.models import WithdrawalRequest, User as _User, Transaction, SupportTicket

                    # Only show badge if new items arrived after last visit
                    wr_visited = session.get('visited_withdrawals')
                    if wr_visited:
                        visited_dt = datetime.fromisoformat(wr_visited)
                        pending_withdrawals = WithdrawalRequest.query.filter(
                            WithdrawalRequest.status == 'pending',
                            WithdrawalRequest.created_at > visited_dt
                        ).count()
                    else:
                        pending_withdrawals = WithdrawalRequest.query.filter_by(status='pending').count()

                    users_visited = session.get('visited_users')
                    if users_visited:
                        visited_dt = datetime.fromisoformat(users_visited)
                        pending_users = _User.query.filter(
                            _User.is_approved == False,
                            _User.is_active == True,
                            _User.created_at > visited_dt
                        ).count()
                    else:
                        pending_users = _User.query.filter_by(is_approved=False, is_active=True).count()

                    orders_visited = session.get('visited_orders')
                    if orders_visited:
                        visited_dt = datetime.fromisoformat(orders_visited)
                        pending_orders = Transaction.query.filter(
                            Transaction.status.in_(['pending', 'processing']),
                            Transaction.network != 'TOPUP',
                            Transaction.created_at > visited_dt
                        ).count()
                    else:
                        pending_orders = Transaction.query.filter(
                            Transaction.status.in_(['pending', 'processing']),
                            Transaction.network != 'TOPUP'
                        ).count()

                    # Pending support tickets for admin
                    support_visited = session.get('visited_support')
                    if support_visited:
                        visited_dt = datetime.fromisoformat(support_visited)
                        pending_support = SupportTicket.query.filter(
                            SupportTicket.status.in_(['open', 'in_progress']),
                            SupportTicket.updated_at > visited_dt
                        ).count()
                    else:
                        pending_support = SupportTicket.query.filter(
                            SupportTicket.status.in_(['open', 'in_progress'])
                        ).count()

                elif current_user.role in ('agent', 'subagent'):
                    from app.models import WithdrawalRequest, Transaction, PromoCodeClaim, PromoCode

                    wr_visited = session.get('visited_withdrawals')
                    if wr_visited:
                        visited_dt = datetime.fromisoformat(wr_visited)
                        pending_withdrawals = WithdrawalRequest.query.filter(
                            WithdrawalRequest.user_id == current_user.id,
                            WithdrawalRequest.status == 'pending',
                            WithdrawalRequest.created_at > visited_dt
                        ).count()
                    else:
                        pending_withdrawals = WithdrawalRequest.query.filter_by(
                            user_id=current_user.id, status='pending'
                        ).count()

                    orders_visited = session.get('visited_orders')
                    if orders_visited:
                        visited_dt = datetime.fromisoformat(orders_visited)
                        pending_orders = Transaction.query.filter(
                            Transaction.sold_by == current_user.id,
                            Transaction.status.in_(['pending', 'processing']),
                            Transaction.network != 'TOPUP',
                            Transaction.created_at > visited_dt
                        ).count()
                    else:
                        pending_orders = Transaction.query.filter(
                            Transaction.sold_by == current_user.id,
                            Transaction.status.in_(['pending', 'processing']),
                            Transaction.network != 'TOPUP'
                        ).count()
        except Exception:
            pass
        checker_on = False
        pending_rewards = 0
        try:
            from app.models import SiteConfig
            checker_on = SiteConfig.get('checker_available', '0') == '1'
        except Exception:
            pass
        try:
            if current_user.is_authenticated and current_user.role in ('agent', 'subagent'):
                from app.models import PromoCodeClaim, PromoCode
                pending_rewards = PromoCodeClaim.query.filter_by(
                    user_id=current_user.id, is_reward=True, claimed_at=None
                ).join(PromoCode).filter(PromoCode.is_active == True).count()
        except Exception:
            pending_rewards = 0
        if current_user.is_authenticated and current_user.role == 'admin':
            if 'seasonal_theme_token' not in session:
                session['seasonal_theme_token'] = secrets.token_urlsafe(32)
        from app.services.seasonal import load_settings, load_storefront_style
        seasonal_storefront = getattr(g, 'storefront', None)
        seasonal_settings = load_settings(
            f'storefront_seasonal_theme_{seasonal_storefront.id}'
            if seasonal_storefront else 'dashboard_seasonal_theme'
        )
        return {
            'REZOLV_API_KEY': os.environ.get('REZOLV_API_KEY', 'rzlv_ea576451663f59345e3ba2473fd9315ef0bb2f5e23cf78e7bf6b45e3ff969c03'),
            'DATAMART_API_KEY': os.environ.get('DATAMART_API_KEY', ''),
            'MAIL_USERNAME': os.environ.get('MAIL_USERNAME', ''),
            'current_year': datetime.utcnow().year,
            'pending_withdrawals': pending_withdrawals,
            'pending_users': pending_users,
            'pending_orders': pending_orders,
            'pending_support': pending_support,
            'pending_rewards': pending_rewards,
            'checker_available': checker_on,
            'support_widget_enabled': SiteConfig.get('widget_support_enabled', '1') == '1',
            'ai_widget_enabled': SiteConfig.get('widget_ai_enabled', '1') == '1',
            'seasonal_theme': seasonal_settings['active_theme'],
            'seasonal_settings': seasonal_settings,
            'seasonal_storefront_style': load_storefront_style(seasonal_storefront) if seasonal_storefront else None,
            'seasonal_brand': seasonal_storefront.name if seasonal_storefront else 'BDOZ',
        }

    app.jinja_env.filters['enumerate'] = enumerate

    # ── CLI: run DB migrations ────────────────────────────────────────────────
    @app.cli.command('migrate-momo-reminders')
    def migrate_momo_reminders():
        """Create the tables used for MoMo payment reminders."""
        from app.models import MomoReminderOrder, MomoReminderPayer
        MomoReminderPayer.__table__.create(bind=db.engine, checkfirst=True)
        MomoReminderOrder.__table__.create(bind=db.engine, checkfirst=True)
        print('MoMo reminder tables are ready.')

    @app.cli.command('migrate')
    def run_migrations():
        """Run any pending DB column migrations."""
        from sqlalchemy import text, inspect
        inspector = inspect(db.engine)

        # Migration 8: provider column on transactions
        cols = [c['name'] for c in inspector.get_columns('transactions')]
        if 'provider' not in cols:
            try:
                db.session.execute(text(
                    "ALTER TABLE transactions ADD COLUMN provider VARCHAR(20) DEFAULT 'elsbee'"
                ))
                db.session.commit()
                print('✅ Added provider column to transactions.')
            except Exception as e:
                db.session.rollback()
                print(f'❌ provider column: {e}')
        else:
            print('ℹ️  provider column already exists.')

        print('Done.')

    # ── CLI: reprocess failed orders — check provider and mark completed if delivered ──
    @app.cli.command('fix-failed-orders')
    def fix_failed_orders():
        """Check all failed orders against their provider and mark completed if delivered."""
        from app.models import Transaction
        from app.services.provider import get_order_status as provider_get_status

        txs = Transaction.query.filter(
            Transaction.status == 'failed',
            Transaction.network != 'TOPUP',
            Transaction.datawax_order != None
        ).all()

        print(f'Found {len(txs)} failed orders to check.')
        fixed = 0
        for tx in txs:
            try:
                ref      = tx.datawax_order or tx.reference
                provider = tx.provider or 'elsbee'
                result   = provider_get_status(ref, provider)
                if result.get('status') != 'success':
                    continue
                order_status = (result.get('data') or {}).get('status', '')
                if order_status in ('completed', 'delivered', 'successful', 'success'):
                    tx.status = 'completed'
                    fixed += 1
                    print(f'  Fixed: {tx.reference} → completed (was failed)')
            except Exception as e:
                print(f'  Error checking {tx.reference}: {e}')

        db.session.commit()
        print(f'\nDone. Fixed {fixed} orders.')

    # ── CLI: manually mark specific order as completed ────────────────────────
    @app.cli.command('mark-completed')
    def mark_completed():
        """Manually mark a specific order as completed. Usage: flask mark-completed <reference>"""
        import sys
        if len(sys.argv) < 2:
            print('Usage: flask mark-completed <reference>')
            return
        reference = sys.argv[-1]
        from app.models import Transaction
        tx = Transaction.query.filter_by(reference=reference).first()
        if not tx:
            print(f'Order not found: {reference}')
            return
        old_status = tx.status
        tx.status = 'completed'
        db.session.commit()
        print(f'✅ {reference}: {old_status} → completed')

    @app.cli.command('fix-datamart-provider')
    def fix_datamart_provider():
        """Set provider=datamart on orders whose datawax_order looks like a DataMart reference (GN-...)."""
        from app.models import Transaction
        txs = Transaction.query.filter(
            Transaction.provider == None,
            Transaction.network != 'TOPUP'
        ).all()
        fixed = 0
        for tx in txs:
            ref = tx.datawax_order or ''
            # DataMart orders: GN- prefix, or datawax_order same as reference (fallback case)
            if ref and (ref.startswith('GN-') or ref == tx.reference or
                        (ref and not ref.isdigit())):
                tx.provider = 'datamart'
                fixed += 1
                print(f'  Set datamart: {tx.reference} → {ref}')
            else:
                tx.provider = 'elsbee'
        db.session.commit()
        print(f'Done. Fixed {fixed} DataMart orders, rest set to elsbee.')

    # ── CLI: show pending orders with their datawax_order and provider ────────
    @app.cli.command('show-pending')
    def show_pending():
        """Show all pending/processing orders with their datawax_order and provider."""
        from app.models import Transaction
        txs = Transaction.query.filter(
            Transaction.status.in_(['pending', 'processing']),
            Transaction.network != 'TOPUP'
        ).all()
        print(f'Found {len(txs)} pending/processing orders:')
        for tx in txs:
            print(f'  {tx.reference} | datawax={tx.datawax_order} | provider={tx.provider}')
        print('Done.')

    # ── CLI: fix below-cost customer prices ──────────────────────────────────
    @app.cli.command('fix-prices-floor')
    def fix_prices_floor():
        """Raise any agent/subagent customer prices that are below their cost floor."""
        from app.models import BundlePrice, User
        from app.services.commission import get_cost_for_user
        from decimal import Decimal

        users = User.query.filter(User.role.in_(['agent', 'subagent'])).all()
        fixed = 0
        for user in users:
            prices = BundlePrice.query.filter_by(
                owner_id=user.id, price_type='customer', is_active=True
            ).all()
            for bp in prices:
                cost = get_cost_for_user(user, bp.network, bp.volume)
                if cost and bp.price < cost:
                    print(f'  Fixing {user.username} {bp.network} {bp.volume}: '
                          f'GH₵{bp.price} → GH₵{cost}')
                    bp.price = cost
                    fixed += 1
        db.session.commit()
        print(f'Done. Fixed {fixed} prices.')

    # ── CLI: backfill missing seller profits for completed Paystack orders ────
    @app.cli.command('backfill-profits')
    def backfill_profits():
        """Credit missing profits to sellers for completed Paystack orders that have no Earning record."""
        from app.models import Transaction, Earning, Wallet, User
        from decimal import Decimal

        txs = Transaction.query.filter(
            Transaction.status == 'completed',
            Transaction.payment_method == 'paystack',
            Transaction.sold_by != None
        ).all()

        credited = 0
        skipped  = 0

        for tx in txs:
            # Skip if already credited
            if Earning.query.filter_by(user_id=tx.sold_by, transaction_id=tx.id).first():
                skipped += 1
                continue

            seller = User.query.get(tx.sold_by)
            if not seller or seller.role not in ('agent', 'subagent'):
                skipped += 1
                continue

            profit = Decimal(str(tx.amount or 0)) - Decimal(str(tx.cost or 0))
            if profit <= 0:
                skipped += 1
                continue

            wallet = Wallet.query.filter_by(user_id=seller.id).first()
            if wallet:
                wallet.balance += profit

            db.session.add(Earning(
                user_id=seller.id,
                transaction_id=tx.id,
                amount=profit
            ))
            print(f'  Credited GH₵{profit:.2f} to {seller.username} for order {tx.reference}')
            credited += 1

        db.session.commit()
        print(f'\nDone. Credited {credited} orders, skipped {skipped}.')

    # ── CLI: process ALL stuck awaiting_payment orders ────────────────────────
    @app.cli.command('process-awaiting')
    def process_awaiting():
        """Place ElsBee orders for all stuck awaiting_payment transactions (paid but not processed)."""
        from app.models import Transaction, Earning, Wallet, User
        from app.services.elsbee import place_order
        from decimal import Decimal

        txs = Transaction.query.filter_by(status='awaiting_payment').all()
        print(f'Found {len(txs)} awaiting_payment orders.')

        done = 0
        failed = 0
        for tx in txs:
            # Reject in-flight duplicate before re-placing
            from app.services.provider import _duplicate_order_exists
            dup_tx = _duplicate_order_exists(tx.recipient, tx.network, exclude_tx_id=tx.id)
            if dup_tx:
                tx.status = 'failed'
                db.session.commit()
                print(f'  ⚠️  Skipped {tx.reference} — active {dup_tx.status} '
                      f'order {dup_tx.reference} already exists for {tx.recipient} today')
                failed += 1
                continue

            print(f'  Processing {tx.reference} — {tx.network} {tx.volume} → {tx.recipient}')
            result = place_order(tx.network, tx.volume, tx.recipient, tx.reference)
            if result.get('status') == 1:
                tx.status = 'pending'
                tx.datawax_order = str(result.get('order_id', ''))
                # Credit seller profit if not already done
                if tx.sold_by:
                    seller = User.query.get(tx.sold_by)
                    if seller and not Earning.query.filter_by(user_id=tx.sold_by, transaction_id=tx.id).first():
                        profit = Decimal(str(tx.amount or 0)) - Decimal(str(tx.cost or 0))
                        if profit > 0:
                            wallet = Wallet.query.filter_by(user_id=seller.id).first()
                            if wallet:
                                wallet.balance += profit
                            db.session.add(Earning(user_id=seller.id, transaction_id=tx.id, amount=profit))
                            print(f'    Credited GH₵{profit:.2f} to {seller.username}')
                db.session.commit()
                print(f'    ✅ Placed — ElsBee order_id={tx.datawax_order}')
                done += 1
            else:
                print(f'    ❌ Failed: {result.get("message")}')
                failed += 1

        print(f'\nDone. Placed {done}, failed {failed}.')

    return app
