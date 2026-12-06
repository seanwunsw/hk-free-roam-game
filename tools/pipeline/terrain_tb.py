"""Open3Dhk TERRAIN(TB) heightmap: the LandsD 3D terrain mesh of each prepared sheet, rasterised
onto the landscape grid and composed with the SRTM/OSM terrain outside the sheets.

  rasterise   exact TIN (barycentric) height at every grid vertex the triangles cover; where
              triangles overlap the higher one wins.
  merge       each vertex comes from the sheet whose nominal 750 x 600 m rectangle holds it;
              vertices on a shared edge average the two sheets.
  feather     on a seam line delta = zB - zA. Where |delta| > FEATHER_MIN_DELTA_M it is spread
              linearly over FEATHER_M on each side (local, never a whole-map smoothing).
  compose     TB right up to its edge (no blend inside the sheets). Outside TB, including holes,
              a smoothstep over BLEND_M runs from the nearest TB-edge value out to SRTM shifted
              on land by a local TB - SRTM offset (median per OFFSET_TILE_M tile near the TB
              edge, nearest tile outward, smoothed). OSM land/sea stays the authority for the
              shoreline: land >= LAND_MIN_M, sea <= the SRTM shelf; optionally TB-covered sea
              ramps from TB at the bank to the seabed over channel_ramp_m (off by default).
              Long term the margin should come from the LandsD 5 m DTM instead of SRTM.

Prepared sheets come from tools/hkmap (`prepare`): <work_dir>/open3dhk/prepared/<sheet>/objects.json.
Their summary origin must equal the frame origin.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

SHEET_HALF_X_M = 375.0
SHEET_HALF_Y_M = 300.0
FEATHER_M = 8.0
FEATHER_MIN_DELTA_M = 0.05
BLEND_M = 90.0          # >= 3 SRTM cells (1 arc-second ~ 31 x 29 m)
OFFSET_TILE_M = 150.0
OFFSET_TILE_MIN_N = 500
OFFSET_EDGE_BAND_M = 150.0
# Seam gate kept from the REBUILD v1 prototype (not the GSE S1-S4 proposal, which Sean has not adopted).
SEAM_RESIDUAL_MAX_M = 0.05
SEAM_FEATHER_SLOPE_MAX_CM_PER_M = 3.0
# S3 is report-only. The allowance is max(S3_ABS_M, the sheets' own interior roughness + this margin).
# Roughness is the same 4-point step on each sheet, centred S3_INTERIOR_CELLS off the seam, so it
# does not use the seam delta and does not depend on the feather.
S3_ABS_M = 0.15
S3_ROUGHNESS_MARGIN_M = 0.05
S3_INTERIOR_CELLS = 4


# --- glTF -----------------------------------------------------------------------------------------
def _node_mats(g: dict) -> list:
    out = []

    def walk(n, parent):
        node = g["nodes"][n]
        local = np.array(node["matrix"], dtype=np.float64).reshape(4, 4).T if "matrix" in node else np.eye(4)
        if "translation" in node:
            local = local.copy()
            local[:3, 3] += node["translation"]
        world = parent @ local
        if "mesh" in node:
            out.append((node["mesh"], world))
        for child in node.get("children", []):
            walk(child, world)

    for root in g["scenes"][g.get("scene", 0)]["nodes"]:
        walk(root, np.eye(4))
    return out


def read_tris(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Points (game x east, game y north, height mPD) and triangle indices of a prepared glTF.
    Prepared glTF is (x, y up, z) with z = -(N - N0)."""
    path = Path(path)
    g = json.loads(path.read_text(encoding="utf-8"))
    bins = [(path.parent / b["uri"]).read_bytes() for b in g["buffers"]]

    def acc(i, dtype, n):
        a = g["accessors"][i]
        bv = g["bufferViews"][a["bufferView"]]
        return np.frombuffer(bins[bv["buffer"]], dtype=dtype, count=a["count"] * n, offset=bv.get("byteOffset", 0) + a.get("byteOffset", 0))

    pts, tris, base = [], [], 0
    for mesh, world in _node_mats(g):
        for prim in g["meshes"][mesh]["primitives"]:
            pos = acc(prim["attributes"]["POSITION"], np.float32, 3).reshape(-1, 3).astype(np.float64)
            p = (world @ np.c_[pos, np.ones(len(pos))].T).T[:, :3]
            ia = g["accessors"][prim["indices"]]
            dtype = {5125: np.uint32, 5123: np.uint16, 5121: np.uint8}[ia["componentType"]]
            idx = acc(prim["indices"], dtype, 1).reshape(-1, 3).astype(np.int64)
            pts.append(np.c_[p[:, 0], -p[:, 2], p[:, 1]])
            tris.append(idx + base)
            base += len(p)
    if not pts:
        return np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64)
    return np.vstack(pts), np.vstack(tris)


