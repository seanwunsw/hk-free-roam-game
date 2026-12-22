"""Collision proxies for one Open3Dhk building.

REBUILD §3b, the version with the approved gate (not the podium proposals):

- Rasterise the roof at 0.5 m (the highest triangle over each cell centre).
- 1D k-means into 1 to 4 height layers. Each 4-connected piece of a layer is one
  convex hull. The hull top is that layer's p98; the bottom is the mesh base.
- A piece whose hull area exceeds its cells by more than 5% is split. Nine
  candidate cuts in x and nine in y; the cut that leaves the smallest total
  hull area is kept, and only when it actually shrinks the hull.
- At most 8 hulls. Among layer counts that fit, keep the volume ratio closest
  to 1. Volume is hull area times height over cell area times height.

The set gate is median volume ratio <= 1.15, p95 <= 1.35, and <= 8 hulls on
every building. Those three numbers are the approved gate. A building whose
roof p98 is more than 30 m above its base is flagged for FarGrid; placing it
is the UE import, which this module does not do.
"""

from __future__ import annotations

import numpy as np

CELL_M = 0.5
MAX_LAYERS = 4
MAX_HULLS = 8
CONCAVE_EXTRA = 0.05  # split when hull area / cell area > 1 + this
N_CUTS = 9
FAR_GRID_ABOVE_M = 30.0
# Approved collision gate. Do not loosen these to make a run pass.
GATE_MEDIAN = 1.15
GATE_P95 = 1.35
GATE_HULLS = MAX_HULLS

_NEIGHBOURS = np.array([[0, 1, 0], [1, 1, 1], [0, 1, 0]], dtype=int)


def _kmeans_1d(values: np.ndarray, k: int) -> np.ndarray:
    """Deterministic 1D k-means. The first centre is the highest sample, so a
    tower is not lost inside a podium-heavy percentile init. Empty clusters
    are dropped and the labels packed to 0..k'-1."""
    v = np.asarray(values, dtype=np.float64)
    if k <= 1 or len(v) == 0:
        return np.zeros(len(v), dtype=np.int16)
    centres = [float(v[int(np.argmax(v))])]
    for _ in range(1, k):
        dist = np.min(np.abs(v[:, None] - np.asarray(centres)[None, :]), axis=1)
        centres.append(float(v[int(np.argmax(dist))]))
    centres = np.asarray(centres, dtype=np.float64)
    labels = np.zeros(len(v), dtype=np.int64)
    for _ in range(40):
        labels = np.abs(v[:, None] - centres[None, :]).argmin(axis=1)
        nxt = centres.copy()
        for i in range(k):
            take = labels == i
            if take.any():
                nxt[i] = float(v[take].mean())
        if np.allclose(nxt, centres):
            break
        centres = nxt
    used = [i for i in range(k) if np.any(labels == i)]
    remap = {old: new for new, old in enumerate(used)}
    return np.asarray([remap[int(i)] for i in labels], dtype=np.int16)


def _raster(pts: np.ndarray, tris: np.ndarray, spacing: float):
    """Roof height at cell centres, plus the cell-corner origin of cell (0, 0)."""
    from tools.pipeline.terrain_tb import rasterise

    if len(pts) == 0 or len(tris) == 0:
        return None
    minx, miny = float(pts[:, 0].min()), float(pts[:, 1].min())
    maxx, maxy = float(pts[:, 0].max()), float(pts[:, 1].max())
    x0 = float(np.floor(minx / spacing) * spacing)
    y0 = float(np.floor(miny / spacing) * spacing)
    # Cells that can hold a sample. A footprint that ends on a grid line does not gain an extra cell.
    nx = max(1, int(np.ceil((maxx - x0) / spacing - 1e-8)))
    ny = max(1, int(np.ceil((maxy - y0) / spacing - 1e-8)))
    z, _, _ = rasterise(pts, tris, x0 + spacing * 0.5, y0 + spacing * 0.5, spacing, nx, ny)
    return z, x0, y0


def _hull(mask: np.ndarray, x0: float, y0: float, spacing: float) -> tuple[float, list]:
    """Area and corner ring of the convex hull of the occupied cells' squares."""
    from scipy.spatial import ConvexHull, QhullError

    iy, ix = np.nonzero(mask)
    if len(ix) == 0:
        return 0.0, []
    s = spacing
    x = x0 + ix.astype(np.float64) * s
    y = y0 + iy.astype(np.float64) * s
    corners = np.concatenate([
        np.column_stack([x, y]),
        np.column_stack([x + s, y]),
        np.column_stack([x, y + s]),
        np.column_stack([x + s, y + s]),
    ], axis=0)
    corners = np.unique(np.round(corners, 6), axis=0)
    cell_area = float(len(ix) * s * s)
    if len(corners) < 3:
        return cell_area, corners.tolist()
    try:
        hull = ConvexHull(corners)
    except QhullError:
        return cell_area, corners.tolist()
    ring = corners[hull.vertices]
    # Close the ring so a later importer can use it as a polygon.
    ring = np.vstack([ring, ring[:1]])
    return float(hull.volume), [[round(float(a), 4), round(float(b), 4)] for a, b in ring]


