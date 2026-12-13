# Plan: Move the GreenButton fetchers from GitHub Actions to the Proxmox host

## Context

Today `.github/workflows/fetch.yml` runs `fetch_data/fetch_alectra.py` every Monday at 11:00 UTC on an
ephemeral `ubuntu-latest` runner. To reach Home Assistant it joins the tailnet (`tailscale/github-action`
with `tag:gh`), then POSTs the XML to `POST /api/canada_greenbutton/upload`. A `keepalive` job re-enables
the workflow so GitHub does not disable it after 60 days of inactivity. Enbridge (`fetch_enbridge.py`)
exists but is **not** scheduled anywhere.

The original reasons for GitHub Actions (see `plans/auto-fetch-plan.md`) were:

- HA ran on a Raspberry Pi with HA OS, where Chromium/Playwright is unsupported.
- There was no other always-on machine.

Both are gone: HA now runs on a powerful x86 Proxmox host. The fetchers can run on that host next to HA.

### What we gain

| Concern | GitHub Actions (today) | Local on Proxmox |
|---|---|---|
| Reaching HA | Tailscale OAuth client + ACL tag + ping check | Plain LAN `http://<ha-ip>:8123` |
| Scheduling | Cron in UTC, 60-day disable, keepalive hack | systemd timer, local time zone, `Persistent=true` catch-up |
| Secrets | 10+ GitHub repo secrets | One root-only env file on the host |
| Egress IP | Azure datacenter IP (more bot-detection risk) | Home residential IP, same as a normal browser |
| Failure diagnostics | Download a zipped artifact (7-day retention) | `_diag/` folder on disk + `journalctl` |
| Run cost/limits | Public repo or Actions minutes | None |
| Enbridge | Not wired | Trivial to add as a second timer |

### What we give up

- Runs stop when the Proxmox host is down. `Persistent=true` on the timer runs a missed job at next boot.
- We now maintain one more small machine (OS updates, Playwright/Chromium updates).

## Decisions to confirm

Each has a recommended default. The rest of the plan assumes the recommendation.

1. **Where the fetcher runs.** Recommended: **a dedicated unprivileged Debian 12 LXC** on Proxmox, with
   a Python venv and systemd timers. Alternatives:
   - *Docker (`mcr.microsoft.com/playwright/python`) inside an LXC/VM.* Pins the Chromium build, but adds
     Docker plus a cron sidecar for no real benefit at this scale.
   - *A local HA add-on.* Possible now that HA is on x86, but it requires an add-on repo, a Dockerfile,
     and an HA automation calling `hassio.addon_start`. That is more moving parts than an LXC, and the
     Playwright version would be tied to add-on rebuilds.
   - *Inside HA Core.* Rejected, as before: Chromium does not belong in the HA Core process.
