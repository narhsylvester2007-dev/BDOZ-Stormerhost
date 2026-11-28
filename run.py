from app import create_app
import threading
import time
import os

app = create_app()

def _background_poll():
    """
    Poll ElsBee every 90 seconds for pending/processing orders.
    DISABLED in web process - moved to Cron Job via poll_orders.py
    so it doesn't slow down visitors. Kept here for reference only.
    """
    # Wait for app to fully start before first poll
    time.sleep(30)
    while True:
        try:
            with app.app_context():
                from app.models import Transaction
                from app.services.provider import get_order_status as provider_get_status
                from app.routes.webhook import _apply_status_update

                pending = Transaction.query.filter(
                    Transaction.status.in_(['pending', 'processing', 'on_hold']),
                    Transaction.network != 'TOPUP'
                ).all()

                if pending:
                    print(f'[poll] Checking {len(pending)} pending/processing/on-hold orders...')
                    updated = 0
                    for tx in pending:
                        try:
                            ref = tx.datawax_order or tx.reference
                            provider = tx.provider or 'elsbee'
                            result = provider_get_status(ref, provider)
                            if result.get('status') != 'success':
                                continue
                            raw = (result.get('data') or {}).get('status', '')
                            if _apply_status_update(tx, raw):
                                updated += 1
                        except Exception as e:
                            print(f'[poll] Error for {tx.reference}: {e}')
                    if updated:
                        print(f'[poll] Updated {updated} orders')
        except Exception as e:
            print(f'[poll] Background poll error: {e}')

        time.sleep(90)  # poll every 90 seconds

# Start background polling thread (only once, not in debug reloader child process)
# DISABLED - moved to Cron Job so web stays fast
# if os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
#     _poll_thread = threading.Thread(target=_background_poll, daemon=True)
#     _poll_thread.start()
#     print('[poll] Background order polling thread started')

if __name__ == '__main__':
    app.run(debug=True)