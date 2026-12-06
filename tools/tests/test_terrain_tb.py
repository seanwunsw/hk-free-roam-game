"""Open3Dhk TB terrain (tools/pipeline/terrain_tb.py) and the HK-wide r16 encoding it is stored in.

Synthetic prepared sheets run everywhere; the decode-vs-source test needs data/processed from a
pipeline run with the prepared Open3Dhk sheets."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.pipeline import terrain_tb as ttb  # noqa: E402
from tools.pipeline.surface import decode_r16, encode_r16, height_range_m, r16_encoding  # noqa: E402

PROCESSED = ROOT / "data" / "processed"
ORIGIN = (815750.0, 828800.0)


def _write_gltf(folder: Path, name: str, pts_game: np.ndarray, tris: np.ndarray) -> str:
    """Prepared-style glTF: (x, y up, z) with z = -north, metres relative to the frame origin."""
    folder.mkdir(parents=True, exist_ok=True)
    pos = np.c_[pts_game[:, 0], pts_game[:, 2], -pts_game[:, 1]].astype("<f4")
    idx = tris.astype("<u4").reshape(-1)
    blob = pos.tobytes() + idx.tobytes()
    (folder / f"{name}.bin").write_bytes(blob)
    g = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "buffers": [{"uri": f"{name}.bin", "byteLength": len(blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": pos.nbytes},
            {"buffer": 0, "byteOffset": pos.nbytes, "byteLength": idx.nbytes},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": len(pos), "type": "VEC3"},
            {"bufferView": 1, "componentType": 5125, "count": len(idx), "type": "SCALAR"},
        ],
    }
    (folder / f"{name}.gltf").write_text(json.dumps(g), encoding="utf-8")
    return f"{name}.gltf"


def _plane(x, y, lift):
    return 20.0 + 0.01 * x + 0.02 * y + lift


def _sheet(prepared: Path, sheet: str, cx: float, cy: float, lift: float = 0.0, origin=ORIGIN, buildings=()):
    x0, x1 = cx - ttb.SHEET_HALF_X_M, cx + ttb.SHEET_HALF_X_M
    y0, y1 = cy - ttb.SHEET_HALF_Y_M, cy + ttb.SHEET_HALF_Y_M
    corners = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float64)
    pts = np.c_[corners, _plane(corners[:, 0], corners[:, 1], lift)]
    sub = Path("TERRAIN(TB)") / f"TB_{sheet}"
    rel = _write_gltf(prepared / sheet / sub, f"TB_{sheet}", pts, np.array([[0, 1, 2], [0, 2, 3]]))
    objects = [{"id": f"TB_{sheet}", "class": "TERRAIN(TB)", "x_m": cx, "y_m": cy, "h": 0.0, "file": str(sub / rel)}]
    objects += [{"id": f"B{i}", "class": "BUILDING", "x_m": bx, "y_m": by, "h": bh, "file": "x"} for i, (bx, by, bh) in enumerate(buildings)]
    doc = {"summary": {"sheet": sheet, "origin": list(origin)}, "objects": objects}
    (prepared / sheet / "objects.json").write_text(json.dumps(doc), encoding="utf-8")


def _landscape(spacing=2.0, margin=0.0):
    min_x, min_y = -750.0 - margin, -300.0 - margin
    nx = int(round((1500.0 + 2 * margin) / spacing)) + 1
    ny = int(round((600.0 + 2 * margin) / spacing)) + 1
    return {"min_x": min_x, "min_y": min_y, "spacing_x": spacing, "spacing_y": spacing, "verts_x": nx, "verts_y": ny,
            "max_x": min_x + (nx - 1) * spacing, "max_y": min_y + (ny - 1) * spacing}


@pytest.fixture
def two_sheets(tmp_path):
    """West sheet W (x -750..0) and east sheet E (x 0..750), E lifted 0.2 m: a 0.2 m seam step at x = 0."""
    _sheet(tmp_path, "W", -375.0, 0.0, buildings=[(-100.0, 10.0, _plane(-100.0, 10.0, 0.0) + 0.5)])
    _sheet(tmp_path, "E", 375.0, 0.0, lift=0.2)
    return tmp_path


def test_rasterise_is_exact_on_a_plane():
    pts = np.array([[0.0, 0.0, 1.0], [10.0, 0.0, 2.0], [10.0, 10.0, 4.0], [0.0, 10.0, 3.0]])
    z, degenerate, multi = ttb.rasterise(pts, np.array([[0, 1, 2], [0, 2, 3]]), -2.0, -2.0, 1.0, 16, 16)
    assert degenerate == 0
    assert np.isnan(z[0, 0]) and np.isnan(z[15, 15])  # outside the mesh
    jj, ii = np.nonzero(np.isfinite(z))
    x, y = -2.0 + ii, -2.0 + jj
    assert np.allclose(z[jj, ii], 1.0 + 0.1 * x + 0.2 * y)
    assert len(jj) == 11 * 11  # every vertex of the 10 x 10 m square, edges included
    assert multi > 0  # the shared diagonal is hit by both triangles


def test_seams_found_between_neighbouring_sheets():
    boxes = {"A": (-750.0, -300.0, 0.0, 300.0), "B": (0.0, -300.0, 750.0, 300.0), "C": (-750.0, 300.0, 0.0, 900.0)}
    got = {(a, b, axis, edge) for a, b, axis, edge, *_ in ttb.seams(boxes)}
    assert got == {("A", "B", "x", 0.0), ("A", "C", "y", 300.0)}


def test_build_tb_merges_and_feathers_only_near_the_seam(two_sheets):
    land = _landscape()
    tb = ttb.build_tb(two_sheets, ["W", "E"], ORIGIN, land, log=lambda *_: None)
    h, merged = tb["height"], tb["merged"]
    xs = land["min_x"] + np.arange(land["verts_x"]) * land["spacing_x"]
    ys = land["min_y"] + np.arange(land["verts_y"]) * land["spacing_y"]
    k = int(np.argmin(np.abs(xs)))
    row = 150
    lift = np.where(xs[None, :] > 0, 0.2, 0.0)
    truth = _plane(xs[None, :], ys[:, None], lift)
    # Seam line: the average of the two sheets.
    assert np.allclose(merged[:, k], _plane(0.0, ys, 0.1))
    # Feather W = 8 m / 2 m = 4 vertices each side, linear: +-d/2 * (1 - t/W).
    for t, expect in ((1, 0.075), (2, 0.05), (3, 0.025)):
        assert abs(h[row, k - t] - (truth[row, k - t] + expect)) < 1e-5  # float32 glTF vertices
        assert abs(h[row, k + t] - (truth[row, k + t] - expect)) < 1e-5
    # Beyond the feather nothing moves.
    far = np.abs(xs - 0.0) >= ttb.FEATHER_M
    assert np.allclose(h[:, far], truth[:, far], atol=1e-5)
    assert tb["feathered"][:, k - 3 : k + 4].all() and not tb["feathered"][:, far].any()
    seam = tb["report"]["seams"][0]
    assert seam["pair"] == "W|E" and seam["source_delta"]["max_m"] == 0.2
    assert seam["signed_delta_median_m"] == 0.2  # the step is visible in the report
    assert seam["feather_slope_added_cm_per_m"] == 2.5
    assert tb["anchors"].shape == (1, 3)


def test_small_seam_steps_are_not_feathered(tmp_path):
    _sheet(tmp_path, "W", -375.0, 0.0)
    _sheet(tmp_path, "E", 375.0, 0.0, lift=0.04)  # under FEATHER_MIN_DELTA_M
    tb = ttb.build_tb(tmp_path, ["W", "E"], ORIGIN, _landscape(), log=lambda *_: None)
    assert not tb["feathered"].any()
    assert tb["report"]["seams"][0]["cells_feathered"] == 0


def test_build_tb_refuses_another_origin_and_missing_sheets(tmp_path):
    _sheet(tmp_path, "W", -375.0, 0.0, origin=(815000.0, 828800.0))
    with pytest.raises(ValueError, match="origin"):
        ttb.build_tb(tmp_path, ["W"], ORIGIN, _landscape(), log=lambda *_: None)
    with pytest.raises(FileNotFoundError):
        ttb.build_tb(tmp_path, ["nope"], ORIGIN, _landscape(), log=lambda *_: None)


def test_compose_tb_inside_srtm_outside_blended(two_sheets):
    land = _landscape(spacing=4.0, margin=100.0)
    tb = ttb.build_tb(two_sheets, ["W", "E"], ORIGIN, land, log=lambda *_: None)
    ny, nx = tb["height"].shape
    ys = land["min_y"] + np.arange(ny) * land["spacing_y"]
    base = np.full((ny, nx), 3.0, dtype=np.float32)
    is_land = np.ones((ny, nx), dtype=bool)
    is_land[ys < -350.0, :] = False  # a sea strip in the southern margin
    base[~is_land] = -4.0
    out, info = ttb.compose(base, is_land, tb, land, land_min_m=0.6, sea_max_m=-2.0)
    has = np.isfinite(tb["height"])
    w = info["weight"]
    # The blend sits outside the sheets, so every TB land vertex, including the edge cell, is TB.
    land_tb = has & is_land
    assert land_tb.any() and np.allclose(out[land_tb], tb["height"][land_tb].astype(np.float32), atol=1e-5)
    assert info["blend_side"] == "outside"
    core = has & (w >= 1.0)
    assert core.any() and np.allclose(out[core], tb["height"][core].astype(np.float32))
    # The first land vertex outside the east edge follows the TB edge, not raw SRTM (3 m).
    xs = land["min_x"] + np.arange(nx) * land["spacing_x"]
    j = ny // 2
    east = np.flatnonzero(~has[j] & (xs > 700.0))
    edge_i = int(np.flatnonzero(has[j])[-1])
    assert east.size and abs(float(out[j, east[0]]) - float(tb["height"][j, edge_i])) < 1.0
    assert abs(float(out[j, east[0]]) - 3.0) > 5.0
    # Outside: SRTM + a local offset that follows the TB edge (the plane tilts ~19 m over the region),
    # so the edge residual is far below what one region-wide offset leaves.
    off = info["srtm_offset"]
    assert off["tiles"] > 4 and off["tile_median_max_m"] - off["tile_median_min_m"] > 5.0
    assert off["edge_residual_abs_p90_m"] < 0.5 * off["edge_residual_abs_p90_with_global_m"]
    outside = ~has & is_land
    assert (out[outside] >= 0.6 - 1e-6).all()
    # No cliff anywhere on land: the plane rises 0.04-0.08 m per 4 m vertex.
    gy, gx = np.gradient(out.astype(np.float64), land["spacing_y"], land["spacing_x"])
    inland = is_land & (ys[:, None] > -340.0)  # away from the sea strip's coast step
    assert np.hypot(gx, gy)[inland].max() < 0.1
    # p50 is the outside blend. The reported max includes the land cell beside the sea cut,
    # whose gradient sees the seabed, so it is not a blend cliff.
    assert info["blend_band_slope"]["p50"] < 0.05
    assert info["blend_band_slope"]["where"] == "outside TB"
    # OSM sea stays sea (hard cut, channel_ramp_m = 0).
    assert (out[~is_land] <= -2.0).all()
    # Untouched = full TB weight, not feathered, land.
    assert not (info["untouched"] & tb["feathered"]).any()
    assert not (info["untouched"] & (w < 1.0)).any()
    assert info["untouched"].sum() > 0.8 * (core & is_land).sum()


def test_local_offset_recovers_tile_medians_and_fills_outward():
    land = {"spacing_x": 1.0, "spacing_y": 1.0}
    diff = np.zeros((300, 300))
    diff[:, 150:] = 4.0
    valid = np.zeros_like(diff, dtype=bool)
    valid[:, 100:200] = True
    field, info = ttb.local_offset(diff, valid, land, tile_m=50.0, min_n=100)
    assert info["tiles"] == 12 and info["tile_median_min_m"] == 0.0 and info["tile_median_max_m"] == 4.0
    # Far west takes the western tiles, far east the eastern ones; smooth in between.
    assert abs(field[150, 5]) < 1e-3 and abs(field[150, 295] - 4.0) < 1e-3
    assert np.abs(np.diff(field[150])).max() < 0.2


def test_channel_ramp_runs_from_tb_at_the_bank_to_the_seabed():
    land = {"spacing_x": 1.0, "spacing_y": 1.0, "min_x": 0.0, "min_y": 0.0}
    ny, nx = 40, 60
    is_land = np.zeros((ny, nx), dtype=bool)
    is_land[:, :20] = True
    is_land[:, 40:] = True  # a 20 m channel
    tbh = np.full((ny, nx), 1.0, dtype=np.float32)
    tb = {"height": tbh, "feathered": np.zeros((ny, nx), dtype=bool)}
    base = np.where(is_land, 3.0, -5.0).astype(np.float32)
    cut, info0 = ttb.compose(base, is_land, tb, land, 0.6, -2.0, blend_m=5.0, offset_tile_m=20.0)
    ramp, info4 = ttb.compose(base, is_land, tb, land, 0.6, -2.0, blend_m=5.0, offset_tile_m=20.0, channel_ramp_m=4.0)
    assert (cut[~is_land] <= -2.0).all()
    # 1 m from land: a = 1/4 -> 0.75 * 1 + 0.25 * -5; >= 4 m from land: the seabed cut.
    assert abs(ramp[20, 20] - (0.75 * 1.0 + 0.25 * -5.0)) < 1e-5
    assert np.allclose(ramp[:, 24:36], cut[:, 24:36])
    assert info4["channel"]["W4m"]["bank_step_median_m"] < info0["channel"]["W0m"]["bank_step_median_m"]
    assert set(info0["channel"]) == {"W0m", "W4m", "W8m"}


def test_s3_keeps_the_seam_row_and_compares_it_to_interior_roughness():
    """Row-k delta stays (a TIN edge is not dropped). S3 is report-only against k±4 roughness."""
    ny, nx = 30, 50
    own_a = np.full((ny, nx), 5.0)
    own_b = np.full((ny, nx), 5.0)
    k = 24
    own_b[:, k] = 5.30  # TIN edge on the seam row only
    own_b[:, k + 5] = 5.25  # interior stencil neighbour, four cells off the seam (centre k+4)
    height = own_b.copy()
    height[:, :k] = own_a[:, :k]
    height[:, k] = 0.5 * (own_a[:, k] + own_b[:, k])
    tb = {
        "own": {"A": own_a, "B": own_b},
        "report": {"seams": [{"pair": "A|B", "axis": "x", "line": [2, ny - 2, k], "feather_m": 8.0}]},
    }
    land = {"spacing_x": 1.0, "spacing_y": 1.0}
    row = ttb.seam_proposal_info(height, tb, land)[0]
    assert row["S1_signed_median_m"] == 0.3  # the seam row, not the flat interior
    assert row["S2_max_abs_delta_m"] == 0.3
    assert row["S3_interior_roughness_m"] == 0.5
    assert row["S3_allowance_m"] == 0.55
    assert row["S3_within_allowance"]
    assert abs(height[10, k] - 5.15) < 1e-9  # the edge row is still in the merged height

    # Same seam step on the terrain, but a flat interior: 0.20 m is over 0.15 m and the report says so.
    # Nothing here turns that into a failing seam gate.
    kink = np.full((ny, nx), 5.0)
    kink[:, k + 1] = 5.10
    flat = {"own": {"A": np.full((ny, nx), 5.0), "B": np.full((ny, nx), 5.30)},
            "report": {"seams": [{"pair": "A|B", "axis": "x", "line": [2, ny - 2, k], "feather_m": 8.0}]}}
    over = ttb.seam_proposal_info(kink, flat, land)[0]
    assert over["S3_float_max_cross_step_m"] == 0.2
    assert over["S3_interior_roughness_m"] == 0.0
    assert over["S3_allowance_m"] == 0.15
    assert not over["S3_within_allowance"]
    assert over["S1_signed_median_m"] == 0.3


def test_building_base_report(two_sheets):
    land = _landscape()
    tb = ttb.build_tb(two_sheets, ["W", "E"], ORIGIN, land, log=lambda *_: None)
    rep = ttb.building_base_report(tb["anchors"], tb["height"], land)
    assert rep["n"] == 1 and abs(rep["median_m"] - 0.5) < 0.02


def test_encoding_round_trips_within_half_a_step_over_the_hk_range():
    enc = r16_encoding(212.0, 47750.0)
    lo, hi = height_range_m()
    assert lo < -60.0 and hi > 1000.0
    z = np.linspace(-65.0, 1020.0, 200001)
    raw = encode_r16(z)
    # Independent decode straight from the manifest formula.
    back = (enc["z_offset_cm"] + (raw.astype(np.float64) - enc["height_mid"]) * enc["z_scale_cm"] / 128.0) / 100.0
    assert np.abs(back - z).max() <= enc["cm_per_height_unit"] / 200.0 + 1e-9
    assert np.allclose(decode_r16(raw, enc), back)
    assert int(encode_r16(np.array([-500.0]))[0]) == 0 and int(encode_r16(np.array([5000.0]))[0]) == 65535


def test_import_landscape_places_the_actor_at_the_z_offset():
    cpp = (ROOT / "UnrealProject" / "Source" / "HKFreeRoamEditor" / "HKBakeLibrary.cpp").read_text(encoding="utf-8")
    body = cpp[cpp.index("bool ImportLandscape(") : cpp.index("return true;", cpp.index("bool ImportLandscape("))]
    assert 'TEXT("z_offset_cm")' in body and 'TEXT("height_mid")' in body
    assert "GameToUnreal(MinX, MaxY, ZOffsetCm / 100.0)" in body
    assert "GameToUnreal(MinX, MaxY, 0.0)" not in body


_HAVE_TB = all((PROCESSED / n).exists() for n in ("manifest.json", "terrain.r16", "terrain_tb_source.f32", "terrain_tb_untouched.u8"))


@pytest.mark.skipif(not _HAVE_TB, reason="pipeline with Open3Dhk TB not run")
def test_processed_r16_decodes_to_the_tb_source():
    """terrain.r16 decoded with manifest.landscape's own numbers equals the TB source within half a
    step on every vertex the pipeline left as pure TB."""
    manifest = json.loads((PROCESSED / "manifest.json").read_text(encoding="utf-8"))
    land = manifest["landscape"]
    shape = (land["verts_y"], land["verts_x"])
    raw = np.fromfile(PROCESSED / "terrain.r16", dtype="<u2").reshape(shape)
    source = np.fromfile(PROCESSED / "terrain_tb_source.f32", dtype="<f4").reshape(shape).astype(np.float64)
    keep = np.fromfile(PROCESSED / "terrain_tb_untouched.u8", dtype=np.uint8).reshape(shape).astype(bool)
    z = (land["z_offset_cm"] + (raw.astype(np.float64) - land["height_mid"]) * land["z_scale_cm"] / 128.0) / 100.0
    half = land["z_scale_cm"] / 128.0 / 200.0
    # Pure TB (not feathered, clamped, sea-cut or carved) covers at least half the survey.
    # The blend is outside TB, so it does not eat this share.
    assert keep.sum() >= 0.5 * np.isfinite(source).sum()
    assert np.abs(z[keep] - source[keep]).max() <= half + 1e-4
    tb = np.isfinite(source)
    assert np.median(np.abs(z[tb] - source[tb])) <= half + 1e-4
