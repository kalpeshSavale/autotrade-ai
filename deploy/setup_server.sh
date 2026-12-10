#!/usr/bin/env bash
# AutoTrade AI - one-time server setup for Ubuntu 24.04 (PAPER TRADING ONLY).
#
# Run on the server as root (safe to run again; it skips what is already done):
#   sudo bash setup_server.sh git@github.com:<you>/autotrade_ai.git [branch]
#
# What it does:
#   1. timezone Asia/Kolkata + NTP time sync
#   2. Python 3.13 (deadsnakes PPA); if that is impossible it uses the newest
#      python3 available and says so clearly at the end
#   3. system user "autotrade", project in /opt/autotrade (git clone)
#   4. .venv + requirements, logs/ and data_cache/
#   5. chmod 600 for .env and config/settings.json (if you already copied them)
#   6. systemd units (bot, 08:45 timer, panel, 08:40 health check) + the sudoers rule
#   7. enables the bot timer, the health-check timer and the panel service
#   8. installs Tailscale (you log in once with: sudo tailscale up)
# It NEVER creates, prints or copies secrets: you copy .env yourself with scp.
# It never starts the trader; the 08:45 timer does that on weekdays.
set -euo pipefail

REPO_URL="${1:-}"
BRANCH="${2:-master}"
APP_USER="autotrade"
APP_DIR="/opt/autotrade"
SYSTEMCTL="/usr/bin/systemctl"
WANT_PYTHON="3.13"

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARNING: %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root: sudo bash $0 <repository-url> [branch]"
if ! grep -q 'VERSION_ID="24.04"' /etc/os-release 2>/dev/null; then
    warn "this script was written for Ubuntu 24.04; continuing anyway"
fi

# ------------------------------------------------------------------ 1. time
say "Timezone Asia/Kolkata and NTP time sync"
timedatectl set-timezone Asia/Kolkata
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y git curl ca-certificates \
    software-properties-common systemd-timesyncd ufw
timedatectl set-ntp true
$SYSTEMCTL enable --now systemd-timesyncd

# ------------------------------------------------------------------ 2. Python
say "Python $WANT_PYTHON"
PYTHON=""
if ! command -v "python$WANT_PYTHON" >/dev/null; then
    if add-apt-repository -y ppa:deadsnakes/ppa && apt-get update -y \
        && DEBIAN_FRONTEND=noninteractive apt-get install -y "python$WANT_PYTHON" "python$WANT_PYTHON-venv"; then
        :
    else
        warn "Python $WANT_PYTHON could not be installed from the deadsnakes PPA"
    fi
fi
if command -v "python$WANT_PYTHON" >/dev/null; then
    PYTHON="$(command -v "python$WANT_PYTHON")"
else
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv
    PYTHON="$(command -v python3)"
fi
PY_VERSION="$("$PYTHON" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')"
echo "Using $PYTHON (Python $PY_VERSION)"

# ------------------------------------------------------------------ 3. user + code
say "User '$APP_USER' and the project in $APP_DIR"
if ! id "$APP_USER" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "/home/$APP_USER" --shell /usr/sbin/nologin "$APP_USER"
fi
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
as_app() { sudo -u "$APP_USER" -H "$@"; }

