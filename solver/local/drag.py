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

Seen 2026-12-01: a second layout ("Place the correct animal icon that fits
the grid pattern", "Complete the pattern by dragging ..."): the piece panel
can be on the left, and empty cells show the board background instead of
white. Often two cells are empty and one piece is a decoy whose row or column
is already full. solve() first finds each piece's
copies on the board by template matching (solve_by_copies); the copies form a
row or column, and the piece goes to the empty slot of that line. Only when
that finds nothing does it use the DINOv2 method above.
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
    # the drag(s) to make, in order: [((x, y) from, (x, y) to), ...]
    moves: list = field(default_factory=list)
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
    """The drag(s) for a drag puzzle: a numbered line segment (segment.py)
    first, then by piece copies, else by DINOv2."""
    seg = _solve_segment(img)
    if seg.moves:
        return seg
    ans = solve_by_copies(img)
    if ans.moves:
        return ans
    old = _solve_by_dino(img, dino)
    if old.start and old.end:
        old.moves = [(old.start, old.end)]
    old.reason = f"{old.reason} (copies: {ans.reason})"
    return old


def _solve_segment(img: Image.Image) -> DragAnswer:
    """"Drag the segment on the right to complete the line" (segment.py)."""
    import segment

    rgb = np.asarray(img.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    cards = [c for c in (_card(gray, lb) for lb in move_labels(gray)) if c]
    if not cards:
        return DragAnswer(None, None, "segment: no piece card")
    start, end, why = segment.solve(img, cards, C._header_bottom(rgb))
    if not (start and end):
        return DragAnswer(None, None, why)
    return DragAnswer(start, end, why, moves=[(start, end)], pieces=cards)


def _solve_by_dino(img: Image.Image, dino) -> DragAnswer:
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


_MOVE = None


def _move_template() -> np.ndarray:
    """The dark "Move" label hCaptcha puts on every draggable piece."""
    global _MOVE
    if _MOVE is None:
        from pathlib import Path

        _MOVE = np.asarray(Image.open(Path(__file__).parent / "assets" / "move_label.png").convert("L"))
    return _MOVE


def move_labels(gray: np.ndarray, threshold: float = 0.6) -> list[tuple[int, int, int, int]]:
    """Boxes of the "Move" labels, top to bottom."""
    tpl = _move_template()
    th, tw = tpl.shape
    if gray.shape[0] <= th or gray.shape[1] <= tw:
        return []
    res = cv2.matchTemplate(gray.astype(np.uint8), tpl, cv2.TM_CCOEFF_NORMED)
    out = []
    while True:
        _, mx, _, (x, y) = cv2.minMaxLoc(res)
        if mx < threshold:
            break
        out.append((x, y, x + tw, y + th))
        res[max(0, y - th):y + th, max(0, x - tw):x + tw] = -1
    return sorted(out, key=lambda b: b[1])


def is_drag_puzzle(img: Image.Image) -> bool:
    """True when the screenshot shows draggable pieces ("Move" labels)."""
    gray = cv2.cvtColor(np.asarray(img.convert("RGB")), cv2.COLOR_RGB2GRAY)
    return len(move_labels(gray)) >= 1


def _card(gray: np.ndarray, label: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """The grey card under a Move label (the piece itself): the light blob below it."""
    x0, y0, x1, y1 = label
    w = x1 - x0
    W = gray.shape[1]
    ox = max(0, x0 - w // 2)
    win = gray[y0:y0 + int(w * 2.2), ox:min(W, x1 + w // 2)]
    m = (win >= 75).astype(np.uint8)
    m[: y1 - y0 + 2] = 0
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(m, 8)
    if n < 2:
        return None
    k = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    x, y, ww, hh = st[k, :4]
    if ww < w * 0.6 or hh < w * 0.6:
        return None
    return (int(ox + x), int(y0 + y), int(ox + x + ww), int(y0 + y + hh))


def _edges(rgb: np.ndarray) -> np.ndarray:
    """Edge strength: the cartoon outlines survive the panel's dimming and
    the tiles' coloured frames, so pieces and their copies are compared on it."""
    g = cv2.GaussianBlur(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32), (3, 3), 0)
    return np.hypot(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1))


def _copies(board_edges: np.ndarray, origin: tuple[int, int], piece_rgb: np.ndarray,
            scales=np.arange(0.8, 1.25, 0.05), threshold: float = 0.4) -> list[tuple[float, float, float, float]]:
    """Where the piece's picture appears on the board: [(score, cx, cy, scale)],
    best first, one per place."""
    P = _edges(piece_rgb)
    found = []
    for s in scales:
        T = cv2.resize(P, None, fx=float(s), fy=float(s), interpolation=cv2.INTER_AREA)
        th, tw = T.shape
        if th >= board_edges.shape[0] or tw >= board_edges.shape[1]:
            continue
        res = cv2.matchTemplate(board_edges, T, cv2.TM_CCOEFF_NORMED)
        # a nearly flat place (an empty cell) gives a meaningless score: it
        # must hold at least a third of the piece's outline strength
        energy = cv2.matchTemplate(board_edges * board_edges, np.ones_like(T), cv2.TM_CCORR) / T.size
        res[energy < float((T * T).mean()) / 3] = -1
        while True:
            _, mx, _, (x, y) = cv2.minMaxLoc(res)
            if mx < threshold:
                break
            found.append((float(mx), x + origin[0] + tw / 2, y + origin[1] + th / 2, float(s)))
            res[max(0, y - th // 2):y + th // 2, max(0, x - tw // 2):x + tw // 2] = -1
    found.sort(reverse=True)
    out: list[tuple[float, float, float, float]] = []
    for f in found:
        if all(abs(f[1] - o[1]) > 25 or abs(f[2] - o[2]) > 25 for o in out):
            out.append(f)
    return out


def _slots(values: list[float], pitch: float, lo: float, hi: float) -> list[float]:
    """Cell centres along one axis: the seen centres (merged when closer than
    half a pitch), gaps filled at the pitch, and extended while a whole cell
    still fits inside [lo, hi]."""
    merged: list[list[float]] = []
    for v in sorted(values):
        if merged and v - merged[-1][-1] < pitch / 2:
            merged[-1].append(v)
        else:
            merged.append([v])
    cs = [float(np.mean(m)) for m in merged]
    out = [cs[0]]
    for c in cs[1:]:
        while c - out[-1] > pitch * 1.5:
            out.append(out[-1] + pitch)
        out.append(c)
    while out[0] - pitch * 1.5 >= lo - pitch * 0.1:
        out.insert(0, out[0] - pitch)
    while out[-1] + pitch * 1.5 <= hi + pitch * 0.1:
        out.append(out[-1] + pitch)
    return out


STRONG = 0.55  # a copy for sure
WEAK = 0.4  # a copy when it sits on the piece's line
SURE_LINE = 0.45  # a line of 2+ copies counts when its best copy reaches this


def solve_by_copies(img: Image.Image) -> DragAnswer:
    """Each piece's copies on the board form a row or a column; the piece goes
    to the slot of that line that has no copy. A piece whose line is already
    full is a decoy and stays put."""
    rgb = np.asarray(img.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    H, W = gray.shape
    top = C._header_bottom(rgb)
    labels = move_labels(gray)
    cards = [c for c in (_card(gray, lb) for lb in labels) if c]
    if not cards:
        return DragAnswer(None, None, "no Move labels" if not labels else "no piece cards under the Move labels")
    left = cards[0][0] < W / 2
    region = (max(c[2] for c in cards) + 10, top, W, H) if left else (0, top, min(c[0] for c in cards) - 10, H)
    board = _edges(rgb)[region[1]:region[3], region[0]:region[2]]
    per_piece = []
    for l, t, r, b in cards:
        m = int((r - l) * 0.12)
        per_piece.append(_copies(board, region[:2], rgb[t + m // 2:b - m, l + m:r - m].copy()))
    sure = [f for p in per_piece for f in p if f[0] >= STRONG]
    if len(sure) < 2:
        return DragAnswer(None, None, "too few copies of the pieces on the board", pieces=cards)
    xs, ys = [f[1] for f in sure], [f[2] for f in sure]
    gaps = [d for v in (sorted(xs), sorted(ys)) for d in np.diff(v) if d > 25]
    if not gaps:
        return DragAnswer(None, None, "too few copies to find the grid", pieces=cards)
    small = min(gaps)
    pitch = float(np.median([g for g in gaps if g < small * 1.5]))
    cols = _slots(xs, pitch, region[0], region[2])
    rows = _slots(ys, pitch, region[1] + 4, region[3])

    def cell(x: float, y: float) -> tuple[int, int] | None:
        i = int(np.argmin([abs(x - c) for c in cols]))
        j = int(np.argmin([abs(y - r) for r in rows]))
        if abs(x - cols[i]) > pitch * 0.25 or abs(y - rows[j]) > pitch * 0.25:
            return None
        return i, j

    # each piece's score per cell
    score: list[dict[tuple[int, int], float]] = []
    for p in per_piece:
        sc: dict[tuple[int, int], float] = {}
        for f in p:
            c = cell(f[1], f[2])
            if c and f[0] > sc.get(c, 0):
                sc[c] = f[0]
        score.append(sc)
    lines = [[(i, j) for j in range(len(rows))] for i in range(len(cols))] + [[(i, j) for i in range(len(cols))] for j in range(len(rows))]
    # cells some piece surely covers are not free for another piece
    taken = {c for sc in score for c, v in sc.items() if v >= STRONG}

    def edge_density(c: tuple[int, int]) -> float:
        x, y, h = cols[c[0]], rows[c[1]], pitch * 0.35
        e = board[int(y - h - region[1]):int(y + h - region[1]), int(x - h - region[0]):int(x + h - region[0])]
        return float(e.mean()) if e.size else 0.0

    moves, notes, used = [], [], set()
    order = sorted(range(len(cards)), key=lambda k: -max(score[k].values(), default=0))
    for k in order:
        sc = score[k]
        if not sc:
            notes.append(f"piece {k}: no copies")
            continue
        # the piece's line: the row or column through its best copy that holds
        # the most of its copies (weak look-alikes elsewhere do not count)
        top_cell = max(sc, key=sc.get)
        best = max((ln for ln in lines if top_cell in ln), key=lambda ln: (sum(1 for c in ln if sc.get(c, 0) >= WEAK), sum(sc.get(c, 0) for c in ln)))
        copies = [c for c in best if sc.get(c, 0) >= WEAK]
        if len(copies) < 2 or max(sc[c] for c in copies) < SURE_LINE:
            notes.append(f"piece {k}: {len(copies)} copies")
            continue
        free = [c for c in best if c not in copies and c not in taken and c not in used]
        if not free:
            notes.append(f"piece {k}: its line is full (a decoy)")
            continue
        slot = min(free, key=edge_density)  # an empty cell has the fewest outlines
        used.add(slot)
        l, t, r, b = cards[k]
        moves.append((((l + r) // 2, (t + b) // 2), (int(cols[slot[0]]), int(rows[slot[1]]))))
        notes.append(f"piece {k} ({len(copies)} copies) -> cell {slot[0] + 1},{slot[1] + 1} of {len(cols)}x{len(rows)}")
    reason = f"copies: {'; '.join(notes)}; pitch {pitch:.0f}"
    if not moves:
        return DragAnswer(None, None, reason, pieces=cards)
    # "Drag the correct item": one drag. The piece with the strongest copies
    # goes first in `order`, so its move is the one made.
    return DragAnswer(moves[0][0], moves[0][1], reason, pieces=cards, moves=moves[:1])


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
    for a, b in ans.moves or ([(ans.start, ans.end)] if ans.start and ans.end else []):
        d.line([a, b], fill=(22, 163, 74), width=4)
        d.ellipse((b[0] - 6, b[1] - 6, b[0] + 6, b[1] + 6), outline=(220, 38, 38), width=3)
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