def _cut_positions(coords: np.ndarray) -> list[float]:
    gaps = np.unique(np.round(coords, 6))
    if len(gaps) < 2:
        return []
    mids = (gaps[:-1] + gaps[1:]) * 0.5
    if len(mids) <= N_CUTS:
        return [float(m) for m in mids]
    pick = np.round(np.linspace(0, len(mids) - 1, N_CUTS)).astype(int)
    return [float(mids[i]) for i in dict.fromkeys(pick.tolist())]


def _best_cut(mask: np.ndarray, x0: float, y0: float, spacing: float, hull_area: float):
    """The x or y cut whose two hulls are smallest, if that beats the unsplit hull."""
    iy, ix = np.nonzero(mask)
    if len(ix) < 4:
        return None
    best = None
    cx = x0 + (ix.astype(np.float64) + 0.5) * spacing
    cy = y0 + (iy.astype(np.float64) + 0.5) * spacing
    for axis, coord in (("x", cx), ("y", cy)):
        for cut in _cut_positions(coord):
            side = coord < cut
            if not side.any() or side.all():
                continue
            left = np.zeros(mask.shape, dtype=bool)
            right = np.zeros(mask.shape, dtype=bool)
            left[iy[side], ix[side]] = True
            right[iy[~side], ix[~side]] = True
            area_l, _ = _hull(left, x0, y0, spacing)
            area_r, _ = _hull(right, x0, y0, spacing)
            total = area_l + area_r
            if total < hull_area - 1e-6 and (best is None or total < best[0]):
                best = (total, axis, cut, left, right)
    return best


def _components(labels: np.ndarray) -> list[tuple[int, np.ndarray]]:
    from scipy.ndimage import label

    out = []
    for layer in range(int(labels.max()) + 1 if labels.size and labels.max() >= 0 else 0):
        mask = labels == layer
        if not mask.any():
            continue
        lab, n = label(mask, structure=_NEIGHBOURS)
        for i in range(1, n + 1):
            out.append((layer, lab == i))
    return out


def _merge_until(pieces: list[dict], x0: float, y0: float, spacing: float) -> list[dict]:
    """Join the pair that adds the least hull area, until at most MAX_HULLS remain.

    Only used when a building already has more than 8 separate pieces before any
    concave split. The taller top is kept so the merge does not slice a roof.
    """
    while len(pieces) > MAX_HULLS:
        best = None
        for i in range(len(pieces)):
            for j in range(i + 1, len(pieces)):
                both = pieces[i]["mask"] | pieces[j]["mask"]
                area, ring = _hull(both, x0, y0, spacing)
                added = area - pieces[i]["area"] - pieces[j]["area"]
                if best is None or added < best[0]:
                    best = (added, i, j, area, ring, both)
        _, i, j, area, ring, both = best
        kept, drop = (i, j) if pieces[i]["top"] >= pieces[j]["top"] else (j, i)
        pieces[kept] = {
            **pieces[kept],
            "mask": both,
            "area": area,
            "ring": ring,
            "top": max(pieces[i]["top"], pieces[j]["top"]),
        }
        del pieces[drop]
    return pieces


def _piece(layer: int, mask: np.ndarray, top: float, x0: float, y0: float, spacing: float) -> dict:
    area, ring = _hull(mask, x0, y0, spacing)
    return {"layer": layer, "mask": mask, "top": top, "area": area, "ring": ring, "frozen": False}


def _split_until(pieces: list[dict], x0: float, y0: float, spacing: float) -> list[dict]:
    while len(pieces) < MAX_HULLS:
        choice = None
        for i, piece in enumerate(pieces):
            if piece["frozen"]:
                continue
            cells = float(piece["mask"].sum()) * spacing * spacing
            if cells <= 0 or piece["area"] <= cells * (1.0 + CONCAVE_EXTRA):
                piece["frozen"] = True
                continue
            extra = piece["area"] - cells
            if choice is None or extra > choice[0]:
                choice = (extra, i)
        if choice is None:
            break
        i = choice[1]
        piece = pieces[i]
        cut = _best_cut(piece["mask"], x0, y0, spacing, piece["area"])
        if cut is None:
            piece["frozen"] = True
            continue
        _, _, _, left, right = cut
        pieces[i] = _piece(piece["layer"], left, piece["top"], x0, y0, spacing)
        pieces.append(_piece(piece["layer"], right, piece["top"], x0, y0, spacing))
    return pieces


