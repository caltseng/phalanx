"""Record the landing-page demo clips from the real Scribe board with fictional data.

Usage: python scripts/landing-demo/record.py [scene ...]
       python scripts/landing-demo/record.py og     # social card only

Serves the repository on loopback, mounts ``server/assets/operator-board.js`` in
``scripts/landing-demo/demo.html`` with scripted fictional work items (no server,
tokens or owner data), captures a headless Chrome screencast and re-encodes it to
WebM (and MP4 when the browser can) inside Chrome. Writes clips, WebP posters and
WebVTT captions to ``server/assets/landing/``. Standard library only; reuses the
DevTools client from ``tests/browser_fixtures.py``.
"""

import base64
import functools
import http.server
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from browser_fixtures import Socket, find_browser  # noqa: E402

OUTPUT = ROOT / "server" / "assets" / "landing"
SCENES = ("flow", "question", "delivery")
WIDTH, HEIGHT = 1280, 640
FORMATS = (("webm", "video/webm;codecs=vp9"), ("mp4", "video/mp4;codecs=avc1.42E01E"))


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class QuietServer(http.server.ThreadingHTTPServer):
    # Chrome opens several connections at once; Windows refuses those beyond the default backlog of 5.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def open_page(port, url):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{url}", method="PUT")
    with urllib.request.urlopen(request, timeout=30) as response:
        target = json.load(response)
    return target, Socket(target["webSocketDebuggerUrl"])


def close_page(port, target, page):
    page.close()
    urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{target['id']}", timeout=30).close()


def wait_for(page, expression, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if page.call("Runtime.evaluate", expression=expression, returnByValue=True)["result"].get("value"):
            return
        time.sleep(0.1)
    raise RuntimeError("Timed out waiting for " + expression)


def capture(port, origin, scene, theme):
    target, page = open_page(port, "about:blank")
    try:
        page.call("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT, deviceScaleFactor=1, mobile=False)
        page.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme},
                                                          {"name": "prefers-reduced-motion", "value": "no-preference"}])
        page.call("Page.enable")
        page.call("Page.navigate", url=f"{origin}/scripts/landing-demo/demo.html?scene={scene}&theme={theme}")
        wait_for(page, "window.demoReady === true")
        time.sleep(0.8)
        page.call("Page.startScreencast", format="jpeg", quality=90, maxWidth=WIDTH, maxHeight=HEIGHT)
        page.next_id += 1
        play_id = page.next_id
        started = time.time()
        page.send({"id": play_id, "method": "Runtime.evaluate",
                   "params": {"expression": "window.demo.play()", "awaitPromise": True}})
        frames = []
        while True:
            message = page.receive()
            if message.get("method") == "Page.screencastFrame":
                params = message["params"]
                frames.append({"data": params["data"], "at": params["metadata"]["timestamp"]})
                page.next_id += 1
                page.send({"id": page.next_id, "method": "Page.screencastFrameAck",
                           "params": {"sessionId": params["sessionId"]}})
            elif message.get("id") == play_id:
                if "error" in message or message["result"].get("exceptionDetails"):
                    raise RuntimeError(f"{scene} failed: {message}")
                break
        ended = time.time()
        page.call("Page.stopScreencast")
        values = page.call("Runtime.evaluate", expression="({cues: window.demo.cues, poster: window.demo.posterAt()})",
                           returnByValue=True)["result"]["value"]
    finally:
        close_page(port, target, page)
    first = frames[0]["at"]
    # Keep at most ~30 fps; a later frame in the same slot replaces an earlier one.
    frames = list({round((frame["at"] - first) * 30): frame for frame in frames}.values())
    duration = ended - first + 0.4
    for frame in frames:
        frame["at"] -= first
    offset = started - first
    poster_at = duration if values["poster"] is None else values["poster"] + offset
    poster = min(frames, key=lambda frame: abs(frame["at"] - poster_at))["data"]
    return frames, duration, poster, [{**cue, "at": max(0.0, cue["at"] + offset)} for cue in values["cues"]]


