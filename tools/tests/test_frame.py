"""1:1 HK1980 game frame (tools/hkframe, shared/hk_frame.h).

Reads tools/tests/fixtures/golden_hk80.csv, made by tools/hkframe/make_golden.py from a fixed PROJ
pipeline. No pyproj needed here. Gates: forward and inverse <= 2 mm, round trip <= 1 mm.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.hkframe import hk80  # noqa: E402
from tools.hkframe.frame import Frame, build_frame, load_config  # noqa: E402

GOLDEN = ROOT / "tools" / "tests" / "fixtures" / "golden_hk80.csv"
M_PER_DEG_LAT = 110_760.0  # upper bounds over 22.1-22.6N, fine for a mm gate
M_PER_DEG_LON = 103_000.0
TUENMUN_0 = (113.977785, 22.396457)
OUTER = ("TungPingChau", "PoToi", "LantauWest_FanLau")
WARP_KEYS = (
    "origin_lon", "origin_lat", "bounds", "scale_x_knots_m", "scale_y_knots_m", "harbour_tanh_width_m",
    "harbour_amplitude_m", "harbour_yc_smooth_m", "harbour_centerline_lonlat", "harbour_yc_lonlat",
    "lut_x0_m", "lut_x1_m", "lut_y0_m", "lut_y1_m", "lut_step_m", "min_harbour_width_m",
    "target_long_axis_min_m", "target_long_axis_max_m",
)


def _golden():
    rows = [line.rstrip("\n").split(",") for line in GOLDEN.read_text().splitlines() if line and not line.startswith("#")]
    assert rows[0] == ["dir", "name", "lon", "lat", "E", "N"]
    rows = rows[1:]
    d = np.array([r[0] for r in rows])
    name = np.array([r[1] for r in rows])
    v = np.array([[float(x) for x in r[2:]] for r in rows])
    return d, name, v


@pytest.fixture(scope="module")
def frame() -> Frame:
    return build_frame(load_config())


def test_golden_forward_inverse_round_trip_within_mm():
    d, _, v = _golden()
    assert len(v) >= 1024
    f, i = d == "fwd", d == "inv"
    e, n = hk80.lonlat_to_hk80(v[f, 0], v[f, 1])
    fwd = max(np.abs(e - v[f, 2]).max(), np.abs(n - v[f, 3]).max())
    lon, lat = hk80.hk80_to_lonlat(v[i, 2], v[i, 3])
    inv = max((np.abs(lon - v[i, 0]) * M_PER_DEG_LON).max(), (np.abs(lat - v[i, 1]) * M_PER_DEG_LAT).max())
    e2, n2 = hk80.lonlat_to_hk80(*hk80.hk80_to_lonlat(v[:, 2], v[:, 3]))
    rt = max(np.abs(e2 - v[:, 2]).max(), np.abs(n2 - v[:, 3]).max())
    assert fwd <= 0.002, fwd
    assert inv <= 0.002, inv
    assert rt <= 0.001, rt


def test_golden_has_fixed_points_both_ways():
    d, name, _ = _golden()
    corners = [f"corner_{e}_{n}" for e in (815000, 815750, 816500) for n in (827600, 828200, 828800, 829400)]
    for label in ("origin", "TuenMun_0", *OUTER, *corners):
        assert {"fwd", "inv"} <= set(d[name == label]), label


def test_golden_origin_matches_world_json_and_hkmap(frame):
    d, name, v = _golden()
    row = v[(name == "origin") & (d == "inv")][0]
    assert (row[2], row[3]) == (frame.origin_e, frame.origin_n)
    toml = tomllib.loads((ROOT / "tools" / "hkmap" / "config.toml").read_text(encoding="utf-8"))
    assert (toml["frame"]["origin_e"], toml["frame"]["origin_n"]) == (frame.origin_e, frame.origin_n)


def test_origin_maps_to_zero_and_north_is_minus_y(frame):
    d, name, v = _golden()
    row = v[(name == "origin") & (d == "inv")][0]
    x, y = frame.lonlat_to_game_m(row[0], row[1])
    assert abs(x) < 0.002 and abs(y) < 0.002
    ux, uy = frame.lonlat_to_unreal_cm(*frame.game_m_to_lonlat(0.0, 100.0))
    assert abs(float(ux)) < 0.2 and abs(float(uy) + 10000.0) < 0.2


def test_origin_is_subtracted_in_double_before_float32(frame):
    # HK1980 values are ~8e5 m where a float32 step is 6.25 cm; after the subtraction it is sub-mm.
    x, y = frame.lonlat_to_game_m(*TUENMUN_0)
    assert np.spacing(np.float32(815767.19)) >= 0.06
    assert abs(float(np.float32(x)) - x) < 1e-5 and abs(float(np.float32(y)) - y) < 1e-4


def test_vector_and_scalar_agree(frame):
    lon = np.array([113.97, 113.98, 113.99])
    lat = np.array([22.39, 22.40, 22.41])
    xs, ys = frame.lonlat_to_game_m(lon, lat)
    for k in range(3):
        x, y = frame.lonlat_to_game_m(float(lon[k]), float(lat[k]))
        assert x == pytest.approx(xs[k], abs=1e-6) and y == pytest.approx(ys[k], abs=1e-6)  # micrometre
    gx, gy = frame.lonlat_to_game_m(*frame.game_m_to_lonlat(xs[:, None], ys[None, :]))
    assert gx.shape == (3, 3)


def test_region_is_the_six_pilot_sheets(frame):
    assert frame.region == "tuenmun-pilot"
    assert frame.sheets == ("6-SW-1C", "6-SW-1D", "6-SW-6A", "6-SW-6B", "6-SW-6C", "6-SW-6D")
    e = frame.geographic_extent_m()
    assert (e["width_m"], e["height_m"]) == (1500.0, 1800.0)  # 2 x 750 m by 3 x 600 m sheets
    assert bool(frame.contains_game(0.0, 0.0))
    assert not bool(frame.contains_lonlat(114.1583, 22.2849))  # Central is outside the pilot


def test_spawn_pin_is_tuenmun_0_and_inside_region(frame):
    config = load_config()
    starts = [p for p in config["places"] if p.get("player_start")]
    assert [p["id"] for p in starts] == ["TuenMun"]
    pin = starts[0]
    assert (pin["lon"], pin["lat"]) == TUENMUN_0
    x, y = frame.lonlat_to_game_m(pin["lon"], pin["lat"])
    assert (round(x, 3), round(y, 3)) == (17.192, -209.522)
    assert bool(frame.contains_game(x, y, margin_m=-50.0))  # at least 50 m inside the region


def test_region_config_keeps_only_places_in_region(frame):
    from tools.pipeline.build_world import region_config

    kept = region_config(load_config(), frame, lambda *_: None)["places"]
    assert [p["id"] for p in kept] == ["TuenMun"]


def _built(player_xy, car_xy, off_ribbon=0):
    return {
        "spawns": {
            "player": {"id": "TuenMun", "x_m": player_xy[0], "y_m": player_xy[1]},
            "cars": [{"id": "TuenMun_0", "place": "TuenMun", "x_m": car_xy[0], "y_m": car_xy[1]}],
        },
        "road_heights": {"spawn_lanes": {"cars": 1, "unmeasured": 0, "body_off_ribbon": off_ribbon}},
    }


def test_frame_checks_spawn_near_pin_and_car_on_road(frame):
    from tools.pipeline.build_world import frame_checks, region_config

    config = region_config(load_config(), frame, lambda *_: None)
    pin = frame.lonlat_to_game_m(*TUENMUN_0)
    ok = frame_checks(frame, _built((pin[0] - 20.0, pin[1]), (pin[0] - 23.0, pin[1])), config)
    assert ok["ok"] and ok["player_from_pin_m"] == 20.0 and ok["cars_from_pin_m"] == {"TuenMun_0": 23.0}
    assert not frame_checks(frame, _built((pin[0] - 31.0, pin[1]), (pin[0] - 3.0, pin[1])), config)["ok"]
    assert not frame_checks(frame, _built((pin[0], pin[1]), (pin[0] + 40.0, pin[1])), config)["ok"]
    assert not frame_checks(frame, _built((pin[0], pin[1]), (pin[0] + 3.0, pin[1]), off_ribbon=1), config)["ok"]


def test_world_json_has_no_warp_keys():
    config = load_config()
    assert not [k for k in WARP_KEYS if k in config]
    assert config["frame"]["crs"] == "EPSG:2326"


def test_landscape_height_constants_cover_hong_kong(frame):
    assert (frame.landscape_z_offset_cm, frame.landscape_scale_z) == (47750.0, 212.0)
    lo, hi = frame.landscape_height_range_m()
    assert lo <= -5.0 and hi >= 960.0  # sea bed near shore .. Tai Mo Shan 957 m
    assert frame.landscape_step_m <= 0.02
    block = frame.manifest_block()
    assert block["landscape_scale_z"] == 212.0 and block["origin_e"] == 815750.0


def test_r16_encoding_is_the_hk_wide_frame_encoding():
    from tools.pipeline.build_world import encode_height
    from tools.pipeline.surface import decode_r16, r16_encoding

    config = load_config()
    f = config["frame"]
    enc = r16_encoding(f["landscape_scale_z"], f["landscape_z_offset_cm"])
    assert (enc["z_scale_cm"], enc["z_offset_cm"], enc["height_mid"]) == (212.0, 47750.0, 32768)
    assert enc["cm_per_height_unit"] == f["landscape_scale_z"] / 128.0
    assert "landscape_z_scale_cm" not in config  # the old per-map ScaleZ 512 is gone
    z = np.array([-10.0, -2.0, 0.0, 0.6, 123.45, 583.0, 957.0])
    raw = encode_height(z)
    # Mid-grey is the z offset, not sea level.
    assert int(encode_height(np.array([f["landscape_z_offset_cm"] / 100.0]))[0]) == enc["height_mid"]
    z_cm = enc["z_offset_cm"] + (raw.astype(np.float64) - enc["height_mid"]) * enc["z_scale_cm"] / 128.0
    assert np.abs(z_cm / 100.0 - z).max() <= enc["cm_per_height_unit"] / 200.0 + 1e-9  # half a step
    assert np.allclose(decode_r16(raw), z_cm / 100.0)
    assert np.allclose(decode_r16(raw, enc), z_cm / 100.0)
    with pytest.raises(ValueError):
        r16_encoding(512, 0.0)
    with pytest.raises(ValueError):
        r16_encoding(f["landscape_scale_z"], 0.0)


@pytest.mark.skipif(not (ROOT / "data" / "processed" / "manifest.json").exists(), reason="pipeline not run")
def test_processed_manifest_states_the_r16_encoding():
    from tools.pipeline.surface import r16_encoding

    manifest = json.loads((ROOT / "data" / "processed" / "manifest.json").read_text(encoding="utf-8"))
    land = manifest["landscape"]
    assert land["encoding"] == r16_encoding(land["z_scale_cm"], land["z_offset_cm"])
    assert land["cm_per_height_unit"] == land["z_scale_cm"] / 128.0
    assert land["height_mid"] == land["encoding"]["height_mid"]
    assert (land["z_scale_cm"], land["z_offset_cm"]) == (
        manifest["frame"]["landscape_scale_z"],
        manifest["frame"]["landscape_z_offset_cm"],
    )


def test_bounds_lonlat_contains_region_corners(frame):
    b = frame.bounds_lonlat(margin_m=0.0)
    e = frame.geographic_extent_m()
    lon, lat = frame.game_m_to_lonlat(np.array([e["min_x_m"], e["max_x_m"]]), np.array([e["min_y_m"], e["max_y_m"]]))
    assert b["min_lon"] <= lon.min() and lon.max() <= b["max_lon"]
    assert b["min_lat"] <= lat.min() and lat.max() <= b["max_lat"]


def test_convert_cli_prints_unreal_cm():
    out = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "hkframe" / "convert.py"), "--lat", "22.396457", "--lon", "113.977785"],
        capture_output=True, text=True, check=True,
    ).stdout
    m = re.search(r"x_cm (-?[\d.]+) y_cm (-?[\d.]+)", out)
    assert m, out
    assert abs(float(m.group(1)) - 1719.24) < 0.05 and abs(float(m.group(2)) - 20952.18) < 0.05


def _compiler() -> list[str] | None:
    if os.environ.get("HK_CXX"):
        return shlex.split(os.environ["HK_CXX"])
    for name in ("g++", "clang++"):
        if shutil.which(name):
            return [name]
    return None


def test_cpp_header_matches_golden(tmp_path):
    compiler = _compiler()
    if compiler is None:
        if os.environ.get("HK_REQUIRE_CXX") == "1":
            pytest.fail("HK_REQUIRE_CXX=1 but no C++ compiler found (g++, clang++ or HK_CXX)")
        pytest.skip("no C++ compiler (set HK_CXX, e.g. 'python -m ziglang c++')")
    binary = tmp_path / "test_hk_frame"
    cmd = [*compiler, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT / "shared"),
           "-o", str(binary), str(ROOT / "tools" / "tests" / "test_hk_frame.cpp")]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    ran = subprocess.run([str(binary), str(GOLDEN)], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr
