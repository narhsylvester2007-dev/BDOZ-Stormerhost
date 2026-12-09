# Deploy Best Data Offer Zone on StormerHost (cPanel)

StormerHost uses **cPanel + Setup Python App** (Phusion Passenger).  
Your original app used PostgreSQL; StormerHost shared hosting provides **MySQL**.  
A MySQL dump is already prepared (`bdoz_mysql_dump.sql`).

---

## 1. Prepare your domain / subdomain

1. Log in to **cPanel**.
2. Go to **Domains** → create an **Addon Domain** or **Subdomain**  
   (e.g. `bestdataofferzone.shop` or `app.yourdomain.com`).
3. Note the **document root** (usually `public_html` or `public_html/subdomain`).

---

## 2. Create a MySQL database

1. cPanel → **MySQL® Databases**.
2. Create a new database, e.g. `username_bdoz`.
3. Create a MySQL user and give it **ALL PRIVILEGES** on that database.
4. Note the full names:
   - Database: `username_bdoz`
   - User: `username_bdozuser`
   - Password: (the one you set)
   - Host: `localhost`

5. Open **phpMyAdmin** → select the database → **Import** → upload `bdoz_mysql_dump.sql` → Go.

---

## 3. Create the Python application

1. cPanel → **Software** → **Setup Python App**.
2. Click **Create Application**.
3. Fill in:
   - **Python version**: 3.11 or 3.10 (recommended)
   - **Application root**: `bdoz` (or any folder name; this is **outside** public_html is fine, e.g. `bdoz`)
   - **Application URL**: select your domain/subdomain
   - **Application startup file**: `passenger_wsgi.py`
   - **Application entry point**: `application`
4. Click **Create**.

cPanel will create a virtualenv and show you the activation command (copy it).
   It will also generate the Passenger `.htaccess` file for the domain document
   root. Keep that generated file on the server; do not add its host paths or
   environment variables to the project repository.

---

## 4. Upload the project files

1. Open **File Manager**.
2. Go to the **Application root** folder you chose (e.g. `/home/username/bdoz`).
3. Upload the project ZIP (or upload files via FTP/SFTP).
4. Extract so that these are **directly** in the app root:
   ```
   passenger_wsgi.py
   run.py
   requirements.txt   (or requirements-stormerhost.txt)
   app/
   templates/
   static/
   .env
   ```
5. **Do not** put the whole nested folder `Best-Data-Offer-Zone-1-...` as an extra level — the files must sit in the application root.

---

## 5. Create the `.env` file

Copy `.env.example` to a new file named `.env` in the application root, then
replace the placeholders (at minimum, the database values from step 2):

```env
SECRET_KEY=change-this-to-a-long-random-string
DATABASE_URL=mysql+pymysql://username_bdozuser:YOUR_DB_PASSWORD@localhost/username_bdoz

# Copy only the remaining provider keys that your deployment uses
AI_CHAT_TIMEOUT_HOURS=4
AI_PROVIDER=groq
```

Important:
- Use the `mysql+pymysql://` scheme (not `postgresql://`).
- Never commit the real `.env` to a public repo.

### Enable AI fallback

For Groq-generated answers when the local assistant cannot answer, configure
`AI_PROVIDER=groq`, `GROQ_API_KEY`, `GROQ_MODEL`, and
`GROQ_BASE_URL=https://api.groq.com/openai/v1` in the server's existing
`.env`. Choose a Groq model available to your API key.

Alternatively, configure `AI_PROVIDER=google`, `GOOGLE_API_KEY`, and
`GOOGLE_MODEL` for Gemini. Set `GOOGLE_BASE_URL` to
`https://generativelanguage.googleapis.com/v1beta/openai` if needed. Use a
Gemini model available to your API key. Alternatively, the same endpoint can
be configured as `OPENAI_BASE_URL` with `AI_PROVIDER=openai`, `OPENAI_API_KEY`,
and `OPENAI_MODEL`. Restart the app after changes. Never send or commit API
keys.

Use only one `AI_PROVIDER` setting. A local-only response means the
running application has not enabled a supported fallback. Check the deployed
files and effective provider settings, then restart the app.

Account lookups and chat history are not sent. Groq may receive eligible
general questions along with a matching built-in guide. For privacy-filtered
questions, only the built-in guide may be sent for rewriting. Google receives
only the guide when rewriting it. Administrator-added guides stay local.
The privacy filter cannot detect every sensitive message, so users must not
enter sensitive information into questions sent to the provider.

### Storefront audit Unicode repair

