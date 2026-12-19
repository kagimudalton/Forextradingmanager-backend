# QUANTIS Bridge — setup (Windows)

The bridge links your MT5 terminal to your QUANTIS backend on Render.
It only connects OUT to Render. No ports to open, nothing exposed.

## 1. Make a secret key
In PowerShell:

    [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")

Copy the long result. This is your secret. Don't share it.

## 2. Add it to Render
Render > your backend service > Environment > add:

    BRIDGE_SECRET = <the long result>

Save. Render redeploys. (If METAAPI_TOKEN is set, remove it, or MetaApi mode wins.)

## 3. Install on the Windows PC
1. Install Python 3.9+ from python.org (tick "Add Python to PATH").
2. Open MetaTrader 5, log in to your Exness DEMO account, and keep it open.
   In MT5: Tools > Options > Expert Advisors > tick "Allow algorithmic trading".
3. Put this `bridge` folder anywhere, e.g. C:\quantis-bridge
4. In PowerShell inside that folder:  `pip install MetaTrader5`
5. Copy `.env.example` to `.env` and edit it:
   - BACKEND_URL (already set)
   - BRIDGE_KEY = the same secret as BRIDGE_SECRET on Render
   - SYMBOL_SUFFIX: look at MT5 Market Watch. If gold is `XAUUSDm`, keep `m`.
     If it's `XAUUSD`, leave it empty.
   - MAX_LOT: largest order the bridge will accept (start small).

## 4. Run
Double-click `start_bridge.bat` (or run `python quantis_bridge.py`).
You should see: `MT5 connected ... type=demo` and `Trading ENABLED`.
In the QUANTIS Admin panel the MT5 status becomes Connected.

Keep the PC on, awake (Power settings: never sleep) and online, with MT5 open.

## Safety built in
- Real-money accounts are blocked unless you set ALLOW_LIVE=1.
- ALLOW_TRADING=0 makes the bridge read-only.
- Orders above MAX_LOT are refused.
- Orders that wait too long are discarded, never executed late.
- Orders are never retried automatically.

## Troubleshooting
- `Symbol 'XAUUSDm' not found`: fix SYMBOL_SUFFIX / SYMBOL_MAP to match Market Watch.
- `401`: BRIDGE_KEY differs from BRIDGE_SECRET.
- `Could not start/attach to MT5`: open MT5 and log in first; if needed set MT5_PATH
  to the full path of terminal64.exe.
- Dashboard shows "Bridge offline": the script isn't running or the PC is asleep.
- First scanner load can take ~10 s (many symbols); later loads use a short cache.


## Linking a new PC (fast way)

1. On the website: **Admin Panel > System Status > Get pairing code** (a code like `WV23-YSXZ`, valid 10 minutes, works once).
2. On the Windows PC: double-click **Install QUANTIS Bridge.bat** and type the code when asked.
3. That's it. It finds MT5, saves the settings, and puts **Start QUANTIS Bridge** on the desktop. The bridge also starts by itself when Windows starts.

## Version 1.2 (needed for the smarter bot)
The bot's break-even, trailing stop and the "SL/TP" button use a new `modify` command, and its profit tracking uses
the position id and close reason from MT5 history. Re-run the update command so you have bridge 1.2; an older
bridge still trades but the bot will tell you "update the bridge" instead of moving stops.


## Each customer has their own connection

Every user links their OWN MT5 account from **Connect MT5** in the app:

1. The user presses **Get pairing code** (or you press it for them in Admin > Customer connections).
2. On their Windows PC or VPS they run **Install QUANTIS Bridge.bat** and type the code.
3. The code is traded for a private key that belongs only to that user. The server keeps only a hash of it.

The bot, charts, trades and alerts of a user only ever use that user's own bridge. If a user has no bridge online,
nothing is read or traded for them. **Disconnect** (in the app) revokes the key at once.

The old shared `BRIDGE_SECRET` still works and belongs to the owner (first admin, or the user id in `BRIDGE_OWNER_USER`).
Set `BRIDGE_ENABLED=1` on Render if you later remove `BRIDGE_SECRET` but still want customers to connect.
