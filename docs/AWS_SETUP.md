# AWS EC2 server runbook (PAPER TRADING ONLY)

Copy-paste steps to run the paper trader on **this** server:

| | |
|---|---|
| Server | AWS EC2 `t3.small`, Ubuntu 24.04, region `ap-south-1` (Mumbai) |
| Login user | `ubuntu` |
| Public IP | `13.127.117.54` (Elastic IP, allowed in MongoDB Atlas as `/32`) |
| Key pair | `autotrade-key.pem` (downloaded at launch) |
| Repository | `git@github.com:kalpeshSavale/autotrade-ai.git` (private), branch `master` |
| Already done | `apt upgrade`, timezone Asia/Kolkata, 2 GB swap, reboot |

Nothing in this guide can place a real order. The server runs exactly the same
paper-only code as the laptop: `EXECUTION_MODE` only accepts `paper`, and every
Angel One call goes through the read-only gateway.

**Where to type each block:**
* **LAPTOP** = PowerShell on your Windows laptop.
* **SERVER** = the server's terminal, reached with `ssh` from the laptop (step 1), or with
  **EC2 Instance Connect** in the browser (AWS console > EC2 > Instances > select the
  server > **Connect** > EC2 Instance Connect > **Connect**). Instance Connect is your
  fallback whenever `ssh` does not work.

**Secrets rule:** `.env` and `config/settings.json` go **only** from the laptop to the
server with `scp` (encrypted). Never through GitHub, e-mail, WhatsApp or any chat
(including Claude). Nothing below prints a secret value.

What will run on the server once you are done:

| Name | When | What |
|---|---|---|
| `autotrade-healthcheck.timer` | every day 08:50 IST | Telegram "Server OK" / "Server PROBLEM" |
| `autotrade-bot.timer` | Mon-Fri 08:55 IST | starts the paper trader; it stops by itself after 15:30 |
| `autotrade-panel.service` | always | control panel on `127.0.0.1:8501`, published only to your Tailscale devices |
| security updates | daily 19:30-19:50 IST | a reboot, if one is needed, at 20:30 IST (market closed) |

---

## 1. Connect from Windows with the key file

**LAPTOP.** Move the key into your `.ssh` folder and make it readable **only by you**
(Windows `ssh` refuses a key that other users can read):

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.ssh" | Out-Null
Move-Item "$env:USERPROFILE\Downloads\autotrade-key.pem" "$env:USERPROFILE\.ssh\autotrade-key.pem"
$key = "$env:USERPROFILE\.ssh\autotrade-key.pem"
icacls $key /inheritance:r
icacls $key /grant:r "${env:USERNAME}:R"
icacls $key
```

The last command must list **only your user** with `(R)`. (If it still shows other
users, remove each one: `icacls $key /remove "NAME"`.)

Give the server a short name, so you never type the IP and the key again:

```powershell
@"
Host autotrade-aws
    HostName 13.127.117.54
    User ubuntu
    IdentityFile ~/.ssh/autotrade-key.pem
"@ | Add-Content -Encoding ascii "$env:USERPROFILE\.ssh\config"
ssh autotrade-aws
```

The first time, answer `yes` to the fingerprint question. The prompt changes to
`ubuntu@ip-...:~$`: you are on the server. Type `exit` to come back to the laptop.

(Without the short name the same is: `ssh -i $key ubuntu@13.127.117.54`.)

## 2. Read-only GitHub access (deploy key) and the clone

The server downloads the code from your private repository with a **deploy key**:
an SSH key made **on the server** that can only READ this one repository.

> The server gets what is on GitHub `master`. Push from the laptop first if you have
> new commits (`git push`).

**LAPTOP** (project folder) - copy the setup script to the server:

```powershell
cd D:\Projects\autotrade_ai
scp deploy\setup_server.sh autotrade-aws:~/
```

**SERVER** - first run:

```bash
sudo bash ~/setup_server.sh git@github.com:kalpeshSavale/autotrade-ai.git master
```

This first run installs the system parts (time sync, security updates, Python 3.13,
user `autotrade`), then makes the deploy key and **stops** with
`ERROR: add the deploy key above, then run this script again`. Above that it prints
one line starting with `ssh-ed25519 ... autotrade-server-deploy-key`. That is the
**public** half; it is safe to copy. (The private half never leaves the server:
`/home/autotrade/.ssh/id_ed25519`.)

To show the public key again later: `sudo cat /home/autotrade/.ssh/id_ed25519.pub`

**On github.com** (browser):
1. Open `https://github.com/kalpeshSavale/autotrade-ai`.
2. **Settings** (top bar of the repository) > **Deploy keys** (left menu) > **Add deploy key**.
3. Title: `aws-mumbai-server (read-only)`.
4. Key: paste the whole `ssh-ed25519 ...` line.
5. Leave **"Allow write access" UNTICKED**.
6. **Add key**.

