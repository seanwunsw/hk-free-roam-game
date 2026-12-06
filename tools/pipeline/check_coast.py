"""Land/sea agreement between a terrain.r16 and the OSM coastline mask.

    python -m tools.pipeline.check_coast [--terrain other.r16] [--processed DIR]

For every landscape vertex: is it land in data/processed/land_mask.png, and is
the stored height above or below the sea plane (Z = 0)?
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SEABED_M = 2.0


def _pct(num, den) -> float:
    return round(100.0 * float(num) / float(den), 3) if den else 0.0


def agreement(height: np.ndarray, is_land: np.ndarray, inside: np.ndarray | None = None) -> dict:
    """Percentages over vertices (optionally only where `inside`)."""
    sel = np.ones(height.shape, dtype=bool) if inside is None else inside
    sea = sel & ~is_land
    land = sel & is_land
    return {
        "vertices": int(sel.sum()),
        "osm_sea_vertices": int(sea.sum()),
        "osm_land_vertices": int(land.sum()),
        "sea_below_0_pct": _pct((height[sea] < 0.0).sum(), sea.sum()),
        "sea_below_seabed_pct": _pct((height[sea] <= -SEABED_M + 0.02).sum(), sea.sum()),
        "land_above_0_pct": _pct((height[land] > 0.0).sum(), land.sum()),
        "agree_pct": _pct((height[sea] < 0.0).sum() + (height[land] > 0.0).sum(), sea.sum() + land.sum()),
    }


# Offshore coast gate (approved by Sean 2026-11-29 14:21). Defined in metres, not cells, so it means
# the same at 8.7 m (SRTM) and 1 m (TB) spacing. The shore band is reported, not gated: seawalls,
# road shoulders and SRTM smoothing of channel banks live there. The direction checks catch what the
# band would hide: a frame/datum shift fails on one side of every channel, smoothing fails on both.
OFFSHORE_MIN_M = 20.0
OFFSHORE_MIN_PCT = 99.0
OFFSHORE_MIN_N = 500
DIRECTION_MAX_R = 0.3
OPPOSITE_MAX_RATIO = 2.0
SHORE_BAND_M = 30.0
OCTANT_MIN_N = 50
OCTANT_MIN_FAILS = 10
OCTANTS = ("E", "NE", "N", "NW", "W", "SW", "S", "SE")


def offshore_gate(height: np.ndarray, is_land: np.ndarray, spacing_x: float, spacing_y: float, inside: np.ndarray | None = None) -> dict:
    """Sea at least OFFSHORE_MIN_M from OSM land must sit at or below the seabed (-SEABED_M) for
    OFFSHORE_MIN_PCT of at least OFFSHORE_MIN_N vertices. Failing sea vertices (any distance) must not
    point one way: mean resultant length R of their direction to the nearest land <= DIRECTION_MAX_R,
    and shore-band fail rates on opposite octants within OPPOSITE_MAX_RATIO of each other.
    Rows are north (row 0 = south), columns east."""
    from scipy.ndimage import distance_transform_edt

    sel = np.ones(height.shape, dtype=bool) if inside is None else inside
    sea_all = ~is_land
    sea = sel & sea_all
    fail = sea & ~(height <= -SEABED_M + 0.02)
    dist, (iy, ix) = distance_transform_edt(sea_all, sampling=(spacing_y, spacing_x), return_indices=True)
    offshore = sea & (dist >= OFFSHORE_MIN_M)
    n_off = int(offshore.sum())
    off_fail = int((offshore & fail).sum())
    off_pct = _pct(n_off - off_fail, n_off)

    rows, cols = np.indices(height.shape)
    ang = np.arctan2((iy - rows) * spacing_y, (ix - cols) * spacing_x)  # direction to nearest land, 0 = east
    octant = (np.rint(ang / (np.pi / 4.0)).astype(np.int64)) % 8
    fa = ang[fail]
    r = float(np.hypot(np.cos(fa).mean(), np.sin(fa).mean())) if fa.size else 0.0
    band = sea & (dist <= SHORE_BAND_M)
    rates = {}
    for k, name in enumerate(OCTANTS):
        n = int((band & (octant == k)).sum())
        f = int((band & fail & (octant == k)).sum())
        rates[name] = {"n": n, "fail": f, "rate": round(f / n, 4) if n else None}
    pairs = {}
    ratio_ok = True
    for k in range(4):
        a, b = rates[OCTANTS[k]], rates[OCTANTS[k + 4]]
        key = f"{OCTANTS[k]}/{OCTANTS[k + 4]}"
        if a["n"] < OCTANT_MIN_N or b["n"] < OCTANT_MIN_N or max(a["fail"], b["fail"]) < OCTANT_MIN_FAILS:
            pairs[key] = None  # too few samples to compare
            continue
        lo, hi = sorted((a["rate"], b["rate"]))
        ratio = float("inf") if lo == 0 else hi / lo
        pairs[key] = round(ratio, 3) if np.isfinite(ratio) else "inf"
        ratio_ok &= ratio <= OPPOSITE_MAX_RATIO
    ok = n_off >= OFFSHORE_MIN_N and off_pct >= OFFSHORE_MIN_PCT and r <= DIRECTION_MAX_R and ratio_ok
    shore = sea & (dist < OFFSHORE_MIN_M)
    return {
        "offshore_min_m": OFFSHORE_MIN_M,
        "offshore_vertices": n_off,
        "offshore_below_seabed_pct": off_pct,
        "shore_band_vertices": int(shore.sum()),
        "shore_band_below_seabed_pct": _pct(int(shore.sum()) - int((shore & fail).sum()), int(shore.sum())),
        "fail_vertices": int(fail.sum()),
        "fail_direction_R": round(r, 3),
        "fail_rate_by_octant": rates,
        "opposite_octant_ratio": pairs,
        "ok": bool(ok),
    }


# GSE coast option D (proposal, pending Sean; selected by world.json terrain.coast_gate = "d").
# 1. Stored terrain: only the offshore part of the gate (>= OFFSHORE_MIN_M from land, >= OFFSHORE_MIN_PCT
#    at or below the seabed, n >= OFFSHORE_MIN_N). The direction checks are dropped: in OSM sea the
#    natural terrain is forced below the seabed, so they only see the road-carve fringe.
# 2. Carve fringe (sea vertices the road carve raised): report only, in metres from OSM land.
# 3. Registration: TB (before any sea pressing) above REG_LAND_MIN_M vs OSM land, on TB vertices within
#    REG_BAND_M of the OSM coast, OSM shifted up to REG_MAX_SHIFT_M. An axis is constrained when the score
#    at the best shift beats both +-REG_DROP_AT_M scores by >= REG_MIN_DROP. E/W is gated (|best| <=
#    REG_MAX_BEST_M when constrained). The E/W profile is the row at the best dy, and samples within
#    REG_MAX_SHIFT_M of the array border are dropped so a shift cannot wrap. N/S stays the dx = 0
#    slice and is report only.
REG_LAND_MIN_M = 2.0
REG_BAND_M = 15.0
REG_MAX_SHIFT_M = 12.0
REG_DROP_AT_M = 8.0
REG_MIN_DROP = 0.03
REG_MAX_BEST_M = 5.0


def registration_scan(tb: np.ndarray, is_land: np.ndarray, spacing_x: float, spacing_y: float) -> dict:
    """Accuracy of (TB > REG_LAND_MIN_M) == OSM land(p - d) over the coast band, for shifts d.
    Positive dx moves OSM east, positive dy moves it north (rows run north).

    Samples within REG_MAX_SHIFT_M of the array border are dropped: indexing with `% ny` wrapped
    the north edge onto the south edge. The E/W profile is the row at the best north shift, not
    the slice at dy = 0, so a peak at (+1 m, +4 m) is not reported as an east shift of 0."""
    from scipy.ndimage import distance_transform_edt

    fin = np.isfinite(tb)
    dl = distance_transform_edt(is_land, sampling=(spacing_y, spacing_x))
    ds = distance_transform_edt(~is_land, sampling=(spacing_y, spacing_x))
    near = fin & ((dl + ds) <= REG_BAND_M)
    j, i = np.nonzero(near)
    ny, nx = is_land.shape
    kx = int(round(REG_MAX_SHIFT_M / spacing_x))
    ky = int(round(REG_MAX_SHIFT_M / spacing_y))
    if len(j) and (kx > 0 or ky > 0):
        keep = (i >= kx) & (i < nx - kx) & (j >= ky) & (j < ny - ky)
        j, i = j[keep], i[keep]
    land_tb = np.where(fin, tb, -np.inf)[j, i] > REG_LAND_MIN_M if len(j) else np.zeros(0, dtype=bool)

    def acc(dx, dy):
        if not len(j):
            return 0.0
        return float((land_tb == is_land[j - dy, i - dx]).mean())

    grid = {(dx, dy): acc(dx, dy) for dy in range(-ky, ky + 1) for dx in range(-kx, kx + 1)}

    def axis(name, spacing, k, fixed):
        prof = {s: grid[(s, fixed)] if name == "ew" else grid[(fixed, s)] for s in range(-k, k + 1)}
        best = max(prof, key=prof.get)
        at = int(round(REG_DROP_AT_M / spacing))
        drop = prof[best] - max(prof[-at], prof[at])
        return {
            "best_m": round(best * spacing, 3),
            "acc_best": round(prof[best], 4),
            "acc_0": round(prof[0], 4),
            "acc_minus_4m": round(prof[-int(round(4 / spacing))], 4),
            "acc_plus_4m": round(prof[int(round(4 / spacing))], 4),
            "acc_minus_8m": round(prof[-at], 4),
            "acc_plus_8m": round(prof[at], 4),
            "drop_8m": round(drop, 4),
            "constrained": bool(drop >= REG_MIN_DROP),
        }

    best2 = max(grid, key=grid.get)
    ew = axis("ew", spacing_x, kx, best2[1])
    ns = axis("ns", spacing_y, ky, 0)
    ew["profile_at_dy_m"] = round(best2[1] * spacing_y, 3)
    ew_ok = (not ew["constrained"]) or abs(ew["best_m"]) <= REG_MAX_BEST_M
    return {
        "band_vertices": int(len(j)),
        "border_masked_m": REG_MAX_SHIFT_M,
        "ew": ew,
        "ns": ns,
        "best_2d_m": [round(best2[0] * spacing_x, 3), round(best2[1] * spacing_y, 3)],
        "acc_best_2d": round(grid[best2], 4),
        "ew_ok": bool(ew_ok),
        "ew_note": "constrained" if ew["constrained"] else "unconstrained (passes, reported)",
        "ns_note": "report only",
    }


def carve_fringe_report(stored: np.ndarray, natural: np.ndarray, is_land: np.ndarray, spacing_x: float, spacing_y: float,
                        fringe_m: float, inside: np.ndarray | None = None) -> dict:
    """OSM-sea vertices the road carve left above the natural terrain, by distance from OSM land."""
    from scipy.ndimage import distance_transform_edt

    sel = np.ones(stored.shape, dtype=bool) if inside is None else inside
    dist = distance_transform_edt(~is_land, sampling=(spacing_y, spacing_x))
    raised = sel & ~is_land & (stored > natural + 0.02)
    d = dist[raised]
    return {
        "fringe_m": fringe_m,
        "raised_vertices": int(raised.sum()),
        "within_1m": int((d <= 1.0).sum()),
        "within_1_2m": int(((d > 1.0) & (d <= 2.0)).sum()),
        "beyond_fringe": int((d > fringe_m + 1e-6).sum()),
        "max_dist_m": round(float(d.max()), 3) if len(d) else 0.0,
        "median_raise_m": round(float(np.median((stored - natural)[raised])), 3) if len(d) else 0.0,
    }


def option_d(stored: np.ndarray, natural: np.ndarray, is_land: np.ndarray, tb: np.ndarray, spacing_x: float, spacing_y: float,
             fringe_m: float, inside: np.ndarray | None = None, offshore: dict | None = None) -> dict:
    off = offshore or offshore_gate(stored, is_land, spacing_x, spacing_y, inside)
    stored_ok = off["offshore_vertices"] >= OFFSHORE_MIN_N and off["offshore_below_seabed_pct"] >= OFFSHORE_MIN_PCT
    reg = registration_scan(tb, is_land, spacing_x, spacing_y)
    return {
        "rule": (f"stored: sea >= {OFFSHORE_MIN_M:g} m from OSM land >= {OFFSHORE_MIN_PCT:g}% at or below -{SEABED_M:g} m (n >= {OFFSHORE_MIN_N}); "
                 f"TB-vs-OSM shift scan: E/W |best| <= {REG_MAX_BEST_M:g} m when constrained (drop >= {REG_MIN_DROP} at +-{REG_DROP_AT_M:g} m), "
                 "N/S and carve fringe report only"),
        "stored_offshore_pct": off["offshore_below_seabed_pct"],
        "stored_offshore_n": off["offshore_vertices"],
        "stored_offshore_ok": bool(stored_ok),
        "carve_fringe": carve_fringe_report(stored, natural, is_land, spacing_x, spacing_y, fringe_m, inside),
        "registration": reg,
        "ok": bool(stored_ok and reg["ew_ok"]),
    }


def vertex_lonlat(processed: Path):
    from tools.hkframe.frame import Frame

    manifest = json.loads((processed / "manifest.json").read_text(encoding="utf-8"))
    ls = manifest["landscape"]
    # The frame the terrain was baked in (manifest), not today's world.json.
    f = manifest["frame"]
    r = f["region_hk80"]
    frame = Frame(f["origin_e"], f["origin_n"], f["region"], (r["min_e"], r["min_n"], r["max_e"], r["max_n"]))
    xs = ls["min_x_m"] + np.arange(ls["verts_x"]) * ls["spacing_x_m"]
    ys = ls["min_y_m"] + np.arange(ls["verts_y"]) * ls["spacing_y_m"]
    lon, lat = frame.game_m_to_lonlat(xs[None, :], ys[:, None])
    return ls, lon, lat


def main(argv=None) -> int:
    from tools.pipeline.coast import LandMask, land_at, read_poly
    from tools.pipeline.surface import decode_r16

    parser = argparse.ArgumentParser()
    parser.add_argument("--processed", default=str(ROOT / "data" / "processed"))
    parser.add_argument("--terrain", default=None)
    args = parser.parse_args(argv)
    processed = Path(args.processed)
    ls, lon, lat = vertex_lonlat(processed)
    raw = np.fromfile(args.terrain or processed / "terrain.r16", dtype="<u2").reshape(ls["verts_y"], ls["verts_x"])
    height = decode_r16(raw, ls.get("encoding"))
    is_land = LandMask(processed).is_land(lon, lat)
    import shapely

    extract = read_poly(ROOT / "data" / "config" / "hong-kong.poly")
    inside = land_at(shapely.box(-180, -90, 180, 90), extract, lon, lat)
    out = {
        "all": agreement(height, is_land),
        "inside_extract": agreement(height, is_land, inside),
        "offshore_gate": offshore_gate(height, is_land, ls["spacing_x_m"], ls["spacing_y_m"], inside),
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