def _hulls_for_labels(labels: np.ndarray, heights: np.ndarray, x0: float, y0: float, spacing: float, base: float) -> list[dict]:
    pieces = []
    for layer, mask in _components(labels):
        samples = heights[mask]
        top = float(np.percentile(samples, 98)) if len(samples) else base
        pieces.append(_piece(layer, mask, top, x0, y0, spacing))
    pieces = _merge_until(pieces, x0, y0, spacing)
    pieces = _split_until(pieces, x0, y0, spacing)
    return pieces


def _ratio(pieces: list[dict], heights: np.ndarray, base: float, spacing: float) -> float | None:
    cell = float(np.maximum(heights[np.isfinite(heights)] - base, 0.0).sum()) * spacing * spacing
    if cell <= 1e-6:
        return None
    proxy = 0.0
    for piece in pieces:
        proxy += piece["area"] * max(0.0, piece["top"] - base)
    return proxy / cell


def build_proxy(pts: np.ndarray, tris: np.ndarray, spacing: float = CELL_M, layers: int | None = None) -> dict:
    """One building. `layers` forces a layer count; the default tries 1..4.

    Points are game metres: x east, y north, z up.
    """
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
    tris = np.asarray(tris, dtype=np.int64).reshape(-1, 3)
    base = float(pts[:, 2].min()) if len(pts) else 0.0
    empty = {
        "base_m": base,
        "roof_p98_m": base,
        "height_m": 0.0,
        "far_grid": False,
        "layers": 0,
        "n_hulls": 0,
        "volume_ratio": None,
        "hulls": [],
        "cells": 0,
    }
    raster = _raster(pts, tris, spacing) if len(tris) else None
    if raster is None:
        return empty
    grid, x0, y0 = raster
    occ = np.isfinite(grid)
    if not occ.any():
        return empty
    heights = np.where(occ, grid, np.nan)
    samples = grid[occ]
    roof_p98 = float(np.percentile(samples, 98))
    height = roof_p98 - base
    tried = [layers] if layers is not None else range(1, MAX_LAYERS + 1)
    best = None
    for k in tried:
        flat = _kmeans_1d(samples, int(k))
        labels = np.full(grid.shape, -1, dtype=np.int16)
        labels[occ] = flat
        pieces = _hulls_for_labels(labels, heights, x0, y0, spacing, base)
        ratio = _ratio(pieces, heights, base, spacing)
        if ratio is None or len(pieces) > MAX_HULLS:
            continue
        # Closest to 1. A tie keeps fewer hulls, then the smaller layer count.
        rank = (abs(ratio - 1.0), len(pieces), int(k))
        if best is None or rank < best[0]:
            best = (rank, int(flat.max()) + 1 if len(flat) else 0, pieces, ratio)
    if best is None:
        return {**empty, "roof_p98_m": round(roof_p98, 3), "height_m": round(height, 3), "cells": int(occ.sum())}
    _, n_layers, pieces, ratio = best
    hulls = []
    for piece in pieces:
        hulls.append({
            "layer": int(piece["layer"]),
            "bottom_m": round(base, 4),
            "top_m": round(float(piece["top"]), 4),
            "area_m2": round(float(piece["area"]), 4),
            "ring": piece["ring"],
        })
    return {
        "base_m": round(base, 4),
        "roof_p98_m": round(roof_p98, 4),
        "height_m": round(height, 4),
        "far_grid": bool(height > FAR_GRID_ABOVE_M),
        "layers": int(n_layers),
        "n_hulls": len(hulls),
        "volume_ratio": round(float(ratio), 4),
        "hulls": hulls,
        "cells": int(occ.sum()),
    }


def summarise(proxies: list[dict]) -> dict:
    """The approved set gate. `ok` is false when the median, the p95, or any
    building's hull count is outside it. Nothing here widens the limits."""
    ratios = np.asarray([p["volume_ratio"] for p in proxies if p.get("volume_ratio") is not None], dtype=np.float64)
    hulls = np.asarray([int(p.get("n_hulls") or 0) for p in proxies], dtype=np.int64)
    med = float(np.median(ratios)) if len(ratios) else None
    p95 = float(np.percentile(ratios, 95)) if len(ratios) else None
    max_hulls = int(hulls.max()) if len(hulls) else 0
    ok = med is not None and med <= GATE_MEDIAN + 1e-9 and p95 <= GATE_P95 + 1e-9 and max_hulls <= GATE_HULLS
    return {
        "n": len(proxies),
        "n_with_volume": int(len(ratios)),
        "median": None if med is None else round(med, 4),
        "p95": None if p95 is None else round(p95, 4),
        "max_hulls": max_hulls,
        "far_grid": int(sum(1 for p in proxies if p.get("far_grid"))),
        "limits": {"median": GATE_MEDIAN, "p95": GATE_P95, "hulls": GATE_HULLS},
        "ok": bool(ok),
    }
