# Running AutoTrade AI on a Linux server (PAPER TRADING ONLY)

Two systemd services:

* `autotrade-bot` — the paper trader. Started every weekday at 08:45 IST by
  `autotrade-bot.timer`; it stops by itself after 15:30 IST.
* `autotrade-panel` — the control panel web page, reachable only through Tailscale.

The steps below assume the project is in `/opt/autotrade_ai`, owned by a user
called `autotrade`. If you use other names, change them in the files in `deploy/`.

## 1. Install

```bash
sudo useradd --system --create-home autotrade
sudo git clone <your repository> /opt/autotrade_ai
sudo chown -R autotrade:autotrade /opt/autotrade_ai
cd /opt/autotrade_ai
sudo -u autotrade python3.13 -m venv .venv
sudo -u autotrade .venv/bin/pip install -r requirements.txt
```

Create `/opt/autotrade_ai/.env` with the SECRETS only (see `.env.example`), and make
it readable only by the service user:

```bash
sudo -u autotrade cp .env.example .env      # then fill in the values
sudo chmod 600 .env
```

Non-secret settings go in `config/settings.json`. Copy
`config/settings.example.json` to `config/settings.json`, or let the panel create it.
Set `"panel_host"` to this server's Tailscale address (find it with `tailscale ip -4`):

```json
{ "panel_host": "100.x.y.z", "panel_port": 8501 }
```

## 2. Services

```bash
sudo cp deploy/systemd/autotrade-bot.service deploy/systemd/autotrade-bot.timer \
        deploy/systemd/autotrade-panel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now autotrade-bot.timer autotrade-panel.service
```

The panel starts and stops the bot with `sudo -n systemctl ...`. Allow exactly those
commands with the rule in `deploy/sudoers-autotrade`:

```bash
sudo visudo -f /etc/sudoers.d/autotrade
```

Check where `systemctl` is with `which systemctl`; the sudoers file needs the full path.

## 3. Use

Open `http://<tailscale-address>:8501` on a device in your Tailscale network.
For an extra password, put `PANEL_PASSWORD=...` in `.env`. You can make a hash with
`.venv/bin/python scripts/hash_panel_password.py`.

* **Stop** writes `logs/stop_requested.flag` and runs `systemctl stop`. The trader
  stops cleanly, writes its final report and exits with code 0 (no restart).
* **Exit code 3** (already running) is never restarted. **Exit code 4** (main loop
  stuck) and other errors are restarted after 2 minutes.
* Bot logs are in `logs/`, and are also in `journalctl -u autotrade-bot`.
