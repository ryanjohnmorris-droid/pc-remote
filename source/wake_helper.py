"""
PC Remote - Wake PC helper.

A PC that is turned off can't run PC Remote, so it can't hear your phone.
This small helper runs on something at home that is always on (a Raspberry Pi,
a NAS, an old laptop, another PC...) and turns your PC on for you with
Wake-on-LAN. It gives your phone a "Wake PC" page.

Run it:          python3 wake_helper.py
First time:      paste your PC Remote link when it asks (the PC must be on).
Then:            PC Remote on your phone > More > Settings > Wake PC shows the
                 Wake PC page. Open it and add it to your Home Screen.

Other commands:  python3 wake_helper.py --add LINK   add another PC
                 python3 wake_helper.py --wake       wake all PCs now
                 python3 wake_helper.py --list       show the PCs it knows
                 python3 wake_helper.py --background  run without asking anything

Uses only the Python standard library.
"""

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote
from urllib.request import Request, urlopen

VERSION = "1.0"
PORT = int(os.environ.get("WAKE_PORT", "8766"))
CONFIG = Path(os.environ.get("WAKE_CONFIG", Path.home() / ".pc-remote-wake.json"))
BACKGROUND = "--background" in sys.argv
LOCK = threading.Lock()


# ==========================================================================
# Settings: our own key + the PCs we can wake
# ==========================================================================
def load():
    try:
        cfg = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    if not cfg.get("key"):
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
        cfg["key"] = "".join(secrets.choice(alphabet) for _ in range(10))
    cfg.setdefault("pcs", [])
    return cfg


def save(cfg):
    tmp = CONFIG.with_name(CONFIG.name + ".tmp")
    clean = dict(cfg, pcs=[{k: v for k, v in p.items() if not k.startswith("_")} for p in cfg.get("pcs", [])])
    tmp.write_text(json.dumps(clean, indent=1))
    tmp.replace(CONFIG)
    try:
        os.chmod(CONFIG, 0o600)   # it holds the PC Remote keys
    except OSError:
        pass


CFG = load()
KEY = CFG["key"]


# ==========================================================================
# Network bits
# ==========================================================================
def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packets are sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def is_ts(ip):
    try:
        a, b = (int(x) for x in ip.split(".")[:2])
        return a == 100 and 64 <= b <= 127
    except ValueError:
        return False


def tailscale_ip():
    """Our Tailscale address, if this device has Tailscale. Then the Wake PC page
    works away from home too (Tailscale on on the phone)."""
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if is_ts(ip):
                return ip
    except OSError:
        pass
    for exe in ("tailscale", r"C:\Program Files\Tailscale\tailscale.exe"):
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, timeout=4).stdout.decode().split()
            if out and is_ts(out[0]):
                return out[0]
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def my_links():
    home = f"http://{lan_ip()}:{PORT}/?k={KEY}"
    ts = tailscale_ip()
    return home, (f"http://{ts}:{PORT}/?k={KEY}" if ts else None)


def magic_packet(mac):
    hexmac = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(hexmac) != 12:
        raise ValueError("bad MAC address: " + mac)
    return b"\xff" * 6 + bytes.fromhex(hexmac) * 16


def send_wake(pc):
    """Send the Wake-on-LAN 'magic packet' for every network card of this PC.
    It goes to the whole home network (broadcast), because a PC that is off
    has no working IP address."""
    targets = {"255.255.255.255"}
    me = lan_ip()
    if me.count(".") == 3 and not me.startswith("127."):
        # most home networks are x.x.x.0/24; some routers only pass this kind  (GUESS: /24)
        targets.add(me.rsplit(".", 1)[0] + ".255")
    if pc.get("ip"):
        targets.add(pc["ip"])        # in case the router still remembers it
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):           # UDP can get lost: send a few times
            for mac in pc.get("macs", []):
                pkt = magic_packet(mac)
                for host in targets:
                    for port in (9, 7):
                        try:
                            s.sendto(pkt, (host, port))
                            sent += 1
                        except OSError:
                            pass
            time.sleep(0.1)
    return sent


