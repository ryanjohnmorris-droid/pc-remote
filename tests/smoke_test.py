"""Start PC Remote in dry-run mode and check the basics work.

Runs both source/server.py and the built root server.py (or the files given on the
command line). Each runs with a throwaway home folder and a free port, so nothing on
this machine is changed. Needs Linux or macOS: on Windows the server would really
press keys and move the mouse.
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(url, data=None, key=None):
    headers = {"X-Key": key} if key is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def check(script):
    print(f"--- {script.relative_to(ROOT)}")
    port = free_port()
    with tempfile.TemporaryDirectory() as home:
        env = dict(os.environ, HOME=home, REMOTE_PORT=str(port), PYTHONUNBUFFERED="1")
        env.pop("APPDATA", None)
        proc = subprocess.Popen([sys.executable, str(script)], env=env, cwd=home,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(100):   # wait up to ~10 s for it to start
                if proc.poll() is not None:
                    raise AssertionError("server stopped early:\n" + proc.stdout.read())
                try:
                    request(base + "/manifest.json")
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise AssertionError("server did not start within 10 s")

            key = json.loads((pathlib.Path(home) / ".config" / "PC Remote" / "config.json").read_text())["key"]

            st, h, body = request(base + "/")
            assert st == 200 and b"<html" in body.lower(), f"phone app page: {st}"
            for f in ("manifest.json", "icon.svg", "icon-192.png"):
                st, _, body = request(f"{base}/{f}")
                assert st == 200 and body, f"{f}: {st}"
            assert request(base + "/no-such-file")[0] == 404, "missing file should be 404"

            assert request(base + "/api/info", b"", "wrong")[0] == 403, "wrong key should be refused"
            assert request(f"{base}/ws?k=wrong")[0] == 403, "wrong key should be refused (GET)"

            st, _, body = request(base + "/api/info", b"", key)
            info = json.loads(body)
            assert st == 200 and info["dryRun"] is True and info["version"], f"/api/info: {st} {info}"
            print("    version", info["version"])

            cmds = [{"t": "move", "dx": 5, "dy": 5}, {"t": "button", "b": "left", "a": "click"},
                    {"t": "scroll", "dy": 3}, {"t": "text", "s": "hi"}, {"t": "key", "k": "enter"}]
            assert request(base + "/api", json.dumps(cmds).encode(), key)[0] == 200, "/api commands"
            for path in ("/api/stats", "/api/media", "/api/apps", "/api/buttons", "/api/windows", "/api/files"):
                st, _, body = request(base + path, b"", key)
                assert st == 200, f"{path}: {st} {body[:200]!r}"
                json.loads(body)
            st, h, body = request(base + "/api/screen", b"", key)
            assert st == 200 and h["Content-Type"].startswith("image/") and body, f"/api/screen: {st}"
            assert proc.poll() is None, "server crashed during the test"
        finally:
            proc.terminate()
            try:
                out = proc.communicate(timeout=5)[0]
            except subprocess.TimeoutExpired:
                proc.kill()
                out = proc.communicate()[0]
            if "Traceback" in out or "command failed" in out:
                print(out)
                raise AssertionError(f"{script.name} printed an error (above)")
    print("    ok")


def main():
    if sys.platform == "win32":
        print("Skipped: on Windows this would really control the PC. Run it on Linux or macOS.")
        return 0
    scripts = [pathlib.Path(a).resolve() for a in sys.argv[1:]] or [ROOT / "source" / "server.py", ROOT / "server.py"]
    failed = 0
    for s in scripts:
        try:
            check(s)
        except AssertionError as e:
            print("    FAILED:", e)
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
