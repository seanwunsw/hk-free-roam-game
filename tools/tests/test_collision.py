"""Open3Dhk collision proxies (REBUILD §3b) and the D1 texture / material pass.

The approved gate is the whole set: volume-ratio median <= 1.15, p95 <= 1.35,
at most 8 hulls. These tests lock that gate and check the proxy on synthetic
meshes. They do not run the 1,410 Tuen Mun buildings; that needs the prepared
sheets, and a miss is reported rather than a looser limit.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.pipeline import collision_proxies as cp  # noqa: E402
from tools.pipeline import open3dhk_d1 as d1  # noqa: E402
from tools.pipeline.terrain_tb import read_tris  # noqa: E402


def _box(x0, x1, y0, y1, z0, z1) -> tuple[np.ndarray, np.ndarray]:
    v = np.array([
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ], dtype=np.float64)
    faces = [(0, 1, 2, 3), (4, 7, 6, 5), (0, 4, 5, 1), (1, 5, 6, 2), (2, 6, 7, 3), (3, 7, 4, 0)]
    tris = []
    for a, b, c, d in faces:
        tris += [(a, b, c), (a, c, d)]
    return v, np.asarray(tris, dtype=np.int64)


def _join(parts: list[tuple[np.ndarray, np.ndarray]]) -> tuple[np.ndarray, np.ndarray]:
    pts, tris, base = [], [], 0
    for v, t in parts:
        pts.append(v)
        tris.append(t + base)
        base += len(v)
    return np.vstack(pts), np.vstack(tris)


def test_gate_limits_are_the_approved_ones():
    assert cp.GATE_MEDIAN == 1.15
    assert cp.GATE_P95 == 1.35
    assert cp.GATE_HULLS == 8
    assert cp.FAR_GRID_ABOVE_M == 30.0
    good = [{"volume_ratio": 1.10, "n_hulls": 3, "far_grid": False} for _ in range(30)]
    assert cp.summarise(good)["ok"]
    over_median = [{"volume_ratio": 1.16, "n_hulls": 1, "far_grid": False} for _ in range(30)]
    assert not cp.summarise(over_median)["ok"]
    over_p95 = [{"volume_ratio": 1.0, "n_hulls": 1}] * 20 + [{"volume_ratio": 1.40, "n_hulls": 1}] * 2
    assert not cp.summarise(over_p95)["ok"]
    assert not cp.summarise([{"volume_ratio": 1.0, "n_hulls": 9}])["ok"]


def test_a_box_is_one_hull_with_ratio_near_one():
    proxy = cp.build_proxy(*_box(0.0, 10.0, 0.0, 10.0, 0.0, 8.0))
    assert proxy["n_hulls"] == 1
    assert proxy["layers"] == 1
    assert 0.98 <= proxy["volume_ratio"] <= 1.05
    assert proxy["far_grid"] is False
    assert proxy["height_m"] == pytest.approx(8.0, abs=0.02)
    again = cp.build_proxy(*_box(0.0, 10.0, 0.0, 10.0, 0.0, 8.0))
    assert again["volume_ratio"] == proxy["volume_ratio"] and again["n_hulls"] == proxy["n_hulls"]


def test_far_grid_starts_strictly_above_30m():
    at = cp.build_proxy(*_box(0.0, 8.0, 0.0, 8.0, 0.0, 30.0))
    over = cp.build_proxy(*_box(0.0, 8.0, 0.0, 8.0, 0.0, 30.05))
    assert at["far_grid"] is False
    assert over["far_grid"] is True
    assert over["n_hulls"] <= 8


def test_an_l_splits_and_lands_closer_to_one_than_its_convex_hull():
    pts, tris = _join([
        _box(0.0, 10.0, 0.0, 5.0, 0.0, 6.0),
        _box(0.0, 5.0, 5.0, 10.0, 0.0, 6.0),
    ])
    forced = cp.build_proxy(pts, tris, layers=1)
    # One layer, but the concave split is allowed to use more than one hull.
    assert forced["n_hulls"] >= 2
    assert forced["n_hulls"] <= 8
    assert forced["volume_ratio"] < 1.15
    assert forced["far_grid"] is False


def test_a_tower_on_a_podium_uses_more_than_one_layer():
    pts, tris = _join([
        _box(0.0, 20.0, 0.0, 20.0, 0.0, 5.0),
        _box(7.0, 13.0, 7.0, 13.0, 0.0, 40.0),
    ])
    one = cp.build_proxy(pts, tris, layers=1)
    picked = cp.build_proxy(pts, tris)
    assert one["volume_ratio"] > 2.0
    assert picked["layers"] >= 2
    assert picked["n_hulls"] <= 8
    assert picked["volume_ratio"] < 1.15
    assert abs(picked["volume_ratio"] - 1.0) < abs(one["volume_ratio"] - 1.0)
    assert picked["far_grid"] is True
    assert picked["height_m"] == pytest.approx(40.0, abs=0.05)


def test_hull_count_never_exceeds_eight():
    parts = [_box(i * 6.0, i * 6.0 + 4.0, 0.0, 4.0, 0.0, 5.0) for i in range(10)]
    proxy = cp.build_proxy(*_join(parts))
    assert proxy["cells"] > 0
    assert proxy["n_hulls"] == 8


def _write_building(folder: Path, name: str, pts: np.ndarray, tris: np.ndarray, alpha: str, image: tuple[int, int]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", image, (20, 40, 60)).save(folder / "albedo.png")
    pos = np.c_[pts[:, 0], pts[:, 2], -pts[:, 1]].astype("<f4")
    idx = tris.astype("<u4").reshape(-1)
    blob = pos.tobytes() + idx.tobytes()
    (folder / f"{name}.bin").write_bytes(blob)
    g = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "materials": [{
            "name": "wall",
            "alphaMode": alpha,
            "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}},
        }],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "material": 0}]}],
        "textures": [{"source": 0}],
        "images": [{"uri": "albedo.png", "mimeType": "image/png"}],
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
    if alpha == "BLEND":
        g["materials"][0]["alphaCutoff"] = 0.2
    (folder / f"{name}.gltf").write_text(json.dumps(g), encoding="utf-8")


def test_prepared_gltf_round_trips_into_the_same_proxy(tmp_path: Path):
    pts, tris = _box(0.0, 10.0, 0.0, 10.0, 1.0, 9.0)
    _write_building(tmp_path, "B0", pts, tris, "OPAQUE", (32, 32))
    got = read_tris(tmp_path / "B0.gltf")
    direct = cp.build_proxy(pts, tris)
    via = cp.build_proxy(*got)
    assert via["n_hulls"] == direct["n_hulls"] == 1
    assert via["volume_ratio"] == pytest.approx(direct["volume_ratio"], abs=1e-3)
    assert via["height_m"] == pytest.approx(8.0, abs=0.05)


def test_textures_are_capped_at_1024_and_blend_becomes_mask(tmp_path: Path):
    assert d1.pot_size(300, 80) == (256, 64)
    assert d1.pot_size(2000, 1500)[0] <= 1024 and max(d1.pot_size(2000, 1500)) == 1024
    assert d1.pot_size(512, 256) == (512, 256)
    for side in d1.pot_size(2000, 1500):
        assert side > 0 and (side & (side - 1)) == 0

    src = tmp_path / "src"
    pts, tris = _box(0.0, 6.0, 0.0, 6.0, 0.0, 4.0)
    _write_building(src, "B0", pts, tris, "BLEND", (300, 80))
    # Keep an explicit cutoff through the BLEND -> MASK change.
    stats = d1.rewrite_materials_and_textures(src / "B0.gltf", tmp_path / "out" / "B0.gltf")
    assert stats["blend_to_mask"] == 1
    assert stats["translucent_left"] == 0
    assert stats["unresolved"] == 0
    assert stats["resized"] == 1
    assert stats["non_pot"] == 0
    g = json.loads((tmp_path / "out" / "B0.gltf").read_text(encoding="utf-8"))
    assert g["materials"][0]["alphaMode"] == "MASK"
    assert g["materials"][0]["alphaCutoff"] == 0.2
    written = Image.open(tmp_path / "out" / g["images"][0]["uri"])
    assert written.size == (256, 64)
    assert max(written.size) <= 1024

    missing = tmp_path / "missing"
    _write_building(missing, "B1", pts, tris, "OPAQUE", (16, 16))
    (missing / "albedo.png").unlink()
    bad = d1.rewrite_materials_and_textures(missing / "B1.gltf", tmp_path / "bad" / "B1.gltf")
    assert bad["unresolved"] == 1


def test_sheet_prep_passes_the_gate_and_reuses_the_mesh_cache(tmp_path: Path):
    sheet = tmp_path / "prepared" / "6-SW-6A"
    _write_building(sheet / "BUILDING" / "B0", "B0", *_box(0.0, 10.0, 0.0, 10.0, 0.0, 8.0), "OPAQUE", (32, 32))
    _write_building(sheet / "BUILDING" / "B1", "B1", *_box(20.0, 28.0, 0.0, 8.0, 0.0, 40.0), "BLEND", (64, 32))
    objects = {
        "summary": {"sheet": "6-SW-6A", "origin": [815750.0, 828800.0]},
        "objects": [
            {"id": "B0", "class": "BUILDING", "file": "BUILDING/B0/B0.gltf"},
            {"id": "B1", "class": "BUILDING", "file": "BUILDING/B1/B1.gltf"},
            {"id": "TB", "class": "TERRAIN(TB)", "file": "nope"},
        ],
    }
    (sheet / "objects.json").write_text(json.dumps(objects), encoding="utf-8")
    out = tmp_path / "d1"
    report = d1.prepare_tree(tmp_path / "prepared", out)
    assert report["buildings"] == 2
    assert report["collision"]["ok"]
    assert report["collision"]["median"] <= 1.15
    assert report["collision"]["p95"] <= 1.35
    assert report["collision"]["max_hulls"] <= 8
    assert report["far_grid_n"] == 1
    assert report["textures"]["translucent_left"] == 0
    assert report["textures"]["unresolved"] == 0
    assert report["ok"]
    doc = json.loads((out / "6-SW-6A" / "collision.json").read_text(encoding="utf-8"))
    flags = {row["id"]: row["far_grid"] for row in doc["buildings"]}
    assert flags == {"B0": False, "B1": True}
    masked = json.loads((out / "6-SW-6A" / "BUILDING" / "B1" / "B1.gltf").read_text(encoding="utf-8"))
    assert masked["materials"][0]["alphaMode"] == "MASK"
    again = d1.prepare_sheet(sheet, out / "6-SW-6A")
    assert again["cache_hits"] == 2