# --- raster ---------------------------------------------------------------------------------------
def rasterise(p: np.ndarray, t: np.ndarray, x0: float, y0: float, spacing: float, nx: int, ny: int) -> tuple[np.ndarray, int, int]:
    """TIN height at grid vertices (row 0 = south); overlaps keep the max. NaN where no triangle.
    Returns (grid, degenerate triangles, vertices hit by more than one triangle)."""
    z = np.full((ny, nx), -np.inf)
    hits = np.zeros((ny, nx), dtype=np.int32)
    if len(t) == 0:
        return np.full((ny, nx), np.nan), 0, 0
    a, b, c = p[t[:, 0]], p[t[:, 1]], p[t[:, 2]]
    det = (b[:, 1] - c[:, 1]) * (a[:, 0] - c[:, 0]) + (c[:, 0] - b[:, 0]) * (a[:, 1] - c[:, 1])
    ok = np.abs(det) > 1e-9
    degenerate = int((~ok).sum())
    a, b, c, det = a[ok], b[ok], c[ok], det[ok]
    xs = np.stack([a[:, 0], b[:, 0], c[:, 0]], 1)
    ys = np.stack([a[:, 1], b[:, 1], c[:, 1]], 1)
    ix0 = np.ceil((xs.min(1) - x0) / spacing - 1e-9).astype(np.int64)
    ix1 = np.floor((xs.max(1) - x0) / spacing + 1e-9).astype(np.int64)
    iy0 = np.ceil((ys.min(1) - y0) / spacing - 1e-9).astype(np.int64)
    iy1 = np.floor((ys.max(1) - y0) / spacing + 1e-9).astype(np.int64)
    ix0, iy0 = np.maximum(ix0, 0), np.maximum(iy0, 0)
    ix1, iy1 = np.minimum(ix1, nx - 1), np.minimum(iy1, ny - 1)
    live = (ix1 >= ix0) & (iy1 >= iy0)
    w = ix1 - ix0 + 1
    h = iy1 - iy0 + 1

    def fill(sel, ox, oy):
        cx = ix0[sel][:, None] + ox[None, :]
        cy = iy0[sel][:, None] + oy[None, :]
        inb = (cx <= ix1[sel][:, None]) & (cy <= iy1[sel][:, None])
        px = x0 + cx * spacing
        py = y0 + cy * spacing
        aa, bb, cc, dd = a[sel], b[sel], c[sel], det[sel]
        l1 = ((bb[:, 1] - cc[:, 1])[:, None] * (px - cc[:, 0][:, None]) + (cc[:, 0] - bb[:, 0])[:, None] * (py - cc[:, 1][:, None])) / dd[:, None]
        l2 = ((cc[:, 1] - aa[:, 1])[:, None] * (px - cc[:, 0][:, None]) + (aa[:, 0] - cc[:, 0])[:, None] * (py - cc[:, 1][:, None])) / dd[:, None]
        l3 = 1.0 - l1 - l2
        eps = -1e-7
        m = inb & (l1 >= eps) & (l2 >= eps) & (l3 >= eps)
        zz = l1 * aa[:, 2][:, None] + l2 * bb[:, 2][:, None] + l3 * cc[:, 2][:, None]
        np.maximum.at(z, (cy[m], cx[m]), zz[m])
        np.add.at(hits, (cy[m], cx[m]), 1)

    k = 16
    small = live & (w <= k) & (h <= k)
    oy, ox = np.divmod(np.arange(k * k), k)
    idx = np.nonzero(small)[0]
    for s in range(0, len(idx), 20000):
        sel = np.zeros(len(a), bool)
        sel[idx[s:s + 20000]] = True
        fill(sel, ox, oy)
    for i in np.nonzero(live & ~small)[0]:
        sel = np.zeros(len(a), bool)
        sel[i] = True
        oyy, oxx = np.divmod(np.arange(w[i] * h[i]), w[i])
        fill(sel, oxx, oyy)
    z[np.isinf(z)] = np.nan
    return z, degenerate, int((hits > 1).sum())


