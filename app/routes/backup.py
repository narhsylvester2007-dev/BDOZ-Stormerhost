"""Admin-only access to private database backups."""
import logging

from flask import Blueprint, abort, render_template, send_file
from flask_login import current_user, login_required

from app.services.db_backup import list_backups, open_backup

backup_bp = Blueprint('backup', __name__, url_prefix='/admin/backups')
logger = logging.getLogger(__name__)


@backup_bp.before_request
@login_required
def check_admin():
    if current_user.role != 'admin':
        abort(403)


@backup_bp.after_request
def prevent_cache(response):
    response.headers['Cache-Control'] = 'no-store, private'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@backup_bp.route('/')
def list_backups_view():
    try:
        backups = list_backups()
    except (OSError, ValueError):
        logger.exception('Could not list database backups.')
        return render_template('dashboard/admin_backups.html', backups=[], error='Could not access backup storage. Check server configuration and logs.'), 503
    return render_template('dashboard/admin_backups.html', backups=backups, error=None)


@backup_bp.route('/download/<filename>')
def download_backup(filename):
    try:
        backup = open_backup(filename)
    except FileNotFoundError:
        abort(404)
    except (OSError, ValueError):
        logger.exception('Could not open database backup.')
        abort(503)
    response = send_file(backup, mimetype='application/gzip', as_attachment=True,
                         download_name=filename, conditional=False, max_age=0)
    response.call_on_close(backup.close)
    return response