2. **Schedule: daily** (decided). Alectra at **09:00 America/Toronto**, Enbridge at **09:45**, each with
   up to 30 min of random delay. See [Schedule rationale](#schedule-rationale).
3. **Google Drive sync.** Recommended: keep it as is. It is optional (it only runs when
   `GDRIVE_REFRESH_TOKEN` is set) and works the same locally.
4. **Failure alerts.** Recommended: on failure, the fetcher calls HA's REST API to create a
   `persistent_notification`. It reuses `HA_TOKEN` and needs no new service.
5. **GitHub workflow.** Recommended: delete it after one successful week of local runs. Do not keep it
   as a fallback, because a fallback still needs the Tailscale and HA secrets.

## Architecture after the move

```mermaid
flowchart LR
  subgraph PVE["Proxmox host"]
    subgraph LXC["LXC: greenbutton-fetch (Debian 12)"]
      T1[greenbutton-alectra.timer] --> S1[greenbutton@alectra.service]
      T2[greenbutton-enbridge.timer] --> S2[greenbutton@enbridge.service]
      S1 --> PY1[fetch_alectra.py<br/>Playwright + Chromium]
      S2 --> PY2[fetch_enbridge.py<br/>Playwright + Chromium]
      ENV[/etc/greenbutton/fetch.env<br/>0600 root/] -. EnvironmentFile .-> S1 & S2
    end
    subgraph HAVM["HA OS VM"]
      VIEW[POST /api/canada_greenbutton/upload] --> WD[watch_dir] --> WATCH[60s watcher → parser → store → statistics]
    end
  end
  PY1 & PY2 -- "LAN HTTP, Bearer token" --> VIEW
  PY1 & PY2 -. "optional" .-> DRIVE[Google Drive JSON]
  PY1 & PY2 -. "on failure" .-> NOTIFY[HA persistent_notification]
```

The HA integration (`custom_components/canada_greenbutton/`) **does not change**. The upload endpoint,
watcher, parsers, store, and statistics stay the same. Only the place the fetchers run changes.

## Implementation steps

### Phase 1 — Provision the LXC (manual, one time)

**Status: done (2026-12-10)** via [phase1-handoff.md](phase1-handoff.md). The headless Chromium
and HA connectivity checks passed. The Debian 12 template lacked `libatomic1`, which Playwright's
Node driver needs. The installer now adds it. If the container cannot resolve `homeassistant.local`,
use HA's IP for `HA_BASE_URL`.

1. Proxmox UI → Create CT:
   - Template: `debian-12-standard`
   - Unprivileged: yes. No nesting needed; Playwright launches Chromium with `--no-sandbox` by default.
   - 2 vCPU, 2 GB RAM, 8 GB disk. Chromium plus deps take about 1 GB.
   - Static IP or a DHCP reservation on the same LAN/VLAN as the HA VM.
   - Time zone: `America/Toronto` (`timedatectl set-timezone America/Toronto`). The date-range code uses
     local `datetime.now()`.
2. Inside the CT:
   ```bash
   apt update && apt install -y git python3 python3-venv ca-certificates
   useradd --system --create-home --home-dir /opt/greenbutton greenbutton
   sudo -u greenbutton git clone https://github.com/<owner>/homeassistant-canada-greenbutton /opt/greenbutton/repo
   sudo -u greenbutton python3 -m venv /opt/greenbutton/venv
   sudo -u greenbutton /opt/greenbutton/venv/bin/pip install -r /opt/greenbutton/repo/fetch_data/requirements.txt
   /opt/greenbutton/venv/bin/python -m playwright install-deps chromium      # as root: apt deps
   sudo -u greenbutton /opt/greenbutton/venv/bin/python -m playwright install chromium
   ```
3. Check connectivity: `curl -sS -o /dev/null -w '%{http_code}\n' http://<ha-ip>:8123/api/` should print
   `401` (reachable, no token).

All of step 2 is scripted in Phase 2 (`deploy/local/install.sh`), so a rebuild of the CT is a single command.

### Phase 2 — Repo changes

**Status: written (2026-12-10), not yet run in the container.** Tested offline: freshness log against the
sample XMLs, plus failure notification, success dismissal and `_diag/` pruning against a fake HA.
`fetch_support.py` was added as the shared entry point (`run_main`): scrapers now raise on failure
instead of returning 1. The Enbridge Drive sync now runs before the HA upload, as in Alectra.

New files:

| File | Purpose |
|---|---|
| `deploy/local/install.sh` | Idempotent installer: creates the user, clones or pulls the repo, builds the venv, installs Playwright and Chromium, copies systemd units, creates `/etc/greenbutton/fetch.env` from the example if it is missing, and runs `systemctl daemon-reload` and `enable --now` on the timers. |
| `deploy/local/greenbutton@.service` | Template unit. `Type=oneshot`, `User=greenbutton`, `WorkingDirectory=/opt/greenbutton/repo/fetch_data`, `EnvironmentFile=/etc/greenbutton/fetch.env`, `ExecStart=/opt/greenbutton/venv/bin/python fetch_%i.py`, `TimeoutStartSec=15min`, plus hardening (`NoNewPrivileges=yes`, `ProtectSystem=strict`, `ReadWritePaths=/opt/greenbutton`, `PrivateTmp=yes`). |
| `deploy/local/greenbutton-alectra.timer` | `OnCalendar=*-*-* 09:00:00 America/Toronto`, `RandomizedDelaySec=30min`, `FixedRandomDelay=no`, `Persistent=true`, `Unit=greenbutton@alectra.service`. |
| `deploy/local/greenbutton-enbridge.timer` | Same, at 09:45, so the two Chromium runs never overlap. |
| `deploy/local/fetch.env.example` | The env keys below, without the GitHub/Tailscale-only ones. |
| `fetch_data/ha_notify.py` | `notify_failure(source, err)`: POST `/api/services/persistent_notification/create` with `notification_id=greenbutton_fetch_<source>`. Best effort: never raises. `notify_success(source)` dismisses that notification. |
| `deploy/local/README.md` | Setup, run now, logs, update, and troubleshooting steps (see Phase 4). |

Edits:

| File | Change |
|---|---|
| `fetch_data/fetch_alectra.py`, `fetch_data/fetch_enbridge.py` | Call `ha_notify.notify_failure` on every `return 1` path and `notify_success` on success. Prune `_diag/` entries older than 14 days at startup, because nothing expires them on a persistent disk. After a successful download, log the newest interval timestamp in the XML (`latest reading: 2026-05-02 18:00 EDT`) so the journal shows how far behind the portal is; this is the data used to tune the run time. Remove the duplicate `import asyncio` in `fetch_alectra.py`. |
| `fetch_data/fetch_enbridge.py` | Check whether it already returns non-zero when the HA upload fails, like Alectra does, and make it match. Check that the Drive sync runs before the HA upload. |
| `fetch_data/env_local.py` | Docstring: "Real env (systemd `EnvironmentFile`) always wins." |
| `fetch_data/.env.example` | Replace the "GitHub Actions secrets" wording with a pointer to `/etc/greenbutton/fetch.env`. Set `HA_BASE_URL` to `http://<ha-lan-ip>:8123`. |
| `fetch_data/.gitignore` | Add `test.py` (or `*_scratch.py`); see the security note below. |
| `fetch_data/README.md` | Rewrite "What runs where", "Schedule", "Repo secrets", and "60-day inactivity" for the LXC setup. |
| `README.md` | Update any mention of GitHub Actions for auto-fetch. |

Env file contents (`/etc/greenbutton/fetch.env`, `root:greenbutton`, mode `0640`):

```
HA_BASE_URL=http://192.168.x.x:8123
HA_TOKEN=...
ALECTRA_ACCOUNT_NAME=...
ALECTRA_ACCOUNT_NUMBER=...
ALECTRA_PHONE=...
ALECTRA_METER_ID=...
ALECTRA_LOOKBACK_DAYS=14
ENBRIDGE_EMAIL=...
ENBRIDGE_PASSWORD=...
ENBRIDGE_SERVICE_ADDRESS=...
ENBRIDGE_LOOKBACK_DAYS=14
GDRIVE_CLIENT_ID=...          # optional
GDRIVE_CLIENT_SECRET=...      # optional
GDRIVE_REFRESH_TOKEN=...      # optional
GDRIVE_FILE_NAME=...          # optional
```

`ALECTRA_LOGIN_URL` no longer needs to be pinned in the env, because the scripts already have the same
default. `TS_OAUTH_CLIENT_ID` and `TS_OAUTH_SECRET` go away.

### Phase 3 — Parallel run (one week)

1. Fill in `/etc/greenbutton/fetch.env` and run `install.sh`.
2. Run each fetcher once by hand: `systemctl start greenbutton@alectra.service`, then
   `journalctl -u greenbutton@alectra -e`. Check that a new `alectra_*.xml.imported` file appears in
   HA's watch dir and that the energy statistics update.
3. Same for Enbridge. Its first scheduled run ever happens here, so watch it closely; selectors may have drifted.
4. Force a failure (for example, a wrong `ALECTRA_METER_ID`) and check that the HA persistent
   notification appears and `_diag/` gets a screenshot.
5. Leave the GitHub workflow enabled for one Monday. Duplicate uploads are harmless to the store, which
   dedup-merges by start/date_key/label, and to the Drive file, which also dedups. They are **not** harmless
   to statistics until the [statistics fix](#prerequisite-fix-statistics-and-monthly-totals-for-daily-runs) ships.
6. Compare the `latest reading:` lines in the journal over the week. If the newest data is always older
   than about 30 hours regardless of run time, keep 09:00. If it clearly jumps at a fixed hour, move the
   timer to about an hour after that.

### Phase 4 — Cutover and cleanup

1. Delete `.github/workflows/fetch.yml`. The `keepalive` job goes with it.
2. GitHub → Settings → Secrets and variables → Actions: delete every fetch secret (`ALECTRA_*`, `HA_*`,
   `GDRIVE_*`, `TS_OAUTH_*`) and the `GDRIVE_FILE_NAME` variable.
3. Tailscale admin: revoke the OAuth client used by the workflow and remove `tag:gh` from the ACLs if
   nothing else uses it.
4. HA: revoke the old long-lived token used by GitHub. The LXC gets a fresh one (see security notes).
5. Add a note at the top of `plans/auto-fetch-plan.md` saying it is superseded by this plan.

### Phase 5 — Operations (documented in `deploy/local/README.md`)

- **Run now:** `systemctl start greenbutton@alectra.service`
- **Next runs:** `systemctl list-timers 'greenbutton*'`
- **Logs:** `journalctl -u 'greenbutton@*' --since '7 days ago'`
- **Diagnostics:** `/opt/greenbutton/repo/fetch_data/_diag/*.png`, or `HEADLESS=0` from a desktop session when re-recording selectors with `playwright codegen`.
- **Update code:** `deploy/local/install.sh` (runs `git pull`, `pip install -r`, and `playwright install chromium`). Run it after each selector fix pushed to GitHub.
- **Back up:** include the CT in the Proxmox backup job (vzdump). The only state is `fetch.env`.

## Schedule rationale

There is no published time at which Alectra's Green Button portal refreshes. Data flows from the meter
through Ontario's MDM/R, which processes reads for all utilities in a daily batch, then to Alectra, then to
the Savage Data portal. The only hard evidence we have is a download saved locally:

| File | Downloaded | Newest hourly reading |
|---|---|---|
| `Alectra_Electric_2025-05-29-2026-05-03.xml` | 2026-05-03 23:42 EDT | 2026-05-02 18:00 EDT (19 of 24 hours) |
| First run in the container | 2026-12-10 11:26 EST | 2026-12-09 18:00 EST (17 h old) |

So late on day D, the portal had nothing for D-1 and only part of D-2. By late morning on the next day
it had D-1 up to 18:00. Both fit a single overnight refresh, sometime between about 23:45 and 11:25, that
publishes the previous day up to about 19:00. The lag is at least about 30 hours,
and days fill in piecemeal rather than all at once. Consequences:

- **No run time gives same-day or next-day data.** A daily run gets data through about D-2.
- **The exact hour matters little** as long as it is after the overnight batch window. 09:00 is safely
  past any overnight MDM/R or Alectra processing, and it falls in business hours, so if the portal is down
  or changed, a failure notification arrives while it is easy to look into.
- **Keep `ALECTRA_LOOKBACK_DAYS=14`.** Each daily run re-downloads the last two weeks, so a day that was
  partial yesterday is completed today; the store replaces entries by key.
- **Tune with data, not guesses.** The `latest reading:` log line (Phase 2) records the freshness at every
  run. After two weeks, adjust the timer if a clear refresh hour shows up.

Enbridge gas data is far coarser (billing periods and multi-day reads), so daily runs add little there.
It still runs daily for one code path and one alert path, offset to 09:45 so it never overlaps Alectra.

## Prerequisite: fix statistics and monthly totals for daily runs

**Status: fixed in code (2026-12-10), verified offline against the sample XMLs; not yet deployed.**
`STATS_VERSION = 2` makes setup re-push all stored history once, which repairs sums already written
by the old code. After deploying, check the Energy dashboard for leftover negative spikes.

Two existing bugs were triggered weekly by the 14-day upload window, and daily runs would have triggered
them every day:

1. **Cumulative `sum` restarts at 0 on every import.** `_import_one` in `__init__.py` passes the freshly
   parsed 14-day `dataset.hourly_readings` to `push_alectra_statistics`, which starts `sums` at `0.0`.
   Hours before the window keep their old, larger sums, so the Energy dashboard sees a large negative
   step at the start of each upload window. Fix: seed each stream's starting sum from the last statistic
   before the window (`get_last_statistics` / `statistics_during_period` for the hour before the first
   reading), or push from the merged store's full `hourly_readings` instead of the fresh file.
   `push_enbridge_statistics` has the same pattern.
2. **Partial months overwrite full months.** `store._merge` replaces `monthly_tou` entries by `label`.
   A 14-day file that crosses a month boundary yields a `monthly_tou` entry for the earlier month with
   only a few days in it, and that entry replaces the complete one. Fix: rebuild `monthly_tou` (and any
   other aggregate) from the merged `hourly_readings` / `daily_summaries` after merging, instead of
   merging the aggregates themselves.

## Optional later improvements

- **"Fetch now" button in HA.** Add an HA `shell_command` or a small LXC-side webhook so a dashboard
  button can trigger `greenbutton@alectra.service`. Skipped for now because it means exposing a trigger
  endpoint on the LXC.
- **Freshness sensor.** The fetcher sets `sensor.greenbutton_last_fetch_<source>` through `POST /api/states`
  on success, so an HA automation can alert if no fetch has happened in 8 days. This also catches the
  case where the timer itself stops running, which a failure notification cannot.
- **Pin the Playwright version** in `requirements.txt` so an unattended `install.sh` cannot pull a
  breaking Chromium build.

## Security notes

- Keep OAuth credentials in the ignored `.env.local` file during development. Keep local test scripts
  out of Git and rotate any credentials that were pushed or shared.
- Create a **dedicated non-admin HA user** (for example `greenbutton-fetcher`) and issue the long-lived
  token from it. The upload view only checks `requires_auth`, so it does not need admin. A leaked
  token then exposes less than an admin token would.
- The LXC holds utility-portal credentials. Keep it unprivileged, with no inbound ports, and SSH by key only.
- LAN HTTP to HA sends the bearer token in plain text on the LAN. This is acceptable on a trusted LAN.
  Use `https://` if HA already terminates TLS internally.

## Verification checklist

- [ ] `systemctl list-timers` shows both timers with correct next-run times in local time
- [ ] Manual run of each fetcher exits 0; journal shows "Uploaded N bytes"
- [ ] HA watch dir gets `<source>_*.xml.imported`; card and Energy dashboard show the new days
- [ ] Forced failure → HA persistent notification + `_diag/` screenshot; next success dismisses it
- [ ] Stop the CT across 09:00, start it at 10:00 → missed job runs on boot (`Persistent=true`)
- [ ] Energy dashboard shows no negative spikes at the boundary of a daily upload
- [ ] One full week of scheduled runs succeeds before Phase 4
- [ ] GitHub secrets, Tailscale OAuth client and old HA token revoked
