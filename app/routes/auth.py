from flask import Blueprint, render_template, redirect, url_for, flash, request, session, current_app
from flask_login import login_user, logout_user, login_required, current_user
from app.models import StorefrontAgent, User, Wallet
from app import db, mail
from flask_mail import Mail, Message
from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature
from datetime import datetime, timedelta
import os
from app.email_utils import normalize_email


auth_bp = Blueprint('auth', __name__)


def get_admin_slug():
    admin = User.query.filter_by(role='admin').first()
    return admin.username if admin else None


def _send_via_https(to, subject, html, sender_addr, sender_name):
    """Send mail over HTTPS (port 443). StormerHost blocks Gmail SMTP."""
    import requests

    brevo = os.environ.get('BREVO_API_KEY', '').strip()
    if brevo:
        r = requests.post(
            'https://api.brevo.com/v3/smtp/email',
            headers={
                'api-key': brevo,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
            json={
                'sender': {'name': sender_name, 'email': sender_addr},
                'to': [{'email': to}],
                'subject': subject,
                'htmlContent': html,
            },
            timeout=20,
        )
        if r.status_code < 300:
            return
        raise RuntimeError('Brevo %s: %s' % (r.status_code, r.text[:240]))

    resend = os.environ.get('RESEND_API_KEY', '').strip()
    if resend:
        r = requests.post(
            'https://api.resend.com/emails',
            headers={
                'Authorization': 'Bearer ' + resend,
                'Content-Type': 'application/json',
            },
            json={
                'from': '%s <%s>' % (sender_name, sender_addr),
                'to': [to],
                'subject': subject,
                'html': html,
            },
            timeout=20,
        )
        if r.status_code < 300:
            return
        raise RuntimeError('Resend %s: %s' % (r.status_code, r.text[:240]))

    raise RuntimeError(
        'Set BREVO_API_KEY (or RESEND_API_KEY). StormerHost cannot send SMTP to Gmail.'
    )


def _send_via_gmail(to, subject, html):
    """Send authentication messages through the selected mail transport."""
    if os.environ.get('MAIL_TRANSPORT', 'https').strip().lower() != 'https':
        from app.services.mailer import send_email
        ok, error = send_email(to, subject, html)
        if not ok:
            raise RuntimeError(error)
        return
    sender_name = os.environ.get('MAIL_SENDER_NAME', 'Best Data Offer Zone')
    sender_addr = os.environ.get('MAIL_USERNAME') or 'noreply@bestdataofferzone.shop'
    _send_via_https(to, subject, html, sender_addr, sender_name)


def get_serializer():
    return URLSafeTimedSerializer(os.environ.get('SECRET_KEY', 'dev-secret'))

@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard.index'))
    if request.method == 'POST':
        # Normalize email for login consistency
        email_input = request.form.get('email', '').strip()
        normalized_email = normalize_email(email_input)
        user = User.query.filter_by(email=normalized_email).first()
        if user and user.check_password(request.form['password']):
            if not user.is_active:
                return render_template('auth/deactivated.html')
            if not user.is_approved and user.role != 'admin':
                return render_template('auth/pending.html')
            # Auto-create wallet if missing (safety net for old accounts)
            if not user.wallet:
                from app.models import Wallet
                db.session.add(Wallet(user_id=user.id, balance=0.00))
                db.session.commit()
            session.pop('login_attempts', None)
            # Record login history
            try:
                from app.models import LoginHistory
                ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
                db.session.add(LoginHistory(
                    user_id=user.id,
                    ip_address=ip[:45],
                    user_agent=(request.user_agent.string or '')[:300]
                ))
                db.session.commit()
            except Exception:
                pass
            # 2FA check (only if user has explicitly enabled it on their profile)
            if getattr(user, 'two_fa_enabled', False):
                session['otp_user_id'] = user.id
                if not _send_otp(user):
                    session.pop('otp_user_id', None)
                    flash('Could not send a verification code. Please try again or contact support.', 'error')
                    return redirect(url_for('auth.login'))
                flash('A verification code has been sent to your email.', 'completed')
                return redirect(url_for('auth.verify_otp'))
            login_user(user)
            return redirect(url_for('dashboard.index'))
        else:
            attempts = session.get('login_attempts', 0) + 1
            session['login_attempts'] = attempts
            if attempts >= 3:
                flash('Too many failed attempts. Please contact support to reset your password.', 'error')
            else:
                flash(f'Invalid email or password ({3 - attempts} attempt{"s" if 3 - attempts != 1 else ""} remaining)', 'error')
    else:
        session.pop('login_attempts', None)
    show_support = session.get('login_attempts', 0) >= 3
    return render_template('auth/login.html', admin_slug=get_admin_slug(), show_support=show_support)

@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    ref = request.args.get('ref', '').strip()
    ref_clean = ref.replace('-', ' ')
    referrer = User.query.filter(
        db.func.lower(User.username) == ref_clean.lower()
    ).first() if ref else None
    if not referrer and ref:
        referrer = User.query.filter(
            db.func.lower(User.username) == ref.lower()
        ).first()

    if request.method == 'POST':
        step = request.form.get('step', 'register')
        ref = request.form.get('ref', '').strip()
        ref_clean = ref.replace('-', ' ')
        referrer = User.query.filter(db.func.lower(User.username) == ref_clean.lower()).first() if ref else None
        if not referrer and ref:
            referrer = User.query.filter(db.func.lower(User.username) == ref.lower()).first()

        if step == 'register':
            # Step 1: validate fields and send OTP
            username = request.form.get('username', '').strip()
            email    = request.form.get('email', '').strip()
            password = request.form.get('password', '')

            # Normalize Gmail address: lowercase, remove dots, ignore everything after '+'
            normalized_email = normalize_email(email)

            # Check if normalized email is already registered
            if (User.query.filter(db.func.lower(User.email) == normalized_email).first()
                    or StorefrontAgent.query.filter(
                        db.func.lower(StorefrontAgent.email) == normalized_email
                    ).first()):
                flash('Email already registered', 'error')
                return render_template('auth/register.html', admin_slug=get_admin_slug(), ref=ref, referrer=referrer)
            if User.query.filter(db.func.lower(User.username) == username.lower()).first():
                flash('Username already taken', 'error')
                return render_template('auth/register.html', admin_slug=get_admin_slug(), ref=ref, referrer=referrer)

            # Accept any email address
            # Note: We still normalize for consistency (lowercase, Gmail-specific rules)
            pass

            # Store pending registration in session
            import random
            code = f'{random.randint(100000, 999999)}'
            session['pending_reg'] = {
                'username': username, 'email': normalized_email,
                'password': password, 'ref': ref, 'code': code
            }
            session.permanent = True  # persist across restarts
            try:
                _send_via_gmail(
                    to=normalized_email,
                    subject='Verify your email — Best Data Offer Zone',
                    html=f'''
                    <div style="font-family:sans-serif;max-width:400px;margin:auto;padding:24px">
                        <h2 style="color:#1e293b">Verify Your Email</h2>
                        <p style="color:#64748b">Enter this code to complete your registration. Expires in 10 minutes.</p>
                        <div style="font-size:36px;font-weight:900;letter-spacing:8px;color:#2563eb;
                                    background:#eff6ff;border-radius:12px;padding:16px;text-align:center;margin:16px 0">
                            {code}
                        </div>
                        <p style="color:#94a3b8;font-size:12px">If you didn\'t request this, ignore this email.</p>
                    </div>
                    '''
                )
            except Exception:
                flash(f'Could not send verification email: {e}', 'error')
                return render_template('auth/register.html', admin_slug=get_admin_slug(), ref=ref, referrer=referrer)

            referrer_name = referrer.username if referrer else None
            return render_template('auth/verify_email.html', email=normalized_email, ref=ref, referrer_name=referrer_name)

        elif step == 'verify':
            # Step 2: verify code and create account
            pending = session.get('pending_reg')
            if not pending:
                flash('Session expired. Please register again.', 'error')
                return redirect(url_for('auth.register'))

            entered = request.form.get('code', '').strip()
            if entered != pending['code']:
                flash('Invalid code. Please try again.', 'error')
                return render_template('auth/verify_email.html',
                    email=pending['email'], ref=pending['ref'], referrer_name=None)

            # Create the account
            if (User.query.filter(db.func.lower(User.email) == pending['email']).first()
                    or StorefrontAgent.query.filter(
                        db.func.lower(StorefrontAgent.email) == pending['email']
                    ).first()):
                session.pop('pending_reg', None)
                flash('That email is already registered. Use a different email for BDOZ.', 'error')
                return redirect(url_for('auth.register'))

            ref = pending['ref']
            ref_clean = ref.replace('-', ' ')
            referrer = User.query.filter(db.func.lower(User.username) == ref_clean.lower()).first() if ref else None
            if not referrer and ref:
                referrer = User.query.filter(db.func.lower(User.username) == ref.lower()).first()

            user = User(
                username=pending['username'],
                email=pending['email'],
                role='subagent' if referrer else 'agent',
                is_approved=False,
                parent_id=referrer.id if referrer else None
            )
            user.set_password(pending['password'])
            db.session.add(user)
            db.session.flush()
            db.session.add(Wallet(user_id=user.id, balance=0.00))
            db.session.commit()
            session.pop('pending_reg', None)

            # Notify admin
            try:
                admin_email = os.environ.get('SUPPORT_EMAIL', '') or os.environ.get('MAIL_USERNAME', '')
                if admin_email:
                    _send_via_gmail(
                        to=admin_email,
                        subject=f'New Registration — {user.username}',
                        html=f'''
                        <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                            <h2 style="color:#1e293b">New User Registered</h2>
                            <table style="width:100%;border-collapse:collapse;font-size:14px;margin:16px 0">
                                <tr><td style="padding:6px 0;color:#64748b">Username</td><td style="font-weight:600">{user.username}</td></tr>
                                <tr><td style="padding:6px 0;color:#64748b">Email</td><td>{user.email}</td></tr>
                                <tr><td style="padding:6px 0;color:#64748b">Role</td><td style="text-transform:capitalize">{user.role}</td></tr>
                                <tr><td style="padding:6px 0;color:#64748b">Referred by</td><td>{referrer.username if referrer else '—'}</td></tr>
                            </table>
                            <p style="color:#64748b;font-size:13px">Log in to the admin dashboard to approve this account.</p>
                        </div>
                        '''
                    )
            except Exception as e:
                print(f'Admin registration email error: {e}')

            if referrer:
                flash(f'✅ Email verified! Account created under {referrer.username}. Awaiting admin approval.', 'completed')
            else:
                flash('✅ Email verified! Account created. Awaiting admin approval.', 'completed')
            return redirect(url_for('auth.login'))

    return render_template('auth/register.html', admin_slug=get_admin_slug(), ref=ref, referrer=referrer)

@auth_bp.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('auth.login'))


