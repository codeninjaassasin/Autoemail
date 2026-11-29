"""Render one captcha solve as a PNG for review.

Reads a JSON description on stdin and writes one image: a banner with the
result (hCaptcha passed true/false, relay caught yes/no, post, proxy, time),
then every round's screenshot with the solver's answer drawn on it (picked
objects in green with their number, the other objects in grey) and the
solver's reason underneath.

stdin: {"out_dir": "...", "url": "...", "proxy": "...", "source": "scrape",
        "signal": "success", "seconds": 72, "relay": false, "steps": "...",
        "rounds": [{"image": "...png", "prompt": "...", "objects": [[x0,y0,x1,y1], ...],
                    "pick": [1, 4], "reason": "...", "seconds": 31.2}]}
stdout: the written file's path.
"""

from __future__ import annotations

import json
import re
import sys
import textwrap
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

GREEN, GREY, RED, INK = (22, 163, 74), (150, 150, 150), (220, 38, 38), (20, 20, 20)


def font(size: int):
    for f in ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Helvetica.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    return ImageFont.load_default()


def round_panel(r: dict, n: int) -> Image.Image:
    try:
        shot = Image.open(r["image"]).convert("RGB")
    except OSError:
        shot = Image.new("RGB", (500, 300), (235, 235, 235))
    d = ImageDraw.Draw(shot)
    f = font(16)
    for i, (x0, y0, x1, y1) in enumerate(r.get("objects") or []):
        picked = i in (r.get("pick") or [])
        col = GREEN if picked else GREY
        d.rectangle((x0, y0, x1, y1), outline=col, width=4 if picked else 1)
        d.rectangle((x0, y0, x0 + 22, y0 + 20), fill=col)
        d.text((x0 + 5, y0 + 1), str(i), fill="white", font=f)
    if r.get("path"):  # drag puzzles: from the chosen piece to the empty cell
        d.line([tuple(r["path"][0]), tuple(r["path"][1])], fill=GREEN, width=4)
    reason = textwrap.fill(f"Round {n}: picked {r.get('pick')} in {r.get('seconds', '?')} s. {r.get('reason', '')}", 70)
    lines = reason.count("\n") + 1
    panel = Image.new("RGB", (max(shot.width, 520), shot.height + 12 + lines * 18), "white")
    panel.paste(shot, (0, 0))
    ImageDraw.Draw(panel).multiline_text((6, shot.height + 6), reason, fill=INK, font=font(14), spacing=3)
    return panel


def main() -> None:
    job = json.loads(sys.stdin.read())
    passed = job.get("signal") == "success"
    relay = bool(job.get("relay"))
    rounds = [round_panel(r, i + 1) for i, r in enumerate(job.get("rounds") or [])]

    head_lines = [
        f"hCaptcha passed: {str(passed).lower()}    relay caught: {'yes' if relay else 'no'}",
        f"solver: {job.get('signal')} in {job.get('seconds')} s    source: {job.get('source', '')}    proxy: {job.get('proxy') or 'none'}",
        f"post: {job.get('url', '')}",
    ]
    if job.get("message"):
        head_lines.append(textwrap.shorten(f"solver said: {job['message']}", 150))
    if job.get("steps"):
        head_lines.append(textwrap.shorten(f"Craigslist reply steps: {job['steps']}", 150))
    if not rounds:
        head_lines.append("No puzzle rounds were recorded (the solver never reached a puzzle).")
    width = max([p.width for p in rounds] + [900])
    banner_h = 20 + 26 * len(head_lines)
    height = banner_h + sum(p.height + 10 for p in rounds)
    img = Image.new("RGB", (width, height), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, width, banner_h - 6), fill=(220, 252, 231) if relay else (254, 243, 199) if passed else (254, 226, 226))
    for i, line in enumerate(head_lines):
        d.text((10, 8 + 26 * i), line, fill=(GREEN if relay else RED) if i == 0 else INK, font=font(20 if i == 0 else 15))
    y = banner_h
    for p in rounds:
        img.paste(p, (0, y))
        y += p.height + 10

    out_dir = Path(job.get("out_dir") or Path.home() / "Desktop" / "Captchatest").expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9-]+", "-", (re.search(r"/d/([^/]+)", job.get("url", "")) or [None, "post"])[1].lower())[:40]
    name = f"{time.strftime('%Y%m%d-%H%M%S')}_{'pass' if passed else 'fail'}_{'relay' if relay else 'norelay'}_{slug}.png"
    path = out_dir / name
    img.save(path)
    print(path)


if __name__ == "__main__":
    main()
