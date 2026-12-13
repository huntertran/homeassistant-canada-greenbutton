# Handoff: Create the GreenButton fetcher container on Proxmox (Phase 1)

You are operating the Proxmox VE web UI in this browser for the user. Your job is to create one new
Debian LXC container and prepare it to run Python + Playwright (headless Chromium) scrapers. You will
**not** install the scrapers' secrets or schedules; that is a later phase.

## Inputs (user fills these in before handing over)

| Input | Value | If left blank |
|---|---|---|
| Proxmox UI URL | `https://__________:8006` | Use the tab that is already open |
| Proxmox node name | `__________` | Use the only node, or ask if there are several |
| Home Assistant LAN IP | `http://homeassistant.local:8123/` | **Ask the user.** Required for the last check |
| Container IP | `DHCP` or `192.168.__.__/24`, gateway `192.168.__.__` | DHCP |
| Root disk storage | `__________` | Same storage the existing HA VM uses (look at its Hardware tab), else `local-lvm` |
| Network bridge / VLAN tag | `vmbr0` / none | Same bridge and VLAN tag as the HA VM's network device |

## Ground rules

- **Do not stop, restart, edit, or delete any existing VM or container.** Only create and change the new one.
- Do not change host settings: no host network, storage, firewall, or cluster changes, and no host updates.
- Run shell commands **only inside the new container's Console**, never in the node's `>_ Shell`.
- **Never type, choose, or store a password yourself.** When the wizard asks for the root password,
  stop and ask the user to type it into the field.
- If a screen looks different from what is described here, or a step fails twice, stop and ask the user.
  Describe what you see; don't improvise around it.
- Type long commands one at a time and wait for each to finish (the prompt `root@greenbutton-fetch:~#`
  comes back) before typing the next. Some steps take several minutes.

## Step 1 — Download the Debian 12 template

1. In the left tree, expand the node and click the storage that holds CT templates (usually `local`).
2. Open **CT Templates** → **Templates**. Search `debian-12-standard`, select the newest
   `debian-12-standard_12.x-x_amd64` entry and click **Download**. Wait for `TASK OK`.
   - Skip this if it is already in the list.
   - Use Debian **12**, not 13: Playwright's dependency installer officially supports Debian 12.

## Step 2 — Create the container

Click **Create CT** (top-right). Fill in each tab:

| Tab | Field | Value |
|---|---|---|
| General | Node | from Inputs |
| | CT ID | leave the suggested next free ID |
| | Hostname | `greenbutton-fetch` |
| | Unprivileged container | **checked** |
| | Nesting | leave the default |
| | Password / Confirm | **stop and ask the user to type it** |
| | SSH public key | leave empty unless the user provides one |
| Template | Storage / Template | the `debian-12-standard` template from Step 1 |
| Disks | Storage | from Inputs |
| | Disk size (GiB) | `8` |
| CPU | Cores | `2` |
| Memory | Memory (MiB) | `2048` |
| | Swap (MiB) | `512` |
| Network | Bridge | from Inputs |
| | VLAN Tag | from Inputs (blank if none) |
| | IPv4 | DHCP, or Static with the IP/CIDR and gateway from Inputs |
| | IPv6 | `SLAAC` or leave as is |
| DNS | | leave "use host settings" |
| Confirm | Start after created | **checked** |

Click **Finish** and wait for `TASK OK`.

Then select the new container → **Options** → **Start at boot** → set to **Yes**.

## Step 3 — Prepare the container (Console)

Select the new container → **Console**. Log in as `root`. If a password is needed, ask the user to type it.
Run each block, waiting for it to finish:

```bash
timedatectl set-timezone America/Toronto
apt update && apt -y full-upgrade
apt install -y git python3 python3-venv ca-certificates curl
```

```bash
useradd --system --create-home --home-dir /opt/greenbutton --shell /usr/sbin/nologin greenbutton
runuser -u greenbutton -- env HOME=/opt/greenbutton git clone https://github.com/huntertran/homeassistant-canada-greenbutton /opt/greenbutton/repo
```

If the clone asks for a username/password, the repo is private: **stop and tell the user**. Do not enter credentials.

```bash
runuser -u greenbutton -- env HOME=/opt/greenbutton python3 -m venv /opt/greenbutton/venv
runuser -u greenbutton -- env HOME=/opt/greenbutton /opt/greenbutton/venv/bin/pip install -r /opt/greenbutton/repo/fetch_data/requirements.txt
```

```bash
/opt/greenbutton/venv/bin/python -m playwright install-deps chromium
runuser -u greenbutton -- env HOME=/opt/greenbutton /opt/greenbutton/venv/bin/python -m playwright install chromium
```

(The first of these runs as root because it installs system packages. The second downloads Chromium into
`/opt/greenbutton/.cache/ms-playwright`, where the scrapers will look for it. It takes a few minutes.)

## Step 4 — Verify

Run each check and note the output.

1. **Time zone:** `date` → shows `EST` or `EDT`.
2. **Chromium works headless and the container has internet:**
   ```bash
   runuser -u greenbutton -- env HOME=/opt/greenbutton /opt/greenbutton/venv/bin/python -c "from playwright.sync_api import sync_playwright as s; p=s().start(); b=p.chromium.launch(); pg=b.new_page(); pg.goto('https://example.com'); print('OK', pg.title()); b.close(); p.stop()"
   ```
   Expect `OK Example Domain`.
3. **Home Assistant is reachable on the LAN** (replace `<HA_IP>`):
   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' http://<HA_IP>:8123/api/
   ```
   Expect `401`. That means HA answered and refused because no token was sent, which is correct.
   `000` or a timeout means the container cannot reach HA: check the bridge and VLAN tag against the HA VM.
4. **Container IP:** `hostname -I`

## Step 5 — Report back

When done, or when stopped, give the user this summary to paste back into their coding session:

```
Phase 1 result
- CT ID:            ___
- Hostname:         greenbutton-fetch
- IP:               ___ (DHCP / static)
- Storage / bridge: ___ / ___ (VLAN ___)
- Template:         debian-12-standard_____
- Start at boot:    yes/no
- Repo cloned:      yes/no (commit: output of `git -C /opt/greenbutton/repo log -1 --oneline`)
- Chromium check:   OK Example Domain / error: ___
- HA check:         401 / other: ___
- Problems or deviations from this handoff: ___
```

If the IP came from DHCP, remind the user to create a DHCP reservation for it in their router, so the
address stays stable.