if [[ ! -d "$APP_DIR/.git" ]]; then
    [[ -n "$REPO_URL" ]] || die "give the repository URL: sudo bash $0 git@github.com:<you>/autotrade_ai.git"
    if [[ "$REPO_URL" == git@* || "$REPO_URL" == ssh://* ]]; then
        # Private repository over SSH: the server needs a read-only "deploy key".
        install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$APP_HOME/.ssh"
        if [[ ! -f "$APP_HOME/.ssh/id_ed25519" ]]; then
            as_app ssh-keygen -t ed25519 -N "" -C "autotrade-server-deploy-key" -f "$APP_HOME/.ssh/id_ed25519" >/dev/null
        fi
        if ! grep -q "github.com" "$APP_HOME/.ssh/known_hosts" 2>/dev/null; then
            as_app bash -c "ssh-keyscan -t ed25519 github.com >> '$APP_HOME/.ssh/known_hosts' 2>/dev/null"
        fi
        if ! as_app git ls-remote "$REPO_URL" >/dev/null 2>&1; then
            echo
            echo "The server cannot read the repository yet. Add this PUBLIC key on GitHub:"
            echo "  repository -> Settings -> Deploy keys -> Add deploy key (leave 'write access' OFF)"
            echo
            cat "$APP_HOME/.ssh/id_ed25519.pub"
            echo
            die "add the deploy key above, then run this script again"
        fi
    fi
    install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$APP_DIR"
    as_app git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
else
    echo "$APP_DIR already exists (to update the code later use deploy/update.sh)"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 750 "$APP_DIR"

# ------------------------------------------------------------------ 4. venv + folders
say "Virtual environment and requirements"
cd "$APP_DIR"
if [[ -x .venv/bin/python ]] && ! .venv/bin/python -c 'import sys' >/dev/null 2>&1; then
    rm -rf .venv
fi
[[ -x .venv/bin/python ]] || as_app "$PYTHON" -m venv .venv
as_app .venv/bin/python -m pip install --upgrade pip
as_app .venv/bin/python -m pip install -r requirements.txt
install -d -m 750 -o "$APP_USER" -g "$APP_USER" logs data_cache config

# ------------------------------------------------------------------ 5. secret files
say "Permissions of .env and config/settings.json"
for f in .env config/settings.json; do
    if [[ -f "$f" ]]; then
        chown "$APP_USER:$APP_USER" "$f"
        chmod 600 "$f"
        echo "$f: owner $APP_USER, mode 600"
    else
        echo "$f: not here yet - copy it from your laptop with scp (see deploy/README.md)"
    fi
done

# ------------------------------------------------------------------ 6. systemd + sudoers
say "systemd units and the sudoers rule"
install -m 644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
visudo -cf deploy/sudoers-autotrade >/dev/null || die "deploy/sudoers-autotrade has a syntax error"
install -m 440 -o root -g root deploy/sudoers-autotrade /etc/sudoers.d/autotrade
visudo -c >/dev/null || { rm -f /etc/sudoers.d/autotrade; die "sudoers check failed; rule removed"; }
$SYSTEMCTL daemon-reload

# ------------------------------------------------------------------ 7. Tailscale + firewall
say "Tailscale and firewall"
if ! command -v tailscale >/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh
fi
ufw allow OpenSSH >/dev/null
ufw allow in on tailscale0 >/dev/null
ufw --force enable >/dev/null
echo "Firewall: SSH allowed from anywhere; everything else only through Tailscale."

# ------------------------------------------------------------------ 8. enable
say "Enable the timers and the panel"
$SYSTEMCTL enable --now autotrade-bot.timer autotrade-healthcheck.timer
$SYSTEMCTL enable autotrade-panel.service
$SYSTEMCTL restart autotrade-panel.service || true  # waits for Tailscale by itself

# ------------------------------------------------------------------ summary
say "Done"
echo "Python used: $PY_VERSION"
if [[ "$PY_VERSION" != "$WANT_PYTHON".* ]]; then
    warn "the project is developed on Python $WANT_PYTHON but this server uses $PY_VERSION."
    warn "Run the tests now: cd $APP_DIR && sudo -u $APP_USER .venv/bin/python -m pytest"
fi
TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
if [[ -z "$TS_IP" ]]; then
    echo "NEXT: log in to Tailscale:  sudo tailscale up   (the panel starts by itself afterwards)"
else
    echo "Panel: http://$TS_IP:8501  (from a device in your Tailscale network)"
fi
[[ -f .env ]] || echo "NEXT: copy .env and config/settings.json with scp, then run setup_server.sh again"
echo "Public IP of this server (add it in MongoDB Atlas and the Angel One SmartAPI app):"
curl -fsS --max-time 5 https://api.ipify.org || echo "(could not be found)"
echo
echo "Check everything:  cd $APP_DIR && sudo -u $APP_USER .venv/bin/python scripts/healthcheck.py"
