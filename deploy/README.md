# Running AutoTrade AI on a Linux server (PAPER TRADING ONLY)

This guide moves the paper trader from your laptop to a small rented server (a
"VPS") in India, step by step. You type commands in **PowerShell on your Windows
laptop** and, after logging in with SSH, **on the server**. Each block says where.

**AWS EC2 (Mumbai) server: follow [docs/AWS_SETUP.md](../docs/AWS_SETUP.md)**, a
copy-paste runbook for exactly that server. This page is the general guide for any VPS.

Nothing here can place real orders: the server runs exactly the same paper-only
code as your laptop (`EXECUTION_MODE` only accepts `paper`).

What runs on the server:

| Name | What it does |
|---|---|
| `autotrade-bot.service` | the paper trader |
| `autotrade-bot.timer` | starts the trader every weekday at **08:55 IST** (same as the laptop task); it stops by itself after 15:30 |
| `autotrade-panel.service` | the control panel web page on 127.0.0.1, published **only to your Tailscale devices** with `tailscale serve` |
| `autotrade-healthcheck.timer` | every day at **08:50 IST** sends a Telegram "Server OK" (or "Server PROBLEM") |

Safety nets:
* **One trader per computer** (`logs/paper_trader.lock`).
* **One computer per database**: the trader writes an "active host" record in
  MongoDB (host name, PID, heartbeat every 30 s, expires after 2 minutes). If the
  laptop and the server both try to trade, the second one refuses to start, prints
  who is active and sends a Telegram alert.
* **Safe updates**: `update.sh` tests a new version in a separate folder first and
  only switches if every test passes.

---

## 1. Rent a VPS with a static IP in India

Any provider with an **Indian data centre** (Mumbai, Bangalore, Chennai) and a
**static (fixed) public IPv4 address** is fine, for example AWS Lightsail (Mumbai),
DigitalOcean (Bangalore), Azure (Central India) or a local Indian provider.

Choose:
* **Ubuntu 24.04 LTS**
* at least **2 GB RAM, 1 vCPU, 25 GB disk** (4 GB RAM is more comfortable)
* a **static IP** (on AWS Lightsail: "Networking > Attach static IP"; on most others
  the IP is fixed already - check that it does not change after a reboot)
* log-in with an **SSH key** (recommended) or a password

Why a static IP: MongoDB Atlas and your Angel One SmartAPI app only accept
connections from IP addresses you list. If the IP changed, the trader could not
connect.

Write down the server's **public IP**, e.g. `203.0.113.25` (used below as `SERVER_IP`).

## 2. Connect from Windows with SSH

Windows 10/11 has SSH built in. In **PowerShell on your laptop**:

```powershell
# Only if you do not have a key yet (press Enter for the questions):
ssh-keygen -t ed25519
# Show the PUBLIC key to paste into the VPS provider's "SSH keys" page:
Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub

# Log in (the user is "ubuntu" on most providers, sometimes "root"):
ssh ubuntu@SERVER_IP
```

The first time, answer `yes` to the fingerprint question. You are now on the
server: the prompt changes to something like `ubuntu@vps:~$`.

## 3. Put the code where the server can get it (private GitHub repository)

The server downloads the code with `git`. **Only code goes to GitHub, never
`.env` or `config/settings.json`** (both are in `.gitignore`, and a test fails if a
secret-looking value is ever committed).

On your **laptop** (PowerShell, in the project folder), once:

1. On github.com create a **private** repository, e.g. `autotrade_ai` (no README).
2. Push your code:
   ```powershell
   git remote add origin git@github.com:YOUR_GITHUB_NAME/autotrade_ai.git
   git push -u origin master
   ```

## 4. Run the setup script on the server

Copy the setup script to the server (**PowerShell on the laptop**, project folder):

```powershell
scp deploy\setup_server.sh ubuntu@SERVER_IP:~/
```

Then on the **server**:

```bash
sudo bash ~/setup_server.sh git@github.com:YOUR_GITHUB_NAME/autotrade_ai.git master
```

