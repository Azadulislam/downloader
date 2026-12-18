# Deployment Guide — Django YouTube Downloader

This project was built as a **single-user, local Windows app** (`DEBUG=True`,
`ALLOWED_HOSTS=["127.0.0.1","localhost"]`, `SECRET_KEY` hard-coded). It is
perfectly runnable on a server, but read the two sections below first — they
change how you must deploy it.

---

## 0. Read this before deploying

### 0.1 Architecture constraint — run exactly ONE application process

Downloads run in an **in-process background thread pool**, and task state
(`DownloadManager._tasks`, the queue, cancellation events) lives **in memory**
([download_manager.py](downloads/services/download_manager.py)). There is no
Redis/Celery by design.

Consequences:

* The app **must run as a single process**. If you start 2+ worker processes
  (e.g. `gunicorn --workers 4`, or cPanel with multiple app instances), a status
  poll can hit a process that never saw the task → `404 Unknown task`, and
  cancellation silently fails.
* Use **1 process with threads** (`--workers 1 --threads 8`), never
  `--workers N`.
* On restart, any task left `queued`/`downloading` is auto-recovered as
  `failed` (see `recover_interrupted()`); the user simply retries it.

### 0.2 Legality, abuse and IP blocking

* Downloading YouTube content generally violates YouTube's Terms of Service.
  Hosting a **public** downloader is an invitation to abuse: your server's IP
  will be throttled/bot-checked/banned and you are responsible for what is
  downloaded. **Keep the app private** (see §2.4) — this is a personal tool.
