# OST Weather Station Website
Django website for the OST weather station

## Installing Django and dependencies

In the following we will install the website, Django and all dependencies using a python virtualenv to avoid conflicts with other packages and projects.

### 1. Prerequisites

Create a directory where all files and the required Python modules can be placed:

```
mkdir ost_weather
cd ost_weather
```
Later examples use `/path_to_ost_weather` for the absolute path of this directory (git clone `weather_station_website/`, virtualenv `website_env/`, and Gunicorn socket `run/`). Replace it with the real path, e.g. `/home/you/ost_weather` or `/mnt/data/ost_weather`.

You will need the packages python-dev (we assume here a Debian system or one of its derivatives, such as Ubuntu). Moreover, you should update pip:

```
sudo apt install python-dev-is-python3
pip install -U pip
```

### 2. Create the virtual environment

Create a new virtual python environment and activate it (Bash syntax):

```
python -m venv website_env
source website_env/bin/activate
```

On Windows Computers do

```
python -m venv website_env
website_env\Scripts\Activate
```

If this fails with an error similar to: Error: unsupported locale setting do:

```
export LC_ALL=C
```


### 3. Clone the Website from GitHub

```
git clone https://github.com/OST-Observatory/weather_station_website.git
```

### 4. Install the requirements

```
cd weather_station_website
pip install -r requirements.txt
```


## Running the Website locally

To run the website locally, using the simple sqlite database and the included server:

### 1. Set up the database

```
python manage.py makemigrations datasets
python manage.py migrate
```

In case you want a fresh start, run:

```
find . -path "*/migrations/*.py" -not -name "__init__.py" -delete
find . -path "*/migrations/*.pyc"  -delete
```

and drop the database or remove the db.sqlite3 file.

### 2. Create a admin user

```
python manage.py createsuperuser
>>> Username: admin_user_name
>>> Email address: admin@example.com
>>> Password: **********
>>> Password (again): *********
>>> Superuser created successfully.
```

### 3. Start the development server

```
python manage.py runserver
```

## Setup postgres database for production

This is only necessary if you want to run in production.

Install the postgres database:

```
sudo apt install postgresql
```

Start postgres command line:

```
sudo -u postgres psql
```

Create the database, user and connect them:

```
CREATE DATABASE weather_station_db;
CREATE USER weather_station_user WITH PASSWORD 'password';
ALTER ROLE weather_station_user SET client_encoding TO 'utf8';
ALTER ROLE weather_station_user SET default_transaction_isolation TO 'read committed';
ALTER ROLE weather_station_user SET timezone TO 'UTC';
GRANT ALL PRIVILEGES ON DATABASE weather_station_db TO weather_station_user;
```

List all databases:

```
\l
```

Connect to our database and list all tables:

```
\c weather_station_db
\dt
```

To drop the database and recreate it when you want to completely reset everything (the user does not get deleted in this
process):

```
DROP DATABASE weather_station_db;
CREATE DATABASE weather_station_db;
GRANT ALL PRIVILEGES ON DATABASE weather_station_db TO weather_station_user;
```

Exit the psql:

```
\q
```


## Running the website in production using a postgres database

Instructions modified
from: https://www.digitalocean.com/community/tutorials/how-to-set-up-django-with-postgres-nginx-and-gunicorn-on-ubuntu-18-04

### 1. Create an .env file

To protect secrets like the postgres database password or the Django security key they are embedded in the website via environment variables. The environment variables are defined in the .env file in the weather_station directory. As an example we provide .env.example.

```
cp weather_station/.env.example  weather_station/.env
```

### 2. Adjust the .env file

In .env the secret Django security key, the postgres database password, the server IP and URL, as well as the name of the computer used in production needs to be specified.

```
SECRET_KEY=generate_and_add_your_secret_security_key_here
DATABASE_NAME=weather_station_db
DATABASE_USER=weather_station_user
DATABASE_PASSWORD=your_database_password
DATABASE_HOST=localhost
DATABASE_PORT=
DEVICE=the_name_of_your_device_used_in_production
ALLOWED_HOSTS=server_url,server_ip,localhost
```