# --- sheets and seams -----------------------------------------------------------------------------
def load_objects(sheet_dir: Path) -> tuple[dict, list[dict]]:
    doc = json.loads((Path(sheet_dir) / "objects.json").read_text(encoding="utf-8"))
    if isinstance(doc, list):
        return {}, doc
    return doc.get("summary", {}), doc["objects"]


def sheet_box(tb: dict) -> tuple[float, float, float, float]:
    """Nominal sheet rectangle (game m) from the TB anchor, which is the sheet centre."""
    return (tb["x_m"] - SHEET_HALF_X_M, tb["y_m"] - SHEET_HALF_Y_M, tb["x_m"] + SHEET_HALF_X_M, tb["y_m"] + SHEET_HALF_Y_M)


def seams(boxes: dict) -> list[tuple]:
    """Shared edges (A, B, axis, edge, lo, hi). axis 'x': vertical seam at x = edge, A west of B;
    axis 'y': horizontal seam at y = edge, A south of B."""
    out = []
    for a in sorted(boxes):
        for b in sorted(boxes):
            pa, pb = boxes[a], boxes[b]
            if pa[2] == pb[0] and min(pa[3], pb[3]) > max(pa[1], pb[1]):
                out.append((a, b, "x", pa[2], max(pa[1], pb[1]), min(pa[3], pb[3])))
            if pa[3] == pb[1] and min(pa[2], pb[2]) > max(pa[0], pb[0]):
                out.append((a, b, "y", pa[3], max(pa[0], pb[0]), min(pa[2], pb[2])))
    return out


def _line(z: np.ndarray, axis: str, k: int, lo: int, hi: int) -> np.ndarray:
    return z[lo:hi, k] if axis == "x" else z[k, lo:hi]


def _stats(v: np.ndarray) -> dict | None:
    v = v[~np.isnan(v)]
    if not len(v):
        return None
    return {
        "n": int(len(v)),
        "max_m": round(float(v.max()), 3),
        "p99_m": round(float(np.percentile(v, 99)), 3),
        "p95_m": round(float(np.percentile(v, 95)), 3),
        "over_0_05": int((v > 0.05).sum()),
        "over_0_15": int((v > 0.15).sum()),
    }


