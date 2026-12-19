# QUANTIS on a VPS — start with a few customers

One Windows VPS runs one private MT5 terminal and one bridge per customer. Each customer's bridge
has its own key, so the app only ever trades that customer's own account.

## Size
- Windows itself uses about 2 GB; each MT5 terminal about 300–500 MB (provider's figure — measure yours).
- 2–3 customers: 4 GB RAM can work. 5 customers: choose 8 GB. Upgrade when you add more.
- Pick a Windows VPS with RDP access, close to your brokers/customers if you can.

## One-time setup on the VPS (via Remote Desktop)
1. Install **MetaTrader 5** from your broker (Exness). Do not log in. Close it.
2. Copy the `bridge` and `vps` folders (from the backend repo) to `C:\quantis-app\`.
3. In `bridge`, run `setup_bridge.ps1` once — it installs Python and the MetaTrader5 package. (Cancel when it asks for a pairing code; the manager does that per customer.)
4. In Windows Power options: never sleep. Optionally add `vps\start_vps.bat` to Startup so it runs after a reboot.

## Adding a customer
1. The customer signs up in the app and opens **Connect MT5** → **Get pairing code** (or you press it for them in Admin).
2. On the VPS, in `C:\quantis-app\vps`:   `python quantis_vps.py add ann`
   It asks for: the pairing code, the customer's MT5 login, server, password (hidden) and symbol suffix.
3. Start/refresh the manager:   `python quantis_vps.py run`   (or `start_vps.bat`). New customers are picked up within seconds.
4. The customer's **Connect MT5** page turns green: Connected.

Other commands: `list`, `remove NAME`. Logs are in `C:\quantis\NAME.log`.

## Safety
- Real-money accounts are blocked unless that customer's settings file has `ALLOW_LIVE=1`. Keep everyone on **demo** first.
- `MAX_LOT` (default 0.5) caps any single order. Lower it for small accounts.
- If a customer's bridge crashes the manager restarts it with a growing delay; other customers are unaffected.

## Passwords — read this
Right now the MT5 password is typed on the VPS and stored in that customer's `.env` file on the VPS disk, in plain text.
That means whoever administers the VPS can read it. This is the interim setup for a few trusted customers.
The "sealed credentials" step (next build) replaces it: the customer's browser encrypts the password so only the VPS can open it.
Use investor/demo accounts for early tests, and tell customers plainly who can reach the server.

## Before taking real customers' money
Check licensing and financial-services rules for managing or automating other people's trading in your country.
