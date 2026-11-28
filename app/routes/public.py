from flask import Blueprint, render_template, request, jsonify
from datetime import datetime

public_bp = Blueprint('public', __name__)


@public_bp.route('/landing')
def landing():
    return render_template('public/landing.html', now=datetime.utcnow())


@public_bp.route('/terms')
def terms():
    return render_template('public/terms.html')


@public_bp.route('/privacy')
def privacy():
    return render_template('public/privacy.html')


@public_bp.route('/api/lookup-phone', methods=['GET', 'POST'])
def lookup_phone():
    if request.method == 'GET':
        phone = str(request.args.get('phone') or '').strip()
        network = str(request.args.get('network') or '').strip()
    else:
        data = request.get_json(silent=True) or {}
        phone = str(data.get('phone') or data.get('phoneNumber') or '').strip()
        network = str(data.get('network') or '').strip()

    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()

    if request.args.get('ping') == '1' or (request.method == 'GET' and not phone):
        import os
        info = {
            "ok": True,
            "has_secret": bool(os.environ.get("PAYSTACK_SECRET_KEY", "").strip()),
            "phone_lookup": False,
        }
        try:
            from app.services import phone_lookup as _pl
            info["phone_lookup"] = True
            info["module"] = getattr(_pl, "__file__", "")
        except Exception as e:
            info["import_error"] = type(e).__name__ + ": " + str(e)
        return jsonify(info)

    try:
        from app.services.phone_lookup import lookup_name
        result = lookup_name(phone, network, ip=ip)
        if "message" not in result:
            result = dict(result)
            result["message"] = "ok" if result.get("success") else "not_resolved"
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": type(e).__name__ + ": " + str(e)})