def build_tb(prepared: Path, sheets: list[str], origin: tuple[float, float], landscape: dict, log=print,
             feather_m: float = FEATHER_M, min_delta: float = FEATHER_MIN_DELTA_M, feather_m_by_seam: dict | None = None) -> dict:
    """Merged and feathered TB heights on the landscape grid (NaN where no sheet has TB)."""
    x0, y0 = landscape["min_x"], landscape["min_y"]
    spacing = landscape["spacing_x"]
    if abs(landscape["spacing_y"] - spacing) > 1e-9:
        raise ValueError("TB terrain needs square landscape cells")
    nx, ny = landscape["verts_x"], landscape["verts_y"]
    own, boxes, anchors, sheet_stats = {}, {}, [], {}
    for sheet in sheets:
        folder = Path(prepared) / sheet
        if not (folder / "objects.json").exists():
            raise FileNotFoundError(f"prepared Open3Dhk sheet missing: {folder} (run tools\\hkmap.bat prepare)")
        summary, objects = load_objects(folder)
        if summary.get("origin") and [float(v) for v in summary["origin"]] != [float(origin[0]), float(origin[1])]:
            raise ValueError(f"{sheet}: prepared origin {summary['origin']} != frame origin {list(origin)}; re-run prepare")
        tbs = [o for o in objects if o["class"].startswith("TERRAIN")]
        if len(tbs) != 1:
            raise ValueError(f"{sheet}: expected one TERRAIN(TB) object, found {len(tbs)}")
        anchors += [(o["x_m"], o["y_m"], o["h"]) for o in objects if o["class"] == "BUILDING"]
        boxes[sheet] = sheet_box(tbs[0])
        p, t = read_tris(folder / tbs[0]["file"])
        z, degenerate, multi = rasterise(p, t, x0, y0, spacing, nx, ny)
        own[sheet] = z
        sheet_stats[sheet] = {"verts": int(len(p)), "tris": int(len(t)), "degenerate_2d": degenerate, "cells_hit_twice_or_more": multi}
        log(f"TB {sheet}: {len(t)} triangles, {int(np.isfinite(z).sum())} vertices covered")
    xs = x0 + np.arange(nx) * spacing
    ys = y0 + np.arange(ny) * spacing
    acc = np.zeros((ny, nx))
    cnt = np.zeros((ny, nx))
    for sheet, z in own.items():
        bx0, by0, bx1, by1 = boxes[sheet]
        mx = (xs >= bx0 - 1e-6) & (xs <= bx1 + 1e-6)
        my = (ys >= by0 - 1e-6) & (ys <= by1 + 1e-6)
        m = my[:, None] & mx[None, :] & np.isfinite(z)
        acc[m] += z[m]
        cnt[m] += 1
    merged = np.where(cnt > 0, acc / np.maximum(cnt, 1), np.nan)
    del acc, cnt
    height = merged.copy()
    feathered = np.zeros((ny, nx), dtype=bool)
    rows = []
    for a, b, axis, edge, lo, hi in seams(boxes):
        seam_feather_m = float((feather_m_by_seam or {}).get(f"{a}|{b}", feather_m))
        width = max(1, int(round(seam_feather_m / spacing)))
        k = int(round(((edge - x0) if axis == "x" else (edge - y0)) / spacing))
        lo_i = int(round(((lo - y0) if axis == "x" else (lo - x0)) / spacing))
        hi_i = int(round(((hi - y0) if axis == "x" else (hi - x0)) / spacing)) + 1
        # Row k itself, including a TIN edge that sits above the next interior row. Dropping
        # that row and extrapolating the delta is the S3 formula, so it cannot be the check.
        za, zb = _line(own[a], axis, k, lo_i, hi_i), _line(own[b], axis, k, lo_i, hi_i)
        delta = zb - za
        d = np.where(np.isnan(delta) | (np.abs(delta) <= min_delta), 0.0, delta)
        for step in range(1, width):
            wgt = 0.5 * (1.0 - step / width)
            if axis == "x":
                height[lo_i:hi_i, k - step] += d * wgt
                height[lo_i:hi_i, k + step] -= d * wgt
                feathered[lo_i:hi_i, k - step] |= d != 0
                feathered[lo_i:hi_i, k + step] |= d != 0
            else:
                height[k - step, lo_i:hi_i] += d * wgt
                height[k + step, lo_i:hi_i] -= d * wgt
                feathered[k - step, lo_i:hi_i] |= d != 0
                feathered[k + step, lo_i:hi_i] |= d != 0
        if axis == "x":
            feathered[lo_i:hi_i, k] |= d != 0
        else:
            feathered[k, lo_i:hi_i] |= d != 0
        raw = np.abs(delta)
        residual = np.where(d != 0, raw / width, raw)
        slope = round(float(np.nanmax(np.abs(d))) / (2 * width) * 100.0, 2) if np.any(d) else 0.0
        rows.append({
            "pair": f"{a}|{b}", "axis": axis, "edge_m": edge, "line": [lo_i, hi_i, k], "feather_m": seam_feather_m,
            "source_delta": _stats(raw),
            "signed_delta_median_m": round(float(np.nanmedian(delta)), 4) if np.isfinite(delta).any() else None,
            "cells_feathered": int((d != 0).sum()),
            "residual_seam_step_m": _stats(residual),
            "feather_slope_added_cm_per_m": slope,
        })
    seam_ok = all(
        (r["residual_seam_step_m"] is None or r["residual_seam_step_m"]["max_m"] <= SEAM_RESIDUAL_MAX_M)
        and r["feather_slope_added_cm_per_m"] <= SEAM_FEATHER_SLOPE_MAX_CM_PER_M
        for r in rows
    )
    return {
        "height": height,
        "merged": merged,
        "feathered": feathered,
        "boxes": boxes,
        "own": own,
        "anchors": np.array(anchors, dtype=np.float64).reshape(-1, 3),
        "report": {
            "sheets": list(sheets),
            "feather_m": feather_m,
            "feather_min_delta_m": min_delta,
            "sheet_stats": sheet_stats,
            "seams": rows,
            "seam_gate": {
                "rule": f"per seam: residual step after feather <= {SEAM_RESIDUAL_MAX_M} m and feather slope <= {SEAM_FEATHER_SLOPE_MAX_CM_PER_M} cm/m",
                "note": "REBUILD v1 prototype gate; GSE S1-S4 is a proposal pending Sean",
                "ok": bool(seam_ok),
            },
        },
    }