Instructions on how to generate a secret key can be found
here: https://tech.serhatteker.com/post/2020-01/django-create-secret-key/

### 3. Set up the database

```
python manage.py migrate
```

### 4. Create a admin user

```
python manage.py createsuperuser
>>> Username: admin_user_name
>>> Email address: admin@example.com
>>> Password: **********
>>> Password (again): *********
>>> Superuser created successfully.
```

You should use a different username instead of admin to increase security.

### 5. Collect static files

```
python manage.py collectstatic
```

**After every deploy** that changes `site_static/` (e.g. `dashboard.js`, Bokeh assets, CSS), run `collectstatic` again. Apache serves files from `static/`, not from `site_static/`; if you only restart Gunicorn, the API may be updated while the browser still loads an old `dashboard.js`. That mismatch breaks lazy-loaded Bokeh plots (console: `could not find #… HTML tag`).

### Go-live checklist

- [ ] `DJANGO_ENV=production` and `DEBUG=False`
- [ ] `.env` mode `600`, owned by the Gunicorn user
- [ ] `REDIS_URL` set; Redis on loopback/Unix socket with auth
- [ ] `UPLOAD_CREDENTIAL_MASTER_KEY` set (Fernet); `UPLOAD_AUTH_MODE` chosen
- [ ] Apache templates from `deploy/apache/` (HTTPS redirect, `X-Forwarded-*`, admin IP allowlist)
- [ ] `pip install --require-hashes -r requirements.txt`
- [ ] `python manage.py migrate` and `python manage.py check --deploy`
- [ ] `collectstatic`; Admin TOTP device enrolled (`django-otp`) and `ADMIN_OTP_REQUIRED=True` (see below)
- [ ] Upload canary (R4 + Windows legacy) per `docs/hmac-cutover.md`

### Admin two-factor login (TOTP)

The Django admin asks for a TOTP token in addition to the password (`django-otp`). The switch
`ADMIN_OTP_REQUIRED` in `weather_station/.env` (default `True`) turns this on or off; the app
stays installed either way, so devices can always be managed. With OTP on, an account without
a TOTP device cannot log in to the admin at all. To enrol the first device:

1. Set `ADMIN_OTP_REQUIRED=False` and restart Gunicorn. `check --deploy` now shows warning
   `weather.W001` — that is expected.
2. Log in to the admin with the password only, open **TOTP devices → Add**, select the admin
   user, give the device a name and save.
3. In the device list, open the **QR code** link and scan it with an authenticator app.
4. Set `ADMIN_OTP_REQUIRED=True`, restart Gunicorn and log in with password + token.

Versioned unit files: `deploy/systemd/` (Gunicorn stdout/stderr → journald).

## Setup gunicorn

### 1. Create socket unit

```
sudo nano /etc/systemd/system/gunicorn_weather_station.socket
```

Add the following content to this file (adjust the path as needed):

```
[Unit]
Description=gunicorn socket

[Socket]
ListenStream=/path_to_ost_weather/run/gunicorn.sock

[Install]
WantedBy=sockets.target
```

Replace `path_to_ost_weather` with the directory created in the prerequisites (`ost_weather`).

### 2. Define the service file

```
sudo nano /etc/systemd/system/gunicorn_weather_station.service
```

Add the following content to this file:

```
[Unit]
Description=Weather station gunicorn daemon
Requires=gunicorn_weather_station.socket
After=network.target


[Service]
User=weather_station_user
Group=www-data
WorkingDirectory=/path_to_ost_weather/weather_station_website/
ExecStart=/path_to_ost_weather/website_env/bin/gunicorn \
          --workers 3 \
          --timeout 600 \
          --access-logfile - \
          --error-logfile - \
          --capture-output \
          --log-level info \
          --bind unix:/path_to_ost_weather/run/gunicorn.sock \
          weather_station.wsgi:application

StandardOutput=journal
StandardError=journal
SyslogIdentifier=gunicorn_weather_station


[Install]
WantedBy=multi-user.target
```