The application uses `utf8mb4` for PyMySQL connections and creates the
`storefront_audit_events.details` column with `utf8mb4` for new tables.
Existing databases must be upgraded separately. Back up the database, deploy
`app/__init__.py`, `app/models.py`, `app/routes/dashboard.py`, and
`templates/dashboard/order_retry_migration.html`, then restart the app. Open
`/admin/repair-order-retry-columns`, authenticate as an active administrator,
confirm the backup, and select **Repair storefront audit text encoding**.
The page checks the column definition before changing it and verifies its
encoding after the change. The database user needs `ALTER` permission.

Alternatively, in phpMyAdmin select the BDOZ database and inspect the column:

```sql
SHOW FULL COLUMNS FROM storefront_audit_events LIKE 'details';
```

If it is the standard nullable `VARCHAR(500)` column, run:

```sql
ALTER TABLE storefront_audit_events
  MODIFY COLUMN details VARCHAR(500)
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NULL;
```

This alters only that column, not the whole database. The operation may lock
the table while it runs; verify the result and retry saving the price. If the
column definition is different, ask the host to preserve its attributes while
converting it. Other existing text columns are not automatically converted.
MySQL DDL may commit independently, so check the status again after any error.

---

## 6. Install dependencies

1. Go back to **Setup Python App** → find your app → click the **Edit** (pencil) icon.
2. In the configuration page click **Run Pip Install** and point it to `requirements-stormerhost.txt`  
   **OR** open Terminal / SSH and run:

```bash
source ~/virtualenv/bdoz/3.11/bin/activate   # use the path cPanel showed you
cd ~/bdoz
pip install -r requirements-stormerhost.txt
```

---

## 7. Fix passenger_wsgi.py (if needed)

Open `passenger_wsgi.py` and make sure it looks like this:

```python
import sys
import os

app_root = os.path.dirname(os.path.abspath(__file__))
if app_root not in sys.path:
    sys.path.insert(0, app_root)

from dotenv import load_dotenv
load_dotenv(os.path.join(app_root, '.env'), override=False)

from run import app as application
```

(The `run.py` already exposes `app = create_app()`.)

---

## 8. Restart the application

In **Setup Python App** click **Restart**.

You can also force a restart with:

```bash
mkdir -p ~/bdoz/tmp
touch ~/bdoz/tmp/restart.txt
```

### Enable assistant feedback and 30-day cleanup

Back up the database and deploy the updated files before creating the feedback
table. In cPanel Terminal, use the app root and virtualenv paths shown in Setup
Python App (the paths below are examples):

```bash
cd /home/CPANEL_USER/bdoz
/home/CPANEL_USER/virtualenv/bdoz/3.11/bin/python -m flask --app run migrate-ai-feedback
```

If Terminal is unavailable, select the existing BDOZ database in phpMyAdmin and
run this instead:

```sql
CREATE TABLE IF NOT EXISTS assistant_feedback (
  id INTEGER NOT NULL AUTO_INCREMENT,
  token_hash VARCHAR(64) NOT NULL,
  rating VARCHAR(10) NOT NULL,
  unanswered BOOLEAN NOT NULL DEFAULT FALSE,
  question TEXT NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_assistant_feedback_token (token_hash),
  KEY ix_assistant_feedback_created_at (created_at)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

In cPanel **Cron Jobs**, add a job every five minutes using the actual app root
and virtualenv paths:

```bash
cd /home/CPANEL_USER/bdoz && /home/CPANEL_USER/virtualenv/bdoz/3.11/bin/python -m flask --app run cleanup-ai-feedback
```

The app's `.env` must be available to the cron process and contain the database
configuration. Check cron output for errors. The job deletes feedback at the
first run after it reaches 30 days; without it, old records can remain until a
feedback submission or an administrator visits AI Knowledge. Restart the app
after deployment. Feedback fails visibly if the table has not been created.

---

## 9. Point the domain document root (if required)

Some cPanel setups put the Python app root separate from the web root.  
If the site does not load:

- Either set the **Application URL** to the domain root, **or**
- Put a simple `.htaccess` in `public_html` that proxies to the Passenger app (cPanel usually handles this automatically when you select the domain in Setup Python App).

---

## 10. Post-deploy checklist

### Database backups

Backups require `mysqldump` in cron's PATH, a MySQL account with the privileges
needed for tables, triggers, routines and events, and sufficient disk space for
an uncompressed dump plus a compressed backup. The job supports plain
`mysql://` and `mysql+pymysql://` DATABASE_URL values (without query options).
It uses a consistent transaction for transactional tables; other table engines
are not guaranteed to be consistent while writes occur.