The first run stops and prints a **deploy key** (a line starting with
`ssh-ed25519`). On GitHub open your repository > **Settings > Deploy keys > Add
deploy key**, paste it, leave **"Allow write access" OFF**, save. Run the same
`sudo bash ~/setup_server.sh ...` command again.

The script then:
* sets the timezone to Asia/Kolkata and switches on NTP time sync
* installs **Python 3.13** (from the "deadsnakes" package source). If that is not
  possible it uses the newest Python on the server and **prints a clear warning
  with the version it used** - tell me (Claude) if you see that
* creates the user `autotrade`, puts the code in `/opt/autotrade`, creates `.venv`
  and installs the requirements, creates `logs/` and `data_cache/`
* installs the systemd services and timers, and the sudoers rule
* sets up automatic **security** updates in the evening only (upgrades 19:30-19:50,
  a needed reboot at 20:30 IST; the trader and panel are never restarted by it)
* keeps `chrony` for time sync if the server has it (AWS EC2)
* installs Tailscale and a firewall (SSH open, everything else only via Tailscale)
* enables the 08:55 bot timer, the 08:50 health-check timer and the panel

It never starts the trader; the 08:55 timer does that on weekdays.

## 5. Copy `.env` and `settings.json` with scp (never via git or chat)

Your secrets travel **only** directly from your laptop to the server, encrypted by
SSH. Never paste them into GitHub, e-mail, WhatsApp or a chat (including Claude).

**PowerShell on the laptop**, in the project folder:

```powershell
scp .env ubuntu@SERVER_IP:~/autotrade.env
scp config\settings.json ubuntu@SERVER_IP:~/autotrade.settings.json
```

**On the server**, move them into place, owned by `autotrade`, readable only by it:

```bash
sudo install -m 600 -o autotrade -g autotrade ~/autotrade.env /opt/autotrade/.env
sudo install -m 600 -o autotrade -g autotrade ~/autotrade.settings.json /opt/autotrade/config/settings.json
rm ~/autotrade.env ~/autotrade.settings.json
```

(Running `setup_server.sh` again also fixes the permissions to 600.)

You do not need to change `panel_host` in `settings.json`: on the server the panel
always listens on the server's Tailscale address.

## 6. Tailscale on the server, your phone and your laptop

Tailscale makes a private network between your own devices. The panel is only
reachable inside it - not from the internet.

1. Make a free account at tailscale.com.
2. **Server**: `sudo tailscale up` - open the link it prints and log in.
   `tailscale ip -4` shows the server's Tailscale address (`100.x.y.z`).
3. **Laptop**: install "Tailscale" for Windows from tailscale.com, log in with the
   same account.
4. **Phone**: install the Tailscale app (Play Store / App Store), log in with the
   same account.

Then publish the panel (it listens on 127.0.0.1 only) to your Tailscale devices, once:

```bash
sudo tailscale serve --bg 8501
tailscale serve status          # shows https://<server-name>.<tailnet>.ts.net
```

If it asks you to enable HTTPS certificates, open the link it prints and allow it.

## 7. Open the control panel

On your laptop or phone (with Tailscale switched on) open:

```
https://<server-name>.<tailnet>.ts.net
```

(the address from `tailscale serve status`) and log in with your panel password. Leave
"Remember this device" ticked and the phone does not ask again for 30 days, also after the
app was minimised. Lost a phone? Side menu > **Log out** > **Log out all devices**; changing
`PANEL_PASSWORD` also logs out every remembered device. The secret behind this is
`/opt/autotrade/config/panel_login.json` (made automatically, not in git, kept by updates).

The panel **requires** `PANEL_PASSWORD` in `.env` whenever it is reachable through
Tailscale; without it the panel does not start (`journalctl -u autotrade-panel` says
so). Make the line on your laptop with `scripts\hash_panel_password.py`, put it in
`.env`, copy `.env` again (step 5), then `sudo systemctl restart autotrade-panel`.
On the server Streamlit listens on 127.0.0.1 only (`--tailscale-serve`); Tailscale
forwards HTTPS from your own devices to it. Nothing listens on the public IP.