Adjusts the directories and the username as needed.

### 3. Start gunicorn and set it up to start at boot

```
sudo systemctl start gunicorn_weather_station.socket
sudo systemctl enable gunicorn_weather_station.socket
```

Check status of gunicorn with and the log files with:

```
sudo systemctl status gunicorn_weather_station.socket
sudo journalctl -u gunicorn_weather_station.socket
```

Check that a gunicorn.sock file is created:

```
ls /path_to_ost_weather/run/
>>> gunicorn.sock
```

When changes are made to the gunicorn.service file run:

```
sudo systemctl daemon-reload
sudo systemctl restart gunicorn_weather
```

Check status:

```
sudo systemctl status gunicorn_weather
```

## Configure Apache web server

We will deploy the website using the Gunicorn Unix socket defined above on an Apache web server. The Apache reverse proxy functionality will be used for this purpose.

The website should be available on a specific subpage. In our case this is "weather_station". For this to work the variable 'FORCE_SCRIPT_NAME' in 'settings_production.py' is set to '/weather_station'.

### 1. Activate proxy modules

In the first step we will activate the necessary proxy modules.

```
sudo a2enmod proxy
sudo a2enmod proxy_http
sudo a2enmod headers
```

### 2. Configure the virtual host

The second step is to configure the virtual host. Add the following to your virtual host definition in '/etc/apache2/sites-enabled'.

```
SSLProxyEngine on
SSLProxyVerify none
SSLProxyCheckPeerCN off
SSLProxyCheckPeerName off
ProxyPreserveHost On

# Tell Django the client used HTTPS (required for secure cookies / CSRF behind the proxy).
RequestHeader set X-Forwarded-Proto "https" env=HTTPS

ProxyPass /weather_station/static/ !

Define SOCKET_NAME /path_to_ost_weather/run/gunicorn.sock
ProxyPass /weather_station unix://${SOCKET_NAME}|http://%{HTTP_HOST}
ProxyPassReverse /weather_station unix://${SOCKET_NAME}|http://%{HTTP_HOST}
```

The first block of lines ensures that our Django weather station app trusts our web server, while the second block ensures that requests for static files are not directed to the Unix socket, as these files are supplied directly by the Apache server (see next step). The third block of commands directs requests to the 'weather_station' page to the Unix socket, and thus to our Django weather app. Replace `path_to_ost_weather` with the directory that contains `weather_station_website/`, `website_env/`, and `run/`.

**HTTPS / redirect loops:** Apache terminates TLS; Gunicorn receives plain HTTP. Keep `SECURE_SSL_REDIRECT=False` in `weather_station/.env` (default). If you enable `SECURE_SSL_REDIRECT=True`, Apache must send `X-Forwarded-Proto: https` (see `RequestHeader` above) or the browser will report “The page isn’t redirecting properly”.


### 3. Serve static files

Since Django itself does not serve files, the static files must be served directly from the Apache server. For this purpose, we create a configuration file in "/etc/apache2/conf-available", which we name "weather_station.conf".

Add the following lines to this file:

```
Alias /weather_station/robots.txt /path_to_ost_weather/weather_station_website/templates/robots.txt
Alias "/weather_station/static" "/path_to_ost_weather/weather_station_website/static"

<Directory /path_to_ost_weather/weather_station_website/static>
        Require all granted
</Directory>
```

As always, replace `path_to_ost_weather` with the correct path.

Activate this configuration file with:

```
sudo a2enconf weather_station
```

### 4. Restart the Apache server

Restart the Apache web server so that the changes take into effect:

```
sudo systemctl restart apache2
```

The weather station website should now be up and running.


## Add data

The best way to add data is via the API (`POST /weather_api/datasets/`) using **WEATHER-HMAC-V1** device credentials. Provision with:

```bash
python manage.py provision_upload_device --device-id r4-main --label "UNO R4"
```

