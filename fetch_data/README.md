# fetch_data — auto-fetch GreenButton XML

Playwright + Chromium scrapers that log into the Alectra and Enbridge portals, download the
GreenButton XML, and POST it to the Home Assistant integration's upload endpoint. The integration
writes it into the watch folder, and the existing watcher imports it.

Alectra runs daily in the Proxmox container. Enbridge is in visible testing.
Setup, schedule, and troubleshooting are in [`deploy/local/README.md`](../deploy/local/README.md).

Nothing in this directory ships to HA. HACS only reads `custom_components/canada_greenbutton/`.

## What runs where

| Piece | Where | When |
|---|---|---|
| `fetch_alectra.py` | Proxmox LXC, `greenbutton@alectra.service` | Daily 09:00 ET (+0–30 min) |
| `fetch_enbridge.py` | Desktop trial, then `greenbutton@enbridge.service` | Proposed daily 09:45 ET (+0–30 min) |
| `ha_upload.py` | Same | After each download |
| `ha_notify.py` | Same | HA notification on failure, dismissed on next success |
| `fetch_support.py` | Same | Shared entry point: error handling, `_diag/` pruning, freshness log |
| `drive_upload.py`, `enbridge_drive_upload.py` | Same | Optional Drive JSON sync, when `GDRIVE_REFRESH_TOKEN` is set |
| `env_local.py` | Local debug only | Loads `.env.local` if present |
| `gmail_2fa.py`, `setup_gmail_oauth.py` | Not wired | Kept for portals that send email codes |
| `http_view.py` (in `custom_components/`) | Home Assistant | Always |

Alectra uses account name, account number and phone number. Enbridge uses email and
password. If Enbridge offers both **Skip MFA** and **Activate MFA** on the
optional enrollment screen, the fetcher chooses Skip MFA once. Required verification
and unfamiliar sign-in prompts still require manual review.

Alectra logs a line like `latest reading: 2026-05-02 18:00 EDT (30 h ago)`. Alectra's data lags
by at least ~30 hours, and each run re-downloads 14 days so partial days get completed.

## Enbridge testing

Run these offline checks from `fetch_data` in PowerShell. The second opens a visible
Chromium window for a simulated download with dummy data and networking disabled.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p visible_enbridge.py -v
```

For a **single live trial** after the offline checks, use a desktop with a display.
Set `ENBRIDGE_EMAIL`, `ENBRIDGE_PASSWORD` and `ENBRIDGE_SERVICE_ADDRESS` in the
ignored `.env.local`. Include the street number and name so only one address matches.
The 90-day window worked in the December 2026 trial. The trial command contacts Enbridge.

```powershell
$env:ENBRIDGE_LOOKBACK_DAYS = '90'
$file = Join-Path $env:LOCALAPPDATA "enbridge-$(Get-Date -Format yyyyMMdd-HHmmss).xml.local"
.\.venv\Scripts\python.exe fetch_enbridge.py --download-only $file
```

`--download-only` always shows the browser, slows actions by 1.5 seconds and keeps
the window open for 10 seconds at the end. It skips Drive, HA and notifications,
even if configured. It requires a new filename under LocalAppData on Windows or
inside an owner-only directory on Linux. Treat the saved XML as private.

Check the requested dates, bill count, latest bill end (UTC) and usable interval
count. A billing-only file can have zero intervals. If a step fails, review the last
progress message before trying again. On HTTP 429 stop and wait for the portal's
limit to clear. There is no automatic portal retry.

**Running without `--download-only` enables uploads and HA notifications.**
`SAVE_LOCAL` only adds a copy. Keep Enbridge visible until the
[rollout checks](../plans/enbridge-daily-fetch-plan.md) pass. For later scheduled
use, set `HEADLESS=1` for the Enbridge service.

## Local debug

```bash
cd fetch_data
cp .env.example .env.local        # then fill in the values; .env.local is gitignored
pip install -r requirements.txt
python -m playwright install chromium
python fetch_alectra.py
```

`.env.local` is loaded automatically. Real environment variables always win over `.env.local`. Useful
flags inside `.env.local`:

```
HEADLESS=0          # show the browser
SAVE_LOCAL=./out.xml
```

Point `HA_BASE_URL` at a test instance, or expect the run to upload into your real HA. A failed local run
also raises the HA failure notification.

Re-record selectors when a portal ships a UI change:
```bash
python -m playwright codegen https://alectrautilitiesgbportal.savagedata.com/
```
Paste new selectors into `fetch_alectra.py` (or `fetch_enbridge.py`), push, then run
`deploy/local/install.sh` in the container to pull them.

## File map

```
fetch_data/
├── fetch_alectra.py        # Alectra scraper
├── fetch_enbridge.py       # Enbridge scraper and visible download-only mode
├── tests/                  # offline Enbridge tests and visible browser rehearsal
├── fetch_support.py        # shared runner: notify, _diag pruning, freshness log
├── ha_upload.py            # POST XML to HA with retries
├── ha_notify.py            # HA persistent notification on failure
├── alectra_parser.py, enbridge_parser.py        # XML → JSON for Drive sync
├── drive_upload.py, enbridge_drive_upload.py    # optional Drive sync
├── setup_drive_oauth.py    # one-time Drive refresh token
├── env_local.py            # tiny .env loader, local debug only
├── .env.example            # copy to .env.local
├── gmail_2fa.py, setup_gmail_oauth.py           # unused, reserved
└── requirements.txt
deploy/local/               # install.sh, systemd units, fetch.env.example
```