The **Setup** page has two buttons: "Run setup checks" (logs in to Angel One and
downloads a few candles) and "Run health check" (disk, memory, time sync,
MongoDB, Angel One reachable without logging in, services).

## 8. Allow the server's IP in MongoDB Atlas and Angel One

**MongoDB Atlas** (cloud.mongodb.com): your project > **Network Access > Add IP
Address** > enter `SERVER_IP` (the public IP from step 1) > Confirm. Keep your
laptop's entry only as long as you still use the laptop.

**Angel One SmartAPI** (smartapi.angelbroking.com > My Apps): open your app and
add `SERVER_IP` to the allowed / static IP field, then save. If the app has no
such field nothing needs to be done.

Then test everything on the **server**. (`/opt/autotrade` is closed to other users,
mode 750, so a plain `cd /opt/autotrade` with your own login says "Permission denied".
The commands below go into the folder as the `autotrade` user instead.)

```bash
sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/check_setup.py'
sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/healthcheck.py --telegram'
```

All lines should say PASS (WARN is OK), and Telegram shows "Server OK".

## 9. Switch off the laptop's daily task once the server is live

When the server has traded one full day correctly, stop the laptop from also
starting at 08:55. **PowerShell on the laptop**, in the project folder:

```powershell
.\scripts\unregister_daily_task.ps1
```

(Even if you forget, the active-host lock refuses the second trader and sends a
Telegram alert - but do not rely on that.)

## 10. Everyday commands (on the server)

```bash
# Is everything OK?
systemctl status autotrade-bot autotrade-panel --no-pager
systemctl list-timers 'autotrade*'
sudo -u autotrade /opt/autotrade/.venv/bin/python /opt/autotrade/scripts/healthcheck.py

# Logs
journalctl -u autotrade-bot -f                 # live (Ctrl+C to leave)
journalctl -u autotrade-bot --since today
journalctl -u autotrade-panel --since "1 hour ago"
journalctl -u autotrade-healthcheck --since today
ls /opt/autotrade/logs/                        # the trader's own log files

# Start / stop by hand (the panel's buttons do the same)
sudo systemctl start autotrade-bot
sudo systemctl stop autotrade-bot              # graceful: final report, no restart
```

Restarts: exit code 0 (finished / stopped) and 3 (already running, or another
computer is active) are never restarted. Exit code 4 (main loop stuck), exit code 5
(live price feed down for 30 minutes; a clean stop for a fresh start) and other
errors are restarted after 2 minutes.

## 11. Updating the code

Push new commits from your laptop (`git push`), then on the **server**:

```bash
sudo bash /opt/autotrade/deploy/update.sh
```

It downloads the new version, installs its requirements and runs **all tests in a
separate staging folder**. Only if every test passes does it switch
`/opt/autotrade` to the new version and restart the panel. If anything fails it
says why and **the old version keeps running** untouched.

If the bot is running during trading hours (08:50-15:30) it is not restarted: it
picks up the new version at the next 08:55 start. To restart it now anyway
(open paper positions are reloaded from MongoDB):
`sudo bash /opt/autotrade/deploy/update.sh --restart-bot`.

## 12. Rolling back to a previous version

`update.sh` prints the previous commit at the end. To go back to it (or any other
commit), on the **server**:

```bash
sudo -u autotrade bash -c 'cd /opt/autotrade && git log --oneline -10'    # pick a commit
sudo bash /opt/autotrade/deploy/update.sh --to 8785be3                    # tested, then switched
```

The same rule applies: the older version is tested first and only used if its
tests pass. The next normal `update.sh` (without `--to`) goes back to the newest
version of the branch.

## Files in this folder

* `setup_server.sh` - one-time server setup (step 4); safe to run again
* `update.sh` - safe update / rollback (steps 11-12)
* `systemd/` - the services and timers
* `sudoers-autotrade` - lets the panel user run ONLY
  `systemctl start|stop|restart --no-block autotrade-bot.service` and
  `systemctl status --no-pager autotrade-bot.service` as root - nothing else
  (checked by `tests/test_deploy.py`)
