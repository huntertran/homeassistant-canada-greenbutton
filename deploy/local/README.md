# Local fetcher (Proxmox LXC)

Runs `fetch_data/fetch_alectra.py` and `fetch_data/fetch_enbridge.py` once a day in a Debian 12
container, using systemd timers. Each run downloads the last 14 days of GreenButton XML and POSTs it to
the integration's upload endpoint (`/api/canada_greenbutton/upload`) over the LAN.

| Piece | Path in the container |
|---|---|
| Code (git clone) | `/opt/greenbutton/repo` |
| Python venv | `/opt/greenbutton/venv` |
| Chromium | `/opt/greenbutton/.cache/ms-playwright` |
| Secrets | `/etc/greenbutton/fetch.env` (root:greenbutton, 0640) |
| Units | `/etc/systemd/system/greenbutton@.service`, `greenbutton-{alectra,enbridge}.timer` |
| Enbridge display | `greenbutton@enbridge.service.d/90-xvfb.conf`: headed Chromium under `xvfb-run` (the portal's Share My Data page never loads headless) |
| Failure screenshots | `/opt/greenbutton/repo/fetch_data/_diag/` (pruned after 14 days) |

Schedule: Alectra daily at 09:00, Enbridge at 09:45 (America/Toronto), each with up to 30 min of random
delay. Missed runs (container off) run at next boot.

## First-time setup

The container needs Debian 12 and a clone of this repo at `/opt/greenbutton/repo`. Phase 1 of
`plans/local-fetch-plan.md` covers creating it. Then, as root in the container:

```bash
bash /opt/greenbutton/repo/deploy/local/install.sh
nano /etc/greenbutton/fetch.env          # fill in HA_BASE_URL (LAN IP), HA_TOKEN, portal logins
systemctl start greenbutton@alectra      # test run, takes 1-3 minutes
journalctl -u greenbutton@alectra -e     # expect "latest reading: ..." and "Uploaded N bytes"
systemctl start greenbutton@enbridge
journalctl -u greenbutton@enbridge -e
systemctl start greenbutton-alectra.timer greenbutton-enbridge.timer
systemctl list-timers 'greenbutton*'
```

`HA_BASE_URL` must use HA's IP, e.g. `http://192.168.x.x:8123`. The container cannot resolve
`homeassistant.local`.

For `HA_TOKEN`, create a dedicated **non-admin** HA user (Settings → People → Add person, allow login,
not administrator). Log in as that user once, then create a long-lived token on its profile → Security tab.
The upload endpoint and notifications don't need admin rights.

## Everyday commands

| Task | Command |
|---|---|
| Run now | `systemctl start greenbutton@alectra` (or `@enbridge`) |
| Next scheduled runs | `systemctl list-timers 'greenbutton*'` |
| Logs, last week | `journalctl -u 'greenbutton@*' --since '-7d'` |
| Freshness over time | `journalctl -u 'greenbutton@*' -g 'latest reading'` |
| Update code + Chromium | `bash /opt/greenbutton/repo/deploy/local/install.sh` |
| Pause schedule | `systemctl stop greenbutton-alectra.timer greenbutton-enbridge.timer` |

After changing `fetch.env`, nothing needs reloading: each run reads it fresh.

## When a run fails

- HA shows a persistent notification "GreenButton <source> fetch failed" with the error. The next
  successful run dismisses it. If HA itself was unreachable, the failure is only in the journal.
- Screenshots and HTML of the failing page are in `fetch_data/_diag/`. Copy them off with
  `pct pull <ctid> <path> <dest>` on the Proxmox host, or `scp`.
- **Selector drift** (portal changed its UI) is the most common cause. Re-record selectors on a desktop
  with `python -m playwright codegen <portal url>`, fix `fetch_*.py`, push, and run `install.sh` in
  the container.
- **`status=226/NAMESPACE`**: the container cannot apply the unit's sandboxing. Enable *Nesting* on the
  container (Options → Features), or comment out the hardening lines in `greenbutton@.service`.
- **`libatomic.so.1: cannot open shared object file`**: run `apt install libatomic1`. `install.sh` does
  this already.
- **HA upload `401`**: the token was revoked or mistyped. **Connection refused or timeout**: check
  `HA_BASE_URL` and that HA's IP hasn't changed.

## Backups

Include the container in a Proxmox backup job. The only state worth keeping is `/etc/greenbutton/fetch.env`;
everything else is rebuilt by `install.sh`.
