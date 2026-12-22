"""Land/sea mask from OSM coastline direction, and its agreement with the terrain."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

shapely = pytest.importorskip("shapely")

from tools.pipeline import coast  # noqa: E402
from tools.pipeline.check_coast import agreement, offshore_gate  # noqa: E402

PROCESSED = ROOT / "data" / "processed"


def _square():
    return shapely.box(0.0, 0.0, 10.0, 10.0)


def test_open_coastline_crossing_extract_is_land_on_the_left():
    # Runs east across the extract and beyond it, like a Geofabrik clipped way.
    shore = np.array([[-1.0, 5.0], [4.0, 5.2], [11.0, 5.0]])
    island = np.array([[2.0, 1.0], [3.0, 1.0], [3.0, 2.0], [2.0, 2.0], [2.0, 1.0]])  # CCW = land inside
    land, stats = coast.build_land([shore, island], _square())
    assert stats["unlabelled_faces"] == 0
    assert land.contains(shapely.Point(5.0, 8.0))
    assert not land.contains(shapely.Point(5.0, 3.0))
    assert land.contains(shapely.Point(2.5, 1.5))
    north = 100.0 - (0.5 * (5.04 + 5.2) * 4.0 + 0.5 * (5.2 + 5.2 - 6.0 * 0.2 / 7.0) * 6.0)  # above the bent shore
    assert land.area == pytest.approx(north + 1.0, abs=0.01)


def test_reversed_coastline_flips_land_and_sea():
    shore = np.array([[11.0, 5.0], [4.0, 5.2], [-1.0, 5.0]])
    land, _ = coast.build_land([shore], _square())
    assert land.contains(shapely.Point(5.0, 3.0))
    assert not land.contains(shapely.Point(5.0, 8.0))


def test_dem_decides_outside_extract():
    shore = np.array([[-1.0, 5.0], [11.0, 5.0]])
    land, _ = coast.build_land([shore], _square())
    lon = np.array([5.0, 5.0, 20.0, 20.0])
    lat = np.array([8.0, 3.0, 8.0, 3.0])
    dem = np.array([-5.0, 50.0, 30.0, 0.0])  # contradicts OSM inside the extract on purpose
    out = coast.land_at(land, _square(), lon, lat, dem_elev=dem)
    assert out.tolist() == [True, False, True, False]


def test_agreement_counts_both_directions():
    is_land = np.array([[True, True, False, False]])
    height = np.array([[5.0, -1.0, -3.0, 0.5]])
    out = agreement(height, is_land)
    assert out["land_above_0_pct"] == 50.0
    assert out["sea_below_0_pct"] == 50.0
    assert out["sea_below_seabed_pct"] == 50.0


@pytest.mark.skipif(
    not (PROCESSED / "land_mask.json").exists() or not (PROCESSED / "logs" / "report.json").exists(),
    reason="pipeline not run",
)
def test_processed_terrain_follows_osm_coast():
    report = json.loads((PROCESSED / "logs" / "report.json").read_text(encoding="utf-8"))
    coast_report = report["coast"]
    off = coast_report["offshore"]
    assert off["offshore_vertices"] >= 500 and off["offshore_below_seabed_pct"] >= 99.0
    if coast_report.get("gate_mode", "v1") == "d":
        # GSE option D: stored offshore only, plus the E/W TB-vs-OSM registration (N/S, fringe report only).
        d = coast_report["option_d"]
        assert d["stored_offshore_ok"] and d["registration"]["ew_ok"] and d["ok"]
        assert d["carve_fringe"]["beyond_fringe"] == 0
    else:
        assert off["fail_direction_R"] <= 0.3
        assert all(r is None or (r != "inf" and r <= 2.0) for r in off["opposite_octant_ratio"].values())
        assert off["ok"]
    assert coast_report["land_above_0_pct"] >= 99.0
    assert not coast_report["spawns_over_sea"]
    mask = coast.LandMask(PROCESSED)
    # The mask covers the frame region plus margin (tuenmun-pilot): the TuenMun_0 pin is land,
    # and the region has some OSM sea (Tuen Mun River channel / Castle Peak Bay side).
    assert mask.is_land(113.977785, 22.396457)
    manifest = json.loads((PROCESSED / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["frame"]["region"] == report["frame_checks"]["region"]
    assert 0.0 < float(np.mean(mask.grid)) < 1.0


def test_roads_over_open_sea_become_fixed_decks():
    from tools.pipeline.roads import deck_over_sea

    xs = np.linspace(0.0, 400.0, 41)
    road = {
        "mode": "tunnel",
        "layer": 0,
        "highway": "primary",
        "width": 10.0,
        "xy": np.column_stack([xs, np.zeros_like(xs)]),
        "terrain": np.zeros_like(xs),
        "design": np.full_like(xs, 2.0),
    }
    out = deck_over_sea([road], lambda x, y: (np.asarray(x) > 100) & (np.asarray(x) < 300), log=lambda *_: None)
    decks = [r for r in out if r["mode"] == "bridge"]
    assert len(decks) == 1
    assert decks[0]["xy"][0, 0] < 110 and decks[0]["xy"][-1, 0] > 290
    assert np.all(decks[0]["deck_fixed"] >= 2.0)
    assert {r["mode"] for r in out} == {"tunnel", "bridge"}


def _channel(n=120, width=60, spacing=1.0):
    """A north-south channel of sea `width` cells wide through land; seabed -10 m."""
    is_land = np.ones((n, n), dtype=bool)
    lo = (n - width) // 2
    is_land[:, lo : lo + width] = False
    height = np.where(is_land, 5.0, -10.0)
    return height, is_land, lo


def test_offshore_gate_ignores_a_symmetric_shore_band():
    height, is_land, lo = _channel()
    # Both banks too high for 10 m (smoothing/seawall): fails near shore only, on both sides.
    height[:, lo : lo + 10] = 0.5
    height[:, lo + 50 : lo + 60] = 0.5
    out = offshore_gate(height, is_land, 1.0, 1.0)
    assert out["offshore_vertices"] >= 500 and out["offshore_below_seabed_pct"] == 100.0
    assert out["fail_direction_R"] < 0.05
    assert out["ok"]


def test_offshore_gate_catches_a_one_sided_shift():
    height, is_land, lo = _channel()
    # A frame shift: the west bank is 15 m too far into the sea, the east bank is fine.
    height[:, lo : lo + 15] = 0.5
    out = offshore_gate(height, is_land, 1.0, 1.0)
    assert out["offshore_below_seabed_pct"] == 100.0  # the offshore share alone would pass
    assert out["fail_direction_R"] > 0.9
    assert not out["ok"]


def test_offshore_gate_needs_enough_offshore_sea_and_uses_metres():
    height, is_land, _ = _channel(width=30)
    assert not offshore_gate(height, is_land, 1.0, 1.0)["ok"]  # nothing is 20 m from shore
    assert offshore_gate(height, is_land, 8.0, 8.0)["offshore_vertices"] > 0  # same grid at 8 m spacing


def test_offshore_gate_fails_deep_water_too_shallow():
    height, is_land, lo = _channel()
    height[:, lo + 25 : lo + 35] = -1.0
    out = offshore_gate(height, is_land, 1.0, 1.0)
    assert out["offshore_below_seabed_pct"] < 99.0 and not out["ok"]


def test_registration_ew_profile_follows_the_best_north_shift():
    from tools.pipeline.check_coast import registration_scan

    ny, nx = 80, 80
    yy, xx = np.indices((ny, nx))
    is_land = xx < 40
    is_land = is_land.copy()
    is_land[30:50, 40:46] = True  # a bulge, so a pure east slice is not the best alignment
    shifted = np.zeros_like(is_land)
    shifted[4:, 1:] = is_land[:-4, :-1]  # TB coast is 1 m east and 4 m north of OSM
    tb = np.where(shifted, 5.0, -1.0)
    reg = registration_scan(tb.astype(np.float64), is_land, 1.0, 1.0)
    assert reg["best_2d_m"] == [1.0, 4.0]
    assert reg["ew"]["profile_at_dy_m"] == 4.0
    assert reg["ew"]["best_m"] == 1.0 and reg["ew"]["constrained"] and reg["ew_ok"]
    # The border mask drops the outer 12 m, so the wrapped north/south edges are not samples.
    assert reg["band_vertices"] > 0 and reg["border_masked_m"] == 12.0


def test_registration_scan_finds_a_known_east_west_shift():
    from tools.pipeline.check_coast import registration_scan

    ny, nx = 200, 200
    xx = np.indices((ny, nx))[1]
    is_land = xx < 100  # vertical coast, land to the west. A diagonal aliases an east shift into a north one.
    tb = np.where(xx - 3 < 100, 5.0, -1.0)  # TB coast 3 m further east
    reg = registration_scan(tb, is_land, 1.0, 1.0)
    assert reg["best_2d_m"][0] == 3.0
    assert reg["ew"]["best_m"] == 3.0 and reg["ew"]["constrained"]
    assert reg["ew_ok"]
    tb_far = np.where(xx - 7 < 100, 5.0, -1.0)
    assert not registration_scan(tb_far, is_land, 1.0, 1.0)["ew_ok"]


def test_open_sea_fringe_is_in_metres():
    from tools.pipeline.build_world import _open_sea_grid

    is_land = np.zeros((10, 40), dtype=bool)
    is_land[:, :5] = True
    one = _open_sea_grid(is_land, {"spacing_x": 1.0, "spacing_y": 1.0}, 2.0)
    half = _open_sea_grid(is_land, {"spacing_x": 0.5, "spacing_y": 0.5}, 2.0)
    assert not one[0, 6] and one[0, 7]  # 2 m / 1 m: first open column 3 cells out
    assert not half[0, 8] and half[0, 9]  # 2 m / 0.5 m: 5 cells out