# ── 2FA via email OTP ─────────────────────────────────────────────────────────
@auth_bp.route('/verify-otp', methods=['GET', 'POST'])
def verify_otp():
    user_id = session.get('otp_user_id')
    if not user_id:
        return redirect(url_for('auth.login'))
    user = User.query.get(user_id)
    if not user:
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        code = request.form.get('code', '').strip()
        from app.models import OTPCode
        otp = OTPCode.query.filter_by(user_id=user.id, code=code, used=False)\
            .filter(OTPCode.expires_at > datetime.utcnow()).first()
        if otp:
            otp.used = True
            db.session.commit()
            session.pop('otp_user_id', None)
            login_user(user)
            return redirect(url_for('dashboard.index'))
        else:
            flash('Invalid or expired code. Try again.', 'error')

    return render_template('auth/verify_otp.html')


def _send_otp(user):
    import random
    from app.models import OTPCode
    code = f'{random.randint(100000, 999999)}'
    expires = datetime.utcnow() + timedelta(minutes=10)
    db.session.add(OTPCode(user_id=user.id, code=code, expires_at=expires))
    db.session.commit()
    try:
        _send_via_gmail(
            to=user.email,
            subject='Your Login Code — Best Data Offer Zone',
            html=f'''
            <div style="font-family:sans-serif;max-width:400px;margin:auto;padding:24px">
                <h2 style="color:#1e293b">Your Login Code</h2>
                <p style="color:#64748b">Use this code to complete your login. It expires in 10 minutes.</p>
                <div style="font-size:36px;font-weight:900;letter-spacing:8px;color:#2563eb;
                            background:#eff6ff;border-radius:12px;padding:16px;text-align:center;margin:16px 0">
                    {code}
                </div>
                <p style="color:#94a3b8;font-size:12px">If you didn\'t request this, ignore this email.</p>
            </div>
            '''
        )
        return True
    except Exception as e:
        OTPCode.query.filter_by(user_id=user.id, code=code, used=False).update(
            {'used': True}
        )
        db.session.commit()
        current_app.logger.exception('Could not send login verification code')
        return False


@auth_bp.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        original_email = request.form.get('email', '').strip()
        normalized_email = normalize_email(original_email)
        user = User.query.filter_by(email=normalized_email).first()
        if user:
            token = get_serializer().dumps(normalized_email, salt='password-reset')
            reset_url = url_for('auth.reset_password', token=token, _external=True)
            try:
                _send_via_gmail(
                    to=normalized_email,
                    subject='Reset Your Password - Best Data Offer Zone',
                    html=f'''
                    <div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
                        <h2 style="color:#1e293b">Password Reset</h2>
                        <p style="color:#64748b">Click the button below to reset your password. This link expires in 30 minutes.</p>
                        <a href="{reset_url}" style="display:inline-block;background:#2563eb;color:white;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:bold;margin:16px 0">
                            Reset Password
                        </a>
                        <p style="color:#94a3b8;font-size:12px">If you didn\'t request this, ignore this email.</p>
                    </div>
                    '''
                )
            except Exception as e:
                flash(f'Could not send email: {e}', 'error')
                return render_template('auth/forgot_password.html')
        # Always show success to prevent email enumeration
        flash('If that email exists, a reset link has been sent.', 'completed')
        return redirect(url_for('auth.login'))
    return render_template('auth/forgot_password.html')


@auth_bp.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    try:
        email = get_serializer().loads(token, salt='password-reset', max_age=1800)
    except (SignatureExpired, BadSignature):
        flash('Reset link is invalid or has expired.', 'error')
        return redirect(url_for('auth.forgot_password'))

    user = User.query.filter_by(email=email).first_or_404()

    if request.method == 'POST':
        password = request.form.get('password', '')
        confirm  = request.form.get('confirm', '')
        if len(password) < 6:
            flash('Password must be at least 6 characters', 'error')
        elif password != confirm:
            flash('Passwords do not match', 'error')
        else:
            user.set_password(password)
            db.session.commit()
            flash('Password updated! Please log in.', 'completed')
            return redirect(url_for('auth.login'))

    return render_template('auth/reset_password.html', token=token)