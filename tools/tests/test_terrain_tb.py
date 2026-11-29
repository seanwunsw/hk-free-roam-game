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
    # Deep inside the sheets: TB exactly. Outside: SRTM + the region's land offset.
    core = has & (w >= 1.0)
    assert np.allclose(out[core], tb["height"][core].astype(np.float32))
    expect_offset = float(np.median(tb["height"][core & is_land] - 3.0))
    assert abs(info["srtm_offset_on_land_m"] - round(expect_offset, 3)) < 1e-9
    outside = ~has & is_land
    assert np.allclose(out[outside], max(3.0 + expect_offset, 0.6), atol=1e-5)
    # The blend band spreads the TB/SRTM mismatch over BLEND_M instead of a cliff at the sheet edge.
    assert ((w > 0) & (w < 1)).any()
    row = out[ny // 2, :].astype(np.float64)
    mismatch = abs(float(tb["height"][ny // 2, np.isfinite(tb["height"][ny // 2])][0]) - float(row[0]))
    assert mismatch > 5.0
    assert np.abs(np.diff(row)).max() <= mismatch * land["spacing_x"] / ttb.BLEND_M + 0.1
    # OSM sea stays sea.
    assert (out[~is_land] <= -2.0).all()
    # Untouched = full TB weight, not feathered, land.
    assert not (info["untouched"] & tb["feathered"]).any()
    assert not (info["untouched"] & (w < 1.0)).any()
    assert info["untouched"].sum() > 0.8 * core.sum()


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
    assert keep.sum() >= 0.5 * np.isfinite(source).sum()
    assert np.abs(z[keep] - source[keep]).max() <= half + 1e-4
    # And the whole TB area stays close: feather and blend are local.
    tb = np.isfinite(source)
    assert np.median(np.abs(z[tb] - source[tb])) <= half + 1e-4