During migration, `UPLOAD_AUTH_MODE=dual` also accepts Basic Auth for the dedicated `data_upload_user` only. After cutover set `UPLOAD_AUTH_MODE=hmac_only` (see `docs/hmac-cutover.md`).

**Production URL:** `https://<host>/weather_station/weather_api/datasets/`  
**Development URL:** `http://127.0.0.1:<port>/weather_api/datasets/` (trailing slash required)  
**Canonical HMAC path** (always, including local canaries): `/weather_station/weather_api/datasets/`

**Bulk upload** (R4 firmware ≥ 1.9): `POST /weather_api/datasets/bulk/` with `Content-Type: text/csv`, a header line and one CSV row per sample, signed for the path `/weather_station/weather_api/datasets/bulk/`. Invalid rows and duplicates are skipped and reported in the response. Deploy this server version **before** flashing firmware 1.9. Firmware ≥ 1.10 adds the optional columns `supply_voltage,supply_current`; deploy (and `migrate`) the server version that accepts them before flashing 1.10.

Protocol details and test vectors: `docs/upload-hmac-v1.md`. Operations runbook: `docs/security-operations.md`.

### API usage (CSV download)

- Last 24h as CSV (streamed): `/weather_api/download-csv/?last_24h=1&dl=csv`
- Custom date range: `/weather_api/download-csv/?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD&dl=csv`

### Dashboard plot controls

- Time resolution is automatically increased when needed to keep plots responsive. A notice is shown on the page if this occurs.
- **Plot cache:** main plots are cached only when time resolution is **≥ 60 s** (finer resolutions, e.g. 1 s for live station tests, are always recomputed). Cached entries use a data fingerprint (`max(added_on)`, `max(pk)`, row count in the JD window) and a short TTL fallback (30 s). Append `?fresh=1` to bypass cache for debugging.
- Cache backend: Django **LocMem** per Gunicorn worker by default. For multiple workers, configure **Redis** as `CACHES` in production settings so plot cache is shared.
- **Bokeh** is served from local static files (`site_static/bokeh/`, version 3.9.1) instead of the pydata CDN.
- **Plot display timezone:** set `PLOT_DISPLAY_TIMEZONE` in `.env` / settings (IANA name, default `Europe/Berlin`). Plot X-axes and dashboard local clock (date, sunrise/sunset) use this zone with DST abbreviations (e.g. CET/CEST). Database storage is UTC.

### Historical data merge (`merge_data_cron.py`)

The cron script downsamples old raw rows (`merged=False`) into binned `merged=True` records and deletes raw rows in the processed window. For live dashboard display, keep the **most recent 1–3 days unmerged** so plots can use full-resolution data. Only merge windows older than that span (tune `days_to_go_back`, `merge_time_span`, and `bin_size` to your retention policy).

```
1 0 * * * /path_to_ost_weather/website_env/bin/python /path_to_ost_weather/weather_station_website/merge_data_cron.py 91 1 600 >/dev/null
```

### Cloud detection (`update_cloud_status`)

The dashboard shows the cloud cover (Clear / Partly cloudy / Cloudy) from a self-calibrating detector (`datasets/cloud_detection.py`):

- **Night** (sun below 0°): IR sky temperature minus MLX90614 die temperature.
- **Day** (sun above 5°): illuminance relative to a clear-sky model, and the solar heating of the sensor box.
- **Twilight** (0–5°): no statement.

There are no fixed thresholds. Each signal is rescaled to the percentiles of the last 30 days (score 0 = clearest, 1 = most overcast seen recently). Score < 0.35 is shown as clear, > 0.65 as cloudy, a median over 30 min smooths the result. Validated against DWD Potsdam: about 94 % (night) and 88 % (day) balanced accuracy for clear vs. overcast skies on the decided intervals (`cloud_eval/validate_detector.py` next to this repository).

Run every 10 minutes from cron; the first run backfills 30 days of history:

```
*/10 * * * * systemd-cat -t ost-weather-cloud /path_to_ost_weather/website_env/bin/python /path_to_ost_weather/weather_station_website/manage.py update_cloud_status
```

