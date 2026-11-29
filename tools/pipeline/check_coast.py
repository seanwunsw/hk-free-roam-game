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
