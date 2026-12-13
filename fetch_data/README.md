# fetch_data — auto-fetch GreenButton XML

Headless scrapers (Playwright + Chromium) that log into the Alectra and Enbridge portals, download the
GreenButton XML, and POST it to the Home Assistant integration's upload endpoint. The integration
writes it into the watch folder, and the existing watcher imports it.

They run **daily in a Debian container on the Proxmox host**, next to HA, driven by systemd timers.
Setup, schedule, and troubleshooting are in [`deploy/local/README.md`](../deploy/local/README.md).

Nothing in this directory ships to HA. HACS only reads `custom_components/canada_greenbutton/`.

## What runs where

| Piece | Where | When |
|---|---|---|
| `fetch_alectra.py` | Proxmox LXC, `greenbutton@alectra.service` | Daily 09:00 ET (+0–30 min) |
| `fetch_enbridge.py` | Proxmox LXC, `greenbutton@enbridge.service` | Daily 09:45 ET (+0–30 min) |
| `ha_upload.py` | Same | After each download |
| `ha_notify.py` | Same | HA notification on failure, dismissed on next success |
| `fetch_support.py` | Same | Shared entry point: error handling, `_diag/` pruning, freshness log |
| `drive_upload.py`, `enbridge_drive_upload.py` | Same | Optional Drive JSON sync, when `GDRIVE_REFRESH_TOKEN` is set |
| `env_local.py` | Local debug only | Loads `.env.local` if present |
| `gmail_2fa.py`, `setup_gmail_oauth.py` | Not wired | Kept for portals that send email codes |
| `http_view.py` (in `custom_components/`) | Home Assistant | Always |

Alectra's portal has no 2FA: login is account name + account number + phone number. Enbridge uses
email + password and skips the optional MFA prompt.

Each run logs a line like `latest reading: 2026-05-02 18:00 EDT (30 h ago)`. Alectra's data lags
by at least ~30 hours, and each run re-downloads 14 days so partial days get completed.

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
├── fetch_enbridge.py       # Enbridge scraper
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