Results are stored as 10-min `CloudBin` rows (~144 per day, visible read-only in the admin). `/weather_api/last_dataset/` includes them as `cloud_status` (`label`, `score`, `period`, `time`; `null` if there is no result from the last 30 min).

**After every change at the sky sensors** (window, mounting, sensor swap, firmware affecting them), add a **Calibration epoch** in the admin with the time of the change. The detector then ignores older data and shows "Calibrating (n/7 nights)" until it has seen 7 nights/days. During calibration the dashboard icon falls back to fixed thresholds on ambient − sky temperature, which are meaningful for an IR sensor with open sky view. To re-classify bins already computed after the change, run `manage.py update_cloud_status --recompute-days N`. Detector options can be overridden in `CLOUD_DETECTION` (settings), e.g. to add the UV index once its new window has been validated.

### Data protection / retention (`purge_personal_data`)

The central privacy policy (landing page, `static/datenschutz.html#weather-station`) states how long personal data is kept; change both together. Run the purge daily from cron:

```
31 0 * * * systemd-cat -t ost-weather-purge /path_to_ost_weather/website_env/bin/python /path_to_ost_weather/weather_station_website/manage.py purge_personal_data
```

Output and errors go to the journal (`journalctl -t ost-weather-purge`), so a failing run is visible. It deletes expired sessions, django-axes login logs older than `AXES_ACCESS_LOG_RETENTION_DAYS` (default 30; IP, user agent, username of admin logins) and failed-login records whose lockout (`AXES_COOLOFF_TIME`) has expired. Active lockouts are kept — do not use `axes_reset` for this.

Public visitors get no cookie: the dashboard forms use GET and carry no CSRF token (a test checks this). The Gunicorn access log goes to journald, which the server keeps for 7 days as the policy states; set `MaxRetentionSec=7day` in `/etc/systemd/journald.conf` (or a drop-in) again if the host changes.

### Upload field semantics (weather station → database)

| Field | Unit / meaning | Notes |
|-------|----------------|-------|
| `jd` | Julian date | Usually set at upload time |
| `temperature`, `sky_temp`, `box_temp` | °C | |
| `pressure` | hPa | 800–1200 |
| `humidity` | % | 0–100 |
| `illuminance` | lx | R4 firmware ≥ 1.7 uses the Adafruit TSL2591 formula: about 40 % lower in daylight than before, night sky no longer 0 — break in the series at the flashing date |
| `wind_speed` | revolutions per sample | Dashboard converts × `0.14` → m/s; R4 firmware ≥ 1.9 samples at 1 Hz, so this is revolutions per second |
| `rain` | mm in collector | **1.25 mm per gauge tip** × tip count; **not** mm/m² |
| `is_raining` | 0 or 1 | Drop sensor flag |
| `pm1_0`, `pm2_5`, `pm10` | ug/m3 | PM max 1000 |
| `uv_index` | 0–11+ (WHO) | max 20 |
| `supply_voltage` | V, optional | INA219 at the charge controller's load output (≈ battery voltage), 0–30; null without sensor (firmware < 1.10) |
| `supply_current` | mA, optional | Current of the whole station incl. DC/DC converter, −3200…3200; null without sensor |

**Supply on the dashboard** (firmware ≥ 1.10): header shows battery voltage and station power; the additional plots show the battery voltage with the median of the 30 min before each sunrise (state-of-charge trend; lead-acid at rest ≈ 12.7 V full, 12.2 V half, 11.8 V empty), the station power, and for ranges ≥ 2 days the energy per local day (pale bars: day covered < 80 % by data). See `datasets/energy.py`.

**Rain on the dashboard:** stored values are collector depth (mm). Plots sum per time bin, then multiply by `0.07534` (= `10000 / (π×65²)` mm²) to show **mm/m²**. See `datasets/plots.py` (`RAIN_TO_MM_PER_M2_FACTOR`).

Fields `rain_analog` from the Arduino client are ignored by the API.
