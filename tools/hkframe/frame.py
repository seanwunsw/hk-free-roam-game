"""The 1:1 game frame: game metres = HK1980 Grid (EPSG:2326) minus a fixed origin.

x = E - E0 (east), y = N - N0 (north), z = height in mPD. Unreal: (x * 100, -y * 100) cm (HKAxes.h).
The origin is subtracted in float64; convert to float32 only after that (HK1980 values are ~8e5 m,
where a float32 step is 6.25 cm).

Config: data/config/world.json "frame" (origin and region name). The region file
data/manifest/regions/<region>.json gives the HK1980 rectangle the pipeline crops to.

Landscape height constants are fixed for all of Hong Kong, not derived per region, so every
Landscape (and every re-bake) quantises heights the same way and LODs/edges line up:
    z_cm = landscape_z_offset_cm + (r16 - 32768) * landscape_scale_z / 128
47750 cm and ScaleZ 212 give 1.656 cm per step over -65.2 .. 1020.2 mPD (HK is about -5 .. 960 m;
Castle Peak next to Tuen Mun is about 583 m). The OSM/SRTM terrain.r16 still uses its own encoding
(ScaleZ 512, sea level at 32768) until the TB terrain PR switches the encoder to these constants.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from tools.hkframe import hk80

ROOT = Path(__file__).resolve().parents[2]
R16_MID = 32768


def repo_root() -> Path:
    return ROOT


def default_config_path() -> Path:
    return ROOT / "data" / "config" / "world.json"


def load_config(path: Path | None = None) -> dict:
    return json.loads((path or default_config_path()).read_text(encoding="utf-8"))


def region_path(name: str, root: Path = ROOT) -> Path:
    return root / "data" / "manifest" / "regions" / f"{name}.json"


@dataclass(frozen=True)
class Frame:
    origin_e: float
    origin_n: float
    region: str
    # HK1980 rectangle of the region: min_e, min_n, max_e, max_n
    region_hk80: tuple[float, float, float, float]
    crs: str = "EPSG:2326"
    sheets: tuple[str, ...] = field(default=())
    landscape_z_offset_cm: float = 47750.0
    landscape_scale_z: float = 212.0

    # --- landscape height encoding (fixed HK-wide) --------------------------------------------------
    @property
    def landscape_step_m(self) -> float:
        return self.landscape_scale_z / 128.0 / 100.0

    def landscape_height_range_m(self) -> tuple[float, float]:
        z0 = self.landscape_z_offset_cm / 100.0
        return z0 - R16_MID * self.landscape_step_m, z0 + (65535 - R16_MID) * self.landscape_step_m

    # --- conversions -------------------------------------------------------------------------------
    def lonlat_to_game_m(self, lon, lat):
        lon, lat = np.broadcast_arrays(np.asarray(lon, np.float64), np.asarray(lat, np.float64))
        e, n = hk80.lonlat_to_hk80(lon, lat)
        x, y = e - self.origin_e, n - self.origin_n
        if x.ndim == 0:
            return float(x), float(y)
        return x, y

    def game_m_to_lonlat(self, x, y):
        x, y = np.broadcast_arrays(np.asarray(x, np.float64), np.asarray(y, np.float64))
        lon, lat = hk80.hk80_to_lonlat(x + self.origin_e, y + self.origin_n)
        if lon.ndim == 0:
            return float(lon), float(lat)
        return lon, lat

    def lonlat_to_unreal_cm(self, lon, lat):
        x, y = self.lonlat_to_game_m(lon, lat)
        return game_m_to_unreal_cm(x, y)

    def unreal_cm_to_lonlat(self, x_cm, y_cm):
        return self.game_m_to_lonlat(*unreal_cm_to_game_m(x_cm, y_cm))

    # --- region ------------------------------------------------------------------------------------
    def geographic_extent_m(self) -> dict:
        """The region rectangle in game metres (the old warp API name, kept for the pipeline)."""
        min_e, min_n, max_e, max_n = self.region_hk80
        min_x, max_x = min_e - self.origin_e, max_e - self.origin_e
        min_y, max_y = min_n - self.origin_n, max_n - self.origin_n
        return {
            "min_x_m": min_x,
            "max_x_m": max_x,
            "min_y_m": min_y,
            "max_y_m": max_y,
            "width_m": max_x - min_x,
            "height_m": max_y - min_y,
            "long_axis_m": max(max_x - min_x, max_y - min_y),
        }

    def contains_game(self, x, y, margin_m: float = 0.0):
        e = self.geographic_extent_m()
        x = np.asarray(x, np.float64)
        y = np.asarray(y, np.float64)
        return (x >= e["min_x_m"] - margin_m) & (x <= e["max_x_m"] + margin_m) & (y >= e["min_y_m"] - margin_m) & (y <= e["max_y_m"] + margin_m)

    def contains_lonlat(self, lon, lat, margin_m: float = 0.0):
        return self.contains_game(*self.lonlat_to_game_m(lon, lat), margin_m=margin_m)

    def bounds_lonlat(self, margin_m: float = 0.0, samples: int = 9) -> dict:
        """Lon/lat envelope of the region rectangle grown by margin_m (for lon/lat rasters)."""
        e = self.geographic_extent_m()
        xs = np.linspace(e["min_x_m"] - margin_m, e["max_x_m"] + margin_m, samples)
        ys = np.linspace(e["min_y_m"] - margin_m, e["max_y_m"] + margin_m, samples)
        gx, gy = np.meshgrid(xs, ys)
        lon, lat = self.game_m_to_lonlat(gx, gy)
        return {"min_lon": float(lon.min()), "max_lon": float(lon.max()), "min_lat": float(lat.min()), "max_lat": float(lat.max())}

    def manifest_block(self) -> dict:
        min_e, min_n, max_e, max_n = self.region_hk80
        return {
            "crs": self.crs,
            "origin_e": self.origin_e,
            "origin_n": self.origin_n,
            "region": self.region,
            "region_hk80": {"min_e": min_e, "min_n": min_n, "max_e": max_e, "max_n": max_n},
            "landscape_z_offset_cm": self.landscape_z_offset_cm,
            "landscape_scale_z": self.landscape_scale_z,
            "transform": "HK80 TM + Helmert EPSG:1825 (tools/hkframe/hk80.py, shared/hk_frame.h)",
            "axes": "x = E - origin_e (east), y = N - origin_n (north), metres; Unreal (x*100, -y*100) cm",
        }


def game_m_to_unreal_cm(east_m, north_m):
    """HKAxes: Unreal X = east, Unreal Y = south (north is -Y)."""
    return np.asarray(east_m, np.float64) * 100.0, -np.asarray(north_m, np.float64) * 100.0


def unreal_cm_to_game_m(x_cm, y_cm):
    return np.asarray(x_cm, np.float64) / 100.0, -np.asarray(y_cm, np.float64) / 100.0


def build_frame(config: dict | None = None, root: Path = ROOT) -> Frame:
    config = config if config is not None else load_config()
    block = config["frame"]
    if block.get("crs", "EPSG:2326") != "EPSG:2326":
        raise ValueError(f"unsupported frame crs {block.get('crs')}")
    region = json.loads(region_path(block["region"], root).read_text(encoding="utf-8"))
    b = region["bounds_hk80"]
    rect = (float(b["min_e"]), float(b["min_n"]), float(b["max_e"]), float(b["max_n"]))
    if not (rect[0] < rect[2] and rect[1] < rect[3]):
        raise ValueError(f"region {block['region']} has an empty bounds_hk80")
    return Frame(
        origin_e=float(block["origin_e"]),
        origin_n=float(block["origin_n"]),
        region=str(block["region"]),
        region_hk80=rect,
        sheets=tuple(region.get("sheets", ())),
        landscape_z_offset_cm=float(block["landscape_z_offset_cm"]),
        landscape_scale_z=float(block["landscape_scale_z"]),
    )


def load_frame(path: Path | None = None) -> Frame:
    return build_frame(load_config(path))