## 3. Run the setup script (second run)

**SERVER:**

```bash
sudo bash ~/setup_server.sh git@github.com:kalpeshSavale/autotrade-ai.git master
```

This time it clones the repository and finishes (about 5-10 minutes). It:
* clones into `/opt/autotrade` (owner `autotrade`), creates `.venv` with Python 3.13 and
  installs `requirements.txt` (including streamlit and plotly), creates `logs/` and
  `data_cache/`;
* installs the systemd units: bot timer **08:55 Mon-Fri**, health check **08:50**, panel
  service on **127.0.0.1** only, plus the sudoers rule that lets the panel start/stop the
  bot (and nothing else);
* sets up security updates (step 4), installs Tailscale and the `ufw` firewall.

The end shows `Python used: 3.13.x`. If it shows a yellow WARNING about another Python
version, stop and tell Claude. It also says `.env: not here yet`; that is step 5.

The script never starts the trader. **The bot timer is ON from now on**, so the server
would try to trade at 08:55 on the next weekday. While you are still testing and the
laptop stays primary, switch it off (step 8 switches it on again):

```bash
sudo systemctl disable --now autotrade-bot.timer
```

(The health check then reports "08:55 timer: FAIL". That is expected until step 8.)

## 4. Automatic security updates (no reboot during market hours)

`setup_server.sh` already configured this. What it set up:

