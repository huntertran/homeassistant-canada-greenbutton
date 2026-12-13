#!/usr/bin/env bash
# Install or update the GreenButton fetchers in a Debian 12 container.
#
# Run as root inside the container, from a clone of the repo:
#   bash /opt/greenbutton/repo/deploy/local/install.sh
#
# Idempotent: first run sets everything up, later runs pull the latest code,
# upgrade Python deps and Chromium, and refresh the systemd units.
# Never overwrites /etc/greenbutton/fetch.env once it exists.
set -euo pipefail

# Everything is inside main() so bash parses the whole script before running
# it: `git pull` below may rewrite this very file.
main() {
    local REPO_URL="${REPO_URL:-https://github.com/huntertran/homeassistant-canada-greenbutton}"
    local SVC_USER=greenbutton
    local PREFIX=/opt/greenbutton
    local REPO="$PREFIX/repo"
    local VENV="$PREFIX/venv"
    local ENV_DIR=/etc/greenbutton
    local ENV_FILE="$ENV_DIR/fetch.env"
    local UNIT_DIR=/etc/systemd/system

    if [[ $EUID -ne 0 ]]; then
        echo "Run as root." >&2
        exit 1
    fi

    as_user() { runuser -u "$SVC_USER" -- env HOME="$PREFIX" "$@"; }
    step() { printf '\n==> %s\n' "$*"; }

    step "System packages"
    apt-get update -qq
    # libatomic1: needed by Playwright's bundled Node driver, missing from the Debian 12 template.
    # xvfb + xauth: Enbridge runs a headed browser on a virtual display (xvfb-run).
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
        git python3 python3-venv ca-certificates curl libatomic1 xvfb xauth

    step "Service user $SVC_USER"
    if ! id "$SVC_USER" >/dev/null 2>&1; then
        useradd --system --create-home --home-dir "$PREFIX" --shell /usr/sbin/nologin "$SVC_USER"
    fi

    step "Repo $REPO"
    if [[ -d "$REPO/.git" ]]; then
        as_user git -C "$REPO" pull --ff-only
    else
        as_user git clone "$REPO_URL" "$REPO"
    fi
    as_user git -C "$REPO" log -1 --oneline

    step "Python venv + requirements"
    [[ -x "$VENV/bin/python" ]] || as_user python3 -m venv "$VENV"
    as_user "$VENV/bin/pip" install -q --upgrade pip
    as_user "$VENV/bin/pip" install -q --upgrade -r "$REPO/fetch_data/requirements.txt"

    step "Playwright Chromium"
    "$VENV/bin/python" -m playwright install-deps chromium
    as_user "$VENV/bin/python" -m playwright install chromium

    step "Env file $ENV_FILE"
    install -d -m 0750 -o root -g "$SVC_USER" "$ENV_DIR"
    local needs_env=0
    if [[ ! -f "$ENV_FILE" ]]; then
        install -m 0640 -o root -g "$SVC_USER" "$REPO/deploy/local/fetch.env.example" "$ENV_FILE"
        needs_env=1
        echo "Created from example. Fill it in before the timers fire."
    else
        echo "Exists, left unchanged."
    fi

    step "systemd units"
    install -m 0644 "$REPO/deploy/local/greenbutton@.service" "$UNIT_DIR/"
    install -m 0644 "$REPO/deploy/local/greenbutton-alectra.timer" "$UNIT_DIR/"
    install -m 0644 "$REPO/deploy/local/greenbutton-enbridge.timer" "$UNIT_DIR/"
    install -d -m 0755 "$UNIT_DIR/greenbutton@enbridge.service.d"
    install -m 0644 "$REPO/deploy/local/greenbutton@enbridge.service.d/90-xvfb.conf" \
        "$UNIT_DIR/greenbutton@enbridge.service.d/"
    systemctl daemon-reload
    if [[ $needs_env -eq 1 ]]; then
        # Don't let a timer fire against an empty env file.
        systemctl enable greenbutton-alectra.timer greenbutton-enbridge.timer
    else
        systemctl enable --now greenbutton-alectra.timer greenbutton-enbridge.timer
    fi
    systemctl list-timers --no-pager 'greenbutton*'

    step "Done"
    if [[ $needs_env -eq 1 ]]; then
        echo "Next: edit $ENV_FILE, test with: systemctl start greenbutton@alectra"
        echo "      then arm the timers: systemctl start greenbutton-alectra.timer greenbutton-enbridge.timer"
    else
        echo "Test with: systemctl start greenbutton@alectra && journalctl -u greenbutton@alectra -e"
    fi
}

main "$@"
