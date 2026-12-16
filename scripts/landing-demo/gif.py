"""Make the README's looping GIFs from the landing-page demo clips.

Usage: python scripts/landing-demo/gif.py [scene ...]

Run after ``record.py``. Cuts one task from each ``server/assets/landing/<scene>.webm``
recording, crossfades its end into its start so the loop has no jump, and writes an
800 px, 12 fps GIF to ``docs/media/<scene>.gif``, which neither the server image nor
the package ships. Needs ffmpeg on PATH or at the path in ``FFMPEG``.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "server" / "assets" / "landing"
OUTPUT = ROOT / "docs" / "media"
# Seconds into each recording: the start and end of the one task the GIF shows.
SEGMENTS = {"flow": (1.8, 9.8), "question": (4.5, 12.5), "delivery": (3.0, 11.0)}
FADE, FPS, WIDTH = 0.5, 12, 800
MAX_BYTES, MAX_TOTAL = 5_000_000, 15_000_000


def ffmpeg():
    path = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if not path:
        raise SystemExit("ffmpeg not found: install it or set FFMPEG to its path")
    return path


def make(binary, scene):
    start, end = SEGMENTS[scene]
    length = end - start
    graph = (
        # The screencast has variable frame timing; resample before cutting so the loop keeps its length.
        f"[0:v]fps={FPS},trim=start={start}:end={end},setpts=PTS-STARTPTS,"
        f"scale={WIDTH}:-2:flags=lanczos,split[body][head];"
        f"[head]trim=end={FADE},setpts=PTS-STARTPTS[intro];"
        f"[body]trim=start={FADE},setpts=PTS-STARTPTS[rest];"
        # The loop ends on the frame it starts with, so playback wraps without a jump.
        f"[rest][intro]xfade=transition=fade:duration={FADE}:offset={length - 2 * FADE},split[a][b];"
        "[a]palettegen=stats_mode=diff[palette];"
        "[b][palette]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"
    )
    path = OUTPUT / f"{scene}.gif"
    subprocess.run([binary, "-hide_banner", "-loglevel", "error", "-y", "-i", str(SOURCE / f"{scene}.webm"),
                    "-filter_complex", graph, "-loop", "0", str(path)], check=True)
    size = path.stat().st_size
    print(f"{scene}.gif: {length - FADE:.1f}s loop, {size} bytes", flush=True)
    if size > MAX_BYTES:
        raise SystemExit(f"{scene}.gif is over {MAX_BYTES} bytes")
    return size


def main(scenes):
    binary = ffmpeg()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for scene in scenes:
        if scene not in SEGMENTS:
            raise SystemExit(f"Unknown scene {scene!r}; choose from {', '.join(SEGMENTS)}")
    for scene in scenes or SEGMENTS:
        make(binary, scene)
    total = sum(path.stat().st_size for path in OUTPUT.glob("*.gif"))
    if total > MAX_TOTAL:
        raise SystemExit(f"README GIFs total {total} bytes, over {MAX_TOTAL}")


if __name__ == "__main__":
    main(sys.argv[1:])
