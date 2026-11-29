"""Open3Dhk TERRAIN(TB) heightmap: the LandsD 3D terrain mesh of each prepared sheet, rasterised
onto the landscape grid and composed with the SRTM/OSM terrain outside the sheets.

  rasterise   exact TIN (barycentric) height at every grid vertex the triangles cover; where
              triangles overlap the higher one wins.
  merge       each vertex comes from the sheet whose nominal 750 x 600 m rectangle holds it;
              vertices on a shared edge average the two sheets.
  feather     on a seam line delta = zB - zA. Where |delta| > FEATHER_MIN_DELTA_M it is spread
              linearly over FEATHER_M on each side (local, never a whole-map smoothing).
  compose     TB inside the sheets; SRTM (plus the region's median TB - SRTM offset on land)
              outside them and in TB holes, blended over BLEND_M. OSM land/sea stays the
              authority for the shoreline: land >= LAND_MIN_M, sea <= the SRTM shelf.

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
BLEND_M = 30.0
# Seam gate kept from the REBUILD v1 prototype (not the GSE S1-S4 proposal, which Sean has not adopted).
SEAM_RESIDUAL_MAX_M = 0.05
SEAM_FEATHER_SLOPE_MAX_CM_PER_M = 3.0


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
             feather_m: float = FEATHER_M, min_delta: float = FEATHER_MIN_DELTA_M) -> dict:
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
    width = max(1, int(round(feather_m / spacing)))
    rows = []
    for a, b, axis, edge, lo, hi in seams(boxes):
        k = int(round(((edge - x0) if axis == "x" else (edge - y0)) / spacing))
        lo_i = int(round(((lo - y0) if axis == "x" else (lo - x0)) / spacing))
        hi_i = int(round(((hi - y0) if axis == "x" else (hi - x0)) / spacing)) + 1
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
            "pair": f"{a}|{b}", "axis": axis, "edge_m": edge, "line": [lo_i, hi_i, k],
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


def compose(base: np.ndarray, is_land: np.ndarray, tb: dict, landscape: dict, land_min_m: float, sea_max_m: float,
            blend_m: float = BLEND_M) -> tuple[np.ndarray, dict]:
    """Final natural terrain: TB where it exists, SRTM elsewhere, blended over blend_m.

    Returns (height float32, info). info["untouched"] marks vertices whose height is the TB value
    unchanged (full TB weight, not feathered, OSM land, not clamped): the decode-vs-source check uses it."""
    from scipy.ndimage import distance_transform_edt

    h = tb["height"]
    has = np.isfinite(h)
    dist = distance_transform_edt(has, sampling=(landscape["spacing_y"], landscape["spacing_x"]))
    w = np.clip(dist / blend_m, 0.0, 1.0)
    w[~has] = 0.0
    core = has & (w >= 1.0) & is_land
    offset = float(np.median(h[core] - base[core])) if core.any() else 0.0
    base_adj = np.where(is_land, np.maximum(base.astype(np.float64) + offset, land_min_m), base.astype(np.float64))
    mixed = np.where(has, w * np.where(has, h, 0.0) + (1.0 - w) * base_adj, base_adj)
    out = np.where(is_land, np.maximum(mixed, land_min_m), np.minimum(np.minimum(mixed, base), sea_max_m))
    sea = ~is_land
    untouched = has & (w >= 1.0) & ~tb["feathered"] & is_land & (np.where(has, h, -np.inf) >= land_min_m)
    info = {
        "blend_m": blend_m,
        "tb_vertices": int(has.sum()),
        "tb_pct_of_landscape": round(100.0 * float(has.mean()), 2),
        "srtm_offset_on_land_m": round(offset, 3),
        "tb_on_osm_sea_vertices": int((has & sea).sum()),
        "tb_on_osm_sea_above_0m": int((has & sea & (np.where(has, h, -np.inf) > 0.0)).sum()),
        "tb_on_osm_land_below_land_min": int((has & is_land & (np.where(has, h, np.inf) < land_min_m)).sum()),
        "untouched_vertices": int(untouched.sum()),
        "untouched_pct_of_tb": round(100.0 * float(untouched.sum()) / max(1, int(has.sum())), 2),
    }
    return out.astype(np.float32), {**info, "untouched": untouched, "weight": w}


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