def pc_api(pc, path, body=None, timeout=4):
    req = Request(f"http://{pc['ip']}:{pc['port']}{path}", data=json.dumps(body or {}).encode(),
                  headers={"X-Key": pc["key"], "Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def is_on(pc, timeout=1.0):
    """Is PC Remote answering? (So the PC is on and ready.)"""
    try:
        with socket.create_connection((pc["ip"], pc["port"]), timeout=timeout):
            return True
    except OSError:
        pass
    # its address may have changed; try its name now and then  (GUESS: works on many home routers)
    if time.time() - pc.get("_named", 0) < 60:
        return False
    pc["_named"] = time.time()
    try:
        ip = socket.gethostbyname(pc["name"])
        if ip != pc["ip"] and not ip.startswith("127."):
            with socket.create_connection((ip, pc["port"]), timeout=timeout):
                with LOCK:
                    pc["ip"] = ip
                    save(CFG)
                return True
    except OSError:
        pass
    return False


# ==========================================================================
# Pairing with a PC: from its PC Remote link we learn its name and MAC
# ==========================================================================
def parse_link(link):
    u = urlparse(link.strip())
    key = parse_qs(u.query).get("k", [""])[0]
    if u.scheme not in ("http", "https") or not u.hostname or not key:
        raise ValueError("That doesn't look like a PC Remote link. It looks like http://192.168.1.20:8765/?k=abc...")
    return u.hostname, u.port or 8765, key


def sync(pc, quiet=True):
    """Ask the PC (while it's on) for its latest details, and tell it where we are."""
    info = pc_api(pc, "/api/wakeinfo")
    about = pc_api(pc, "/api/info")
    macs = [a["mac"] for a in info.get("adapters", []) if a.get("mac")]
    with LOCK:
        pc["name"] = info.get("name") or pc.get("name") or "PC"
        if macs:
            pc["macs"] = macs
        pc["ip"] = info.get("ip") or pc["ip"]
        pc["home"] = about.get("home") or pc.get("home")
        pc["away"] = about.get("away") or pc.get("away")
        pc["wired"] = info.get("wiredConnected")
        pc["fastStartup"] = info.get("fastStartup")
        pc["synced"] = int(time.time())
        save(CFG)
    home, away = my_links()
    try:
        pc_api(pc, "/api/wakehelper", {"url": home, "away": away, "host": socket.gethostname()})
    except OSError:
        if not quiet:
            print(" (Couldn't tell the PC about this helper. Update PC Remote on the PC to 2.4 or newer.)")
    return pc


def add_pc(link):
    host, port, key = parse_link(link)
    pc = {"name": host, "ip": host, "port": port, "key": key, "macs": []}
    try:
        sync(pc, quiet=False)
    except OSError as e:
        code = getattr(e, "code", None)
        if code == 403:
            raise ValueError("The PC said the key is wrong. Copy the link again.")
        if code == 404:
            raise ValueError("PC Remote on the PC is too old. Update it to version 2.4 or newer.")
        raise ValueError(f"Couldn't reach the PC at {host}:{port}. Is it on, with PC Remote running? ({e})")
    if not pc["macs"]:
        raise ValueError("The PC didn't report a network card it can be woken through.")
    with LOCK:
        CFG["pcs"] = [p for p in CFG["pcs"] if p.get("key") != key] + [pc]
        save(CFG)
    return pc


def _sync_loop():
    """Every few minutes, refresh details from PCs that are on (their address can change)."""
    while True:
        for pc in list(CFG["pcs"]):
            if is_on(pc):
                try:
                    sync(pc)
                except (OSError, ValueError):
                    pass
        time.sleep(300)


# ==========================================================================
# The phone page
# ==========================================================================
PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Wake PC">
<meta name="theme-color" content="#111318">
<link rel="icon" href="/icon.svg">
<link rel="manifest" href="/manifest.json">
<title>Wake PC</title>
<style>
  :root { --bg:#111318; --card:#1c1f26; --text:#f2f4f8; --muted:#9aa3b2; --on:#30a46c; --btn:#3a7afe; --off:#5b6270; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:17px/1.4 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
         padding: calc(env(safe-area-inset-top) + 20px) 16px calc(env(safe-area-inset-bottom) + 20px); }
  h1 { font-size:24px; margin:0 0 4px; }
  .sub { color:var(--muted); margin:0 0 20px; font-size:15px; }
  .pc { background:var(--card); border-radius:18px; padding:18px; margin-bottom:14px; }
  .top { display:flex; align-items:center; gap:10px; margin-bottom:14px; }
  .dot { width:12px; height:12px; border-radius:50%; background:var(--off); flex:none; }
  .dot.on { background:var(--on); box-shadow:0 0 10px var(--on); }
  .dot.wait { background:#f5a524; animation:blink 1s infinite; }
  @keyframes blink { 50% { opacity:.3; } }
  .name { font-weight:700; font-size:19px; flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .state { color:var(--muted); font-size:15px; }
  button, a.btn { display:block; width:100%; border:0; border-radius:14px; padding:16px; font:inherit; font-weight:700;
         text-align:center; text-decoration:none; color:#fff; background:var(--btn); cursor:pointer; }
  button:active, a.btn:active { transform:scale(.98); }
  button[disabled] { opacity:.5; }
  a.btn.go { background:var(--on); }
  .hint { color:var(--muted); font-size:14px; margin:10px 0 0; }
  .warn { color:#f5a524; font-size:14px; margin:10px 0 0; }
  #msg { text-align:center; color:var(--muted); }
</style>
</head><body>
<h1>⚡ Wake PC</h1>
<p class="sub" id="sub">Turn your PC on from your phone.</p>
<div id="list"></div>
<p id="msg"></p>
<script>
const $ = s => document.querySelector(s);
const KEY = new URLSearchParams(location.search).get("k") || localStorage.getItem("wakeKey") || "";
try { if (KEY) localStorage.setItem("wakeKey", KEY); } catch {}
const away = /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(location.hostname);
const waking = {};   // pc index -> time we pressed Wake
let pcs = [], opened = false;

async function api(path) {
  const r = await fetch(path, { method: "POST", headers: { "X-Key": KEY } });
  if (r.status === 403) throw new Error("key");
  if (!r.ok) throw new Error("error " + r.status);
  return r.json();
}
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const linkFor = p => (away ? p.away || p.home : p.home || p.away);

function render() {
  const list = $("#list");
  list.replaceChildren();
  if (!pcs.length) { $("#msg").textContent = "No PCs yet. On the helper device, run wake_helper.py and paste your PC Remote link."; return; }
  $("#msg").textContent = "";
  pcs.forEach((p, i) => {
    const card = el("div", "pc"), top = el("div", "top"), dot = el("span", "dot");
    const since = waking[i] ? Math.round((Date.now() - waking[i]) / 1000) : null;
    let state;
    if (p.on) { dot.classList.add("on"); state = "On"; }
    else if (since != null) { dot.classList.add("wait"); state = `Starting… ${since}s`; }
    else state = "Off or asleep";
    top.append(dot, el("span", "name", p.name), el("span", "state", state));
    card.append(top);
    if (p.on) {
      const go = el("a", "btn go", "Open PC Remote");
      const url = linkFor(p);
      if (url) go.href = url; else go.removeAttribute("href");
      card.append(go);
    } else {
      const b = el("button", "", since != null ? "Send again" : "Wake PC");
      b.addEventListener("click", () => wake(i, b));
      card.append(b);
      if (since != null && since > 120)
        card.append(el("p", "warn", "This is taking long. If the PC doesn't turn on, check the setup steps (Ethernet cable, BIOS, Fast Startup)."));
      else if (since != null)
        card.append(el("p", "hint", "Most PCs take 20 to 60 seconds to start. PC Remote opens by itself when it's ready."));
      else if (p.wired === false)
        card.append(el("p", "warn", "This PC was on Wi-Fi last time. Waking usually only works with an Ethernet cable."));
    }
    list.append(card);
  });
}

async function refresh() {
  if (!KEY) { $("#msg").textContent = "This link is missing its key. Open the Wake PC link from PC Remote (More → Settings → Wake PC)."; return; }
  try {
    pcs = await api("/api/state");
    pcs.forEach((p, i) => {
      if (p.on && waking[i]) {
        delete waking[i];
        const url = linkFor(p);
        if (url && !opened && !document.hidden) { opened = true; location.href = url; }
      }
    });
    render();
  } catch (e) {
    $("#msg").textContent = e.message === "key" ? "Wrong key. Open the Wake PC link from PC Remote again." : "Can't reach the Wake PC helper.";
  }
}

async function wake(i, b) {
  b.disabled = true; b.textContent = "Sending…";
  try {
    await api("/api/wake?pc=" + i);
    if (navigator.vibrate) navigator.vibrate(20);
    waking[i] = waking[i] || Date.now();
  } catch { $("#msg").textContent = "Couldn't send. Is the helper still running?"; }
  render();
}

if (away) $("#sub").textContent = "Turn your PC on from anywhere (Tailscale on).";
refresh();
setInterval(() => { if (!document.hidden) { if (Object.keys(waking).length) refresh(); else render(); } }, 1000);
setInterval(() => { if (!document.hidden && !Object.keys(waking).length) refresh(); }, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
</script>
</body></html>
"""

ICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100" rx="22" '
        'fill="#111318"/><path d="M57 12 27 56h20l-6 32 32-46H52z" fill="#f5a524"/></svg>')
MANIFEST = json.dumps({"name": "Wake PC", "short_name": "Wake PC", "display": "standalone",
                       "background_color": "#111318", "theme_color": "#111318",
                       "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", ""):
            return self._reply(200, PAGE.encode(), "text/html; charset=utf-8")
        if path == "/icon.svg":
            return self._reply(200, ICON.encode(), "image/svg+xml")
        if path == "/manifest.json":
            return self._reply(200, MANIFEST.encode(), "application/manifest+json")
        self._reply(404, b"not found")

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0) or 0)
        if 0 < n < 100_000:
            self.rfile.read(n)
        if not secrets.compare_digest(self.headers.get("X-Key", ""), KEY):
            return self._reply(403, b"bad key")
        pcs = list(CFG["pcs"])
        if u.path == "/api/state":
            with ThreadPoolExecutor(max(1, len(pcs))) as ex:
                on = list(ex.map(is_on, pcs))
            out = [{"name": p.get("name", "PC"), "on": o, "home": p.get("home"), "away": p.get("away"),
                    "wired": p.get("wired")} for p, o in zip(pcs, on)]
            return self._reply(200, json.dumps(out).encode(), "application/json")
        if u.path == "/api/wake":
            try:
                pc = pcs[int(parse_qs(u.query).get("pc", ["0"])[0])]
            except (ValueError, IndexError):
                return self._reply(404, b"no such PC")
            sent = send_wake(pc)
            print(time.strftime(" %H:%M:%S ") + f"Wake sent to {pc.get('name')} ({', '.join(pc.get('macs', []))})", flush=True)
            return self._reply(200, json.dumps({"sent": sent}).encode(), "application/json")
        self._reply(404, b"not found")


# ==========================================================================
# Start
# ==========================================================================
def ask_for_pc():
    print(" First, pair it with your PC (the PC must be on, with PC Remote running).")
    print(" Paste your PC Remote link. You'll find it in the black PC Remote window")
    print(" on the PC, or on your phone in PC Remote > More > Settings > Wake PC.\n")
    while True:
        try:
            link = input(" PC Remote link: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not link:
            return None
        try:
            pc = add_pc(link)
            print(f"\n Paired with {pc['name']}  (network card: {', '.join(pc['macs'])})\n")
            return pc
        except ValueError as e:
            print(" " + str(e) + "\n")


def main():
    args = [a for a in sys.argv[1:] if a != "--background"]
    if args[:1] == ["--add"] and len(args) > 1:
        try:
            pc = add_pc(args[1])
            print(f"Paired with {pc['name']} ({', '.join(pc['macs'])})")
        except ValueError as e:
            sys.exit(str(e))
        return
    if args[:1] == ["--list"]:
        for p in CFG["pcs"]:
            print(f"{p.get('name')}: {p.get('ip')}:{p.get('port')}  MAC {', '.join(p.get('macs', []))}")
        return
    if args[:1] == ["--wake"]:
        for p in CFG["pcs"]:
            send_wake(p)
            print("Wake sent to", p.get("name"))
        return
    save(CFG)   # keep our key the same from now on
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        sys.exit(f"Port {PORT} is busy. Is the Wake PC helper already running?")
    if not CFG["pcs"] and not BACKGROUND:
        print("=" * 62)
        print(" PC Remote - Wake PC helper " + VERSION)
        print("=" * 62)
        ask_for_pc()
    for pc in CFG["pcs"]:     # let each PC know where we are (so the phone app can show our link)
        try:
            sync(pc)
        except (OSError, ValueError):
            pass
    threading.Thread(target=_sync_loop, daemon=True).start()
    home, away = my_links()
    if not BACKGROUND:
        print("=" * 62)
        print(" Wake PC helper is running. Keep this window open.")
        print(" PCs: " + (", ".join(p.get("name", "PC") for p in CFG["pcs"]) or "none yet"))
        print("\n On your phone: PC Remote > More > Settings > Wake PC, then tap")
        print(" 'Open Wake PC page' and add it to your Home Screen. Or type:\n")
        print("   " + home)
        if away:
            print("\n Away from home (Tailscale on):\n\n   " + away)
        print("=" * 62, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
