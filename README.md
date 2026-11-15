# Malkia Konnect Smart Attendance Management System

Django 5 + MySQL + Bootstrap 5 + Chart.js. QR-code clock in/out, role-based dashboards, reports (PDF/Excel), audit logs, backups, installable as a PWA.

> **Read first:** this code was written in a sandbox without internet access, so Django could not be installed or executed there.
> It was checked statically (Python compile, template tag balance, URL-name and template cross-references) but **not run**.
> A test suite (`attendance/tests.py`, ~35 tests) is included. **Run it before anything else** (step 4). If a test fails, send me the traceback and I'll fix it.
> For the same reason, migrations are generated on your machine by `makemigrations` (step 3) so they match the models exactly.

## 1. How attendance works

| Who | How they clock in/out |
|---|---|
| **Everyone, including directors and managers** | Open the app on their phone, tap **Clock in / out**, scan the **office QR poster** (Administration > Office locations > QR poster). The server records the logged-in user, time and GPS. |
| **Anyone, via reception** | A Super Admin/HR user opens **Reception kiosk** on a tablet; staff show their **personal badge QR** (Employees > profile > Print badge). A USB barcode scanner also works. |

Rules (Administration > Work shifts / Settings): late after shift start + grace; early departure before shift end - tolerance; a second scan within 5 minutes is rejected; after clock-out, further scans for the day are rejected; holidays and non-working days never count as late/absent; with *Require location* on, scans without GPS or outside the office radius are refused.

