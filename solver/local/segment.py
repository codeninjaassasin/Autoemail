"""Segment puzzles: "Please drag the segment on the right to complete the line".

Seen 2026-12-01: a line drawn in numbered segments 1 to 6 runs over a busy
background; one segment (so far always 3) is missing from the line and sits
on a card under a "Move" label. Each segment carries its number on a dark
round marker near its middle, and the colours run along the line (pink at 1,
lavender and blue around 3, teal, green, yellow at 6). The piece has to be
dragged so it joins the end of segment k-1 to the start of segment k+1.

Steps, all on the screenshot of the challenge view:
1. the markers: dark discs with a light rim (a ring-minus-disc filter), and
   their digits by template (assets/segment_digits.npy, cut from 16 server
   screenshots);
2. the piece: the marker on the card under the Move label, and the blue /
   lavender pixels joined to it;
3. the two stroke ends at the gap: the blue / lavender part of the strokes
   through markers k-1 and k+1, and of each part's two ends the one whose
   colour is nearest the piece's (the colours run along the line, so the
   ends at the gap are the ones most like the piece);
4. the drag: the piece's two ends are matched to the two stroke ends (both
   pairings tried); for a matched pair the stroke's centre-line end is one
   stroke width inside its tip, so the piece moves by
   stroke tip - piece tip - width * (stroke's outward direction). The two
   ends' moves are averaged; the pairing whose moves agree best (and whose
   directions face each other) wins.

Checked by eye on those 16 screenshots: the moved piece bridges the gap in
all of them.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

WIDTH = 16  # stroke width in screenshot pixels
# A worse fit is not used. Passed answers (2026-12-01, 30 rounds) cost 9 to
# 44; at 60 three right answers (cost 61 to 68) were refused, and a refused
# round is a skipped puzzle after 20 s of retries.
MAX_COST = 80
CARD_PAD = 3  # pixels around the piece's card left out of the board

_DIGITS = None


def _digits() -> np.ndarray:
    global _DIGITS
    if _DIGITS is None:
        _DIGITS = np.load(Path(__file__).resolve().parent / "assets" / "segment_digits.npy")
    return _DIGITS


def _filters():
    R = 12
    yy, xx = np.mgrid[-R:R + 1, -R:R + 1]
    d = np.hypot(xx, yy)
    disc = (d >= 4.5) & (d <= 7.5)
    ring = (d >= 8.5) & (d <= 10.5)
    return (ring / ring.sum() - disc / disc.sum()).astype(np.float32), (disc / disc.sum()).astype(np.float32)


_RING, _DISC = _filters()


def markers(gray: np.ndarray, top: int) -> dict[int, dict]:
    """Numbered markers: {digit: {x, y, cor}}, the best match per digit."""
    g = gray.astype(np.float32)
    h, w = g.shape
    score = cv2.filter2D(g, -1, _RING)
    score[cv2.filter2D(g, -1, _DISC) > 95] = 0  # the disc must be dark
    score[:, :25] = 0
    score[:, w - 25:] = 0
    score[: top + 30] = 0
    score[h - 25:] = 0
    found = []
    while len(found) < 12:
        y, x = np.unravel_index(np.argmax(score), score.shape)
        if score[y, x] < 55:
            break
        p = g[y - 7:y + 8, x - 7:x + 8]
        if p.shape == (15, 15):
            p = (p - p.min()) / (p.max() - p.min() + 1e-6)
            cor = [float(np.corrcoef(p.ravel(), t.ravel())[0, 1]) for t in _digits()]
            k = int(np.argmax(cor))
            found.append({"x": int(x), "y": int(y), "digit": k + 1, "cor": cor[k]})
        score[max(0, y - 12):y + 13, max(0, x - 12):x + 13] = 0
    best: dict[int, dict] = {}
    for m in found:
        if m["cor"] >= 0.6 and (m["digit"] not in best or m["cor"] > best[m["digit"]]["cor"]):
            best[m["digit"]] = m
    return best


def _blue(rgb: np.ndarray) -> np.ndarray:
    """Lavender to blue pixels: the line around the missing segment, and the piece."""
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    H, S, V = (hsv[..., i].astype(int) for i in range(3))
    m = ((H >= 95) & (H <= 152) & (S > 35) & (S < 175) & (V > 150)).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    return cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))


def _geodesic(mask: np.ndarray, start: tuple[int, int]) -> np.ndarray:
    h, w = mask.shape
    dist = np.full((h, w), -1, int)
    dist[start[1], start[0]] = 0
    q = deque([start])
    while q:
        x, y = q.popleft()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            u, v = x + dx, y + dy
            if 0 <= u < w and 0 <= v < h and mask[v, u] and dist[v, u] < 0:
                dist[v, u] = dist[y, x] + 1
                q.append((u, v))
    return dist


def _ends(comp: np.ndarray, colour: np.ndarray | None = None):
    """The two ends of a band (far points along it), each with its outward
    direction and, when `colour` is given, the median hue near it."""
    ys, xs = np.nonzero(comp)
    d = _geodesic(comp, (xs[0], ys[0]))
    j = int(np.argmax(d[ys, xs]))
    a = (int(xs[j]), int(ys[j]))
    d = _geodesic(comp, a)
    j = int(np.argmax(d[ys, xs]))
    b = (int(xs[j]), int(ys[j]))
    out = []
    for e in (a, b):
        de = _geodesic(comp, e)
        near = (de[ys, xs] >= 0) & (de[ys, xs] <= 14)
        tip = np.array(e, float)
        u = tip - np.array([xs[near].mean(), ys[near].mean()])
        u /= np.linalg.norm(u) + 1e-6
        hue = float(np.median(colour[ys[near], xs[near]])) if colour is not None else 0.0
        out.append((tip, u, hue))
    return out


def _stroke_end(blue: np.ndarray, hue: np.ndarray, c: np.ndarray, piece_hue: float):
    """The end at the gap of the stroke through marker c, or None."""
    m = blue.copy()
    cv2.circle(m, (int(c[0]), int(c[1])), 11, 1, -1)  # the marker splits the band
    _, lab = cv2.connectedComponents(m)
    comp = lab == lab[int(c[1]), int(c[0])]
    if (comp & blue.astype(bool)).sum() < 60:
        return None
    ends = []
    for tip, u, _ in _ends(comp):
        x, y = int(tip[0]), int(tip[1])
        win = (slice(max(0, y - 10), y + 11), slice(max(0, x - 10), x + 11))
        near = hue[win][blue[win].astype(bool)]
        ends.append((abs(float(np.median(near)) - piece_hue) if near.size else 999.0, tip, u))
    _, tip, u = min(ends, key=lambda e: e[0])
    return tip, u


def solve(img: Image.Image, cards: list[tuple[int, int, int, int]], top: int):
    """((from), (to), reason) for a segment puzzle, or (None, None, reason)."""
    rgb = np.asarray(img.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    marks = markers(gray, top)
    on_card = [m for m in marks.values() if any(l - 5 <= m["x"] <= r + 5 and t - 5 <= m["y"] <= b + 5 for l, t, r, b in cards)]
    if not on_card:
        return None, None, "segment: no numbered piece"
    pm = max(on_card, key=lambda m: m["cor"])
    k = pm["digit"]
    board = {d: np.array([m["x"], m["y"]], float) for d, m in marks.items() if m is not pm}
    before, after = board.get(k - 1), board.get(k + 1)
    if before is None or after is None:
        return None, None, f"segment: markers {k - 1} and {k + 1} not both found ({sorted(board)})"
    blue = _blue(rgb)
    hue = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)[..., 0].astype(float)
    # the piece: blue pixels on its card joined to its marker. The card is
    # usually top right, but it can sit over the board (seen 2026-12-01), so
    # only the card itself is cut out of the board: a fixed square around the
    # piece also cut away the stroke ends next to it.
    h, w = blue.shape
    card = next(c for c in cards if c[0] - 5 <= pm["x"] <= c[2] + 5 and c[1] - 5 <= pm["y"] <= c[3] + 5)
    x0, y0 = max(0, min(card[0] - CARD_PAD, pm["x"] - 12)), max(0, min(card[1] - CARD_PAD, pm["y"] - 12))
    x1, y1 = min(w, max(card[2] + CARD_PAD, pm["x"] + 13)), min(h, max(card[3] + CARD_PAD, pm["y"] + 13))
    sub = blue[y0:y1, x0:x1].copy()
    cv2.circle(sub, (pm["x"] - x0, pm["y"] - y0), 11, 1, -1)
    _, lab = cv2.connectedComponents(sub)
    piece = lab == lab[pm["y"] - y0, pm["x"] - x0]
    if piece.sum() < 150:
        return None, None, "segment: piece not found"
    py, px = np.nonzero(piece)
    piece_hue = float(np.median(hue[py + y0, px + x0]))
    tips = [(tip + [x0, y0], u) for tip, u, _ in _ends(piece)]
    board_blue = blue.copy()
    board_blue[y0:y1, x0:x1] = 0
    gap = [_stroke_end(board_blue, hue, c, piece_hue) for c in (before, after)]
    best = None
    for (ea, ua), (eb, ub) in ((tips[0], tips[1]), (tips[1], tips[0])):
        moves = []
        for end, e, up in ((gap[0], ea, ua), (gap[1], eb, ub)):
            if end is None:
                continue
            tip, u = end
            moves.append((tip - e - WIDTH * u, float(np.dot(u, up))))  # facing ends: dot near -1
        if not moves:
            continue
        t = np.mean([m[0] for m in moves], 0)
        spread = float(np.linalg.norm(moves[0][0] - moves[1][0])) if len(moves) == 2 else 30.0
        facing = float(np.mean([m[1] for m in moves]))
        cost = spread + 30 * (facing + 1)
        if best is None or cost < best[0]:
            best = (cost, t, len(moves))
    if best is None:
        return None, None, "segment: stroke ends at the gap not found"
    cost, t, n = best
    if cost > MAX_COST:
        return None, None, f"segment: no good fit (cost {cost:.0f})"
    # grab the piece by its marker: always on the piece (the pixel nearest
    # the piece's centroid often lay on the inner edge of the curve or on
    # the card around it)
    start = (int(pm["x"]), int(pm["y"]))
    end = (int(round(start[0] + t[0])), int(round(start[1] + t[1])))
    return start, end, f"segment {k}: joins {k - 1} and {k + 1} ({n} stroke ends, fit cost {cost:.0f})"
