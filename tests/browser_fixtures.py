"""Run the operator browser fixtures in headless Chrome and report PASS/FAIL.

Usage: python tests/browser_fixtures.py [fixture.html ...]
       python tests/browser_fixtures.py --quarantined-only [fixture.html ...]

Serves the repository root on loopback, opens each fixture in a headless
Chrome/Chromium/Edge (``PHALANX_CHROME`` overrides discovery) and polls the
fixture's ``#result`` text over the DevTools protocol. Standard library only.
"""

import argparse
import base64
import functools
import http.server
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ("operator-board-fixture.html", "operator-routes-fixture.html", "operator-create-fixture.html")
BOARD_BREAKPOINTS = (1100, 960, 760, 480, 340)  # operator-board.css, inclusive upper bounds
BOARD_VIEWPORTS = ((1920, False),) + tuple(
    (width, True) for edge in BOARD_BREAKPOINTS for width in (edge + 1, edge)
)
TIMEOUT = 180
# Skipped by the default blocking run; --quarantined-only or an explicit name runs them.
QUARANTINED_FIXTURES = {
    "operator-routes-fixture.html": "quarantined: phalanx item adc5239c8a194334979c09074ee525e7--quarantine-and-root-cause-the-flaky-oper",
}


def find_browser():
    if os.environ.get("PHALANX_CHROME"):
        return os.environ["PHALANX_CHROME"]
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge"):
        if found := shutil.which(name):
            return found
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for base in filter(None, (os.environ.get(key) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"))):
        candidates += [os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                       os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")]
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise SystemExit("No Chrome, Chromium or Edge found; set PHALANX_CHROME")


class Socket:
    """Minimal client-side WebSocket for DevTools text messages."""

    def __init__(self, url):
        parts = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {parts.path} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(1)
            if not chunk:
                raise ConnectionError("DevTools closed during handshake")
            header += chunk
        if b" 101 " not in header.split(b"\r\n", 1)[0]:
            raise ConnectionError(header.decode(errors="replace"))
        self.next_id = 0

    def _read(self, size):
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError("DevTools connection closed")
            data += chunk
        return data

    def send(self, payload):
        data = json.dumps(payload).encode()
        mask = os.urandom(4)
        length = len(data)
        if length < 126:
            header = struct.pack("!BB", 0x81, 0x80 | length)
        elif length < 65536:
            header = struct.pack("!BBH", 0x81, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", 0x81, 0x80 | 127, length)
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def receive(self):
        message = b""
        while True:
            first, second = self._read(2)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            data = self._read(length)
            if first & 0x0F == 0x8:
                raise ConnectionError("DevTools closed the connection")
            if first & 0x0F in (0x0, 0x1, 0x2):
                message += data
                if first & 0x80:
                    return json.loads(message)

    def call(self, method, **params):
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        while True:
            reply = self.receive()
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                return reply["result"]

    def close(self):
        self.sock.close()


def check_board_selection(page, origin):
    def evaluate(expression):
        response = page.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in response:
            raise RuntimeError(response["result"].get("description", expression))
        return response["result"].get("value")

    def mouse(event, x, y, count=1, buttons=1):
        page.call("Input.dispatchMouseEvent", type=event, x=x, y=y, clickCount=count,
                  button="none" if not buttons else "left",
                  buttons=0 if event == "mouseReleased" else buttons)

    def copy():
        return evaluate("""(async () => {
          if (getSelection().isCollapsed || !document.execCommand("copy")) throw Error("Nothing copied");
          const [item] = await navigator.clipboard.read();
          const read = async type => item.types.includes(type) ? (await item.getType(type)).text() : null;
          return [await read("text/plain"), await read("text/html")];
        })()""")

    page.call("Page.bringToFront")
    page.call("Browser.grantPermissions", origin=origin, permissions=["clipboardReadWrite"])
    checks = (
        (".goal", "Explain how to run the dashboard locally.", "triple-click"),
        (".goal", "Explain how to run the dashboard locally.", "drag"),
        (".goal", "Explain how to run", "partial drag"),
        ("div.work-brief li", "Keep the setup steps short.", "drag"),
        (".timeline tbody tr td:last-child", "Review loop", "drag"),
        (".facts code[title^='item ']", "item-que / queue", "drag"),
    )
    failures = []
    for selector, expected, gesture in checks:
        left, right, y = evaluate(f"""(() => {{
          getSelection().removeAllRanges();
          const element = document.querySelector({json.dumps("#detail-queue " + selector)});
          element.scrollIntoView({{block: "center", behavior: "instant"}});
          const range = document.createRange();
          const text = element.firstChild;
          range.setStart(text, 0);
          range.setEnd(text, {len(expected)});
          const rect = range.getBoundingClientRect();
          return [rect.left, rect.right, rect.y + rect.height / 2];
        }})()""")
        if gesture == "triple-click":
            for count in (1, 2, 3):
                mouse("mousePressed", left + 12, y, count)
                mouse("mouseReleased", left + 12, y, count)
        else:
            mouse("mouseMoved", left + 1, y, count=0, buttons=0)
            mouse("mousePressed", left + 1, y)
            for fraction in (0.25, 0.5, 0.75, 1):
                mouse("mouseMoved", left + (right - left) * fraction - 1, y, count=0)
            mouse("mouseReleased", right - 1, y)
        copied, html = copy()
        goal_only = selector == ".goal"
        if copied != expected or (html is None) != goal_only:
            leaks = [label for label in ("Acceptance criteria", "Supporting context", "Observed usage",
                      "Review loop", "Recently closed") if label in (html or "")]
            failures.append(f"{selector} {gesture}: expected {expected!r}, copied {copied!r}, "
                            f"rich HTML present: {html is not None}, extra fields in HTML: {leaks}")
    evaluate("""(() => {
      const detail = document.querySelector("#detail-queue");
      const start = detail.querySelector(".goal").firstChild;
      const end = detail.querySelector("div.work-brief li").firstChild;
      getSelection().setBaseAndExtent(start, 0, end, end.length);
    })()""")
    copied, html = copy()
    if "Keep the setup steps short." not in copied or html is None:
        failures.append("Selection spanning the goal and context did not retain native copy")
    return "FAIL: " + "; ".join(failures) if failures else "PASS"


def run_fixture(port, origin, name, width=800, height=600, *, header_only=False, selection=False, quarantine=None):
    params = {}
    if header_only:
        params["header-only"] = "1"
    if selection:
        params["selection"] = "1"
    if quarantine:
        params["quarantine"] = quarantine
    fixture_url = f"{origin}/tests/{name}" + ("?" + urllib.parse.urlencode(params) if params else "")
    target_url = fixture_url if width == 800 and not params else "about:blank"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(target_url, safe=':/?=&')}", method="PUT")
    with urllib.request.urlopen(request, timeout=30) as response:
        target = json.load(response)
    page = Socket(target["webSocketDebuggerUrl"])
    try:
        if target_url == "about:blank":
            page.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                      deviceScaleFactor=1, mobile=width <= 760)
            if not header_only:
                page.call("Emulation.setEmulatedMedia", features=[
                    {"name": "prefers-reduced-motion", "value": "reduce"}])
            page.call("Page.bringToFront")
            page.call("Page.navigate", url=fixture_url)
        deadline = time.monotonic() + TIMEOUT
        text = ""
        while time.monotonic() < deadline:
            value = page.call("Runtime.evaluate", expression="document.querySelector('#result')?.textContent || ''",
                              returnByValue=True)["result"].get("value", "")
            text = value.strip()
            if selection and text == "READY":
                return check_board_selection(page, origin)
            if text.startswith(("PASS", "FAIL")):
                return text
            time.sleep(0.25)
        return "FAIL: timed out; last result: " + text
    finally:
        page.close()
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{target['id']}", timeout=30).close()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class QuietServer(http.server.ThreadingHTTPServer):
    # Chrome opens several connections at once. With socketserver's default backlog of 5, a
    # brief accept stall makes Windows refuse some, and the page runs without those scripts.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def main(names, *, quarantined_only=False):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    handler = functools.partial(QuietHandler, directory=str(ROOT))
    server = QuietServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    profile = tempfile.mkdtemp(prefix="phalanx-fixtures-")
    browser = subprocess.Popen(
        [find_browser(), "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
         "--window-size=800,600", "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank"]
        + (["--no-sandbox"] if sys.platform.startswith("linux") and os.environ.get("CI") else []),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    failures = 0
    try:
        active_port = Path(profile, "DevToolsActivePort")
        deadline = time.monotonic() + 60
        while True:
            try:
                port_text = active_port.read_text().strip()
            except (FileNotFoundError, PermissionError):
                port_text = ""
            if port_text:
                break
            if time.monotonic() > deadline or browser.poll() is not None:
                raise SystemExit("Browser did not start DevTools")
            time.sleep(0.1)
        port = int(port_text.split()[0])
        if quarantined_only:
            for name in names or (FIXTURES[0], *QUARANTINED_FIXTURES):
                if name == FIXTURES[0]:
                    outcome = run_fixture(port, origin, name, 1920, quarantine="only")
                    print(f"{name} (1920px, quarantine): {outcome}", flush=True)
                    failures += outcome != "PASS: Staleness does not change collapsed rows"
                else:
                    outcome = run_fixture(port, origin, name)
                    print(f"{name} (800px, quarantine): {outcome}", flush=True)
                    failures += not outcome.startswith("PASS")
            return int(failures > 0)
        for name in names or FIXTURES:
            if not names and name in QUARANTINED_FIXTURES:
                print(f"{name} (800px): SKIP: {QUARANTINED_FIXTURES[name]}", flush=True)
                continue
            viewports = BOARD_VIEWPORTS if name == "operator-board-fixture.html" else ((800, False),)
            for width, header_only in viewports:
                quarantine = "skip" if name == FIXTURES[0] and width == 1920 else None
                outcome = run_fixture(port, origin, name, width, header_only=header_only, quarantine=quarantine)
                print(f"{name} ({width}px): {outcome}", flush=True)
                failures += not outcome.startswith("PASS")
            if name == "operator-board-fixture.html":
                outcome = run_fixture(port, origin, name, selection=True)
                print(f"{name} (native selection): {outcome}", flush=True)
                failures += not outcome.startswith("PASS")
    finally:
        browser.terminate()
        try:
            browser.wait(timeout=30)
        except subprocess.TimeoutExpired:
            browser.kill()
        server.shutdown()
        shutil.rmtree(profile, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*")
    parser.add_argument("--quarantined-only", action="store_true")
    args = parser.parse_args()
    if args.quarantined_only and not set(args.names) <= {FIXTURES[0], *QUARANTINED_FIXTURES}:
        parser.error("--quarantined-only accepts only quarantined fixture names")
    sys.exit(main(args.names, quarantined_only=args.quarantined_only))