**No signal?** On a phone, scanning the office QR still works. The scan (QR text, GPS fix and the phone's time) is saved on the phone, the screen says **"Saved on this phone, not confirmed yet"**, and it is sent automatically when the phone is back online (any page of the app triggers it). The server then applies the normal rules using the time the scan was *captured*, records it as *Self scan (saved offline, synced later)*, and notifies the employee if it is refused. Conditions:

* The phone must have signed in once while online (this also lets the scanner page open with no signal), and must have opened the app at least twice so the offline scanner is installed.
* A saved scan older than `OFFLINE_SCAN_MAX_AGE_HOURS` (default 24) or timestamped in the future is refused; HR can add the record manually (Records > Add / correct).
* The phone's clock is not trusted blindly: its offset from the server's clock, measured when the scan is sent, is applied to every saved time. The raw time, corrected time and offset are kept in *Offline scans* in the Django admin, and in the audit log.
* Badge scanning at the reception kiosk is not queued; it needs a connection.
* After changing any file under `static/`, increase `SW_VERSION` in `attendance/pwa.py`, otherwise phones keep the old cached copy.

## 2. Requirements

Python 3.10+, MySQL 8 / MariaDB 10.6+, and the build libraries for `mysqlclient`
(Ubuntu: `sudo apt install python3-venv python3-dev default-libmysqlclient-dev build-essential pkg-config mysql-server`).
Camera scanning and GPS work only over **HTTPS** (or `localhost`).

## 3. Install

```bash
# MySQL
sudo mysql -e "CREATE DATABASE malkia_konnect CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'malkia'@'localhost' IDENTIFIED BY 'a-strong-password';
GRANT ALL ON malkia_konnect.* TO 'malkia'@'localhost'; FLUSH PRIVILEGES;"

./install.sh          # 1st run: creates .venv and .env, then stops
nano .env             # set DB_PASSWORD etc.
./install.sh          # 2nd run: makemigrations, migrate, default data, admin user, collectstatic
python manage.py runserver
```
Manual equivalent (also for Windows: `py -m venv .venv`, `.venv\Scripts\activate`):
```bash
pip install -r requirements.txt
copy .env.example .env     # (cp on Linux) and edit
python manage.py makemigrations accounts attendance
python manage.py migrate
python manage.py setup_malkia --admin-username admin     # departments, positions, shift, Super Admin
python manage.py runserver
```
Quick trial without MySQL: set `DB_ENGINE=sqlite` in `.env`. Demo users and 30 days of sample data: `python manage.py seed_demo --yes` (password `Malkia@2026!`, **never in production**).

**Testing on a phone during development:** the camera needs HTTPS. Use a tunnel (`ngrok http 8000`, then add its hostname to `DJANGO_ALLOWED_HOSTS` and its `https://` origin to `DJANGO_CSRF_TRUSTED_ORIGINS`).

## 4. Test

```bash
DB_ENGINE=sqlite DJANGO_DEBUG=1 python manage.py test -v 2
```
Covers: on-time/late/early logic, duplicate-scan blocking, location rules, tamper detection, QR API (self + kiosk), role scopes and 403s, registration rules, forced password change, login lockout, append-only audit log, corrections, dashboard counts, all six reports, PDF/Excel export, absence marking and summary commands.

## 5. First steps after login

1. Sign in as the Super Admin, change nothing yet, open **Administration > Office locations > Add location** (latitude/longitude from Google Maps), print the **QR poster**, put it at the entrance.
2. **Work shifts**: set real hours/grace. **Holidays**: add public holidays. **Settings**: turn on *Require location* once GPS works for your staff.
3. **Departments**: the 9 required ones are pre-created; add more any time.
4. **Employees > Register employee**: choose role, department, position, supervisor. A one-time temporary password is shown; the employee must change it at first login. Set each department's head under Departments.

## 6. Roles

| | Super Admin | Director | HR Manager | Dept Manager | Supervisor | Employee |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| Clock in/out, own history | yes | yes | yes | yes | yes | yes |
| Dashboard / records / reports | all | all | all | own department | own team | own only |
| Register & edit employees | all roles | no | up to Dept Manager | no | no | no |
| Correct attendance (reason required) | yes | no | yes | no | no | no |
| Shifts, holidays, locations, kiosk | yes | no | yes | no | no | no |
| Settings, backups | yes | no | no | no | no | no |
| Audit log (read-only) | yes | yes | no | no | no | no |

## 7. Notifications and scheduled jobs

In-app notifications (bell in the sidebar; email too if `EMAIL_HOST` is set): attendance confirmation, late alerts to supervisor/department managers/HR, absence notices, daily summaries. Absences and summaries need cron (see `deploy/crontab.txt`):

```
30 12 * * 1-5  python manage.py mark_absences
15 17 * * 1-5  python manage.py send_daily_summary
10 1  * * *    python manage.py backup_db
```

## 8. Backup and recovery

`python manage.py backup_db` writes `var/backups/mk-backup-*.sql.gz` (mysqldump; falls back to a JSON dump) and keeps the newest `BACKUP_KEEP`. Super Admins can also create/download backups in the app. Restore (destructive):
`python manage.py restore_db var/backups/<file> --yes`. Copy backups off the server regularly.

## 9. Production deployment (Ubuntu + nginx + gunicorn)

1. Copy the project to `/opt/malkia_konnect`, create user `malkia`, run `./install.sh`. In `.env`: `DJANGO_DEBUG=0`, a long `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS=attendance.yourdomain`, `DJANGO_CSRF_TRUSTED_ORIGINS=https://attendance.yourdomain`, `TRUST_PROXY_HEADERS=1`.
2. `sudo cp deploy/gunicorn.service /etc/systemd/system/ && sudo systemctl enable --now gunicorn` (rename unit as you like).
3. `sudo cp deploy/nginx.conf /etc/nginx/sites-available/malkia`, edit `server_name`, enable it, then `sudo certbot --nginx -d attendance.yourdomain` for HTTPS (required for camera/GPS and the PWA).
4. `crontab -e` as `malkia` with `deploy/crontab.txt`.
5. Install on phones: open the site, then *Add to Home Screen* (Android Chrome / iOS Safari).

## 10. Security design

Passwords hashed with PBKDF2-SHA256, validated for strength; temporary passwords must be changed; 5 failed logins lock a username+IP for 15 minutes; server-side role checks on every view and API; CSRF everywhere; HTTPS-only cookies/HSTS when `DEBUG=0`. Attendance records are signed with an HMAC (`ATTENDANCE_INTEGRITY_KEY`, defaults to the secret key - don't rotate it carelessly), so edits made directly in the database show a **Tampered?** warning. The Django admin cannot add, change or delete attendance records or audit entries; HR corrections require a reason and keep before/after values; employees are never deleted (set status to Terminated). Anyone holding a badge QR can clock in as that person at the kiosk, so use *Replace QR code* if a badge is lost.

## 11. Limitations to know about

* Shifts cannot cross midnight. Leave is recorded via manual records or the *On leave* employee status; there is no leave-request workflow.
* Offline clock-in trusts the phone's clock only up to the checks above: someone who sets the clock back, scans, and puts the clock right again before the scan is sent cannot be detected. A rotating, server-signed QR code would close that gap. Kiosk (badge) scans need a connection.
* GPS can be spoofed on a rooted phone; the office-QR + radius check raises the bar but is not forensic proof.
* Bootstrap, Chart.js and fonts load from CDNs (jsQR is bundled in `static/vendor/`). For air-gapped sites, download the rest into `static/vendor/` and change the links in `templates/base.html` and `templates/attendance/scan_shell.html`.
* Run behind one MySQL database; for several servers move `CACHES` to Redis so login lockout is shared.
