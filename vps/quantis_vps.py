"""
quantis_vps.py — run one QUANTIS bridge per customer on a Windows VPS.

    python quantis_vps.py add NAME      set up a customer (own MT5 terminal + pairing)
    python quantis_vps.py run           start every customer's bridge and keep them alive
    python quantis_vps.py list          show customers
    python quantis_vps.py remove NAME   stop using a customer (their folder is kept, key is dropped)

Layout (default C:\\quantis):
    terminals\\NAME\\     a private "portable" copy of MetaTrader 5 for that customer
    customers\\NAME.env   that customer's bridge settings (BRIDGE_KEY, MT5 login ...)

Every customer gets their own terminal and their own bridge process, so one
customer's problem or account never touches another's.
"""
from __future__ import annotations

import getpass, json, os, shutil, subprocess, sys, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(os.path.dirname(HERE), "bridge", "quantis_bridge.py")
if not os.path.exists(BRIDGE):
    BRIDGE = os.path.join(HERE, "quantis_bridge.py")
ROOT = os.getenv("QUANTIS_ROOT", r"C:\quantis" if os.name == "nt" else os.path.expanduser("~/quantis"))
MT5_SRC = os.getenv("MT5_SRC", r"C:\Program Files\MetaTrader 5")
BACKEND = os.getenv("BACKEND_URL", "https://forextradingmanager-backend.onrender.com").rstrip("/")


def cdir(): return os.path.join(ROOT, "customers")
def tdir(name): return os.path.join(ROOT, "terminals", name)
def envp(name): return os.path.join(cdir(), f"{name}.env")


def log(msg): print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def read_env(path) -> dict:
    out = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8-sig"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1); out[k.strip()] = v.strip()
    return out


def write_env(path, d: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# QUANTIS customer bridge settings — keep private\n")
        for k, v in d.items(): f.write(f"{k}={v}\n")
    try: os.chmod(path, 0o600)
    except OSError: pass


def customers() -> list[str]:
    if not os.path.isdir(cdir()): return []
    return sorted(f[:-4] for f in os.listdir(cdir()) if f.endswith(".env"))


def valid_name(n: str) -> bool:
    return bool(n) and all(c.isalnum() or c in "-_" for c in n)


def redeem(code: str) -> str:
    req = urllib.request.Request(f"{BACKEND}/api/bridge/redeem", data=json.dumps({"code": code}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())["key"]
    except urllib.error.HTTPError as e:
        try: msg = json.loads(e.read()).get("detail", e.reason)
        except Exception: msg = e.reason
        sys.exit(f"Pairing failed: {msg}")


def cmd_add(name: str):
    if not valid_name(name): sys.exit("Use letters, numbers, - or _ for the customer name.")
    if os.path.exists(envp(name)): sys.exit(f"{name} already exists. Use 'remove {name}' first.")
    if not os.path.isdir(MT5_SRC): sys.exit(f"MetaTrader 5 not found at {MT5_SRC}. Install it first, or set MT5_SRC.")
    print(f"Adding customer '{name}'. The customer generates a pairing code in the app (Connect MT5).")
    code = input("Pairing code: ").strip()
    key = redeem(code)
    print("MT5 account of this customer (demo first!):")
    login = input("  MT5 login (number): ").strip()
    server = input("  MT5 server (e.g. Exness-MT5Trial9): ").strip()
    pw = getpass.getpass("  MT5 password (hidden): ")
    suffix = input("  Symbol suffix (e.g. m for Exness Standard, blank if none) []: ").strip()
    if not login.isdigit(): sys.exit("Login must be a number.")
    dst = tdir(name)
    if not os.path.isdir(dst):
        log(f"Copying a private MT5 terminal for {name} …")
        shutil.copytree(MT5_SRC, dst)
    write_env(envp(name), {
        "BACKEND_URL": BACKEND, "BRIDGE_KEY": key,
        "MT5_PATH": os.path.join(dst, "terminal64.exe"), "MT5_PORTABLE": "1",
        "MT5_LOGIN": login, "MT5_SERVER": server, "MT5_PASSWORD": pw,
        "SYMBOL_SUFFIX": suffix, "MAX_LOT": os.getenv("MAX_LOT", "0.5"),
    })
    print(f"Done. '{name}' will start with:  python quantis_vps.py run")


def cmd_list():
    names = customers()
    if not names: print("No customers yet."); return
    for n in names:
        e = read_env(envp(n))
        print(f"{n:20} login {e.get('MT5_LOGIN','?'):>12}  {e.get('MT5_SERVER','?')}  live={'yes' if e.get('ALLOW_LIVE')=='1' else 'no (demo only)'}")


def cmd_remove(name: str):
    p = envp(name)
    if not os.path.exists(p): sys.exit("No such customer.")
    os.replace(p, p + ".removed")
    print(f"{name} is no longer started. Their terminal folder was kept; delete it by hand when you are sure.")


def _start(name: str) -> subprocess.Popen:
    env = dict(os.environ, ENV_FILE=envp(name))
    return subprocess.Popen([sys.executable, BRIDGE], env=env, cwd=os.path.dirname(BRIDGE),
                            stdout=open(os.path.join(ROOT, f"{name}.log"), "a", encoding="utf-8"), stderr=subprocess.STDOUT)


def cmd_run(poll=5.0, max_loops=None):
    os.makedirs(ROOT, exist_ok=True)
    procs: dict[str, subprocess.Popen] = {}
    nextstart: dict[str, float] = {}
    started: dict[str, float] = {}
    delay: dict[str, float] = {}
    loops = 0
    log(f"Supervising customers in {ROOT}. Ctrl+C to stop.")
    try:
        while True:
            names = set(customers())
            for n in list(procs):                      # removed customers: stop their bridge
                if n not in names:
                    procs.pop(n).terminate(); log(f"{n}: removed, stopped")
            for n in names:
                p = procs.get(n)
                if p is not None and p.poll() is None:
                    continue
                if p is not None:                      # it exited: back off, then restart
                    if time.time() - started.get(n, 0) > 600: delay[n] = 2     # it had run healthily for a while
                    delay[n] = min(delay.get(n, 2) * 2, 300)
                    nextstart[n] = time.time() + delay[n]
                    log(f"{n}: bridge exited (code {p.returncode}); restart in {int(delay[n])}s — see {n}.log")
                    procs[n] = None
                if time.time() >= nextstart.get(n, 0):
                    procs[n] = _start(n); started[n] = time.time(); log(f"{n}: bridge started")
                    delay.setdefault(n, 2)
            loops += 1
            if max_loops and loops >= max_loops: break
            time.sleep(poll)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs.values():
            if p is not None and p.poll() is None: p.terminate()
        log("stopped")


def main():
    a = sys.argv[1:]
    if a[:1] == ["add"] and len(a) == 2: cmd_add(a[1])
    elif a[:1] == ["run"]: cmd_run()
    elif a[:1] == ["list"]: cmd_list()
    elif a[:1] == ["remove"] and len(a) == 2: cmd_remove(a[1])
    else: print(__doc__)


if __name__ == "__main__":
    main()
