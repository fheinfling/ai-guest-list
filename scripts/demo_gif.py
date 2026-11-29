#!/usr/bin/env python3
"""Render the README demo GIF from the REAL app UI.

Same approach as scripts/screenshots.py (sample seats → the real engine → the real web UI in
headless Chrome), shot at a few moments of one story:

  1. Codex is working on the "Work" seat, which is filling up,
  2. Work is nearly out,
  3. Work ran out: the session moved to "Personal", Work rests until its window resets.

The token usage view is much taller than the popover, so it stays a still (screenshot-usage.png).

    .venv/bin/python scripts/demo_gif.py

Writes docs/assets/demo.gif. Needs Google Chrome and ffmpeg.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import screenshots  # noqa: E402

OUT = screenshots.OUT / "demo.gif"
WIDTH = 560                      # px in the GIF; the shots are 848 px wide (2x)
BACKDROP = "0xc7d4ea"            # the bottom stop of the screenshot backdrop, pads shorter frames

# (scene, view, seconds on screen)
SCENES = [
    (80.0, "popover", 2.0),
    (96.0, "popover", 2.0),
    (None, "popover", 4.0),
]


def main() -> int:
    if not shutil.which("ffmpeg"):
        print("ffmpeg is required (brew install ffmpeg)", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="agl-gif-") as tmp:
        tmp = Path(tmp)
        payloads: dict = {}
        frames = []
        for i, (work_used, view, secs) in enumerate(SCENES):
            if work_used not in payloads:
                payloads[work_used] = screenshots.sample_payload(work_used)
            frames.append((screenshots.shoot(f"f{i}.png", view, payloads[work_used], tmp), secs))
        # Every frame padded to the tallest one, scaled, then one shared palette for the GIF.
        inputs, chains = [], []
        for i, (png, secs) in enumerate(frames):
            inputs += ["-loop", "1", "-t", str(secs), "-i", str(png)]
            chains.append(f"[{i}:v]pad=848:H_MAX:0:0:color={BACKDROP},scale={WIDTH}:-2:flags=lanczos,"
                          f"fps=10,setsar=1[v{i}]")
        tallest = max(_height(png) for png, _ in frames)
        graph = ";".join(c.replace("H_MAX", str(tallest)) for c in chains)
        graph += ";" + "".join(f"[v{i}]" for i in range(len(frames)))
        graph += f"concat=n={len(frames)}:v=1:a=0,split[a][b];[a]palettegen=stats_mode=full[p];"
        graph += "[b][p]paletteuse=dither=sierra2_4a"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", graph,
                        "-loop", "0", str(OUT)], check=True)
    print(f"wrote {OUT.relative_to(screenshots.ROOT)} ({OUT.stat().st_size // 1024} KB)")
    return 0


def _height(png: Path) -> int:
    with png.open("rb") as f:
        head = f.read(24)
    return int.from_bytes(head[20:24], "big")


if __name__ == "__main__":
    raise SystemExit(main())
