"""Block-shape reader for "Click the THREE matching shapes".

The shapes are flat pieces made of cubes (like tetris pieces), drawn from
slightly above and turned to random angles on a colourful collage. Neither
eye can tell such pieces apart, so this reads their outlines directly:

1. cut each piece out: DINOv2 patch features split block from collage
   (dino_masks), then GrabCut snaps the mask to the real block edges;
2. read each piece as a grid of cubes (three_by_grid): turn it upright, find
   the cube size from the dark lines between cubes, mark covered cells;
3. answer the three pieces whose cube layouts are identical under rotation,
   or else differ by the fewest cubes. A bigger piece that contains the
   target piece differs by at least one cube, so it never ties an exact copy.

The older outline-overlap matcher (three_matching) is kept for comparison.
"""

from __future__ import annotations

import itertools

import cv2
import numpy as np
from PIL import Image

UP = 3  # crops are ~50 px; work at 3x


def round_masks(view: Image.Image, boxes: list[tuple[int, int, int, int]], canvas: tuple[int, int, int, int]) -> list[np.ndarray]:
    """Block masks for every piece in one round, from colour statistics.

    All pieces in a round share one block colour, and that colour is rare in
    the collage. So: colour histogram of the collage (canvas outside every
    box) against the histogram inside the boxes; pixels whose colour is far
    more common inside the boxes are block pixels (histogram backprojection)."""
    lab = cv2.cvtColor(np.array(view), cv2.COLOR_RGB2LAB)
    q = (lab // 16).astype(np.int32)  # 16 bins per channel
    idx = q[..., 0] * 256 + q[..., 1] * 16 + q[..., 2]
    x0, y0, x1, y1 = canvas
    inside = np.zeros(idx.shape, bool)
    for bx0, by0, bx1, by1 in boxes:
        inside[by0:by1, bx0:bx1] = True
    on_canvas = np.zeros(idx.shape, bool)
    on_canvas[y0:y1, x0:x1] = True
    near = cv2.dilate(inside.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
    bg = np.bincount(idx[on_canvas & ~near], minlength=4096).astype(float)
    fg = np.bincount(idx[inside], minlength=4096).astype(float)
    bg /= max(bg.sum(), 1)
    fg /= max(fg.sum(), 1)
    p = fg / (fg + bg + 1e-9)
    prob = p[idx]
    out = []
    for bx0, by0, bx1, by1 in boxes:
        pr = prob[by0:by1, bx0:bx1]
        pr = cv2.resize(pr.astype(np.float32), ((bx1 - bx0) * UP, (by1 - by0) * UP), interpolation=cv2.INTER_LINEAR)
        pr = cv2.GaussianBlur(pr, (0, 0), 1.5)
        m = (pr > 0.6).astype(np.uint8)
        k = UP * 2 + 1
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
        out.append(_largest_filled(m))
    return out


def dino_masks(crops: list[Image.Image], dino, side: int = 448) -> list[np.ndarray]:
    """Block masks from DINOv2 patch features, shared across a round.

    Blocks are drawn see-through (the collage pattern shows through), so
    colour rules fail. DINOv2 patch features ignore such overlays: cluster all
    patches of the tight crops into two groups and keep the group that fills
    the crop centres (the pieces)."""
    import torch
    from sklearn.cluster import KMeans

    def patches(images):
        feats, shapes = [], []
        with torch.no_grad():
            for c in images:
                inp = dino.proc(images=c.resize((side, side), Image.BICUBIC), return_tensors="pt", do_resize=False, do_center_crop=False).to(dino.model.device)
                tok = dino.model(**inp).last_hidden_state[0, 1:]
                feats.append(torch.nn.functional.normalize(tok, dim=-1).float().cpu().numpy())
                shapes.append(int(round(tok.shape[0] ** 0.5)))
        return feats, shapes

    feats, shapes = patches(crops)
    km = KMeans(n_clusters=2, n_init=4, random_state=0).fit(np.concatenate(feats))
    labs = np.split(km.labels_, np.cumsum([len(f) for f in feats])[:-1])
    centre_votes = np.zeros(2)
    for lab, g in zip(labs, shapes):
        grid = lab.reshape(g, g)
        centre_votes += np.bincount(grid[g // 3: 2 * g // 3, g // 3: 2 * g // 3].ravel(), minlength=2)
    block = int(np.argmax(centre_votes))
    out = []
    for c, lab, g in zip(crops, labs, shapes):
        grid = (lab.reshape(g, g) == block).astype(np.float32)
        m = cv2.resize(grid, (c.width * UP, c.height * UP), interpolation=cv2.INTER_LINEAR) > 0.5
        m = cv2.morphologyEx(m.astype(np.uint8), cv2.MORPH_OPEN, np.ones((UP * 3, UP * 3), np.uint8))
        out.append(_refine(c, _largest_filled(m)))
    return out


def _refine(crop: Image.Image, rough: np.ndarray) -> np.ndarray:
    """Snap a rough (patch-sized) mask to the real block edges with GrabCut.

    DINOv2 patches give the right piece but soft, blobby edges; exact shape
    matching needs the edges where the cubes really end."""
    if rough.sum() < 50:
        return rough
    a = np.array(crop.resize((crop.width * UP, crop.height * UP), Image.BICUBIC))
    k = np.ones((UP * 2 + 1, UP * 2 + 1), np.uint8)
    inner = cv2.erode(rough.astype(np.uint8), k, iterations=2).astype(bool)
    outer = cv2.dilate(rough.astype(np.uint8), k, iterations=2).astype(bool)
    gc = np.full(rough.shape, cv2.GC_BGD, np.uint8)
    gc[outer] = cv2.GC_PR_BGD
    gc[rough] = cv2.GC_PR_FGD
    gc[inner] = cv2.GC_FGD
    bg, fg = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(a, gc, None, bg, fg, 4, cv2.GC_INIT_WITH_MASK)
    except cv2.error:
        return rough
    m = np.isin(gc, (cv2.GC_FGD, cv2.GC_PR_FGD)).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    return _largest_filled(m)


def _largest_filled(m: np.ndarray) -> np.ndarray:
    n, lab, st, _ = cv2.connectedComponentsWithStats(m, 8)
    if n <= 1:
        return m.astype(bool)
    # The piece is the blob covering most of the crop's middle (a wider crop
    # can catch part of a neighbour); fall back to the biggest blob.
    h, w = m.shape
    mid = lab[h // 4: 3 * h // 4, w // 4: 3 * w // 4]
    votes = np.bincount(mid.ravel(), minlength=n)[1:]
    k = 1 + int(np.argmax(votes)) if votes.max() > 0 else 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    m = (lab == k).astype(np.uint8)
    ff = np.pad(m, 1)
    cv2.floodFill(ff, np.zeros((h + 4, w + 4), np.uint8), (0, 0), 1)
    return (m | (1 - ff[1:-1, 1:-1])).astype(bool)  # fill holes


def _centred(m: np.ndarray, size: int) -> np.ndarray:
    ys, xs = np.nonzero(m)
    out = np.zeros((size, size), np.uint8)
    if not len(xs):
        return out
    yy = (ys - ys.mean() + size / 2).astype(int)
    xx = (xs - xs.mean() + size / 2).astype(int)
    ok = (yy >= 0) & (yy < size) & (xx >= 0) & (xx < size)
    out[yy[ok], xx[ok]] = 1
    return out


def _rotations(m: np.ndarray, size: int, step: int) -> list[np.ndarray]:
    out = []
    c = size / 2
    for ang in range(0, 360, step):
        r = cv2.warpAffine(m, cv2.getRotationMatrix2D((c, c), ang, 1.0), (size, size), flags=cv2.INTER_NEAREST)
        out.append(_centred(r.astype(bool), size))
    return out


def _solidity(m: np.ndarray) -> float:
    cs, _ = cv2.findContours(m.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cs:
        return 0.0
    c = max(cs, key=cv2.contourArea)
    hull = cv2.contourArea(cv2.convexHull(c))
    return float(cv2.contourArea(c) / hull) if hull else 0.0


def similarity(masks: list[np.ndarray], step: int = 4, mirror: bool = False) -> np.ndarray:
    """Pairwise score: best IoU over rotations, scaled down by area mismatch."""
    size = int(max(max(m.shape) for m in masks) * 1.5)
    cen = [_centred(m, size) for m in masks]
    rots = []
    for c in cen:
        rr = _rotations(c, size, step)
        if mirror:
            rr += _rotations(c[:, ::-1].copy(), size, step)
        rots.append(rr)
    areas = np.array([c.sum() for c in cen], float)
    n = len(masks)
    sim = np.zeros((n, n))
    shifts = [(dy, dx) for dy in range(-6, 7, 3) for dx in range(-6, 7, 3)]
    for i, j in itertools.combinations(range(n), 2):
        a = cen[i].astype(bool)
        small = max(min(areas[i], areas[j]), 1)
        # Exact match, not "fits inside": count the pixels where the two
        # outlines disagree (XOR), at the best rotation and a small shift,
        # relative to the smaller piece. A piece that only contains the other
        # leaves its extra cubes uncovered, so it scores a cube or more of
        # mismatch even when the overlap (IoU) looks good.
        miss = np.inf
        for r in rots[j]:
            r = r.astype(bool)
            for dy, dx in shifts:
                rr = np.roll(np.roll(r, dy, 0), dx, 1)
                miss = min(miss, (a ^ rr).sum() / small)
        sim[i, j] = sim[j, i] = max(0.0, 1.0 - miss)
    return sim


def three_matching(ch, dino=None, mirror: bool = False) -> tuple[list[int], np.ndarray]:
    """The three pieces of a Challenge (see challenge.py) that match best.
    With a DinoEye, masks come from DINOv2 patches; otherwise from colour."""
    from challenge import canvas_box, _header_bottom

    if dino is not None:
        masks = dino_masks([o.crop for o in ch.objects], dino)
    else:
        rgb = np.array(ch.view)
        masks = round_masks(ch.view, [o.box for o in ch.objects], canvas_box(rgb, _header_bottom(rgb)))
    crops = ch.objects
    sim = similarity(masks, mirror=mirror)
    best, pick = -1.0, [0, 1, 2]
    for t in itertools.combinations(range(len(crops)), 3):
        s = min(sim[t[0], t[1]], sim[t[0], t[2]], sim[t[1], t[2]])  # all three must agree
        if s > best:
            best, pick = s, list(t)
    return pick, sim


# ---------- Cube-grid reading: exact shape matching ----------
#
# Pixel outlines only say "roughly alike": a piece that contains the target
# piece plus a cube still overlaps it well. So read each piece as the set of
# grid cells (cubes) it covers, then compare those sets exactly.
# 1. turn the piece so its cube edges run along x and y (minAreaRect angle);
# 2. find the cube size for the round from the dark lines between cubes
#    (they repeat every cube: autocorrelation of the edge profile);
# 3. lay that grid over the piece where it best fits the lines; a cell is a
#    cube when the piece covers more than half of it;
# 4. a piece's "shape key" is its cube layout in a rotation-free form, so
#    two pieces match only when their keys are identical.


def _upright(crop: Image.Image, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Gray image and mask turned so the piece's edges run along x and y."""
    gray = cv2.cvtColor(np.array(crop.resize((mask.shape[1], mask.shape[0]), Image.BICUBIC)), cv2.COLOR_RGB2GRAY)
    cs, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cs:
        return gray, mask
    (cx, cy), _, ang = cv2.minAreaRect(max(cs, key=cv2.contourArea))
    h, w = mask.shape
    side = int(np.hypot(h, w)) + 4
    M = cv2.getRotationMatrix2D((cx, cy), ang, 1.0)
    M[0, 2] += side / 2 - cx
    M[1, 2] += side / 2 - cy
    g = cv2.warpAffine(gray, M, (side, side), flags=cv2.INTER_LINEAR, borderValue=0)
    m = cv2.warpAffine(mask.astype(np.uint8), M, (side, side), flags=cv2.INTER_NEAREST) > 0
    return g, m


def _profiles(gray: np.ndarray, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """How much dark cube-edge line runs down each column (x) and along each
    row (y). Black-hat picks thin dark lines and ignores the softer collage
    swirls that show through the see-through blocks."""
    inner = cv2.erode(mask.astype(np.uint8), np.ones((UP * 2 + 1, UP * 2 + 1), np.uint8)) > 0
    k = UP * 3
    vert = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, np.ones((1, k), np.uint8)).astype(np.float32) * inner
    horiz = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, np.ones((k, 1), np.uint8)).astype(np.float32) * inner
    return vert.sum(0), horiz.sum(1)


def _autocorr(p: np.ndarray, max_lag: int) -> np.ndarray:
    p = p - p.mean()
    full = np.correlate(p, p, "full")[len(p) - 1:]
    full = full / (full[0] or 1)
    return np.pad(full, (0, max(0, max_lag + 1 - len(full))))[: max_lag + 1]


def cube_size(uprights: list[tuple[np.ndarray, np.ndarray]]) -> int:
    """Cube edge length (pixels at UP x) for a round.

    Prior from area: pieces hold about 3 to 9 cubes, so the median piece
    area / 5 is a rough cube area. Then refine with the lag at which the
    edge-line profiles of all pieces repeat best, near that prior."""
    areas = [m.sum() for _, m in uprights if m.sum()]
    prior = float(np.sqrt(np.median(areas) / 5)) if areas else 12 * UP
    lo, hi = int(prior * 0.7), int(prior * 1.8)
    acc = np.zeros(hi + 1)
    for g, m in uprights:
        px, py = _profiles(g, m)
        acc += _autocorr(px, hi) + _autocorr(py, hi)
    band = acc[lo:hi + 1]
    # The swirls behind the blocks add repeats at about half a cube; take the
    # longest lag that repeats nearly as well as the best one.
    good = np.nonzero(band >= band.max() - 0.1 * (band.max() - band.min()))[0]
    return int(lo + good.max())


def read_grid(g: np.ndarray, m: np.ndarray, size: int) -> np.ndarray:
    """The piece as a 0/1 grid of cubes, for a given cube size."""
    px, py = _profiles(g, m)
    ys, xs = np.nonzero(m)
    if not len(xs):
        return np.zeros((0, 0), bool)

    def offset(profile: np.ndarray, lo: int, hi: int) -> int:
        # grid lines where the edge profile peaks, starting near the piece's edge
        best, best_s = lo, -1.0
        for o in range(lo - size // 2, lo + size // 2 + 1):
            pos = np.arange(o, hi + size, size)
            pos = pos[(pos >= 0) & (pos < len(profile))]
            s = float(profile[pos].sum()) if len(pos) else 0.0
            if s > best_s:
                best, best_s = o, s
        return best

    ox = offset(px, xs.min(), xs.max())
    oy = offset(py, ys.min(), ys.max())
    cols = range(ox - size, xs.max() + size, size)
    rows = range(oy - size, ys.max() + size, size)
    grid = np.zeros((len(rows), len(cols)), bool)
    for r, y0 in enumerate(rows):
        for c, x0 in enumerate(cols):
            cell = m[max(0, y0): max(0, y0 + size), max(0, x0): max(0, x0 + size)]
            grid[r, c] = cell.size > 0 and cell.sum() > 0.6 * size * size  # cube sides add a partial row
    rr, cc = np.nonzero(grid)
    return grid[rr.min(): rr.max() + 1, cc.min(): cc.max() + 1] if len(rr) else grid[:0, :0]


def shape_key(grid: np.ndarray, mirror: bool = False) -> str:
    """The same string for a layout and its 90-degree turns (and mirror)."""
    if not grid.size:
        return ""
    forms = [np.rot90(grid, k) for k in range(4)]
    if mirror:
        forms += [np.rot90(grid[:, ::-1], k) for k in range(4)]
    return min("/".join("".join("#" if v else "." for v in row) for row in f) for f in forms)


def grid_distance(a: np.ndarray, b: np.ndarray, mirror: bool = False) -> int:
    """Fewest cells that differ between two cube layouts, over turns and shifts."""
    if not a.size or not b.size:
        return 99
    forms = [np.rot90(b, k) for k in range(4)]
    if mirror:
        forms += [np.rot90(b[:, ::-1], k) for k in range(4)]
    best = 99
    for f in forms:
        H = max(a.shape[0], f.shape[0]) + 2
        W = max(a.shape[1], f.shape[1]) + 2
        A = np.zeros((H * 2, W * 2), bool)
        A[H // 2: H // 2 + a.shape[0], W // 2: W // 2 + a.shape[1]] = a
        for dy in range(0, H * 2 - f.shape[0] + 1):
            for dx in range(0, W * 2 - f.shape[1] + 1):
                B = np.zeros_like(A)
                B[dy: dy + f.shape[0], dx: dx + f.shape[1]] = f
                best = min(best, int((A ^ B).sum()))
    return best


def three_by_grid(ch, dino, mirror: bool = False) -> tuple[list[int], list[str], int, bool]:
    """The three pieces whose cube layouts agree best.

    Returns (pick, keys, cube size, exact): exact is True when the three
    layouts are identical. Otherwise the pick is the triple with the fewest
    differing cubes (a piece that holds the target plus a cube differs by one
    cube, so it loses to exact copies)."""
    crops = [o.crop for o in ch.objects]
    masks = dino_masks(crops, dino)
    ups = [_upright(c, m) for c, m in zip(crops, masks)]
    size = cube_size(ups)
    grids = [read_grid(g, m, size) for g, m in ups]
    keys = [shape_key(gr, mirror) for gr in grids]
    n = len(grids)
    dist = np.full((n, n), 99)
    for i, j in itertools.combinations(range(n), 2):
        dist[i, j] = dist[j, i] = grid_distance(grids[i], grids[j], mirror)
    best, pick = None, [0, 1, 2]
    for t in itertools.combinations(range(n), 3):
        d = sorted([dist[t[0], t[1]], dist[t[0], t[2]], dist[t[1], t[2]]], reverse=True)
        if best is None or d < best:
            best, pick = d, list(t)
    return pick, keys, size, best is not None and best[0] == 0
