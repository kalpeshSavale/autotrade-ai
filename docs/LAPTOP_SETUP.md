# Laptop setup: control panel on your phone + automatic MongoDB Atlas IP update

PAPER TRADING ONLY. Nothing here can place real orders.

All commands are for **PowerShell, in the project folder** (`D:\Projects\autotrade_ai`).

---

## Part 1 - Open the control panel from your phone (Tailscale)

Tailscale makes a small private network between YOUR devices only. The panel is
then reachable from your phone, but not from your home Wi-Fi neighbours or the
internet.

### 1. Install Tailscale on the laptop

1. Go to https://tailscale.com/download/windows, download and install it.
2. Click the Tailscale icon in the taskbar (bottom right, near the clock) and
   **Log in**. Use a Google / Microsoft / GitHub account; remember which one.

### 2. Install Tailscale on your phone

1. Install the **Tailscale** app from the Play Store / App Store.
2. Log in with the **same account** as on the laptop.
3. Switch the VPN toggle **on** (Android asks to allow a VPN connection: allow it).

### 3. Find the laptop's 100.x address

```powershell
& "C:\Program Files\Tailscale\tailscale.exe" ip -4
```

It prints something like `100.101.102.103`. That is the laptop's Tailscale address.
(The Tailscale app on the phone shows it too, under the laptop's name.)

### 4. Set the panel password (required for Tailscale)

The panel only opens its Tailscale address when `PANEL_PASSWORD` is set. Without
it, the panel stays on this laptop only (`http://127.0.0.1:8501`).

```powershell
.\.venv\Scripts\python.exe scripts\hash_panel_password.py
```

Type a password twice (at least the length it asks for). It prints a line that
starts with `PANEL_PASSWORD=pbkdf2_sha256$...`. Open `.env` in Notepad, paste that
line (replace an existing `PANEL_PASSWORD=` line), save. The real password is not
stored anywhere - only the hash.

### 5. Leave `panel_host` on "auto"

`panel_host` (in `config\settings.json`, or not set at all) should be `"auto"`:

| panel_host | the panel listens on |
|---|---|
| `auto` (default) | `127.0.0.1` **and** the Tailscale 100.x address (if Tailscale runs and the password is set) |
| `127.0.0.1` | this laptop only |
| `100.x.y.z` | `127.0.0.1` and that Tailscale address (password required, else the panel does not start) |

It **never** listens on `0.0.0.0`, your home network address (`192.168.x.x`) or the
internet; such values are refused when the settings are loaded.

### 6. Start the panel at every Windows logon (hidden)

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\register_panel_task.ps1
Start-ScheduledTask -TaskName 'AutoTrade Control Panel'     # start it now, without logging off
```

This creates the task **"AutoTrade Control Panel"**: at your logon it starts the
panel with no window, and restarts it 30 seconds after a crash. If Tailscale starts
a little later than the panel, the Tailscale address is added within 30 seconds.
The panel's output is in `logs\control_panel.log`.

To remove it again:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\unregister_panel_task.ps1
```

### 7. Open it

* On the laptop: http://127.0.0.1:8501
* On the phone (Tailscale switched on): `http://<100.x address>:8501`,
  e.g. http://100.101.102.103:8501 - log in with your panel password.

If the phone cannot open it: is Tailscale on (on both devices)? Is the password set?
Look in `logs\control_panel.log` - it says which addresses are open and why.

---

## Part 2 - Automatic MongoDB Atlas IP update

Atlas only lets in IP addresses listed under **Network Access**. When your home
internet IP changes, MongoDB becomes unreachable and the daily start stops at the
setup check. With an Atlas API key in `.env`, `scripts\check_setup.py` fixes this by
itself:

1. It looks up the laptop's public IP before the MongoDB test.
2. If MongoDB is unreachable, it adds exactly that ONE IP to Network Access as a
   **temporary** entry: Atlas deletes it by itself after 7 days. Comment:
   `autotrade auto <laptop name>`.
3. It waits until Atlas says the entry is active (at most 3 minutes) and tests
   MongoDB again. You get a Telegram message "new public IP ... was added".

It never adds `0.0.0.0/0` (everyone), never a range, never deletes anything.
Without the key (or if Atlas refuses), you get the usual Telegram alert with the IP
and "Add current IP in Atlas -> Network Access", plus the exact reason.

### Create a project API key with only "Project Network Access Manager"

Menu names in Atlas change now and then; look for the words in **bold**.

1. Log in at https://cloud.mongodb.com and select the **project** that holds your
   cluster (top-left project selector).
2. Open **Project Identity & Access** (older screens: **Access Manager >
   Project Access**), then the **Applications** tab > **API Keys**.
3. Click **Create API Key**.
4. **Description**: `autotrade laptop IP update`.
5. **Project Permissions**: choose ONLY **Project Network Access Manager**. Remove any
   other role that is pre-selected (for example Project Read Only). This role can
   change the Network Access list of this one project - nothing else: it cannot
   read your data, change users or delete clusters.
6. Click **Next**. Atlas shows the **Public Key** (short) and the **Private Key** (long).
   **Copy the private key now** - Atlas never shows it again.
7. The next screen offers **Add Access List Entry** for the key itself. Leave it
   empty if you can (see the question below), and click **Done**.
8. The **Project ID**: project menu (the three dots next to the project name) >
   **Project Settings** > **Project ID** (24 characters, e.g. `64f1a2b3c4d5e6f7a8b9c0d1`).
9. Open `.env` in Notepad and fill in (never put these anywhere else - not in git,
   not in a chat):
   ```
   ATLAS_PUBLIC_KEY=<public key>
   ATLAS_PRIVATE_KEY=<private key>
   ATLAS_PROJECT_ID=<project id>
   ```
10. Test:
    ```powershell
    .\.venv\Scripts\python.exe scripts\check_setup.py
    ```
    When MongoDB is reachable nothing happens with Atlas (that is normal). The
    Atlas step only runs when MongoDB is unreachable; its result is the line
    **"Atlas access list"** in the table.

### Does the key itself need an API access list?

Two different lists - do not mix them up:

* **Network Access** (project IP access list): who may connect to the DATABASE.
  This is what the tool edits.
* **API access list** (on the API key): from which IPs the KEY may be USED.

The key only needs an API access list if your **organisation** has the setting
**"Require IP Access List for the Atlas Administration API"** switched on
(Organization > **Organization Settings**). Newer Atlas organisations often have it ON
by default.

* Setting **OFF**: no API access list needed. The key works from any IP - which is
  what we need, because the point is that your IP has changed.
* Setting **ON**: the key only works from IPs on its API access list. After your IP
  changes, Atlas refuses the key, and you get the normal alert with the reason
  ("the organisation requires an API access list ..."). The automatic update then
  never helps. Either switch the setting off (only an Organization Owner can; it
  applies to all API keys of the organisation), or keep it on and add IPs by hand
  as before.

Why switching it off is acceptable here: the key can ONLY edit this project's
Network Access list. Someone who stole it could add their IP, but would still need
your MongoDB username and password (also only in `.env`) to read anything. Keep
`.env` private, and if you ever think the key leaked, delete it in Atlas (step 2)
and create a new one.

### What you see

* IP changed, key works: Telegram "MongoDB Atlas: new public IP 49.x.x.x of 'LAPTOP'
  was added to Network Access automatically ... Atlas deletes it on <date>". The
  trader starts normally.
* No key / Atlas refused: Telegram "Daily start STOPPED ... Add current IP in Atlas ->
  Network Access", the IP, and "Automatic Atlas update: <reason>". Add the IP by
  hand (Atlas > Network Access > Add IP Address), then start again.
