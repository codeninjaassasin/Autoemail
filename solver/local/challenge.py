"""Turn an hCaptcha challenge screenshot into the pieces the eyes look at.

hcaptcha-challenger saves each round as `<id>_<n>_challenge_view.png`: the
teal header with the prompt (and, for some prompts, an example picture at the
top right), then either a 3x3 grid of tiles (image_label_binary) or one
canvas with objects pasted on a noisy collage (image_label_area_select).

Neither eye can find objects by itself, so this module cuts them out with
plain image processing:
- grid: the nine tiles, from the light gaps between them (or, when the
  photos are out of line, from the tiles the panel clearly separates);
- canvas: the canvas rectangle, then objects as regions with much more
  fine detail than the blurred collage behind them;
- example: the picture in the header, if there is one.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

# hCaptcha swaps Latin letters for look-alikes from other scripts so naive
# text matching fails ("Сlick on tһe food"). Map the common ones back.
HOMOGLYPHS = str.maketrans({
    "А": "A", "В": "B", "С": "C", "Е": "E", "Н": "H", "І": "I", "Ј": "J", "К": "K", "М": "M", "О": "O",
    "Р": "P", "Ѕ": "S", "Т": "T", "Х": "X", "Υ": "Y", "а": "a", "с": "c", "е": "e", "һ": "h", "і": "i",
    "ј": "j", "ԁ": "d", "ϳ": "j", "ӏ": "l", "о": "o", "р": "p", "ԛ": "q", "ѕ": "s", "ԝ": "w", "х": "x", "у": "y", "ɡ": "g",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
    "Ο": "O", "Ρ": "P", "Τ": "T", "Χ": "X", "ο": "o", "α": "a", "ν": "v", "ι": "i", "ε": "e", "τ": "t",
})


def clean_prompt(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(HOMOGLYPHS)
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class Obj:
    """One thing an eye can judge: a grid tile or an object on the canvas."""

    idx: int
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 in screenshot pixels
    crop: Image.Image = field(repr=False)

    @property
    def center(self) -> tuple[int, int]:
        x0, y0, x1, y1 = self.box
        return (x0 + x1) // 2, (y0 + y1) // 2


@dataclass
class Challenge:
    round_id: str  # "<dir id>_<crumb>"
    kind: str  # "grid" (image_label_binary) or "canvas" (image_label_area_select)
    prompt: str
    view: Image.Image = field(repr=False)
    objects: list[Obj]
    example: Image.Image | None = field(default=None, repr=False)


HEADER_TEAL = np.array([0, 131, 143])  # header background colour


def _header_bottom(rgb: np.ndarray) -> int:
    """First row below the teal header."""
    teal = (np.abs(rgb.astype(int) - HEADER_TEAL).sum(axis=2) < 60).mean(axis=1) > 0.1  # text rows are still mostly teal
    # Only the run from the top: some screenshots end in a teal frame line.
    y = 0
    while y < len(teal) and not teal[y]:
        y += 1
    while y < len(teal) and teal[y]:
        y += 1
    return y


def find_example(rgb: np.ndarray, header_bottom: int) -> Image.Image | None:
    """The example picture in the right part of the header, if any."""
    head = rgb[:header_bottom]
    not_teal = np.abs(head.astype(int) - HEADER_TEAL).sum(axis=2) > 80
    w = head.shape[1]
    right = not_teal[:, int(w * 0.7):]
    ys, xs = np.where(right)
    if len(xs) < 1500:  # only the prompt's white text, no picture
        return None
    # The text ends well left of the picture; keep the dense block on the right.
    cols = right.sum(axis=0)
    dense = np.where(cols > right.shape[0] * 0.5)[0]
    if len(dense) < 20:
        return None
    x0 = int(w * 0.7) + int(dense.min())
    x1 = int(w * 0.7) + int(dense.max()) + 1
    rows = not_teal[:, x0:x1].mean(axis=1)
    yy = np.where(rows > 0.5)[0]
    y0, y1 = int(yy.min()), int(yy.max()) + 1
    return Image.fromarray(rgb[y0:y1, x0:x1])


def grid_tiles(rgb: np.ndarray, top: int) -> list[Obj]:
    """The 3x3 tiles below the header, split on the light gaps between them."""
    body = rgb[top:]
    light = (body.min(axis=2) > 235)
    col_gap = light.mean(axis=0) > 0.9
    row_gap = light.mean(axis=1) > 0.9

    def runs(mask: np.ndarray) -> list[tuple[int, int]]:
        out, start = [], None
        for i, gap in enumerate(mask):
            if not gap and start is None:
                start = i
            if gap and start is not None:
                out.append((start, i))
                start = None
        if start is not None:
            out.append((start, len(mask)))
        return [r for r in out if r[1] - r[0] > 40]

    cols, rows = runs(col_gap), runs(row_gap)
    if len(cols) != 3 or len(rows) != 3:  # fall back to an even split
        h, w = body.shape[:2]
        cols = [(int(w * i / 3), int(w * (i + 1) / 3)) for i in range(3)]
        rows = [(int(h * i / 3), int(h * (i + 1) / 3)) for i in range(3)]
    objs = []
    for r, (y0, y1) in enumerate(rows):
        for c, (x0, x1) in enumerate(cols):
            box = (x0, y0 + top, x1, y1 + top)
            objs.append(Obj(r * 3 + c, box, Image.fromarray(rgb[box[1]:box[3], box[0]:box[2]])))
    return objs


def canvas_box(rgb: np.ndarray, top: int) -> tuple[int, int, int, int] | None:
    """The canvas: the non-grey block inside the light grey panel."""
    body = rgb[top:]
    spread = body.max(axis=2).astype(int) - body.min(axis=2).astype(int)
    panel = (spread < 8) & (body.min(axis=2) > 200)
    frame = np.abs(body.astype(int) - HEADER_TEAL).sum(axis=2) < 60  # teal frame lines
    content = ~panel & ~frame
    rows = np.where(content.mean(axis=1) > 0.3)[0]
    cols = np.where(content.mean(axis=0) > 0.3)[0]
    if not len(rows) or not len(cols):
        return None  # screenshot taken before the canvas was drawn
    return int(cols.min()), int(rows.min()) + top, int(cols.max()) + 1, int(rows.max()) + 1 + top


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    out, start = [], None
    for i, v in enumerate(mask):
        if v and start is None:
            start = i
        if not v and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(mask)))
    return out


def tile_grid(rgb: np.ndarray, box: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """Picture tiles laid out in a grid on the canvas, or [] when there is none.

    Some click puzzles show a 3x3 grid of whole photos (a bicycle, a train...)
    on a plain light panel instead of objects pasted on a collage. Detail-based
    object finding cuts such photos into pieces and misses smooth ones, so
    look for the panel's plain gaps first: rows and columns that are almost
    all panel colour."""
    x0, y0, x1, y1 = box
    can = rgb[y0:y1, x0:x1].astype(int)
    h, w = can.shape[:2]
    border = np.concatenate([can[:3].reshape(-1, 3), can[-3:].reshape(-1, 3), can[:, :3].reshape(-1, 3), can[:, -3:].reshape(-1, 3)])
    bg = np.median(border, axis=0)
    if bg.min() < 180:  # no light panel around the pictures
        return []
    plain = np.abs(can - bg).sum(axis=2) < 25
    row_gap = plain.mean(axis=1) > 0.6
    col_gap = plain.mean(axis=0) > 0.6
    rows = [r for r in _runs(~row_gap) if r[1] - r[0] > h * 0.15]
    cols = [c for c in _runs(~col_gap) if c[1] - c[0] > w * 0.15]
    if not (2 <= len(rows) <= 4 and 2 <= len(cols) <= 4):
        return []
    sizes = [r[1] - r[0] for r in rows] + [c[1] - c[0] for c in cols]
    if max(sizes) > 1.6 * min(sizes):  # tiles of a grid are all about the same size
        return []
    tiles = []
    for ry0, ry1 in rows:
        for cx0, cx1 in cols:
            cell = ~plain[ry0:ry1, cx0:cx1]
            ys, xs = np.nonzero(cell)
            if len(xs) < 0.3 * cell.size:
                continue  # an empty slot
            tiles.append((x0 + cx0 + int(xs.min()), y0 + ry0 + int(ys.min()), x0 + cx0 + int(xs.max()) + 1, y0 + ry0 + int(ys.max()) + 1))
    return tiles if len(tiles) >= 4 else []


PANEL_GREY = np.array([215, 215, 215])


def _clusters(values: list[float], tol: float) -> list[float]:
    """Centres of 1-D clusters: values closer than tol join one cluster."""
    out: list[list[float]] = []
    for v in sorted(values):
        if out and v - out[-1][-1] < tol:
            out[-1].append(v)
        else:
            out.append([v])
    return [float(np.mean(c)) for c in out]


def _pitch(centres: list[float], size: float) -> float | None:
    """Distance between neighbouring grid cells, from cluster centres."""
    if len(centres) < 2:
        return None
    d = min(b - a for a, b in zip(centres, centres[1:]))
    if d > 1.7 * size:  # two cells apart (the middle one was missed)
        d /= 2
    return d if size <= d < 1.4 * size else None


def lattice_grid(rgb: np.ndarray, top: int) -> list[tuple[int, int, int, int]]:
    """The nine tiles of a 3x3 photo grid on the light grey panel, or [].

    tile_grid needs straight gaps across the whole grid; these photos are
    often a little tilted or out of line, and tiles with light backgrounds
    blend into the panel, so it misses grids it should find (and the detail
    finder then cuts photos into pieces and drops smooth ones, like a
    blurred leaf). Here the tiles the panel clearly separates give the cell
    size and spacing, the grid is centred on the panel, and all nine cells
    follow from that, including tiles that were not found on their own."""
    body = rgb[top:].astype(int)
    panel = np.abs(body - PANEL_GREY).sum(axis=2) < 20
    rows = np.where(panel.mean(axis=1) > 0.15)[0]
    cols = np.where(panel.mean(axis=0) > 0.15)[0]
    if not len(rows) or not len(cols):
        return []
    px0, px1, py0, py1 = int(cols.min()), int(cols.max()) + 1, int(rows.min()), int(rows.max()) + 1
    H, W = py1 - py0, px1 - px0
    obj = cv2.morphologyEx((~panel[py0:py1, px0:px1]).astype(np.uint8), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(obj, 8)
    blobs = []
    for x, y, w, h, a in st[1:]:
        if a < 0.02 * H * W or w > 0.45 * W or h > 0.45 * H or not 0.7 < w / max(h, 1) < 1.4 or a < 0.6 * w * h:
            continue
        blobs.append((x, y, w, h))
    if len(blobs) < 3:
        return []
    size = float(np.median([max(w, h) for _, _, w, h in blobs]))
    blobs = [b for b in blobs if 0.8 * size < max(b[2], b[3]) < 1.2 * size]
    if len(blobs) < 3:
        return []
    sw = float(np.median([w for _, _, w, _ in blobs]))
    sh = float(np.median([h for _, _, _, h in blobs]))
    xs = _clusters([x + w / 2 for x, _, w, _ in blobs], size / 2)
    ys = _clusters([y + h / 2 for _, y, _, h in blobs], size / 2)
    if len(xs) > 3 or len(ys) > 3:
        return []
    # spacing per axis (the gaps between rows are often narrower than
    # between columns); an axis with one line found borrows the other's
    px, py = _pitch(xs, sw), _pitch(ys, sh)
    px, py = px or py, py or px
    if px is None:
        return []

    # the grid sits in the middle of the panel; snap the found columns and
    # rows onto the three slots around that centre
    def centre(found: list[float], mid: float, p: float) -> float:
        return float(np.mean([c - round((c - mid) / p) * p for c in found]))

    cx, cy = centre(xs, W / 2, px), centre(ys, H / 2, py)
    slack = 0.1 * size
    tiles = []
    for j in (-1, 0, 1):
        for i in (-1, 0, 1):
            x0, y0 = cx + i * px - sw / 2, cy + j * py - sh / 2
            if x0 < -slack or y0 < -slack or x0 + sw > W + slack or y0 + sh > H + slack:
                return []  # a 3x3 grid of that size does not fit: not a grid
            t = (max(0, int(x0)), max(0, int(y0)), min(W, int(x0 + sw)), min(H, int(y0 + sh)))
            if panel[py0 + t[1]: py0 + t[3], px0 + t[0]: px0 + t[2]].mean() > 0.5:
                return []  # mostly bare panel where a tile should be
            tiles.append((px0 + t[0], top + py0 + t[1], px0 + t[2], top + py0 + t[3]))
    return tiles


def canvas_objects(rgb: np.ndarray, top: int, min_area: int = 900) -> list[Obj]:
    """Objects on the canvas: regions far more detailed than the collage.

    The collage is blurred shapes and gradients; pasted objects are sharp
    photos or renders. Local gradient energy separates them well."""
    box = canvas_box(rgb, top)
    if box is None:
        return []
    tiles = tile_grid(rgb, box) or lattice_grid(rgb, top)
    if tiles:  # whole photos in a grid: each tile is one object
        return [Obj(i, t, Image.fromarray(rgb[t[1]:t[3], t[0]:t[2]])) for i, t in enumerate(tiles)]
    x0, y0, x1, y1 = box
    can = rgb[y0:y1, x0:x1]
    gray = cv2.cvtColor(can, cv2.COLOR_RGB2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    energy = cv2.GaussianBlur(np.sqrt(gx * gx + gy * gy), (0, 0), 6)
    thr = max(float(np.percentile(energy, 70)), float(energy.mean() + 0.6 * energy.std()))
    mask = (energy > thr).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    raw = []
    ch, cw = mask.shape
    for i in range(1, n):
        bx, by, bw, bh, area = stats[i]
        if area < min_area or bw * bh > 0.5 * cw * ch:
            continue
        raw.append((bx, by, bx + bw, by + bh))
    # Objects pasted close together merge into one wide or tall region.
    # They are all about the same size, so split such a region into cells of
    # the typical object size and keep the cells that hold enough detail.
    boxes = []
    if raw:
        # Typical object size: a low quantile of the regions' longer sides (merged pairs inflate the median). Using
        # the longer side keeps long single objects (an L-shaped block) whole;
        # only regions about twice the typical size get split.
        size = float(np.percentile([max(b[2] - b[0], b[3] - b[1]) for b in raw], 30))
        for bx0, by0, bx1, by1 in raw:
            nx = max(1, int((bx1 - bx0) / size + 0.25))  # split only at 1.75x the usual size
            ny = max(1, int((by1 - by0) / size + 0.25))
            for gy_ in range(ny):
                for gx_ in range(nx):
                    cx0 = bx0 + (bx1 - bx0) * gx_ // nx
                    cx1 = bx0 + (bx1 - bx0) * (gx_ + 1) // nx
                    cy0 = by0 + (by1 - by0) * gy_ // ny
                    cy1 = by0 + (by1 - by0) * (gy_ + 1) // ny
                    cell = mask[cy0:cy1, cx0:cx1]
                    if nx * ny > 1 and cell.mean() < 0.35:
                        continue
                    ys, xs = np.nonzero(cell)
                    if not len(xs):
                        continue
                    boxes.append((cx0 + xs.min(), cy0 + ys.min(), cx0 + xs.max() + 1, cy0 + ys.max() + 1))
    pad = 4
    boxes = [(max(0, a - pad), max(0, b - pad), min(cw, c + pad), min(ch, d + pad)) for a, b, c, d in boxes]
    boxes.sort(key=lambda b: (b[1] // 60, b[0]))  # reading order
    objs = []
    for i, (bx0, by0, bx1, by1) in enumerate(boxes):
        box = (bx0 + x0, by0 + y0, bx1 + x0, by1 + y0)
        objs.append(Obj(i, box, Image.fromarray(rgb[box[1]:box[3], box[0]:box[2]])))
    return objs


def load(view_png: Path, prompt: str, request_type: str) -> Challenge:
    stem = view_png.name.replace("_challenge_view.png", "")
    return from_image(Image.open(view_png), prompt, request_type, stem)


def from_image(img: Image.Image, prompt: str, request_type: str, round_id: str = "live") -> Challenge:
    """A Challenge from a screenshot of hCaptcha's challenge view."""
    img = img.convert("RGB")
    rgb = np.array(img)
    top = _header_bottom(rgb)
    kind = "grid" if request_type == "image_label_binary" else "canvas"
    objects = grid_tiles(rgb, top) if kind == "grid" else canvas_objects(rgb, top)
    return Challenge(round_id, kind, clean_prompt(prompt), img, objects, find_example(rgb, top))


def saved_rounds(cache: Path) -> list[Challenge]:
    """Every round hcaptcha-challenger saved under <cache>/challenge."""
    out = []
    for cap in sorted(cache.glob("challenge/*/*/*/*/*_captcha.json")):
        payload = json.loads(cap.read_text())
        prompt = (payload.get("requester_question") or {}).get("en", "")
        for view in sorted(cap.parent.glob("*_challenge_view.png")):
            out.append(load(view, prompt, payload.get("request_type", "")))
    return out


def draw(ch: Challenge) -> Image.Image:
    """The screenshot with each object's box and number, for labelling."""
    img = np.array(ch.view).copy()
    for o in ch.objects:
        x0, y0, x1, y1 = o.box
        cv2.rectangle(img, (x0, y0), (x1, y1), (255, 0, 0), 2)
        cv2.putText(img, str(o.idx), (x0 + 3, y0 + 18), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 0), 2)
    return Image.fromarray(img)