def encode(port, origin, frames, duration, mime, poster):
    """Return (video bytes or None when unsupported, WebP poster bytes)."""
    target, page = open_page(port, f"{origin}/scripts/landing-demo/encode.html")
    try:
        wait_for(page, "typeof window.encode === 'function'")
        still = page.call("Runtime.evaluate", expression=f"window.poster({json.dumps(poster)}, {WIDTH}, {HEIGHT})",
                          awaitPromise=True, returnByValue=True)["result"]["value"]
        if not page.call("Runtime.evaluate", expression=f"MediaRecorder.isTypeSupported({json.dumps(mime)})",
                         returnByValue=True)["result"]["value"]:
            return None, base64.b64decode(still)
        for frame in frames:
            page.call("Runtime.evaluate", expression=f"window.frames_.push({json.dumps(frame)})")
        options = json.dumps({"width": WIDTH, "height": HEIGHT, "duration": duration, "mime": mime, "bitrate": 300_000})
        result = page.call("Runtime.evaluate", expression=f"window.encode({options})",
                           awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        return base64.b64decode(result["result"]["value"]), base64.b64decode(still)
    finally:
        close_page(port, target, page)


def vtt(cues, duration):
    stamp = lambda seconds: f"{int(seconds // 60):02d}:{seconds % 60:06.3f}"
    lines = ["WEBVTT", ""]
    for index, cue in enumerate(cues):
        end = cues[index + 1]["at"] if index + 1 < len(cues) else duration
        lines += [str(index + 1), f"{stamp(cue['at'])} --> {stamp(max(end, cue['at'] + 0.5))}", cue["text"], ""]
    return "\n".join(lines)


def screenshot(port, url, width, height, path, *, theme="light", full=False, reduced=False):
    target, page = open_page(port, "about:blank")
    try:
        page.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=width < 700)
        page.call("Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": theme},
            {"name": "prefers-reduced-motion", "value": "reduce" if reduced else "no-preference"}])
        page.call("Page.enable")
        page.call("Page.navigate", url=url)
        wait_for(page, "document.readyState === 'complete'")
        time.sleep(1.5)
        options = {"format": "png"}
        if full:
            size = page.call("Page.getLayoutMetrics")["cssContentSize"]
            options.update(captureBeyondViewport=True,
                           clip={"x": 0, "y": 0, "width": width, "height": size["height"], "scale": 1})
        Path(path).write_bytes(base64.b64decode(page.call("Page.captureScreenshot", **options)["data"]))
    finally:
        close_page(port, target, page)


def main(scenes):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    handler = functools.partial(QuietHandler, directory=str(ROOT))
    server = QuietServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    profile = tempfile.mkdtemp(prefix="phalanx-landing-")
    browser = subprocess.Popen(
        [find_browser(), "--headless=new", "--no-first-run", "--no-default-browser-check", "--hide-scrollbars",
         "--force-color-profile=srgb", "--remote-debugging-port=0", "--user-data-dir=" + profile,
         f"--window-size={WIDTH},{HEIGHT}", "--autoplay-policy=no-user-gesture-required", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        active = Path(profile, "DevToolsActivePort")
        deadline = time.monotonic() + 60
        while not active.exists() or not active.read_text().strip():
            if time.monotonic() > deadline or browser.poll() is not None:
                raise SystemExit("Browser did not start DevTools")
            time.sleep(0.1)
        port = int(active.read_text().split()[0])
        if scenes == ["og"]:
            screenshot(port, f"{origin}/scripts/landing-demo/og.html", 1200, 630, OUTPUT / "og.png")
            print("og.png", (OUTPUT / "og.png").stat().st_size, flush=True)
            return
        for scene in scenes or SCENES:
            frames, duration, poster, cues = capture(port, origin, scene, "light")
            (OUTPUT / f"{scene}.vtt").write_text(vtt(cues, duration), encoding="utf-8", newline="\n")
            sizes = {}
            for extension, mime in FORMATS:
                video, still = encode(port, origin, frames, duration, mime, poster)
                (OUTPUT / f"{scene}.webp").write_bytes(still)
                sizes["webp"] = len(still)
                path = OUTPUT / f"{scene}.{extension}"
                if video is None:
                    path.unlink(missing_ok=True)
                    continue
                path.write_bytes(video)
                sizes[extension] = len(video)
            print(f"{scene}: {len(frames)} frames, {duration:.1f}s, bytes {sizes}", flush=True)
    finally:
        browser.terminate()
        try:
            browser.wait(timeout=30)
        except subprocess.TimeoutExpired:
            browser.kill()
        server.shutdown()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv[1:])