def local_offset(diff: np.ndarray, valid: np.ndarray, landscape: dict, tile_m: float = OFFSET_TILE_M,
                 min_n: int = OFFSET_TILE_MIN_N) -> tuple[np.ndarray, dict]:
    """Smooth offset field from the median of diff per tile_m tile over `valid` cells; tiles with fewer
    than min_n cells take the nearest valid tile. Falls back to the global median."""
    from scipy.ndimage import distance_transform_edt, gaussian_filter, map_coordinates

    ny, nx = diff.shape
    t = max(1, int(round(tile_m / landscape["spacing_x"])))
    ty, tx = -(-ny // t), -(-nx // t)
    tiles = np.full((ty, tx), np.nan)
    for j in range(ty):
        for i in range(tx):
            m = valid[j * t:(j + 1) * t, i * t:(i + 1) * t]
            if int(m.sum()) >= min_n:
                tiles[j, i] = float(np.median(diff[j * t:(j + 1) * t, i * t:(i + 1) * t][m]))
    good = np.isfinite(tiles)
    if not good.any():
        g = float(np.median(diff[valid])) if valid.any() else 0.0
        return np.full(diff.shape, g, dtype=np.float32), {"tiles": 0, "fallback_global_m": round(g, 3)}
    idx = distance_transform_edt(~good, return_distances=False, return_indices=True)
    filled = tiles[tuple(idx)]
    # tile centres sit at (k + 0.5) * t cells
    jj = (np.arange(ny) + 0.5) / t - 0.5
    ii = (np.arange(nx) + 0.5) / t - 0.5
    field = np.empty((ny, nx), dtype=np.float32)
    for start in range(0, ny, 512):
        rows = jj[start:start + 512]
        cy, cx = np.meshgrid(rows, ii, indexing="ij")
        field[start:start + 512] = map_coordinates(filled, [cy, cx], order=1, mode="nearest")
    field = gaussian_filter(field, sigma=t / 2.0, mode="nearest").astype(np.float32)
    v = tiles[good]
    return field, {
        "tiles": int(good.sum()),
        "tile_m": tile_m,
        "tile_median_min_m": round(float(v.min()), 3),
        "tile_median_p50_m": round(float(np.median(v)), 3),
        "tile_median_max_m": round(float(v.max()), 3),
    }


def bank_edge_steps(height: np.ndarray, is_land: np.ndarray, has_tb: np.ndarray) -> np.ndarray:
    """Max 1-cell step to a 4-neighbour at TB-covered OSM-sea cells next to OSM land."""
    from scipy.ndimage import binary_dilation

    edge = binary_dilation(is_land, iterations=1) & ~is_land & has_tb
    step = np.zeros(height.shape, dtype=np.float32)
    for ax in (0, 1):
        for sh in (1, -1):
            np.maximum(step, np.abs(height - np.roll(height, sh, ax)), out=step)
    return step[edge]


def channel_stats(height: np.ndarray, is_land: np.ndarray, has_tb: np.ndarray) -> dict:
    tsea = has_tb & ~is_land
    st = bank_edge_steps(height, is_land, has_tb)
    return {
        "bank_edge_cells": int(len(st)),
        "bank_step_median_m": round(float(np.median(st)), 3) if len(st) else None,
        "bank_step_p90_m": round(float(np.percentile(st, 90)), 3) if len(st) else None,
        "bank_step_max_m": round(float(st.max()), 3) if len(st) else None,
        "tb_sea_above_0_pct": round(100.0 * float((height[tsea] > 0.0).mean()), 2) if tsea.any() else 0.0,
        "tb_sea_above_seabed_pct": round(100.0 * float((height[tsea] > -2.0 + 0.02).mean()), 2) if tsea.any() else 0.0,
    }


def _smoothstep01(t: np.ndarray) -> np.ndarray:
    t = np.clip(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def compose(base: np.ndarray, is_land: np.ndarray, tb: dict, landscape: dict, land_min_m: float, sea_max_m: float,
            blend_m: float = BLEND_M, offset_tile_m: float = OFFSET_TILE_M, channel_ramp_m: float = 0.0,
            channel_info_widths=(0.0, 4.0, 8.0)) -> tuple[np.ndarray, dict]:
    """Final natural terrain: TB unchanged up to its edge, then a smoothstep outside it.

    Outside TB (and in holes) the height goes from the nearest TB cell's value at the edge to
    SRTM + the local land offset over blend_m. Blending inside the sheets made roads near the
    edge follow SRTM instead of the survey.

    Returns (height float32, info). info["untouched"] marks vertices whose height is the TB value
    unchanged (on TB, not feathered, OSM land, not clamped): the decode-vs-source check uses it.
    info["weight"] is 1 on TB and the outward smoothstep (1 at the edge, 0 at blend_m).
    channel_ramp_m > 0 replaces the hard cut of TB-covered OSM sea to the seabed with a ramp from TB at
    the bank to the seabed at channel_ramp_m from OSM land (GSE proposal, pending Sean; 0 = off)."""
    from scipy.ndimage import distance_transform_edt

    sampling = (landscape["spacing_y"], landscape["spacing_x"])
    h = tb["height"]
    has = np.isfinite(h)
    h0 = np.where(has, h, 0.0)
    dist_in = distance_transform_edt(has, sampling=sampling)
    base64 = base.astype(np.float64)
    diff = h0 - base64
    tb_land = has & is_land & (h0 > land_min_m)
    band = tb_land & (dist_in <= OFFSET_EDGE_BAND_M)
    offset, offset_info = local_offset(diff, band, landscape, offset_tile_m)
    global_offset = float(np.median(diff[tb_land])) if tb_land.any() else 0.0
    edge60 = tb_land & (dist_in <= 60.0)
    resid_local = np.abs(diff[edge60] - offset[edge60])
    resid_global = np.abs(diff[edge60] - global_offset)
    base_adj = np.where(is_land, np.maximum(base64 + offset, land_min_m), base64)
    if has.any():
        dist_out, (iy, ix) = distance_transform_edt(~has, sampling=sampling, return_indices=True)
        edge_val = h0[iy, ix]
        # 1 on the TB edge, 0 once blend_m outside it. TB cells themselves stay at full weight.
        w = np.where(has, 1.0, _smoothstep01(1.0 - dist_out / blend_m))
        mixed = np.where(has, h0, w * edge_val + (1.0 - w) * base_adj)
    else:
        dist_out = np.zeros(h.shape, dtype=np.float64)
        w = np.zeros(h.shape, dtype=np.float64)
        mixed = base_adj
    sea_cut = np.minimum(np.minimum(mixed, base64), sea_max_m)
    tsea = has & ~is_land
    dist_land = distance_transform_edt(~is_land, sampling=sampling)

    def sea_with_ramp(width_m: float) -> np.ndarray:
        if width_m <= 0:
            return sea_cut
        a = np.clip(dist_land / width_m, 0.0, 1.0)
        return np.where(tsea, (1.0 - a) * h0 + a * sea_cut, sea_cut)

    land_val = np.maximum(mixed, land_min_m)
    out = np.where(is_land, land_val, sea_with_ramp(channel_ramp_m))
    channel = {}
    for width_m in sorted(set(float(x) for x in channel_info_widths) | {float(channel_ramp_m)}):
        trial = out if width_m == float(channel_ramp_m) else np.where(is_land, land_val, sea_with_ramp(width_m))
        channel[f"W{width_m:g}m"] = channel_stats(trial.astype(np.float32), is_land, has)
    untouched = has & ~tb["feathered"] & is_land & (h0 >= land_min_m)
    gy, gx = np.gradient(out, landscape["spacing_y"], landscape["spacing_x"])
    slope = np.hypot(gx, gy)
    # The blend band is the SRTM margin, not a strip eaten out of the survey.
    bb = (~has) & is_land & (dist_out > 0.0) & (dist_out < blend_m)
    interior = untouched
    info = {
        "blend_m": blend_m,
        "blend_side": "outside",
        "tb_vertices": int(has.sum()),
        "tb_pct_of_landscape": round(100.0 * float(has.mean()), 2),
        "srtm_offset": {
            "method": f"local: median TB - SRTM per {offset_tile_m:g} m tile over TB land within {OFFSET_EDGE_BAND_M:g} m of the TB edge, nearest tile outward, smoothed",
            **offset_info,
            "global_median_m": round(global_offset, 3),
            "edge_residual_abs_p50_m": round(float(np.median(resid_local)), 3) if len(resid_local) else None,
            "edge_residual_abs_p90_m": round(float(np.percentile(resid_local, 90)), 3) if len(resid_local) else None,
            "edge_residual_abs_p90_with_global_m": round(float(np.percentile(resid_global, 90)), 3) if len(resid_global) else None,
            "long_term": "LandsD 5 m DTM for the margin instead of SRTM",
        },
        "blend_band_slope": {
            "where": "outside TB",
            "p50": round(float(np.percentile(slope[bb], 50)), 3) if bb.any() else None,
            "p99": round(float(np.percentile(slope[bb], 99)), 3) if bb.any() else None,
            "max": round(float(slope[bb].max()), 3) if bb.any() else None,
            "tb_interior_p50": round(float(np.percentile(slope[interior], 50)), 3) if interior.any() else None,
            "tb_interior_p99": round(float(np.percentile(slope[interior], 99)), 3) if interior.any() else None,
        },
        "channel_ramp_m": float(channel_ramp_m),
        "channel": channel,
        "tb_on_osm_sea_vertices": int(tsea.sum()),
        "tb_on_osm_sea_above_0m": int((tsea & (h0 > 0.0)).sum()),
        "tb_on_osm_land_below_land_min": int((has & is_land & (h0 < land_min_m)).sum()),
        "untouched_vertices": int(untouched.sum()),
        "untouched_pct_of_tb": round(100.0 * float(untouched.sum()) / max(1, int(has.sum())), 2),
    }
    return out.astype(np.float32), {**info, "untouched": untouched, "weight": w}


def _cross_step(z: np.ndarray, axis: str, centre: int, lo: int, hi: int) -> np.ndarray | None:
    """|2 z(c+1) - 2 z(c-1) + z(c-2) - z(c+2)| along a seam line. None when the stencil leaves the grid."""
    n = z.shape[1] if axis == "x" else z.shape[0]
    if centre - 2 < 0 or centre + 2 >= n or hi <= lo:
        return None
    zm2, zm1, zp1, zp2 = (_line(z, axis, centre + o, lo, hi).astype(np.float64) for o in (-2, -1, 1, 2))
    step = np.abs(2.0 * zp1 - 2.0 * zm1 + zm2 - zp2)
    step[~(np.isfinite(zm2) & np.isfinite(zm1) & np.isfinite(zp1) & np.isfinite(zp2))] = np.nan
    return step


def seam_proposal_info(height: np.ndarray, tb: dict, landscape: dict) -> list[dict]:
    """GSE S1-S4 per seam, report only (not a gate).

    The delta is the two sheets' own values on seam row k. TIN edge rows stay; they are the
    survey, and extrapolating them away is the same stencil as S3.

    S3 is that stencil on the float terrain (before the road carve and before quantisation),
    max over cells where |delta| > 5 cm. It is reported against
    max(0.15 m, both sheets' own roughness + 0.05 m). Roughness is the same stencil on each
    sheet's untouched raster, centred 4 cells off the seam (k-4 on the west/south sheet, k+4
    on the east/north sheet) at those same cells. S1, the signed median of delta, stays so a
    datum shift is still visible."""
    out = []
    for row in tb["report"]["seams"]:
        a, b = row["pair"].split("|")
        lo_i, hi_i, k = row["line"]
        axis = row["axis"]
        delta = _line(tb["own"][b], axis, k, lo_i, hi_i) - _line(tb["own"][a], axis, k, lo_i, hi_i)
        ok = np.isfinite(delta)
        dv = delta[ok]
        if not len(dv):
            continue
        step = _cross_step(height.astype(np.float64), axis, k, lo_i, hi_i)
        dis = ok & (np.abs(np.where(ok, delta, 0.0)) > FEATHER_MIN_DELTA_M)
        s3_vals = step[dis] if step is not None else np.zeros(0)
        s3_vals = s3_vals[np.isfinite(s3_vals)] if len(s3_vals) else s3_vals
        s3 = float(s3_vals.max()) if len(s3_vals) else 0.0
        rough = []
        for sheet, centre in ((a, k - S3_INTERIOR_CELLS), (b, k + S3_INTERIOR_CELLS)):
            interior = _cross_step(tb["own"][sheet], axis, centre, lo_i, hi_i)
            if interior is None or not dis.any():
                continue
            vals = interior[dis]
            vals = vals[np.isfinite(vals)]
            if len(vals):
                rough.append(float(vals.max()))
        roughness = max(rough) if rough else 0.0
        allowance = max(S3_ABS_M, roughness + S3_ROUGHNESS_MARGIN_M)
        width = max(1, int(round(row["feather_m"] / landscape["spacing_x"])))
        dd = np.where(np.abs(dv) > FEATHER_MIN_DELTA_M, dv, 0.0)
        out.append({
            "seam": row["pair"],
            "feather_m": row["feather_m"],
            "S1_signed_median_m": round(float(np.median(dv)), 4),
            "S1_pct_over_5cm": round(100.0 * float((np.abs(dv) > 0.05).mean()), 2),
            "S2_max_abs_delta_m": round(float(np.abs(dv).max()), 3),
            "S3_float_max_cross_step_m": round(s3, 3),
            "S3_cells": int(dis.sum()),
            "S3_interior_roughness_m": round(roughness, 3),
            "S3_allowance_m": round(allowance, 3),
            "S3_within_allowance": bool(s3 <= allowance + 1e-9),
            "S3_note": "report only; max(0.15 m, both sheets' k±4 roughness + 0.05 m); row-k delta, TIN edge rows kept",
            "S4_feather_slope_cm_per_m": round(float(np.abs(dd).max()) / (2 * width) * 100.0, 2) if dd.any() else 0.0,
        })
    return out


def road_vs_tb_bands(source: np.ndarray, landscape: dict, xy: np.ndarray, z: np.ndarray, cuts=(30.0, 90.0)) -> dict:
    """|centre z − TB| for samples that have TB, split by metres inside the TB edge."""
    from scipy.ndimage import distance_transform_edt

    xy = np.asarray(xy, dtype=np.float64).reshape(-1, 2)
    z = np.asarray(z, dtype=np.float64).reshape(-1)
    if not len(xy) or source.size == 0:
        return {}
    has = np.isfinite(source)
    dist_in = distance_transform_edt(has, sampling=(landscape["spacing_y"], landscape["spacing_x"]))
    ix = np.clip(np.rint((xy[:, 0] - landscape["min_x"]) / landscape["spacing_x"]).astype(np.int64), 0, source.shape[1] - 1)
    iy = np.clip(np.rint((xy[:, 1] - landscape["min_y"]) / landscape["spacing_y"]).astype(np.int64), 0, source.shape[0] - 1)
    ref = source[iy, ix].astype(np.float64)
    ok = np.isfinite(ref)
    delta = np.abs(z[ok] - ref[ok])
    inside = dist_in[iy[ok], ix[ok]]

    def stats(mask: np.ndarray) -> dict:
        if not np.any(mask):
            return {"n": 0, "median_abs_m": None, "p90_abs_m": None}
        v = delta[mask]
        return {
            "n": int(mask.sum()),
            "median_abs_m": round(float(np.median(v)), 3),
            "p90_abs_m": round(float(np.percentile(v, 90)), 3),
        }

    edges = (0.0, *cuts, np.inf)
    bands = {}
    for lo, hi in zip(edges[:-1], edges[1:]):
        label = f"{lo:g}+" if np.isinf(hi) else f"{lo:g}-{hi:g}"
        bands[label] = stats((inside >= lo) & (inside < hi))
    return bands


def building_base_report(anchors: np.ndarray, height: np.ndarray, landscape: dict) -> dict:
    """Open3Dhk building anchor height minus the composed terrain at the anchor."""
    if not len(anchors):
        return {"n": 0}
    ix = np.clip(np.round((anchors[:, 0] - landscape["min_x"]) / landscape["spacing_x"]).astype(int), 0, height.shape[1] - 1)
    iy = np.clip(np.round((anchors[:, 1] - landscape["min_y"]) / landscape["spacing_y"]).astype(int), 0, height.shape[0] - 1)
    dz = anchors[:, 2] - height[iy, ix]
    dz = dz[np.isfinite(dz)]
    return {
        "n": int(len(dz)),
        "median_m": round(float(np.median(dz)), 3),
        "p05_m": round(float(np.percentile(dz, 5)), 3),
        "p95_m": round(float(np.percentile(dz, 95)), 3),
        "over_3m": int((dz > 3.0).sum()),
    }


def prepared_dir() -> Path:
    """<work_dir>/open3dhk/prepared from tools/hkmap's config (config.toml, hkmap.local.toml, HK_WORK_DIR)."""
    from tools.hkmap import config as hkmap_config

    return hkmap_config.load().stage_dir("prepared")