Set `DB_BACKUP_DIR=/home2/bestdata/bdoz-private-backups` in the private `.env`,
adjusting the home directory to your account. It must be an absolute dedicated
folder outside the application and `public_html`, not a symlink into either.
Keep this folder private and outside every web-served directory. The job creates
it with owner-only permissions, uses temporary private files, and retains
completed backups for 30 days. Failures are reported and do not prune older
backups. Stale temporary files left by a forcibly killed process should be
removed securely after confirming no backup is running.

Create a separate cPanel cron job for every two hours (`0 */2 * * *`) with:

```
/home2/bestdata/virtualenv/bdoz/3.12/bin/python -u /home2/bestdata/bdoz/backup_database.py
```

Adjust paths if needed and configure cron email to receive errors. Test one
manual run from Terminal or temporarily run the cron once, then check
**Admin → Database Backups** and download a copy. Creating files alone does not
prove recovery works: restore a downloaded gzip backup into a **separate empty
test database**, for example with `gzip -dc backup_FILE.sql.gz | mysql -u TEST_USER -p TEST_DATABASE`,
and check expected tables and records. Never test restoration against the live
database. Run this periodically and keep an encrypted off-host copy; same-host
backups do not protect against account or host loss. Do not expose `.env`,
backup files, or credentials through the web.

### StormerHost email with Brevo fallback

The default `MAIL_TRANSPORT=https` keeps the existing Brevo/Resend behavior.
To use the StormerHost mailbox as the primary sender, deploy the updated mailer
and authentication route, then set the following in the server's private `.env`:

```env
MAIL_TRANSPORT=smtp
MAIL_SERVER=mail.bestdataofferzone.shop
MAIL_PORT=465
MAIL_USERNAME=noreply@bestdataofferzone.shop
MAIL_PASSWORD=YOUR_MAILBOX_PASSWORD
MAIL_SENDER_NAME=Best Data Offer Zone
BREVO_API_KEY=YOUR_EXISTING_BREVO_API_KEY
```

Keep the actual password and API key private. Ensure `MAIL_DEFAULT_SENDER`, if
set, matches the mailbox and a verified Brevo sender. Restart the Python app,
then test registration/login emails and other notifications with a real recipient.
The host must allow the Python app to connect to its SMTP server; confirm this
with StormerHost if connections fail. SMTP uses implicit TLS with certificate
verification. On connection, authentication, or explicit rejection failures the
app logs the problem and tries Brevo, then configured Resend. If acceptance is
uncertain or only some recipients were accepted, it reports an error instead of
automatically falling back; check delivery before retrying to avoid duplicates.
Queued email retries must likewise be reviewed when delivery is uncertain.
Keep both StormerHost and Brevo domain authentication valid (SPF, DKIM, DMARC);
using either sender does not guarantee inbox delivery. To revert, set
`MAIL_TRANSPORT=https` and restart.

- [ ] Visit `https://yourdomain.com` — landing page loads
- [ ] Visit `/login` — login form works
- [ ] Admin login works (use credentials from the imported database)
- [ ] Test a small Paystack payment in live mode (or switch keys to test first)
- [ ] Check that SMS / webhook endpoints are reachable
- [ ] Set up a **Cron Job** (optional but recommended) if background polling is unreliable on shared hosting:

  ```
  */2 * * * * curl -s "https://yourdomain.com/webhook/poll?secret=YOUR_POLL_SECRET" >/dev/null 2>&1
  ```
  Set `POLL_SECRET` in `.env` to a long random value and use the same value in
  the cron URL. The endpoint rejects requests when it is missing.

---

## Common issues

| Problem | Fix |
|---------|-----|
| 500 error / Passenger error | Check `~/logs/` or the Passenger log shown in Setup Python App |
| `ModuleNotFoundError` | Activate venv and `pip install -r requirements-stormerhost.txt` again |
| Database connection refused | Confirm `DATABASE_URL` uses `mysql+pymysql://` and correct credentials |
| Static files 404 | Ensure `static/` folder is next to `run.py` and Flask can find it |
| Background poll stops | Shared hosting may kill long-lived threads; use a cron job as fallback |

---

## Security notes

- Change `SECRET_KEY` to a long random value.
- Keep `.env` outside any public web directory if possible.
- Do not commit `.env` or a cPanel-generated `.htaccess` containing credentials.
- Rotate any API keys that were previously exposed.
- Enable SSL (Let’s Encrypt) from cPanel → SSL/TLS.

---

## Files you need to upload

- Entire project (without the `android/` folder is fine for web)
- `passenger_wsgi.py` (included)
- `requirements-stormerhost.txt` (MySQL-ready)
- Your real `.env`
- `bdoz_mysql_dump.sql` (import via phpMyAdmin)

Good luck!