| What | Setting |
|---|---|
| Which updates | security updates only (Ubuntu's default `unattended-upgrades` list) |
| When they install | every day 19:30-19:50 IST (Ubuntu's default 06:00 is moved away from market hours) |
| After a boot | no catch-up run (`Persistent=false`): a boot during market hours never starts an upgrade |
| Reboot | only if an update needs one, at **20:30 IST** |
| Service restarts | `needrestart` never restarts `autotrade-*` services; they restart by themselves every morning |

**SERVER** - check it:

```bash
systemctl list-timers apt-daily-upgrade.timer --no-pager    # NEXT: today/tomorrow 19:30-19:50
cat /etc/apt/apt.conf.d/52autotrade-unattended              # Automatic-Reboot-Time "20:30"
sudo unattended-upgrade --dry-run --debug 2>&1 | tail -n 5  # a test run; changes nothing
```

After an update you can see what was installed in `/var/log/unattended-upgrades/`.

## 5. Copy `.env` and `config/settings.json` to the server

Use your laptop's working `.env`. It already has `MONGODB_URI` (Atlas; it stays
exactly the same), the Angel One and Telegram keys, and `ATLAS_PUBLIC_KEY`,
`ATLAS_PRIVATE_KEY` and `ATLAS_PROJECT_ID`.

Before copying, make sure `.env` has a **`PANEL_PASSWORD`** line: on the server the
panel refuses to start without one. If it is missing, make one on the **LAPTOP**
(project folder) and add the printed line to `.env` with Notepad:

```powershell
.\.venv\Scripts\python.exe scripts\hash_panel_password.py
```

**LAPTOP** (project folder) - copy both files:

```powershell
cd D:\Projects\autotrade_ai
scp .env autotrade-aws:~/autotrade.env
scp config\settings.json autotrade-aws:~/autotrade.settings.json
```

**SERVER** - put them in place, readable **only** by the `autotrade` user (mode 600),
then delete the copies:

```bash
sudo install -m 600 -o autotrade -g autotrade ~/autotrade.env /opt/autotrade/.env
sudo install -m 600 -o autotrade -g autotrade ~/autotrade.settings.json /opt/autotrade/config/settings.json
shred -u ~/autotrade.env ~/autotrade.settings.json
sudo ls -l /opt/autotrade/.env /opt/autotrade/config/settings.json
```

Both lines must start with `-rw-------` and show `autotrade autotrade`.

To check which keys are present **without showing any value** (names only):

```bash
sudo grep -oE '^[A-Z_]+=' /opt/autotrade/.env
```

You should see `EXECUTION_MODE=`, the `ANGEL_...`, `MONGODB_URI=`, `TELEGRAM_...`,
`PANEL_PASSWORD=` and the three `ATLAS_...` names. Never `cat` the file.

**Fallback without the laptop** (EC2 Instance Connect in the browser): start from
the template and type or paste the values in `nano`:

```bash
sudo install -m 600 -o autotrade -g autotrade /opt/autotrade/.env.example /opt/autotrade/.env
sudo -u autotrade nano /opt/autotrade/.env
```

(In nano: `Ctrl+O`, Enter to save, `Ctrl+X` to leave.)

Whenever you change `.env` later, copy it again the same way, then:
`sudo systemctl restart autotrade-panel` (the bot reads it at its next start).

## 6. Tailscale, the panel, and closing SSH to the internet

Tailscale is a private network between your own devices. The panel is only reachable
inside it, never from the internet.

### 6a. Server joins Tailscale

**SERVER:**

```bash
sudo tailscale up --ssh --hostname=autotrade-aws
```

Open the link it prints and log in with your Tailscale account. (`--ssh` also turns on
**Tailscale SSH**: a second way in that needs no open port and no key file.) Then:

```bash
tailscale ip -4          # the server's Tailscale address, 100.x.y.z
tailscale status
```

In the Tailscale admin page (login.tailscale.com > **Machines**), open the `...` menu
of `autotrade-aws` and choose **Disable key expiry**. Otherwise the server drops out of
Tailscale after 180 days.

### 6b. Laptop and phone

Install Tailscale on the **laptop** (tailscale.com/download, Windows) and on your
**phone** (Play Store / App Store). Log in with the **same** account.

### 6c. Publish the panel with `tailscale serve`

**SERVER:**

```bash
sudo systemctl restart autotrade-panel
systemctl status autotrade-panel --no-pager     # active (running)
sudo tailscale serve --bg 8501
tailscale serve status
```

If `tailscale serve` asks you to enable HTTPS certificates, open the link it prints,
allow it, and run `sudo tailscale serve --bg 8501` again. `tailscale serve status`
shows the address, e.g. `https://autotrade-aws.tail1234.ts.net`. It survives reboots.

On the laptop or phone (Tailscale switched on), open that `https://...ts.net` address
and log in with your panel password.

The panel itself listens on `127.0.0.1:8501` only (`--tailscale-serve` mode); Tailscale
forwards HTTPS from your own devices to it. Nothing listens on the public IP.

### 6d. SSH through Tailscale instead of the internet

**LAPTOP** - first prove that SSH over Tailscale works. Use the **`100.x.y.z`** address
from 6a (not the short name: that still points at the public IP):

```powershell
ssh -i "$env:USERPROFILE\.ssh\autotrade-key.pem" ubuntu@100.x.y.z
```

Because of `--ssh` in 6a, this goes to **Tailscale SSH**: it may print a
`https://login.tailscale.com/...` link; open it, approve, and the login continues
(it asks again now and then). When that works, point your short name at the Tailscale
address: open `$env:USERPROFILE\.ssh\config` in
Notepad and change `HostName 13.127.117.54` to `HostName 100.x.y.z` (your address).
`ssh autotrade-aws` and `scp ... autotrade-aws:~/` now go through Tailscale.

### 6e. Remove SSH from 0.0.0.0/0 in the AWS security group

Only after 6d works. In the AWS console (region **Asia Pacific (Mumbai)**):

1. **EC2 > Instances** > select the server > tab **Security** > click the security group
   name (`sg-...`).
2. **Edit inbound rules**.
3. On the **SSH / TCP 22** rule with source `0.0.0.0/0`: change the source to
   **Custom** and type `ec2-instance-connect`, then pick the prefix list
   **`com.amazonaws.ap-south-1.ec2-instance-connect`**. This keeps the browser
   **EC2 Instance Connect** working (only AWS's own Instance Connect service may then
   reach port 22).
4. Delete any other inbound rule (for example `8501`). Tailscale needs **no** inbound rule.
5. **Save rules**.

Test both ways in again **right away**:
* **LAPTOP:** `ssh autotrade-aws` (through Tailscale)
* **Browser:** EC2 Instance Connect > Connect

If Instance Connect fails, put the old rule back (source `0.0.0.0/0`) and tell Claude.
From now on, `ssh` and `scp` to `13.127.117.54` no longer work from the internet; that
is the point. Use `autotrade-aws` (Tailscale) or Instance Connect.

## 7. Verify everything

Do this **on a weekday after 15:30 or at the weekend**: `check_setup.py` logs in to
Angel One (not something to do in the middle of a trading day while the laptop
trades), and the dry run below must not meet an open market.

**SERVER.** (`/opt/autotrade` is closed to other users, mode 750, so a plain
`cd /opt/autotrade` as `ubuntu` says "Permission denied". The commands below go into
the folder as the `autotrade` user instead.)

```bash
# 1. Setup checks: .env keys, MongoDB Atlas, Angel One login, a few candles
sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/check_setup.py'
```

The last line must say **`ALL CHECKS PASSED`** (WARN lines are OK).

```bash
# 2. Health check (disk, memory, time sync, MongoDB, Angel One reachable, services)
sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/healthcheck.py --telegram'

# 3. Telegram test message
sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/send_alert.py "Test from the AWS server"'
```

Telegram shows your test message, and the health check. While the bot timer is off
(step 3) the health check says **"Server PROBLEM"** with ONE failed line,
`08:55 timer`; that is expected. Every other line must be PASS (or WARN). After
step 8 it says "Server OK".

```bash
# 4. Dry run of the real service: ONLY on a weekday after 15:30 or at the weekend!
#    (Before 09:15 on a weekday this would really start the trader and wait for the open.)
sudo systemctl start autotrade-bot
journalctl -u autotrade-bot -n 40 --no-pager
systemctl status autotrade-bot --no-pager
```

The log shows the setup checks, then `The market has closed for today` (on a weekday
evening) or `Today is a weekend`, and the service ends with `status=0/SUCCESS`. This
proves the service, user, folder rights, `.venv` and `.env` all work, without trading
and without taking the "active host" lock.

```bash
# 5. Timers
systemctl list-timers 'autotrade*' --no-pager
```

## 8. Switch-over: make the server primary

### How the "active host" lock behaves

* The trader that starts first writes an **active host** record in MongoDB (host
  name, PID, heartbeat every 30 s, expiry 2 minutes after the last heartbeat).
* If the laptop and the server **both** start, the second one prints
  `Another machine is already running the paper trader on this database: host '...'`,
  sends the Telegram alert **"Trader NOT started: another machine is active"** and exits
  with code 3. Neither `start_trading_day.ps1` nor systemd restarts it.
* That second machine does **not** take over later. If the first one then dies, nobody
  trades until you start one by hand. So keep exactly **one** machine scheduled.
* On a clean stop the record is deleted at once. After a crash it expires 2 minutes
  after the last heartbeat; then another machine may start.

### Make the server primary (do it in the evening, after step 7 passed)

**LAPTOP** - switch the daily task **off**, but keep it for fallback:

```powershell
Disable-ScheduledTask -TaskName 'AutoTrade AI Paper'
Get-ScheduledTask -TaskName 'AutoTrade AI Paper' | Select-Object TaskName, State   # State: Disabled
```

**SERVER** - switch the bot timer **on**:

```bash
sudo systemctl enable --now autotrade-bot.timer
systemctl list-timers autotrade-bot.timer --no-pager      # NEXT: next weekday 08:55
```

Next weekday morning, Telegram shows:
* 08:50 "Server OK" (health check);
* about 08:55-09:00 "Bot STARTED" (the server's start).

Open the panel (`https://autotrade-aws....ts.net`) to watch. Keep the laptop's Atlas
IP entry for now: you need it for a fallback.

### Roll back to the laptop

Stop the server's daily start, and the bot if it is running (a graceful stop: final
report, the active-host record is deleted):

**SERVER:**

```bash
sudo systemctl disable --now autotrade-bot.timer
sudo systemctl stop autotrade-bot
```

Wait for the Telegram "Bot STOPPED" message (or up to 2 minutes if the server crashed).
Then on the **LAPTOP** (project folder):

```powershell
Enable-ScheduledTask -TaskName 'AutoTrade AI Paper'      # daily 08:55 start again
.\scripts\start_trading_day.ps1                          # only to start NOW, during the day
```

Open paper positions are in MongoDB Atlas, so the laptop picks them up at its start.
To make the server primary again, repeat "Make the server primary".

## 9. Updating the server later, and reading logs

### Update (best in the evening)

**LAPTOP:** commit and `git push` as usual. Then on the **SERVER**:

```bash
sudo bash /opt/autotrade/deploy/update.sh
```

It downloads the new version, installs its requirements and runs **all tests in a
separate staging folder**, at the lowest CPU priority (on a `t3.small` this can take
15-30 minutes). Only if every test passes does it switch `/opt/autotrade` to the new
version, reinstall the systemd units and restart the panel. If anything fails it says
why and the old version keeps running.

The bot itself:
* not running: the 08:55 timer starts the new version;
* running **outside** 08:50-15:30 on a weekday: restarted (graceful);
* running **during** 08:50-15:30: NOT restarted; it uses the new version from its next
  start. To restart it now anyway (open positions reload from MongoDB):
  `sudo bash /opt/autotrade/deploy/update.sh --restart-bot`

Go back to an older version (tested first, the same way):

```bash
sudo -u autotrade bash -c 'cd /opt/autotrade && git log --oneline -10'    # pick a commit
sudo bash /opt/autotrade/deploy/update.sh --to <commit>
```

### Logs

```bash
journalctl -u autotrade-bot -f                       # live; Ctrl+C to leave
journalctl -u autotrade-bot --since today --no-pager
journalctl -u autotrade-bot --since "09:15" --until "10:00" --no-pager
journalctl -u autotrade-panel --since "1 hour ago" --no-pager
journalctl -u autotrade-healthcheck --since today --no-pager
sudo ls -l /opt/autotrade/logs/                                       # the trader's own files
sudo tail -n 100 /opt/autotrade/logs/paper_trader_$(date +%F).log      # today's full log
systemctl list-timers 'autotrade*' apt-daily-upgrade.timer --no-pager
```

Start / stop by hand (the panel's buttons do the same):

```bash
sudo systemctl start autotrade-bot
sudo systemctl stop autotrade-bot          # graceful: final report, no restart
```

Exit codes in `systemctl status autotrade-bot`: `0` = finished or stopped (no
restart); `3` = another trader or machine is active (no restart); `4` = main loop stuck,
`5` = live price feed down for 30 minutes, other = error (all restarted after 2 minutes).

## Troubleshooting

| You see | Do this |
|---|---|
| `ssh`: `UNPROTECTED PRIVATE KEY FILE` / `bad permissions` | repeat the `icacls` lines of step 1 |
| `ssh` to `13.127.117.54` times out after step 6e | expected: use `ssh autotrade-aws` (Tailscale) or EC2 Instance Connect |
| setup stops at the deploy key again | the key was not saved on GitHub, or "write access" was ticked; check repository > Settings > Deploy keys |
| `journalctl -u autotrade-panel` says `PANEL_PASSWORD is not set` | add it to `.env` (step 5), copy again, `sudo systemctl restart autotrade-panel` |
| the panel page stays on "Please wait..." | `systemctl status autotrade-panel`, then `tailscale serve status`; tell Claude what both say |
| `check_setup.py`: MongoDB FAIL | Atlas > Network Access must list `13.127.117.54/32` |
| Telegram "Trader NOT started: another machine is active" | two machines are scheduled: see step 8 |
