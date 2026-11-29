"""Drag puzzles: "Drag the correct item that fits the pattern into the empty space".

Seen 2026-11-28: a board of tiles in a regular grid where each row (or
column) repeats one picture, one cell left empty (plain white), and a dark
panel on the right holding 2 or more draggable pieces ("Move" label on top).
The answer is the piece that looks like the other tiles of the empty cell's
row or column; it is dragged onto the empty cell.

Steps, all on the screenshot of the challenge view:
1. the dark panel on the right (columns that are mostly dark) and the pieces
   in it (bright blobs);
2. the empty cell: the largest near-white, flat square left of the panel;
3. the grid pitch from the repeating tile edges around the empty cell, so the
   other cells of its row and column can be cut out;
4. DINOv2 similarity of each piece to those cells; the best piece wins.

Returns pixel coordinates in the screenshot; the caller maps them to the page.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np
from PIL import Image

import challenge as C


@dataclass
class DragAnswer:
    start: tuple[int, int] | None  # centre of the chosen piece
    end: tuple[int, int] | None  # centre of the empty cell
    reason: str
    pieces: list[tuple[int, int, int, int]] = field(default_factory=list)
    cells: list[tuple[int, int, int, int]] = field(default_factory=list)  # row/column cells compared
    empty: tuple[int, int, int, int] | None = None
    pick: int | None = None


def _components(mask: np.ndarray, min_area: int) -> list[tuple[int, int, int, int, int]]:
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    return [(x, y, x + w, y + h, a) for x, y, w, h, a in stats[1:] if a >= min_area]


def _panel(gray: np.ndarray, top: int) -> tuple[int, int] | None:
    """x range of the dark piece panel on the right, if there is one."""
    body = gray[top + 8: gray.shape[0] - 4]
    dark = (body < 90).mean(axis=0) > 0.5
    xs = np.where(dark)[0]
    if len(xs) < 40:
        return None
    # the longest run of dark columns that touches the right third
    runs, start = [], xs[0]
    for a, b in zip(xs, xs[1:]):
        if b != a + 1:
            runs.append((start, a))
            start = b
    runs.append((start, xs[-1]))
    x0, x1 = max(runs, key=lambda r: r[1] - r[0])
    if x1 - x0 < 40 or x1 < gray.shape[1] * 0.66:
        return None
    return int(x0), int(x1)


def _pieces(gray: np.ndarray, top: int, panel: tuple[int, int]) -> list[tuple[int, int, int, int]]:
    x0, x1 = panel
    # start where the panel itself starts (the light frame above it spans every column)
    dark_rows = np.where((gray[top:, x0: x1 + 1] < 90).mean(axis=1) > 0.3)[0]
    top = top + int(dark_rows[0]) if len(dark_rows) else top
    sub = gray[top:, x0: x1 + 1]
    bright = sub > 110
    bright = cv2.morphologyEx(bright.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    out = []
    for a, b, c, d, area in _components(bright, min_area=(x1 - x0) ** 2 // 12):
        w, h = c - a, d - b
        if 0.5 < w / max(h, 1) < 2:
            out.append((a + x0, b + top, c + x0, d + top))
    return sorted(out, key=lambda r: r[1])


def _empty_cells(rgb: np.ndarray, gray: np.ndarray, top: int, right: int) -> list[tuple[int, int, int, int]]:
    """Every empty cell: squares of flat near-white pixels left of the panel,
    about as large as the largest one (some puzzles leave two or more cells
    empty and only one piece fits)."""
    region = gray[top:, :right]
    # local mean and spread over 9x9 pixels: screenshots carry some noise
    mean = cv2.blur(region, (9, 9))
    std = np.sqrt(np.maximum(cv2.blur(region * region, (9, 9)) - mean * mean, 0))
    white = (mean > 225) & (std < 10)
    white = cv2.morphologyEx(white.astype(np.uint8), cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    found = []
    for a, b, c, d, area in _components(white, min_area=600):
        w, h = c - a, d - b
        if 0.7 < w / max(h, 1) < 1.4 and area >= 0.7 * w * h:
            found.append((a, b + top, c, d + top, area))
    if not found:
        return []
    biggest = max(f[4] for f in found)
    return [f[:4] for f in sorted(found, key=lambda f: -f[4]) if f[4] >= 0.6 * biggest]


def _pitch(gray: np.ndarray, band: tuple[int, int], axis: int, size: int, limit: tuple[int, int]) -> int:
    """Grid pitch along `axis` (1: x, 0: y) from the autocorrelation of edge
    strength inside a band through the empty cell."""
    edges = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1 if axis == 1 else 0, 0 if axis == 1 else 1, ksize=3))
    a, b = band
    lo, hi = limit
    prof = edges[a:b, lo:hi].mean(axis=0) if axis == 1 else edges[lo:hi, a:b].mean(axis=1)
    prof = prof - prof.mean()
    ac = np.correlate(prof, prof, mode="full")[len(prof) - 1:]
    lags = np.arange(int(size * 1.0), min(int(size * 1.8), len(ac) - 1))
    if not len(lags):
        return int(size * 1.25)
    return int(lags[np.argmax(ac[lags])])


def _line_cells(empty, pitch: int, axis: int, lo: int, hi: int) -> list[tuple[int, int, int, int]]:
    """The other cells in the empty cell's row (axis 1) or column (axis 0),
    within [lo, hi) on that axis."""
    x0, y0, x1, y1 = empty
    out = []
    for k in range(-6, 7):
        if k == 0:
            continue
        if axis == 1:
            a, b = x0 + k * pitch, x1 + k * pitch
            if a >= lo and b <= hi:
                out.append((a, y0, b, y1))
        else:
            a, b = y0 + k * pitch, y1 + k * pitch
            if a >= lo and b <= hi:
                out.append((x0, a, x1, b))
    return out


def solve(img: Image.Image, dino) -> DragAnswer:
    rgb = np.asarray(img.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    H, W = gray.shape
    top = C._header_bottom(rgb)
    panel = _panel(gray, top)
    if panel is None:
        return DragAnswer(None, None, "drag: no piece panel found")
    pieces = _pieces(gray, top, panel)
    if not pieces:
        return DragAnswer(None, None, "drag: no pieces in the panel")
    empties = _empty_cells(rgb, gray, top, panel[0] - 2)
    if not empties:
        return DragAnswer(None, None, "drag: no empty cell found", pieces=pieces)

    piece_emb = _embed(dino, [img.crop(p) for p in pieces])
    best = None  # (score, piece index, empty cell, line cells, use_row, scores, pitch)
    for empty in empties:
        x0, y0, x1, y1 = empty
        size = max(x1 - x0, y1 - y0)
        px = _pitch(gray, (y0, y1), 1, size, (0, panel[0] - 2))
        py = _pitch(gray, (x0, x1), 0, size, (top, H))
        # cells a little larger than the white interior (the tile frame is part of the picture)
        pad = max(0, (min(px, py) - size) // 2)
        grow = lambda r: (r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad)  # noqa: E731
        others = [e for e in empties if e != empty]
        not_empty = lambda c: not any(_overlap(c, e) > 0.5 for e in others)  # noqa: E731
        row = [c for c in (grow(c) for c in _line_cells(empty, px, 1, pad, panel[0] - 2 - pad)) if not_empty(c)]
        col = [c for c in (grow(c) for c in _line_cells(empty, py, 0, top + pad, H - pad)) if not_empty(c)]
        if not row and not col:
            continue
        R = _embed(dino, [img.crop(c) for c in row]) if row else np.zeros((0, piece_emb.shape[1]))
        Co = _embed(dino, [img.crop(c) for c in col]) if col else np.zeros((0, piece_emb.shape[1]))
        # the pattern runs along the line whose tiles look most alike
        use_row = _coherence(R) >= _coherence(Co) if len(R) and len(Co) else bool(len(R))
        line = R if use_row else Co
        scores = (piece_emb @ line.T).mean(axis=1)
        k = int(np.argmax(scores))
        if best is None or scores[k] > best[0]:
            best = (float(scores[k]), k, empty, row if use_row else col, use_row, scores, (px, py))
    if best is None:
        return DragAnswer(None, None, "drag: no other cells in the empty cells' rows or columns", pieces=pieces, empty=empties[0])
    score, k, empty, cells, use_row, scores, (px, py) = best
    bx0, by0, bx1, by1 = pieces[k]
    x0, y0, x1, y1 = empty
    reason = (f"drag: piece {k} of {len(pieces)} onto empty cell {empties.index(empty) + 1} of {len(empties)}; "
              f"pattern by {'row' if use_row else 'column'} (pitch {px}x{py}); similarity {', '.join(f'{s:.2f}' for s in scores)}")
    return DragAnswer(((bx0 + bx1) // 2, (by0 + by1) // 2), ((x0 + x1) // 2, (y0 + y1) // 2), reason,
                      pieces=pieces, cells=cells, empty=empty, pick=k)


def _embed(dino, crops: list[Image.Image]) -> np.ndarray:
    e = dino.embed(crops)
    return e / np.linalg.norm(e, axis=1, keepdims=True)


def _coherence(E: np.ndarray) -> float:
    """How alike a line's tiles are to each other (mean pairwise cosine)."""
    if len(E) < 2:
        return -1.0
    s = E @ E.T
    return float((s.sum() - len(E)) / (len(E) * (len(E) - 1)))


def _overlap(a, b) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return ix * iy / max(1, min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])))


def draw(img: Image.Image, ans: DragAnswer) -> Image.Image:
    """The answer drawn on the screenshot, for review."""
    from PIL import ImageDraw

    out = img.convert("RGB").copy()
    d = ImageDraw.Draw(out)
    for c in ans.cells:
        d.rectangle(c, outline=(150, 150, 150), width=1)
    for i, p in enumerate(ans.pieces):
        d.rectangle(p, outline=(22, 163, 74) if i == ans.pick else (150, 150, 150), width=4 if i == ans.pick else 1)
    if ans.empty:
        d.rectangle(ans.empty, outline=(37, 99, 235), width=3)
    if ans.start and ans.end:
        d.line([ans.start, ans.end], fill=(22, 163, 74), width=4)
    return out


if __name__ == "__main__":
    import sys

    from eyes import DinoEye

    dino = DinoEye()
    for path in sys.argv[1:]:
        im = Image.open(path)
        a = solve(im, dino)
        print(path.split("/")[-1], a.start, a.end, a.reason)
        draw(im, a).save(path.replace(".png", "_drag_answer.png"))