* YouTube frequently blocks **datacenter IPs** ("Sign in to confirm you're not a
  bot"). This is much worse on cheap VPS/shared hosts than on a home
  connection. Keep `yt-dlp` current and expect to need cookies eventually.

### 0.3 Features that only work on a desktop

* **"Open file" / "Open folder"** use `os.startfile()` (Windows) or `xdg-open`
  ([history/views.py](history/views.py)). On a headless Linux server these do
  nothing.
* There is **no HTTP route that serves a downloaded file back to the browser**.
  Files land in `media/downloads` on the server. To retrieve them you must add
  a download view, or use SFTP/`scp`. Plan for this.
* The app has **no login** (Django auth is installed but no view requires it).
  Anyone who reaches the URL can download. Add authentication before exposing
  it (§2.4).

### 0.4 Server software requirements

| Requirement | Why | Notes |
|---|---|---|
| **Python 3.12+** | Django 6.1 requires it (dev used 3.14.3) | Many shared hosts only offer ≤3.11 → **blocker** |
| **FFmpeg** | merging video-only + audio | Not optional for 1080p/best presets |
| **A JS runtime** (deno or node) | yt-dlp "ejs" JavaScript challenges | Detected automatically by the app |
| Writable dirs | `logs/`, `media/downloads/`, and the folder holding `db.sqlite3` | Needs room for `-wal`/`-shm` files too |
| Disk space | video files | SQLite itself stays tiny |

Verify on the server after install:

```bash
python --version          # must be 3.12+
ffmpeg -version           # must print a version
deno --version || node --version
```

The in-app **Settings → environment** panel reports FFmpeg / JS runtime status.

---

## 1. Prepare the project (both targets)

### 1.1 Add `requirements.txt`

Already added at the project root. Install with:

```bash
pip install -r requirements.txt
```

### 1.2 Make settings environment-driven

Keep the local Windows workflow working while allowing a server override.
Edit [config/settings.py](config/settings.py) to read these from the
environment (defaults preserve current local behaviour):

```python
import os

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY", "django-insecure-local-only-do-not-deploy-9f3c1b7a2e"
)
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get(
        "DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost,[::1]"
    ).split(",")
    if h.strip()
]

CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if o.strip()
]
```

Generate a real key once:

```bash
python -c "from django.core.management.utils import get_random_secret_key as k; print(k())"
```

### 1.3 Serve static files

`STATIC_ROOT` is already `BASE_DIR/staticfiles`. After every deploy run:

```bash
python manage.py collectstatic --noinput
```

Serve `staticfiles/` with the web server (nginx alias shown below). If you
cannot configure nginx, add WhiteNoise (`pip install whitenoise`, insert
`whitenoise.middleware.WhiteNoiseMiddleware` right after
`SecurityMiddleware`).

### 1.4 Apply migrations and create the settings row

```bash
python manage.py migrate
python manage.py check --deploy   # review the warnings, fix SECRET_KEY/DEBUG/HSTS
```

The `Setting` row is created automatically on first use.

---

## 2. Option A — VPS (Ubuntu 22.04/24.04 + nginx + gunicorn) ✅ recommended

This is the reliable path: full control over FFmpeg, the JS runtime, and the
single-process requirement.

### 2.1 System packages

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip ffmpeg nginx git curl unzip
# Optional JS runtime for yt-dlp (either one):
curl -fsSL https://deno.land/install.sh | sh
# or: sudo apt install -y nodejs
```

### 2.2 Application user, code and virtualenv

```bash
sudo useradd --system --create-home --home-dir /opt/ytdownloader --shell /usr/sbin/nologin ytdl
sudo -u ytdl git clone <your-repo> /opt/ytdownloader   # or scp/rsync the project
cd /opt/ytdownloader
sudo -u ytdl python3 -m venv .venv
sudo -u ytdl .venv/bin/pip install --upgrade pip
sudo -u ytdl .venv/bin/pip install -r requirements.txt
sudo -u ytdl .venv/bin/pip install gunicorn
```

### 2.3 Environment file

Create `/etc/ytdownloader.env` (root-owned, `chmod 600`):

```ini
DJANGO_SECRET_KEY=<paste-generated-key>
DJANGO_DEBUG=0
DJANGO_ALLOWED_HOSTS=dl.example.com
DJANGO_CSRF_TRUSTED_ORIGINS=https://dl.example.com
```

### 2.4 Put authentication in front (do not skip)

The app has no login. Simplest secure option is HTTP basic auth at nginx:

```bash
sudo apt install -y apache2-utils
sudo htpasswd -c /etc/nginx/.htpasswd yourname
```

### 2.5 Migrate, collect static

```bash
cd /opt/ytdownloader
sudo -u ytdl env $(cat /etc/ytdownloader.env | xargs) .venv/bin/python manage.py migrate
sudo -u ytdl env $(cat /etc/ytdownloader.env | xargs) .venv/bin/python manage.py collectstatic --noinput
```

### 2.6 systemd service (single process — important)

`/etc/systemd/system/ytdownloader.service`:

```ini
[Unit]
Description=YouTube Downloader (gunicorn)
After=network.target

[Service]
User=ytdl
Group=ytdl
WorkingDirectory=/opt/ytdownloader
EnvironmentFile=/etc/ytdownloader.env
ExecStart=/opt/ytdownloader/.venv/bin/gunicorn config.wsgi:application \
    --workers 1 --threads 8 \
    --bind 127.0.0.1:8001 \
    --timeout 120 --graceful-timeout 30
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

`--workers 1` is **mandatory** (§0.1). `--timeout 120` covers the synchronous
metadata call in `/api/analyze/`.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ytdownloader
sudo systemctl status ytdownloader
```

### 2.7 nginx site

`/etc/nginx/sites-available/ytdownloader`:

```nginx
server {
    listen 80;
    server_name dl.example.com;

    auth_basic           "Restricted";
    auth_basic_user_file /etc/nginx/.htpasswd;

    client_max_body_size 10m;

    location /static/ {
        alias /opt/ytdownloader/staticfiles/;
        access_log off;
        expires 7d;
    }

    location / {
        proxy_pass         http://127.0.0.1:8001;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
        proxy_buffering    off;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/ytdownloader /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

### 2.8 HTTPS + firewall

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d dl.example.com
sudo ufw allow OpenSSH && sudo ufw allow 'Nginx Full' && sudo ufw enable
```

Gunicorn listens on `127.0.0.1:8001` only — never expose it directly.

### 2.9 Keep yt-dlp fresh (cron)

YouTube breaks older `yt-dlp` regularly:

```cron
0 4 * * * /opt/ytdownloader/.venv/bin/pip install -U yt-dlp >> /var/log/ytdl-update.log 2>&1
15 4 * * * /bin/systemctl restart ytdownloader
```

### 2.10 Retrieving downloads

Downloads are written under `/opt/ytdownloader/media/downloads`. The web UI
cannot send them to your browser. Either:

* `scp`/SFTP them from the server, or
* add a small authenticated file-serving view (not part of the current app), or
* mount that folder over SMB/NFS/rsync.

Make sure the folder has enough disk:

```bash
sudo -u ytdl mkdir -p /opt/ytdownloader/media/downloads
df -h /opt/ytdownloader
```

---

## 3. Option B — cPanel (Setup Python App / CloudLinux Passenger)

Feasible for light/personal use **only if the host meets the requirements
below**. Expect friction with FFmpeg, the JS runtime, and background processes.

### 3.0 cPanel prerequisites — check these first

* **Python 3.12+ must be selectable** in *Setup Python App*. If the newest
  offered is 3.11 or lower, **Django 6.1 will not run** — you would have to pin
  an older Django, which conflicts with this project. Pick another host.
* **FFmpeg**: almost never available on shared cPanel. Ask support to enable
  it, or compile a static binary into `~/bin` and enter its path in
  **Settings → FFmpeg path** inside the app.
* **Deno/Node**: usually unavailable → yt-dlp may fail on JS challenges. Ask
  support, or upload a static `deno`/`node` binary and place it on `PATH`.
* **Process limits**: CloudLinux LVE entry-process/CPU limits can kill
  long-running downloads. Downloads are single-threaded but long.

If any of these is a hard "no", use a VPS (§2).

### 3.1 Create the application

cPanel → **Setup Python App** → **Create Application**:

| Field | Value |
|---|---|
| Python version | 3.12 or newer |
| Application root | `ytdownloader` |
| Application URL | your domain/subdomain |
| Application startup file | `passenger_wsgi.py` |
| Application Entry point | `application` |

Upload the project into `~/ytdownloader` (File Manager, Git™ Version Control,
or SFTP).

### 3.2 `passenger_wsgi.py` (in `~/ytdownloader`)

```python
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from config.wsgi import application  # noqa: E402
```

### 3.3 Install dependencies

Use the **"Enter to the virtual environment"** command shown at the top of the
Python App page, e.g.:

```bash
source /home/USER/virtualenv/ytdownloader/3.12/bin/activate
cd /home/USER/ytdownloader
pip install --upgrade pip
pip install -r requirements.txt
```

### 3.4 Environment variables

In the Python App page, add:

```
DJANGO_SECRET_KEY = <generated-key>
DJANGO_DEBUG = 0
DJANGO_ALLOWED_HOSTS = yourdomain.com
DJANGO_CSRF_TRUSTED_ORIGINS = https://yourdomain.com
```

(These require the §1.2 settings change.) Then **Restart** the app.

### 3.5 Migrate + collectstatic

From the same activated shell:

```bash
cd /home/USER/ytdownloader
python manage.py migrate
python manage.py collectstatic --noinput
```

### 3.6 Static files on cPanel

Passenger does **not** serve Django static files well. Simplest fix: the app
already writes to `staticfiles/`; map it in `.htaccess` in the app root:

```apache
PassengerAppRoot "/home/USER/ytdownloader"
PassengerBaseURI "/"
PassengerPython "/home/USER/virtualenv/ytdownloader/3.12/bin/python"
PassengerAppType wsgi
PassengerStartupFile passenger_wsgi.py

# Serve collected static without going through Django
Alias /static/ /home/USER/ytdownloader/staticfiles/
<Directory /home/USER/ytdownloader/staticfiles>
    Require all granted
</Directory>
```

(If `Alias` is disallowed on your host, install WhiteNoise instead — §1.3.)

### 3.7 Force a SINGLE app instance

Passenger may spawn several instances. In the app root `.htaccess`:

```apache
PassengerMinInstances 1
PassengerMaxPoolSize 1
PassengerMaxInstancesPerApp 1
```

This is required for the in-memory queue (§0.1). If your host ignores these,
the download queue and status polling will be unreliable — another reason a
VPS is preferable.

### 3.8 Protect it

cPanel → **Directory Privacy** on the app folder (htpasswd), or add:

```apache
AuthType Basic
AuthName "Restricted"
AuthUserFile /home/USER/.htpasswd-app
Require valid-user
```

Enable **AutoSSL** for HTTPS. Then restart the app.

---

## 4. Post-deploy verification

Run these from any machine (replace host):

```bash
curl -I https://dl.example.com/                      # expect 401 (auth) or 200
curl -I https://dl.example.com/static/css/app.css    # expect 200 (static works)
```

In the browser:

1. Open the app → **Settings** → environment panel shows FFmpeg + JS runtime OK.
2. Analyze a video → format list + presets appear.
3. Start a small download → progress bar advances → job appears in **History**.
4. Start a download, click **Cancel** → status becomes `cancelled`.
5. Confirm **only one** app process/instance is running (§0.1).

Automated checks on the server:

```bash
cd /opt/ytdownloader
.venv/bin/python manage.py check
.venv/bin/python manage.py test          # 89 tests should pass
```

---

## 5. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `502 Bad Gateway` | gunicorn/Passenger not running — `systemctl status ytdownloader`, check the env file path |
| CSS/JS missing | forgot `collectstatic`, or wrong static alias/WhiteNoise not installed |
| `Bad Request (400)` on any page | hostname missing from `ALLOWED_HOSTS` |
| `CSRF verification failed` on POSTs | add the `https://domain` to `CSRF_TRUSTED_ORIGINS` |
| Status poll returns `404 Unknown task` | **more than one app process** — set workers/instances to 1 |
| Task stuck `Queued` forever after restart | expected; it is auto-marked `failed` — press **Retry** |
| `FFmpeg is required to merge…` | install FFmpeg or set the path in **Settings** |
| "Sign in to confirm you're not a bot" | datacenter IP blocked — update `yt-dlp`; consider cookies |
| `database is locked` | keep SQLite on local disk (not NFS), single process, ensure `-wal`/`-shm` are writable |
| Downloads stop midway on cPanel | CloudLinux process/CPU limits — move to a VPS |
| Logs | `logs/downloader.log` (rotating, 5 MB × 3) |

---

## 6. Updating the app

```bash
# VPS
cd /opt/ytdownloader
sudo -u ytdl git pull
sudo -u ytdl .venv/bin/pip install -r requirements.txt
sudo -u ytdl .venv/bin/python manage.py migrate
sudo -u ytdl .venv/bin/python manage.py collectstatic --noinput
sudo systemctl restart ytdownloader
```

```bash
# cPanel (in the activated virtualenv)
cd ~/ytdownloader
git pull
pip install -r requirements.txt
python manage.py migrate
python manage.py collectstatic --noinput
# then Restart the app from Setup Python App
```

---

## 7. Minimum go-live checklist

- [ ] `requirements.txt` installed
- [ ] `DJANGO_SECRET_KEY` set to a new random value
- [ ] `DJANGO_DEBUG=0`
- [ ] `ALLOWED_HOSTS` + `CSRF_TRUSTED_ORIGINS` set to your domain
- [ ] Authentication in front of the app
- [ ] HTTPS enabled
- [ ] **Exactly one** app process (1 worker / 1 Passenger instance)
- [ ] FFmpeg present (and JS runtime ideally)
- [ ] `migrate` + `collectstatic` run
- [ ] `logs/` and `media/downloads/` writable, disk space checked
- [ ] Firewall: only 22/80/443 open; gunicorn bound to `127.0.0.1`
- [ ] yt-dlp auto-update cron in place
- [ ] A way to retrieve downloaded files (SFTP) or a file-serving view added
