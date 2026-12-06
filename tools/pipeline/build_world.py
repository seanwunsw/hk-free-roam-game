"""Bake a fixed Hong Kong layout from OSM, Open3Dhk TB terrain and SRTM into data/processed.

Runtime Unreal code does not rebuild the map. This script is the only place
that reads OpenStreetMap and the height data. Inside the region's Open3Dhk
sheets the ground is the LandsD TERRAIN(TB) mesh (tools/pipeline/terrain_tb.py);
SRTM fills the map margin. Coordinates are the 1:1 HK1980
game frame (tools/hkframe): x = E - origin_e, y = N - origin_n, cropped to the
region named in world.json "frame". Outputs:

- terrain.r16 (uint16, row 0 = south, x = east; HK-wide encoding, surface.r16_encoding)
- terrain_tb.json, terrain_tb_source.f32, terrain_tb_untouched.u8 (TB report and decode check inputs)
- tiles/b_IX_IY.glb, r_IX_IY.glb, w_IX_IY.glb
- minimap.png, previews, spawns.json, landmarks.json, manifest.json
- logs/pipeline.log and logs/report.json
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import time
import traceback
from collections import defaultdict
from pathlib import Path

import numpy as np

from tools.hkframe.frame import build_frame, repo_root
from tools.pipeline.dem import load_srtm, sample_srtm
from tools.pipeline.geometry import (
    ROAD_CLASSES,
    WALK_CLASSES,
    MeshAccum,
    append_extrusion,
    clean_ring,
    douglas_peucker,
    ensure_ccw,
    point_in_ring,
    signed_area,
)
from tools.pipeline.glbutil import write_glb
from tools.pipeline import streetscape
from tools.pipeline import coast as coastmask
from tools.pipeline import ground, labels, minimap_tiles
from tools.pipeline import props as street_props
from tools.pipeline import rail as railnet
from tools.pipeline import road_graph
from tools.pipeline import roads as roadnet
from tools.pipeline import spawns as spawn_rules
from tools.pipeline import terrain_tb
from tools.pipeline.surface import decode_r16, encode_r16, quantize_r16, r16_encoding, sample_ue

ROAD_CLASS_SET = set(ROAD_CLASSES)
WALK_CLASS_SET = set(WALK_CLASSES)
SEABED_DROP_M = 2.0
# OSM coastline decides land and sea. Land never dips under this (low SRTM shore
# cells would flood); sea slopes from -SEABED_DROP_M at the shore to SHELF_DEPTH_M.
LAND_MIN_M = 0.6
SHELF_DEPTH_M = 10.0
SHELF_FALLOFF_M = 120.0
DEM_SEA_M = 1.5
MASK_STEP_DEG = 0.0001
HEIGHT_BY_KIND = {
    "house": 8.5,
    "detached": 9.0,
    "semidetached_house": 9.0,
    "terrace": 12.0,
    "bungalow": 6.5,
    "residential": 48.0,
    "apartments": 52.0,
    "dormitory": 36.0,
    "commercial": 28.0,
    "retail": 16.0,
    "office": 60.0,
    "hotel": 70.0,
    "industrial": 12.0,
    "warehouse": 10.0,
    "school": 16.0,
    "university": 24.0,
    "hospital": 28.0,
    "public": 22.0,
    "civic": 20.0,
    "train_station": 16.0,
    "transportation": 14.0,
    "church": 18.0,
    "temple": 16.0,
    "garage": 4.0,
    "garages": 4.0,
    "shed": 3.5,
    "roof": 4.0,
    "kiosk": 3.5,
    "service": 8.0,
    "parking": 12.0,
}
ROAD_DRAW = {
    "motorway": (40, 40, 46),
    "motorway_link": (50, 50, 56),
    "trunk": (48, 46, 42),
    "trunk_link": (58, 54, 48),
    "primary": (70, 64, 52),
    "primary_link": (80, 72, 58),
    "secondary": (90, 88, 80),
    "secondary_link": (100, 96, 88),
    "tertiary": (110, 108, 100),
    "tertiary_link": (120, 116, 108),
    "unclassified": (130, 128, 120),
    "residential": (138, 136, 128),
    "living_street": (142, 140, 132),
    "service": (150, 148, 142),
}


class Log:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fh = path.open("w", encoding="utf-8")

    def __call__(self, message: str) -> None:
        line = time.strftime("%H:%M:%S") + " " + message
        print(line, flush=True)
        self._fh.write(line + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


def parse_metres(text) -> float | None:
    if text is None:
        return None
    raw = str(text).strip().lower()
    if not raw or raw in {"no", "none", "nan"}:
        return None
    feet = "'" in raw or raw.endswith("ft")
    raw = raw.replace("metres", " ").replace("meters", " ").replace("meter", " ")
    raw = raw.replace("ft", " ").replace("'", " ").replace("m", " ")
    raw = raw.split(";")[0].split("~")[-1].strip()
    try:
        value = float(raw)
    except ValueError:
        return None
    if feet:
        value *= 0.3048
    if value <= 0.0 or value > 900.0:
        return None
    return value


def parse_levels(text) -> float | None:
    if text is None:
        return None
    raw = str(text).split(";")[0].split("-")[-1].strip()
    try:
        value = float(raw)
    except ValueError:
        return None
    if value <= 0.0 or value > 160.0:
        return None
    return value * 3.15


def _truthy(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() not in {"", "no", "false", "0"}


def _layer_value(tags) -> int:
    raw = tags.get("layer")
    if raw is None:
        return 0
    try:
        return int(float(str(raw).split(";")[0]))
    except ValueError:
        return 0


def encode_height(z_m: np.ndarray) -> np.ndarray:
    """UE landscape: z_cm = z_offset_cm + (h16 - 32768) * ScaleZ / 128 (surface.r16_encoding)."""
    return encode_r16(z_m)


def largest_ring(geom) -> np.ndarray | None:
    if geom is None or geom.is_empty:
        return None
    kind = geom.geom_type
    if kind == "Polygon":
        coords = np.asarray(geom.exterior.coords, dtype=np.float64)
        if len(coords) >= 2 and np.allclose(coords[0], coords[-1]):
            coords = coords[:-1]
        return coords if len(coords) >= 3 else None
    if kind == "MultiPolygon":
        part = max(geom.geoms, key=lambda item: item.area)
        return largest_ring(part)
    if kind == "GeometryCollection":
        parts = [item for item in geom.geoms if item.geom_type in {"Polygon", "MultiPolygon"} and not item.is_empty]
        if not parts:
            return None
        return largest_ring(max(parts, key=lambda item: item.area))
    return None


def _ring_nodes(ring) -> np.ndarray | None:
    points = []
    for node in ring:
        if not node.location.valid():
            return None
        points.append((node.lon, node.lat))
    if len(points) >= 2 and points[0] == points[-1]:
        points.pop()
    if len(points) < 3:
        return None
    return np.asarray(points, dtype=np.float64)


def _way_nodes(way) -> np.ndarray | None:
    points = []
    for node in way.nodes:
        if not node.location.valid():
            if len(points) >= 2:
                break
            points.clear()
            continue
        points.append((node.lon, node.lat))
    if len(points) < 2:
        return None
    return np.asarray(points, dtype=np.float64)


SKIP_SERVICE = {"parking_aisle", "drive-through", "emergency_access"}
SKIP_FOOTWAY = {"sidewalk", "crossing"}


def oneway_direction(tags) -> int:
    """+1 one-way along the way, -1 one-way against it, 0 two-way.

    oneway=yes/true/1 and -1/reverse; roundabouts and motorways are one-way
    unless tagged oneway=no."""
    value = str(tags.get("oneway") or "").strip().lower()
    if value in {"yes", "true", "1"}:
        return 1
    if value in {"-1", "reverse"}:
        return -1
    if value in {"no", "false", "0", "alternating", "reversible"}:
        return 0
    if tags.get("junction") in {"roundabout", "circular"}:
        return 1
    if tags.get("highway") in {"motorway", "motorway_link"}:
        return 1
    return 0


def _walk_record(tags, highway: str) -> dict | None:
    """Ground-level walkways only: footbridges, subways and indoor paths would drape
    on the terrain in the wrong place, and sidewalks/crossings are drawn by the
    pavement bands and the road surface."""
    if highway == "footway" and tags.get("footway") in SKIP_FOOTWAY:
        return None
    if _truthy(tags.get("bridge")) or _truthy(tags.get("tunnel")) or _truthy(tags.get("indoor")):
        return None
    if tags.get("covered") in {"yes"} or tags.get("level") not in (None, "0") or _layer_value(tags) != 0:
        return None
    return {"highway": highway}


def _signal_approaches(way, direction: int, signal_nodes: dict, out: list) -> None:
    """Traffic arriving at each highway=traffic_signals node of a drivable way: from the
    previous node (along the way) and from the next (against it), unless the way is one-way
    or the node's traffic_signals:direction / direction tag picks one side."""
    refs = way.nodes
    count = len(refs)
    for k in range(count):
        signal = signal_nodes.get(refs[k].ref)
        if signal is None:
            continue
        tag = signal["dir"]
        try:
            here = refs[k]
            if k > 0 and direction >= 0 and tag != "backward":
                prev = refs[k - 1]
                out.append({"id": here.ref, "lon": here.lon, "lat": here.lat, "from_lon": prev.lon, "from_lat": prev.lat})
            if k + 1 < count and direction <= 0 and tag != "forward":
                nxt = refs[k + 1]
                out.append({"id": here.ref, "lon": here.lon, "lat": here.lat, "from_lon": nxt.lon, "from_lat": nxt.lat})
        except Exception:
            continue


def extract_osm(path: Path, log: Log) -> dict:
    import osmium

    buildings_ll = []
    building_meta = []
    roads = []
    walks = []
    waters_ll = []
    coasts = []
    place_nodes = []
    districts_ll = []
    landuse_ll = []
    landmark_items = []
    rivers_ll = []
    rails_ll = []
    signal_nodes = {}
    signal_approaches = []
    island_nodes = []
    island_ways = []
    seen = 0
    processor = osmium.FileProcessor(str(path)).with_locations().with_areas()
    for obj in processor:
        seen += 1
        if seen % 500000 == 0:
            log(f"osm scan {seen}  buildings {len(buildings_ll)}  roads {len(roads)}  water {len(waters_ll)}")
        try:
            if obj.is_area():
                tags = obj.tags
                if not tags.get("building"):
                    ground_class = ground.classify(tags)
                    if ground_class is not None:
                        for ring in obj.outer_rings():
                            outer = _ring_nodes(ring)
                            if outer is not None and len(outer) <= 20000:
                                landuse_ll.append((ground_class, outer))
                landmark = labels.landmark_kind(tags)
                if landmark:
                    zh, en = labels.split_names(tags)
                    if zh or en:
                        for ring in obj.outer_rings():
                            outer = _ring_nodes(ring)
                            if outer is not None:
                                landmark_items.append({"zh": zh, "en": en, "kind": landmark, "lon": float(outer[:, 0].mean()), "lat": float(outer[:, 1].mean())})
                                break
                kind = tags.get("building")
                if kind and kind != "no" and tags.get("location") not in {"underground", "indoor"}:
                    outer = None
                    for ring in obj.outer_rings():
                        outer = _ring_nodes(ring)
                        if outer is not None:
                            break
                    if outer is None:
                        continue
                    height = parse_metres(tags.get("height"))
                    if height is None:
                        height = parse_metres(tags.get("building:height"))
                    if height is None:
                        height = parse_metres(tags.get("est_height"))
                    if height is None:
                        height = parse_levels(tags.get("building:levels"))
                    min_level = parse_levels(tags.get("building:min_level"))
                    elevated = (
                        kind == "roof"
                        or parse_metres(tags.get("min_height")) is not None
                        or (min_level is not None and min_level > 0.0)
                        or (_truthy(tags.get("bridge")) and _layer_value(tags) > 0)
                    )
                    buildings_ll.append(outer)
                    building_meta.append((kind, height, elevated))
                elif (
                    tags.get("boundary") == "administrative"
                    and tags.get("admin_level") == "6"
                    and str(tags.get("name:zh") or tags.get("name") or "").split(" ")[0].endswith("區")
                ):
                    # The 18 Hong Kong districts (Shenzhen's admin_level 6 use simplified 区).
                    zh, en = labels.split_names(tags)
                    rings = [r for r in (_ring_nodes(ring) for ring in obj.outer_rings()) if r is not None]
                    if rings:
                        districts_ll.append({"zh": zh, "en": en, "rings": rings})
                elif (
                    tags.get("natural") == "water"
                    or tags.get("landuse") in {"reservoir", "basin"}
                    or tags.get("water") in {"lake", "reservoir", "pond", "canal", "river"}
                ):
                    for ring in obj.outer_rings():
                        outer = _ring_nodes(ring)
                        if outer is not None and len(outer) <= 8000:
                            waters_ll.append(outer)
                            break
            elif obj.is_way():
                tags = obj.tags
                railway = tags.get("railway")
                if railway in RAIL_KINDS and not (
                    _truthy(tags.get("bridge")) or _truthy(tags.get("tunnel")) or _layer_value(tags) != 0
                    or tags.get("covered") == "yes" or tags.get("disused") == "yes"
                ):
                    # At-grade track only: viaducts and tunnels have no deck or portal to sit on.
                    line = _way_nodes(obj)
                    if line is not None:
                        rails_ll.append({"ll": line, "kind": railway})
                if tags.get("traffic_calming") == "island" or tags.get("area:highway") == "traffic_island":
                    line = _way_nodes(obj)
                    if line is not None and len(line) >= 3:
                        island_ways.append(line)
                if tags.get("waterway") in {"river", "canal"} and (tags.get("name") or tags.get("name:zh") or tags.get("name:en")):
                    line = _way_nodes(obj)
                    if line is not None:
                        zh, en = labels.split_names(tags)
                        rivers_ll.append({"zh": zh, "en": en, "ll": line})
                highway = tags.get("highway")
                if highway in WALK_CLASS_SET:
                    walk = _walk_record(tags, highway)
                    if walk is not None:
                        line = _way_nodes(obj)
                        if line is not None:
                            walk["ll"] = line
                            walks.append(walk)
                    continue
                if highway in ROAD_CLASS_SET:
                    if highway == "service" and tags.get("service") in SKIP_SERVICE:
                        continue
                    line = _way_nodes(obj)
                    if line is None:
                        continue
                    direction = oneway_direction(tags)
                    if signal_nodes:
                        _signal_approaches(obj, direction, signal_nodes, signal_approaches)
                    if direction < 0:
                        line = line[::-1].copy()
                    lanes = None
                    if tags.get("lanes"):
                        try:
                            lanes = max(1, int(float(str(tags.get("lanes")).split(";")[0])))
                        except ValueError:
                            lanes = None
                    layer = _layer_value(tags)
                    # tunnel=building_passage and covered=yes run at grade under a building (Stage
                    # IGC over Lin Cheung Road, Sceneway Plaza). They are ground roads: an open cut
                    # would trench them, and cut_buildings opens the building over them.
                    covered = tags.get("tunnel") == "building_passage" or tags.get("covered") in {"yes", "arcade"}
                    tunnel = (_truthy(tags.get("tunnel")) or layer < 0) and not covered
                    bridge = _truthy(tags.get("bridge")) or layer > 0
                    name_zh, name_en = labels.split_names(tags)
                    roads.append(
                        {
                            "name_zh": name_zh,
                            "name_en": name_en,
                            "ll": line,
                            "highway": highway,
                            "lanes": lanes,
                            "tunnel": tunnel and not bridge,
                            "bridge": bridge and not tunnel,
                            "layer": layer,
                            "oneway": direction != 0,
                            "covered": covered,
                        }
                    )
                elif tags.get("natural") == "coastline":
                    line = _way_nodes(obj)
                    if line is None:
                        continue
                    if len(line) > 1600:
                        line = line[:: max(1, len(line) // 1200)]
                    coasts.append(line)
            elif obj.is_node():
                tags = obj.tags
                if len(tags) and tags.get("place") in labels.PLACE_KINDS and obj.location.valid():
                    zh, en = labels.split_names(tags)
                    if zh or en:
                        place_nodes.append({"zh": zh, "en": en, "kind": tags.get("place"), "lon": obj.location.lon, "lat": obj.location.lat})
                if len(tags) and obj.location.valid():
                    if tags.get("highway") == "traffic_signals":
                        signal_nodes[obj.id] = {
                            "lon": obj.location.lon,
                            "lat": obj.location.lat,
                            "dir": tags.get("traffic_signals:direction") or tags.get("direction"),
                        }
                    if tags.get("crossing:island") == "yes" or tags.get("traffic_calming") == "island":
                        island_nodes.append({"lon": obj.location.lon, "lat": obj.location.lat})
                landmark = labels.landmark_kind(tags) if len(tags) else None
                if landmark and obj.location.valid():
                    zh, en = labels.split_names(tags)
                    if zh or en:
                        landmark_items.append({"zh": zh, "en": en, "kind": landmark, "lon": obj.location.lon, "lat": obj.location.lat})
        except Exception:
            continue
    log(
        f"osm done records {seen}  buildings {len(buildings_ll)}  roads {len(roads)}  "
        f"water {len(waters_ll)}  coast {len(coasts)}  walkways {len(walks)}  "
        f"one-way roads {sum(1 for r in roads if r['oneway'])}  named roads {sum(1 for r in roads if r['name_zh'] or r['name_en'])}  "
        f"place nodes {len(place_nodes)}  districts {len(districts_ll)}  landuse areas {len(landuse_ll)}  "
        f"landmarks {len(landmark_items)}  rivers {len(rivers_ll)}  at-grade rail ways {len(rails_ll)}  "
        f"signal nodes {len(signal_nodes)}  signal approaches {len(signal_approaches)}  island nodes {len(island_nodes)}  island ways {len(island_ways)}"
    )
    return {
        "buildings_ll": buildings_ll,
        "building_meta": building_meta,
        "roads": roads,
        "walks": walks,
        "waters_ll": waters_ll,
        "coasts": coasts,
        "place_nodes": place_nodes,
        "districts_ll": districts_ll,
        "landuse_ll": landuse_ll,
        "landmark_items": landmark_items,
        "rivers_ll": rivers_ll,
        "rails_ll": rails_ll,
        "signal_approaches": signal_approaches,
        "island_nodes": island_nodes,
        "island_ways": island_ways,
    }


def _batch_project(frame, rings: list[np.ndarray]) -> list[np.ndarray]:
    if not rings:
        return []
    counts = np.array([len(ring) for ring in rings], dtype=np.int64)
    lon = np.concatenate([ring[:, 0] for ring in rings])
    lat = np.concatenate([ring[:, 1] for ring in rings])
    gx, gy = frame.lonlat_to_game_m(lon, lat)
    out = []
    cursor = 0
    for count in counts:
        out.append(np.column_stack([gx[cursor : cursor + count], gy[cursor : cursor + count]]))
        cursor += int(count)
    return out


def _simplify_ring(ring: np.ndarray, tolerance: float, limit: int) -> np.ndarray:
    ring = ensure_ccw(clean_ring(ring, 0.15))
    if len(ring) > limit:
        closed = np.vstack([ring, ring[:1]])
        ring = douglas_peucker(closed, tolerance)[:-1]
        ring = ensure_ccw(clean_ring(ring, 0.15))
    if len(ring) > limit:
        ring = ring[:: max(1, int(math.ceil(len(ring) / limit)))]
        ring = ensure_ccw(clean_ring(ring, 0.05))
    return ring


# Hong Kong facades: white and cream tile, pastel paint, grey concrete, brick, glass.
FACADE_PALETTE = {
    "white": (0.88, 0.87, 0.84),
    "cream": (0.86, 0.79, 0.63),
    "grey": (0.68, 0.69, 0.71),
    "pink": (0.84, 0.62, 0.58),
    "blue": (0.58, 0.69, 0.82),
    "mint": (0.62, 0.79, 0.70),
    "ochre": (0.88, 0.73, 0.44),
    "brick": (0.64, 0.40, 0.31),
    "glass": (0.32, 0.42, 0.52),
    "concrete": (0.56, 0.55, 0.51),
}
PALETTE_BY_KIND = {
    "office": ("glass", "glass", "grey", "blue", "white"),
    "commercial": ("glass", "grey", "white", "blue", "cream"),
    "retail": ("white", "cream", "pink", "grey", "ochre"),
    "hotel": ("glass", "white", "cream", "grey"),
    "industrial": ("concrete", "grey", "concrete", "blue", "white"),
    "warehouse": ("concrete", "grey", "blue"),
    "house": ("white", "cream", "pink", "ochre", "brick", "mint"),
    "detached": ("white", "cream", "pink", "ochre", "brick"),
    "school": ("cream", "ochre", "white", "pink"),
    "hospital": ("white", "white", "cream"),
    "temple": ("brick", "ochre", "cream"),
    "church": ("white", "cream", "brick"),
}
DEFAULT_PALETTE = ("white", "cream", "grey", "pink", "blue", "mint", "ochre", "white", "cream", "concrete", "glass", "brick")


def _color_for(kind: str, jitter: float) -> tuple[float, float, float]:
    """Facade tint: a palette entry picked by the footprint hash, brightness +-12%.
    M_Facade shades walls from it and gives the roof its own light grey."""
    names = PALETTE_BY_KIND.get(kind, DEFAULT_PALETTE)
    pick = int(jitter * 65535.0 * 7919.0) % len(names)
    base = FACADE_PALETTE[names[pick]]
    scale = 0.88 + 0.24 * ((jitter * 37.0) % 1.0)
    return tuple(float(np.clip(channel * scale, 0.10, 0.97)) for channel in base)


def _jitter(cx: float, cy: float) -> float:
    digest = hashlib.md5(f"{cx:.2f},{cy:.2f}".encode("ascii")).digest()
    return int.from_bytes(digest[:2], "little") / 65535.0


def _heuristic_height(kind: str, horizontal: float) -> float:
    if kind in {"yes", "building"}:
        return 42.0 if horizontal >= 0.40 else 16.0
    if kind in HEIGHT_BY_KIND:
        return HEIGHT_BY_KIND[kind]
    return 24.0 if horizontal >= 0.40 else 12.0


def prepare_buildings(frame, extracted, bounds, log: Log) -> list[dict]:
    log("projecting buildings")
    rings = _batch_project(frame, extracted["buildings_ll"])
    pending = []
    for ring, meta in zip(rings, extracted["building_meta"]):
        meta = tuple(meta) + (False,) * (3 - len(meta))
        if len(ring) < 3:
            continue
        min_xy = ring.min(axis=0)
        max_xy = ring.max(axis=0)
        if max_xy[0] < bounds[0] or min_xy[0] > bounds[2] or max_xy[1] < bounds[1] or min_xy[1] > bounds[3]:
            continue
        area = abs(signed_area(ring))
        if area < 1.0:
            continue
        pending.append((ring, meta, area, float(ring[:, 0].mean()), float(ring[:, 1].mean())))
    # 1:1 frame: game metres are real metres, so horizontal scale is 1 everywhere.
    horizontal = 1.0
    kept = []
    dropped_area = 0
    for ring, (kind, tagged_height, elevated), area, cx, cy in pending:
        if area < 12.0:
            dropped_area += 1
            continue
        ring = _simplify_ring(ring, 1.1, 12)
        if len(ring) < 3 or abs(signed_area(ring)) < 1.0:
            dropped_area += 1
            continue
        if tagged_height is None:
            real_h = _heuristic_height(kind, horizontal)
        else:
            real_h = min(tagged_height, 520.0)
        jitter = _jitter(cx, cy)
        real_h *= 0.85 + 0.30 * jitter
        game_h = float(np.clip(real_h, 4.0, 600.0))
        kept.append(
            {
                "ring": ring,
                "kind": kind,
                "elevated": bool(elevated),
                "height": game_h,
                "horizontal": horizontal,
                "area": abs(signed_area(ring)),
                "cx": float(ring[:, 0].mean()),
                "cy": float(ring[:, 1].mean()),
                "color": _color_for(kind, jitter),
            }
        )
    log(f"buildings inside map {len(kept)}  dropped small {dropped_area}")
    merged = _merge_small(kept, log)
    culled = _cull_overlaps(merged, log)
    return culled


def _merge_small(buildings: list[dict], log: Log) -> list[dict]:
    cells: dict[tuple, list] = defaultdict(list)
    kept = []
    for building in buildings:
        suburban = building["horizontal"] < 0.25 and building["area"] < 200.0 and building["height"] < 36.0
        small = building["area"] < 45.0 and building["height"] < 28.0
        if not small and not suburban:
            kept.append(building)
            continue
        cell = 16.0 if building["horizontal"] < 0.25 else 10.0
        key = (round(building["cx"] / cell), round(building["cy"] / cell), cell)
        cells[key].append(building)
    merged = 0
    for group in cells.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        points = np.vstack([item["ring"] for item in group])
        min_xy = points.min(axis=0)
        max_xy = points.max(axis=0)
        if max_xy[0] - min_xy[0] < 2.0:
            max_xy[0] = min_xy[0] + 2.0
        if max_xy[1] - min_xy[1] < 2.0:
            max_xy[1] = min_xy[1] + 2.0
        ring = np.array(
            [[min_xy[0], min_xy[1]], [max_xy[0], min_xy[1]], [max_xy[0], max_xy[1]], [min_xy[0], max_xy[1]]],
            dtype=np.float64,
        )
        tallest = max(group, key=lambda item: item["height"])
        kept.append(
            {
                "ring": ring,
                "kind": tallest["kind"],
                "elevated": bool(tallest.get("elevated")),
                "height": tallest["height"],
                "horizontal": tallest["horizontal"],
                "area": abs(signed_area(ring)),
                "cx": float(ring[:, 0].mean()),
                "cy": float(ring[:, 1].mean()),
                "color": tallest["color"],
            }
        )
        merged += len(group) - 1
    log(f"merged {merged} small buildings -> {len(kept)} footprints")
    return kept


def _cull_overlaps(buildings: list[dict], log: Log) -> list[dict]:
    grid = defaultdict(list)
    for index, building in enumerate(buildings):
        grid[(int(math.floor(building["cx"] / 40.0)), int(math.floor(building["cy"] / 40.0)))].append(index)
    drop = set()
    for index, building in enumerate(buildings):
        if index in drop:
            continue
        cx = int(math.floor(building["cx"] / 40.0))
        cy = int(math.floor(building["cy"] / 40.0))
        for ix in range(cx - 1, cx + 2):
            for iy in range(cy - 1, cy + 2):
                for other_index in grid.get((ix, iy), []):
                    if other_index <= index or other_index in drop:
                        continue
                    other = buildings[other_index]
                    if building["area"] >= other["area"]:
                        larger, smaller, smaller_index = building, other, other_index
                    else:
                        larger, smaller, smaller_index = other, building, index
                    if smaller["height"] > larger["height"] + 1.0:
                        continue
                    if point_in_ring(np.array([smaller["cx"], smaller["cy"]]), larger["ring"]):
                        drop.add(smaller_index)
                        if smaller_index == index:
                            break
                if index in drop:
                    break
    kept = [building for index, building in enumerate(buildings) if index not in drop]
    log(f"overlap cull dropped {len(drop)}  remaining {len(kept)}")
    return kept


def _landscape_shape(extent: dict, config: dict) -> dict:
    margin = float(config["map_margin_m"])
    min_x = extent["min_x_m"] - margin
    max_x = extent["max_x_m"] + margin
    min_y = extent["min_y_m"] - margin
    max_y = extent["max_y_m"] + margin
    quads = int(config["landscape_quads_per_section"])
    # Exact square spacing from the margin's south-west corner, so grid vertices land on whole metres
    # and the Open3Dhk sheet seams fall on grid lines; the north and east edges round up to 63 quads.
    spacing = float(config["landscape_spacing_m"])
    comp_x = max(1, int(math.ceil((max_x - min_x) / (spacing * quads) - 1e-9)))
    comp_y = max(1, int(math.ceil((max_y - min_y) / (spacing * quads) - 1e-9)))
    verts_x = comp_x * quads + 1
    verts_y = comp_y * quads + 1
    spacing_x = spacing_y = spacing
    frame = config["frame"]
    return {
        "min_x": min_x,
        "max_x": min_x + spacing_x * (verts_x - 1),
        "min_y": min_y,
        "max_y": min_y + spacing_y * (verts_y - 1),
        "spacing_x": spacing_x,
        "spacing_y": spacing_y,
        "verts_x": verts_x,
        "verts_y": verts_y,
        "components_x": comp_x,
        "components_y": comp_y,
        "quads_per_section": quads,
        "sections_per_component": int(config["landscape_sections_per_component"]),
        "z_scale_cm": float(frame["landscape_scale_z"]),
        "z_offset_cm": float(frame["landscape_z_offset_cm"]),
    }


def build_terrain(frame, grids, landscape, log: Log, land=None, extract=None) -> tuple[np.ndarray, np.ndarray]:
    """Height grid (row 0 = south) and the land mask it was built from.

    With `land`/`extract` the OSM coastline decides land and sea inside the
    extract polygon; outside it, and without them, SRTM above DEM_SEA_M is land.
    """
    from scipy.ndimage import distance_transform_edt, gaussian_filter

    nx = landscape["verts_x"]
    ny = landscape["verts_y"]
    xs = landscape["min_x"] + np.arange(nx) * landscape["spacing_x"]
    ys = landscape["min_y"] + np.arange(ny) * landscape["spacing_y"]
    log(f"terrain grid {nx} x {ny}  spacing {landscape['spacing_x']:.2f} x {landscape['spacing_y']:.2f} m")
    height = np.empty((ny, nx), dtype=np.float32)
    is_land = np.empty((ny, nx), dtype=bool)
    rows = 160
    for start in range(0, ny, rows):
        end = min(ny, start + rows)
        lon, lat = frame.game_m_to_lonlat(xs[None, :], ys[start:end, None])
        elev = sample_srtm(grids, lon, lat).astype(np.float32)
        if land is not None:
            chunk_land = coastmask.land_at(land, extract, lon, lat, dem_elev=elev, dem_land_m=DEM_SEA_M)
        else:
            chunk_land = elev > DEM_SEA_M
        is_land[start:end] = chunk_land
        height[start:end] = np.where(chunk_land, np.maximum(elev, LAND_MIN_M), np.minimum(elev, 0.0) * 0.35)
        if start % 640 == 0:
            log(f"sampled elevation rows {end}/{ny}")
    # Continental shelf: -SEABED_DROP_M at the shore, easing to -SHELF_DEPTH_M offshore.
    dist = distance_transform_edt(~is_land, sampling=(landscape["spacing_y"], landscape["spacing_x"])).astype(np.float32)
    shelf = -(SEABED_DROP_M + (SHELF_DEPTH_M - SEABED_DROP_M) * (1.0 - np.exp(-np.maximum(dist - landscape["spacing_x"], 0.0) / SHELF_FALLOFF_M)))
    height = np.where(is_land, height, np.minimum(height, shelf)).astype(np.float32)
    height = gaussian_filter(height, sigma=0.7).astype(np.float32)
    # Smoothing must not move the shoreline: land stays above the sea plane,
    # sea stays at least SEABED_DROP_M under it so nothing pokes through the water.
    height = np.where(is_land, np.maximum(height, LAND_MIN_M), np.minimum(height, -SEABED_DROP_M)).astype(np.float32)
    log(f"land cells {int(is_land.sum())}  sea cells {int((~is_land).sum())} pushed to <= -{SEABED_DROP_M} m")
    return height, is_land


def bilinear(grid: np.ndarray, xs, ys, landscape) -> np.ndarray:
    xs = np.asarray(xs, dtype=np.float64)
    ys = np.asarray(ys, dtype=np.float64)
    fx = np.clip((xs - landscape["min_x"]) / landscape["spacing_x"], 0.0, grid.shape[1] - 1.001)
    fy = np.clip((ys - landscape["min_y"]) / landscape["spacing_y"], 0.0, grid.shape[0] - 1.001)
    x0 = np.floor(fx).astype(np.int32)
    y0 = np.floor(fy).astype(np.int32)
    tx = (fx - x0).astype(np.float32)
    ty = (fy - y0).astype(np.float32)
    g00 = grid[y0, x0]
    g10 = grid[y0, np.minimum(x0 + 1, grid.shape[1] - 1)]
    g01 = grid[np.minimum(y0 + 1, grid.shape[0] - 1), x0]
    g11 = grid[np.minimum(y0 + 1, grid.shape[0] - 1), np.minimum(x0 + 1, grid.shape[1] - 1)]
    return (g00 * (1.0 - tx) + g10 * tx) * (1.0 - ty) + (g01 * (1.0 - tx) + g11 * tx) * ty


def prepare_roads(frame, extracted, height, landscape, log: Log) -> list[dict]:
    log(f"preparing {len(extracted['roads'])} roads")
    prepared = []
    wet_samples = 0
    clipped_ways = 0
    junctions = road_graph.junction_keys([road["ll"] for road in extracted["roads"]])
    # One cell in from the edge. Samples on or past the edge row read the carved edge, not the hill.
    xmin, ymin, xmax, ymax = roadnet.landscape_road_bounds(landscape)
    for road, jkeys in zip(extracted["roads"], junctions):
        ll = road["ll"]
        gx, gy = frame.lonlat_to_game_m(ll[:, 0], ll[:, 1])
        # Junction nodes stay exact samples so every way through them shares one vertex.
        resampled = road_graph.pinned_resample(np.column_stack([gx, gy]), jkeys, roadnet.STEP_M, 2.5)
        if resampled is None:
            continue
        xy, keys = resampled
        pieces = roadnet.clip_centerline(xy, keys, xmin, ymin, xmax, ymax)
        if not pieces:
            continue
        if len(pieces) != 1 or len(pieces[0][0]) != len(xy):
            clipped_ways += 1
        # 1:1 frame: no horizontal or across-road scale. Tunnel length is the whole OSM way.
        horizontal = 1.0
        perp = 1.0
        real_length = float(np.hypot(np.diff(gx), np.diff(gy)).sum())
        mode = "ground"
        if road["tunnel"] and real_length >= 90.0:
            mode = "tunnel"
        elif road["bridge"]:
            mode = "bridge"
        for pxy, pkeys in pieces:
            terrain_z = np.asarray(bilinear(height, pxy[:, 0], pxy[:, 1], landscape), dtype=np.float64)
            if mode == "ground":
                # A ground road whose samples land on seabed is a seawall, pier or
                # causeway thinner than the terrain grid: keep it at shore height.
                wet = terrain_z < LAND_MIN_M
                wet_samples += int(wet.sum())
                terrain_z = np.where(wet, LAND_MIN_M, terrain_z)
            made = roadnet.make_road(
                pxy, terrain_z, road["highway"], road["lanes"], mode, road.get("layer", 0), horizontal, pkeys,
                perp=perp, oneway=bool(road.get("oneway")),
            )
            made["name_zh"] = road.get("name_zh", "")
            made["name_en"] = road.get("name_en", "")
            prepared.append(made)
    for made in prepared:
        xy = made["xy"]
        if xy[:, 0].min() < xmin - 1e-3 or xy[:, 0].max() > xmax + 1e-3 or xy[:, 1].min() < ymin - 1e-3 or xy[:, 1].max() > ymax + 1e-3:
            raise RuntimeError("road centreline left the landscape")
    tunnels = sum(1 for road in prepared if road["mode"] == "tunnel")
    bridges = sum(1 for road in prepared if road["mode"] == "bridge")
    log(
        f"roads kept {len(prepared)}  bridges {bridges}  open-cut tunnels {tunnels}  "
        f"ground samples lifted to shore {wet_samples}  ways clipped to the landscape inset {clipped_ways}"
    )
    return prepared


def _segment_outline(road: dict, pad: float):
    """Union of per-segment quads plus vertex discs: a tight bend folds the single outline
    ring into a bow tie, and make_valid then drops the inside of the bend, leaving road the
    cutter misses (five residential bends kept 32 m2 of buildings on the carriageway)."""
    import shapely

    xy = road["xy"]
    normals = roadnet.left_normals(xy)
    left = xy + normals * (road["hl"] + pad)[:, None]
    right = xy - normals * (road["hr"] + pad)[:, None]
    quads = [shapely.polygons(np.array([left[k], left[k + 1], right[k + 1], right[k]])) for k in range(len(xy) - 1)]
    radius = np.maximum(road["hl"], road["hr"]) + pad
    discs = [shapely.buffer(shapely.points(xy[k]), float(radius[k]), quad_segs=4) for k in range(1, len(xy) - 1)]
    return shapely.union_all(shapely.make_valid(np.asarray(quads + discs, dtype=object)))


def _ribbon_polys(roads: list[dict], pad: float) -> list:
    """One polygon per road piece covering its ribbon plus pad. The single outline ring is
    used when it is simple and neither offset edge runs backwards; on a bend tighter than
    the half width it folds (invalid) or loops (valid but missing the inside of the bend)."""
    import shapely

    out = []
    for road in roads:
        xy = road["xy"]
        normals = roadnet.left_normals(xy)
        left = xy + normals * (road["hl"] + pad)[:, None]
        right = xy - normals * (road["hr"] + pad)[:, None]
        along = np.diff(xy, axis=0)
        folds = bool(
            np.any(np.einsum("ij,ij->i", np.diff(left, axis=0), along) <= 0.0)
            or np.any(np.einsum("ij,ij->i", np.diff(right, axis=0), along) <= 0.0)
        )
        poly = shapely.polygons(np.vstack([left, right[::-1]]))
        if folds or not poly.is_valid:
            poly = _segment_outline(road, pad)
        if poly is not None and not poly.is_empty:
            out.append(poly)
    return out


def _road_buffers(roads: list[dict], log: Log):
    """Drivable ribbon outlines (with their merged widths) plus 1.5 m, for cutting buildings."""
    import shapely

    pieces = [road for road in roads if road["mode"] != "bridge" and len(road["xy"]) >= 2]
    if not pieces:
        return [], None
    log(f"outlining {len(pieces)} drivable ribbons")
    buffers = _ribbon_polys(pieces, CUT_PAD_M)
    tree = shapely.STRtree(buffers)
    return buffers, tree


def cut_buildings(buildings: list[dict], buffers, tree, log: Log) -> list[dict]:
    import shapely

    if tree is None or not buildings:
        return buildings
    geoms = []
    for building in buildings:
        poly = shapely.polygons(np.asarray(building["ring"], dtype=np.float64))
        if poly is None or poly.is_empty:
            geoms.append(shapely.Polygon())
        elif not poly.is_valid:
            geoms.append(shapely.make_valid(poly))
        else:
            geoms.append(poly)
    hits: dict[int, list[int]] = defaultdict(list)
    batch = 3000
    for start in range(0, len(geoms), batch):
        chunk = geoms[start : start + batch]
        pairs = tree.query(chunk, predicate="intersects")
        if getattr(pairs, "size", 0) == 0:
            continue
        if pairs.ndim == 1:
            for buffer_index in np.atleast_1d(pairs):
                hits[start].append(int(buffer_index))
        else:
            for local, buffer_index in zip(pairs[0], pairs[1]):
                hits[start + int(local)].append(int(buffer_index))
        if start % 15000 == 0:
            log(f"road overlap query {min(start + batch, len(geoms))}/{len(geoms)}")
    log(f"buildings overlapping roads {len(hits)}")
    kept = []
    cut = 0
    removed = 0
    canopies = 0
    slivers = 0
    split = 0
    for index, building in enumerate(buildings):
        chosen = hits.get(index)
        if not chosen:
            kept.append(building)
            continue
        cutter = buffers[chosen[0]] if len(chosen) == 1 else shapely.union_all([buffers[item] for item in chosen])
        if _canopy_over_road(building, geoms[index], cutter):
            canopies += 1
            continue
        diff = shapely.difference(geoms[index], cutter)
        rings = []
        for piece in _solid_pieces(diff):
            for ring in _cut_rings(piece, cutter):
                if _too_thin(ring):
                    slivers += 1
                    continue
                rings.append(ring)
        rings.sort(key=lambda r: -abs(signed_area(r)))
        # The largest piece always stays; the others (the far side of a road through the
        # footprint, the arms of a block a covered road runs under) only if they are buildings.
        rings = rings[:1] + [r for r in rings[1:] if abs(signed_area(r)) >= EXTRA_PIECE_M2]
        if not rings:
            removed += 1
            continue
        if len(rings) > 1:
            split += 1
        for ring in rings:
            piece = dict(building)
            piece["ring"] = ring
            piece["area"] = abs(signed_area(ring))
            piece["cx"] = float(ring[:, 0].mean())
            piece["cy"] = float(ring[:, 1].mean())
            kept.append(piece)
        cut += 1
    log(
        f"cut {cut} footprints  removed {removed}  elevated canopies over roads {canopies}  "
        f"slivers {slivers}  split into pieces {split}  remaining {len(kept)}"
    )
    return kept


CUT_PAD_M = 1.5
SLIVER_M = 2.0
CANOPY_COVER = 0.3
EXTRA_PIECE_M2 = 25.0
HOLE_SPLIT_DEPTH = 6


def _polygons_of(geom) -> list:
    if geom is None or geom.is_empty:
        return []
    kind = geom.geom_type
    if kind == "Polygon":
        return [geom]
    if kind in {"MultiPolygon", "GeometryCollection"}:
        return [p for item in geom.geoms for p in _polygons_of(item)]
    return []


def _solid_pieces(geom, min_m2: float = 3.0, depth: int = 0) -> list[np.ndarray]:
    """Hole-free CCW rings covering a cut footprint.

    Buildings are extruded from their exterior ring only, so a road that ends inside a
    footprint or runs under it (covered=yes, tunnel=building_passage) leaves a hole that the
    extrusion fills in again: Stage IGC put 602 m2 back on Lin Cheung Road. Split each
    polygon with a hole through the hole, across its long side, until no holes remain."""
    import shapely

    out = []
    for poly in _polygons_of(geom):
        if poly.area < min_m2:
            continue
        holes = [h for h in poly.interiors if shapely.Polygon(h).area >= 0.5]
        if not holes or depth >= HOLE_SPLIT_DEPTH:
            ring = np.asarray(poly.exterior.coords, dtype=np.float64)[:-1]
            if len(ring) >= 3:
                ring = ensure_ccw(clean_ring(ring, 0.15))
                if len(ring) >= 3 and abs(signed_area(ring)) >= min_m2:
                    out.append(ring)
            continue
        hole = max(holes, key=lambda h: shapely.Polygon(h).area)
        c = shapely.Polygon(hole).centroid
        minx, miny, maxx, maxy = poly.bounds
        if maxx - minx >= maxy - miny:
            halves = (shapely.box(minx - 1, miny - 1, c.x, maxy + 1), shapely.box(c.x, miny - 1, maxx + 1, maxy + 1))
        else:
            halves = (shapely.box(minx - 1, miny - 1, maxx + 1, c.y), shapely.box(minx - 1, c.y, maxx + 1, maxy + 1))
        for half in halves:
            out.extend(_solid_pieces(shapely.intersection(poly, half), min_m2, depth + 1))
    return out


def _too_thin(ring: np.ndarray) -> bool:
    """A cut remnant narrower than SLIVER_M (short side of its minimum rotated
    rectangle) is the strip of footprint left between two carriageways or along a kerb.
    Extruded, it is a wall standing on the road edge."""
    import shapely

    box = shapely.minimum_rotated_rectangle(shapely.polygons(np.asarray(ring, dtype=np.float64)))
    if box.geom_type != "Polygon":
        return True
    e = np.asarray(box.exterior.coords)
    return min(float(np.linalg.norm(e[1] - e[0])), float(np.linalg.norm(e[2] - e[1]))) < SLIVER_M


def _canopy_over_road(building: dict, poly, cutter) -> bool:
    """Elevated structures (building=roof canopies, noise-barrier enclosures, min_level>0)
    are extruded from the ground, so any part left beside the road becomes a wall.
    Drop a roof that touches a road, and any other elevated footprint that is mostly road."""
    import shapely

    if not building.get("elevated"):
        return False
    if building.get("kind") == "roof":
        return True
    area = float(poly.area)
    return area > 0.0 and float(shapely.intersection(poly, cutter).area) / area >= CANOPY_COVER


def _cut_rings(ring: np.ndarray, cutter) -> list[np.ndarray]:
    """Simplify a cut footprint without letting it grow back over the road.

    _simplify_ring's last resort keeps every k-th vertex, which chords straight across
    the notch the road was cut out of. Douglas-Peucker below the cut pad can only move
    the outline by less than CUT_PAD_M; the final difference makes it exact again."""
    import shapely

    out = None
    for tolerance in (0.3, 0.6, 1.0):
        out = ensure_ccw(clean_ring(douglas_peucker(np.vstack([ring, ring[:1]]), tolerance)[:-1], 0.15))
        if len(out) <= 16:
            break
    if out is None or len(out) < 3:
        return []
    return _solid_pieces(shapely.difference(shapely.make_valid(shapely.polygons(out)), cutter))


BRIDGE_DECK_M = 1.0
BRIDGE_HEADROOM_M = 0.3


def _bridge_segments(roads: list[dict], pad: float):
    """One quad per bridge centreline segment with the lower deck top of its two ends."""
    import shapely

    quads, decks = [], []
    for road in roads:
        if road["mode"] != "bridge" or "center" not in road or len(road["xy"]) < 2:
            continue
        xy = road["xy"]
        nrm = roadnet.left_normals(xy)
        left = xy + nrm * (road["hl"] + pad)[:, None]
        right = xy - nrm * (road["hr"] + pad)[:, None]
        z = road["center"][:, 2]
        for i in range(len(xy) - 1):
            quads.append(shapely.make_valid(shapely.polygons(np.array([left[i], left[i + 1], right[i + 1], right[i]]))))
            decks.append(float(min(z[i], z[i + 1])))
    return quads, np.asarray(decks)


def clip_under_bridges(buildings: list[dict], roads: list[dict], log: Log) -> list[dict]:
    """cut_buildings skips bridges so real buildings can stand under flyovers. A building
    whose top reaches the deck underside would poke through it, and a tagged elevated
    structure (building=roof canopy, noise enclosure, min_height) is extruded from the
    ground as a solid block: cut both out of the bridge footprint."""
    import shapely

    quads, decks = _bridge_segments(roads, CUT_PAD_M)
    if not quads or not buildings:
        return buildings
    tree = shapely.STRtree(quads)
    kept, cut, dropped = [], 0, 0
    for building in buildings:
        poly = shapely.make_valid(shapely.polygons(np.asarray(building["ring"], dtype=np.float64)))
        hits = tree.query(poly, predicate="intersects")
        if len(hits) == 0:
            kept.append(building)
            continue
        top = float(building["z"] + building["height"])
        bad = [quads[i] for i in hits if building.get("elevated") or top > decks[i] - BRIDGE_DECK_M - BRIDGE_HEADROOM_M]
        if not bad:
            kept.append(building)
            continue
        cutter = shapely.union_all(bad)
        rings = [r for piece in _solid_pieces(shapely.difference(poly, cutter)) for r in _cut_rings(piece, cutter)]
        rings = [r for r in rings if not _too_thin(r)]
        if not rings:
            dropped += 1
            continue
        ring = max(rings, key=lambda r: abs(signed_area(r)))
        building = dict(building)
        building["ring"] = ring
        building["area"] = abs(signed_area(ring))
        building["cx"] = float(ring[:, 0].mean())
        building["cy"] = float(ring[:, 1].mean())
        kept.append(building)
        cut += 1
    log(f"bridge clearance: cut {cut} footprints  removed {dropped}  remaining {len(kept)}")
    return kept


RAIL_KINDS = frozenset({"light_rail", "rail", "narrow_gauge"})
CARRIAGEWAY_CLASSES = frozenset(
    (
        "motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link", "secondary",
        "secondary_link", "tertiary", "tertiary_link", "residential", "unclassified", "living_street",
    )
)


def building_road_overlap(buildings: list[dict], roads: list[dict], min_m2: float = 1.0) -> dict:
    """Bake-report check: drivable ribbon area (no pad) covered by a building whose
    vertical span contains the road surface. Ground and tunnel ribbons count wherever
    they meet a footprint; bridge decks only where the deck is inside the building.

    "ground" is split by class: "carriageway" (through roads, hard check) and "service"
    (driveways, car-park lanes and estate roads that OSM itself draws under podiums)."""
    import shapely

    polys = [shapely.make_valid(shapely.polygons(np.asarray(b["ring"], dtype=np.float64))) for b in buildings]
    flat = [r for r in roads if r["mode"] in ("ground", "tunnel") and len(r["xy"]) >= 2]
    ground = _ribbon_polys(flat, 0.0)
    carriage = [g for g, r in zip(ground, flat) if r.get("highway") in CARRIAGEWAY_CLASSES]
    service = [g for g, r in zip(ground, flat) if r.get("highway") not in CARRIAGEWAY_CLASSES]
    quads, decks = _bridge_segments(roads, 0.0)
    out = {}
    for name, cutters, zs in (
        ("ground", ground, None),
        ("carriageway", carriage, None),
        ("service", service, None),
        ("bridge", quads, decks),
    ):
        if not cutters or not polys:
            out[name] = {"buildings": 0, "area_m2": 0.0, "max_m2": 0.0, "worst": []}
            continue
        tree = shapely.STRtree(cutters)
        hit_b, hit_c = tree.query(polys, predicate="intersects")
        groups: dict[int, list[int]] = defaultdict(list)
        for b, c in zip(hit_b, hit_c):
            if zs is not None:
                building = buildings[int(b)]
                if not (building["z"] - 0.5 <= zs[int(c)] <= building["z"] + building["height"]):
                    continue
            groups[int(b)].append(int(c))
        hits = []
        for b, cs in groups.items():
            area = float(shapely.intersection(polys[b], shapely.union_all([cutters[c] for c in cs])).area)
            if area >= min_m2:
                hits.append((area, b))
        hits.sort(reverse=True)
        out[name] = {
            "buildings": len(hits),
            "area_m2": round(float(sum(a for a, _ in hits)), 1),
            "max_m2": round(float(hits[0][0]) if hits else 0.0, 1),
            "worst": [
                {"area_m2": round(a, 1), "x_m": round(buildings[b]["cx"], 1), "y_m": round(buildings[b]["cy"], 1), "kind": buildings[b].get("kind")}
                for a, b in hits[:5]
            ],
        }
    out["buildings"] = out["ground"]["buildings"] + out["bridge"]["buildings"]
    thin = [i for i, b in enumerate(buildings) if _too_thin(b["ring"])]
    near = 0
    if thin and ground:
        tree = shapely.STRtree(ground)
        hit, _ = tree.query([polys[i] for i in thin], predicate="dwithin", distance=CUT_PAD_M)
        near = len(set(int(h) for h in hit))
    out["thin_beside_road"] = near
    return out


def overlap_checks(overlap: dict, config: dict) -> tuple[bool, list[str]]:
    """Hard check on carriageways and bridge decks; warnings for service roads and slivers."""
    carriage = overlap.get("carriageway") or {}
    bridge = overlap.get("bridge") or {}
    service = overlap.get("service") or {}
    hard = int(carriage.get("buildings", 0)) + int(bridge.get("buildings", 0))
    ok = hard <= int(config.get("max_carriageway_overlaps", 0))
    warnings = []
    if not ok:
        warnings.append(f"buildings over carriageways {carriage.get('buildings', 0)}, over bridge decks {bridge.get('buildings', 0)}")
    if float(service.get("area_m2", 0.0)) > float(config.get("service_overlap_budget_m2", 2500.0)):
        warnings.append(f"service-road overlap {service.get('area_m2')} m2 over budget")
    if float(service.get("max_m2", 0.0)) > float(config.get("service_overlap_max_m2", 700.0)):
        warnings.append(f"one building covers {service.get('max_m2')} m2 of service road")
    if "max_building_road_overlaps" in config and int(overlap.get("buildings", 0)) > int(config["max_building_road_overlaps"]):
        warnings.append(f"buildings over any drivable road {overlap.get('buildings')} above {config['max_building_road_overlaps']}")
    if int(overlap.get("thin_beside_road", 0)) > int(config.get("max_thin_beside_road", 50)):
        warnings.append(f"thin walls beside roads {overlap.get('thin_beside_road')}")
    return ok, warnings


def repair_rings(buildings: list[dict], log: Log) -> list[dict]:
    """Decimated footprints can cross themselves; their triangulated roofs and walls
    then spill over roads while point-in-polygon spawn checks miss them. Replace each
    self-intersecting ring with its largest valid part, or drop it."""
    import shapely

    kept = []
    fixed = dropped = 0
    for building in buildings:
        poly = shapely.polygons(np.asarray(building["ring"], dtype=np.float64))
        if poly.is_valid:
            kept.append(building)
            continue
        ring = largest_ring(shapely.make_valid(poly))
        if ring is not None:
            ring = largest_ring(shapely.simplify(shapely.polygons(ring), 0.3, preserve_topology=True))
        if ring is not None:
            ring = ensure_ccw(clean_ring(ring, 0.15))
        if ring is None or len(ring) < 3 or abs(signed_area(ring)) < 3.0 or not shapely.polygons(ring).is_valid:
            dropped += 1
            continue
        building = dict(building)
        building["ring"] = ring
        building["area"] = abs(signed_area(ring))
        building["cx"] = float(ring[:, 0].mean())
        building["cy"] = float(ring[:, 1].mean())
        kept.append(building)
        fixed += 1
    log(f"self-intersecting footprints repaired {fixed}  dropped {dropped}")
    return kept


def assign_building_z(buildings: list[dict], surface_at, log: Log) -> list[dict]:
    """Base each building on the lowest landscape point under its footprint so no
    wall floats on a slope; keep the roof where the centroid rule put it."""
    if not buildings:
        return []
    kept = []
    dropped = 0
    for building in buildings:
        ring = np.asarray(building["ring"], dtype=np.float64)
        xs = np.append(ring[:, 0], building["cx"])
        ys = np.append(ring[:, 1], building["cy"])
        zs = surface_at(xs, ys)
        centre = float(zs[-1])
        # Open water sits SEABED_DROP_M lower than it used to, so this is the
        # old "centre below -0.5 m" rule shifted by the same amount.
        if centre < -0.5 - SEABED_DROP_M:
            dropped += 1
            continue
        top = max(centre, 0.2) + float(building["height"])
        base = max(float(zs.min()), -3.0)
        building = dict(building)
        building["z"] = base
        building["height"] = top - base
        kept.append(building)
    log(f"buildings on land {len(kept)}  dropped in water {dropped}")
    return kept


def prepare_water(frame, extracted, height, landscape, log: Log) -> list[dict]:
    if not extracted["waters_ll"]:
        return []
    log(f"projecting water {len(extracted['waters_ll'])}")
    rings = _batch_project(frame, extracted["waters_ll"])
    kept = []
    for ring in rings:
        if len(ring) < 3:
            continue
        area = abs(signed_area(ring))
        if area < 80.0 or area > 1.5e6:
            continue
        ring = _simplify_ring(ring, 6.0, 48)
        if len(ring) < 3:
            continue
        cx = float(ring[:, 0].mean())
        cy = float(ring[:, 1].mean())
        if cx < landscape["min_x"] or cx > landscape["max_x"] or cy < landscape["min_y"] or cy > landscape["max_y"]:
            continue
        z = float(bilinear(height, cx, cy, landscape))
        if z < 1.5:
            continue
        kept.append({"ring": ring, "z": z + 0.15})
    log(f"inland water polygons {len(kept)}")
    return kept


def _tile_index(x: float, y: float, landscape, tile: float) -> tuple[int, int]:
    ix = int(math.floor((x - landscape["min_x"]) / tile))
    iy = int(math.floor((y - landscape["min_y"]) / tile))
    max_ix = max(0, int(math.floor((landscape["max_x"] - landscape["min_x"] - 1e-3) / tile)))
    max_iy = max(0, int(math.floor((landscape["max_y"] - landscape["min_y"] - 1e-3) / tile)))
    return max(0, min(max_ix, ix)), max(0, min(max_iy, iy))


def _road_tile_prims(meshes: list[dict], landscape, tile: float) -> dict:
    """Split world-space road meshes into primitives per tile (by triangle
    centroid) and per material: 1 drivable ribbon, 3 junction fill, 4 pavement
    and walkway. Colours and UV1 carry the M_Road marking data."""
    meshes = [m for m in meshes if m is not None and len(m["tris"])]
    if not meshes:
        return {}
    verts, uvs, uv1s, colors, mats, tris = [], [], [], [], [], []
    base = 0
    for mesh in meshes:
        n = len(mesh["verts"])
        verts.append(mesh["verts"])
        uvs.append(mesh["uv"])
        uv1s.append(mesh.get("uv1", np.zeros((n, 2))))
        col = np.asarray(mesh.get("color", np.tile((1.0, 0.0, 0.0, 1.0), (n, 1))), dtype=np.float64).copy()
        col[:, 3] = mesh["alpha"] if np.ndim(mesh["alpha"]) == 0 else mesh["alpha"]
        colors.append(col)
        mats.append(np.full(len(mesh["tris"]), int(mesh.get("material", 1))))
        tris.append(mesh["tris"] + base)
        base += n
    verts = np.concatenate(verts)
    uvs = np.concatenate(uvs)
    uv1s = np.concatenate(uv1s)
    colors = np.concatenate(colors)
    mats = np.concatenate(mats)
    tris = np.concatenate(tris)
    centroid = verts[tris].mean(axis=1)
    max_ix = max(0, int(math.floor((landscape["max_x"] - landscape["min_x"] - 1e-3) / tile)))
    max_iy = max(0, int(math.floor((landscape["max_y"] - landscape["min_y"] - 1e-3) / tile)))
    tix = np.clip(np.floor((centroid[:, 0] - landscape["min_x"]) / tile).astype(np.int64), 0, max_ix)
    tiy = np.clip(np.floor((centroid[:, 1] - landscape["min_y"]) / tile).astype(np.int64), 0, max_iy)
    key = (tix * 100000 + tiy) * 8 + mats
    order = np.argsort(key, kind="stable")
    key_sorted = key[order]
    starts = np.flatnonzero(np.r_[True, key_sorted[1:] != key_sorted[:-1]])
    ends = np.r_[starts[1:], len(order)]
    out: dict = {}
    for start, end in zip(starts, ends):
        cell, material = divmod(int(key_sorted[start]), 8)
        ix, iy = cell // 100000, cell % 100000
        ox = landscape["min_x"] + ix * tile
        oy = landscape["min_y"] + iy * tile
        tile_tris = tris[order[start:end]]
        used, local = np.unique(tile_tris, return_inverse=True)
        local = local.reshape(-1, 3)
        v = verts[used]
        gl = np.column_stack([v[:, 0] - ox, v[:, 2], v[:, 1] - oy])
        out.setdefault((ix, iy), []).append(
            {
                "positions": gl.astype(np.float32),
                "normals": roadnet.vertex_normals_gltf(gl, local).astype(np.float32),
                "uvs": uvs[used].astype(np.float32),
                "uvs1": uv1s[used].astype(np.float32),
                "colors": colors[used].astype(np.float32),
                "indices": local.reshape(-1).astype(np.uint32),
                "material": material,
            }
        )
    return out


def _write_tile_meshes(tile_dir: Path, tiles: dict, roads, waters, landscape, tile: float, log: Log, rails=()) -> dict:
    road_tiles = _road_tile_prims(roads, landscape, tile)
    rail_tiles = _road_tile_prims(list(rails), landscape, tile)
    water_index = defaultdict(list)
    for water in waters:
        ix, iy = _tile_index(float(water["ring"][:, 0].mean()), float(water["ring"][:, 1].mean()), landscape, tile)
        water_index[(ix, iy)].append(water)
    keys = set(tiles) | set(road_tiles) | set(water_index) | set(rail_tiles)
    rail_tris = 0
    records = []
    tris = 0
    written = 0
    road_tris_by_material: dict[int, int] = {}
    building_tris = 0
    for index, (ix, iy) in enumerate(sorted(keys)):
      try:
        origin = (landscape["min_x"] + ix * tile, landscape["min_y"] + iy * tile)
        record = {"ix": ix, "iy": iy, "origin_x_m": origin[0], "origin_y_m": origin[1]}
        buildings = tiles.get((ix, iy), [])
        if buildings:
            prims = []
            for building in buildings:
                accum = MeshAccum()
                if append_extrusion(
                    accum,
                    building["ring"],
                    building["z"],
                    building["z"] + building["height"],
                    building["color"],
                    origin,
                ):
                    prim = accum.primitive(0)
                    if prim is not None:
                        prims.append(prim)
            if prims:
                path = tile_dir / f"b_{ix}_{iy}.glb"
                write_glb(path, prims)
                record["buildings"] = f"tiles/{path.name}"
                tris += sum(len(prim["indices"]) // 3 for prim in prims)
                building_tris += sum(len(prim["indices"]) // 3 for prim in prims)
        road_prims = road_tiles.get((ix, iy))
        if road_prims:
            path = tile_dir / f"r_{ix}_{iy}.glb"
            write_glb(path, road_prims)
            record["roads"] = f"tiles/{path.name}"
            for prim in road_prims:
                tris += len(prim["indices"]) // 3
                road_tris_by_material[prim["material"]] = road_tris_by_material.get(prim["material"], 0) + len(prim["indices"]) // 3
        rail_prims = rail_tiles.get((ix, iy))
        if rail_prims:
            path = tile_dir / f"l_{ix}_{iy}.glb"
            write_glb(path, rail_prims)
            record["rail"] = f"tiles/{path.name}"
            count = sum(len(prim["indices"]) // 3 for prim in rail_prims)
            tris += count
            rail_tris += count
        accum = MeshAccum()
        for water in water_index.get((ix, iy), []):
            append_extrusion(
                accum,
                water["ring"],
                water["z"],
                water["z"] + 0.4,
                (0.25, 0.45, 0.55),
                origin,
                min_height=0.35,
            )
        prim = accum.primitive(2)
        if prim is not None:
            path = tile_dir / f"w_{ix}_{iy}.glb"
            write_glb(path, [prim])
            record["water"] = f"tiles/{path.name}"
            tris += len(prim["indices"]) // 3
        if "buildings" in record or "roads" in record or "water" in record or "rail" in record:
            records.append(record)
            written += 1
        if index and index % 400 == 0:
            log(f"wrote tiles {index}/{len(keys)}")
      except Exception:
            log(f"tile {ix},{iy} failed\n" + traceback.format_exc())
    log(f"tile files referenced {written}  triangles {tris}  buildings {building_tris}  road by material {road_tris_by_material}  rail {rail_tris}")
    return {"tiles": records, "triangles": tris, "building_triangles": building_tris, "rail_triangles": rail_tris, "road_triangles_by_material": {str(k): v for k, v in sorted(road_tris_by_material.items())}}


def _find_pad(x: float, y: float, height: np.ndarray, landscape) -> tuple[float, float, float]:
    spacing = landscape["spacing_x"]
    radius = 300.0
    ix = int(round((x - landscape["min_x"]) / landscape["spacing_x"]))
    iy = int(round((y - landscape["min_y"]) / landscape["spacing_y"]))
    reach = int(radius / spacing)
    best = None
    best_d = 1.0e18
    ny, nx = height.shape
    for row in range(max(1, iy - reach), min(ny - 1, iy + reach)):
        for col in range(max(1, ix - reach), min(nx - 1, ix + reach)):
            z = float(height[row, col])
            if z < 1.0 or z > 40.0:
                continue
            slope = max(
                abs(float(height[row, col] - height[row + 1, col])),
                abs(float(height[row, col] - height[row, col + 1])),
                abs(float(height[row, col] - height[row - 1, col])),
                abs(float(height[row, col] - height[row, col - 1])),
            )
            if slope > 2.5:
                continue
            px = landscape["min_x"] + col * landscape["spacing_x"]
            py = landscape["min_y"] + row * landscape["spacing_y"]
            dist = (px - x) ** 2 + (py - y) ** 2
            if dist < best_d:
                best_d = dist
                best = (px, py, z)
    if best is not None:
        return best
    z = float(bilinear(height, x, y, landscape))
    return x, y, max(z, 1.0)


def build_land_mask(root: Path, pbf: Path, extracted, grids, log: Log):
    """OSM land polygon (lon/lat) inside the extract polygon, minus sea-level water.

    OSM water polygons that sit at sea level in SRTM (tidal channels, nullahs,
    fish ponds) become sea so the sea plane shows in them; raised reservoirs
    stay land and get their own water plane from prepare_water.
    """
    import shapely

    poly_path = root / "data" / "config" / "hong-kong.poly"
    extract = coastmask.read_poly(poly_path)
    coastlines = coastmask.load_coastlines(pbf)
    land, stats = coastmask.build_land(coastlines, extract)
    log(
        f"coastline ways {stats['coastline_ways']}  faces {stats['faces']}  land {stats['land_faces']}  "
        f"sea {stats['sea_faces']}  unlabelled {stats['unlabelled_faces']}"
    )
    low = []
    for ring in extracted["waters_ll"]:
        if len(ring) < 4:
            continue
        poly = shapely.make_valid(shapely.Polygon(ring))
        if poly.is_empty or poly.area <= 0.0:
            continue
        probe = shapely.get_coordinates(shapely.point_on_surface(poly))
        elev = float(sample_srtm(grids, probe[:, 0], probe[:, 1])[0])
        if elev <= DEM_SEA_M:
            low.append(poly)
    if low:
        land = shapely.difference(land, shapely.union_all(low))
    km2 = shapely.area(land) * (111_320.0 * 110_570.0 * math.cos(math.radians(22.35))) / 1e6
    log(f"land mask {km2:.1f} km^2 inside extract  sea-level water polygons {len(low)}")
    stats["land_km2_in_extract"] = round(km2, 1)
    stats["sea_level_water_polygons"] = len(low)
    return land, extract, stats


def write_land_mask(out: Path, frame, landscape, land, extract, grids, log: Log):
    """North-up lon/lat land raster over the landscape (region plus margin), for tools and tests."""
    b = frame.bounds_lonlat(margin_m=_landscape_pad_m(frame, landscape))
    lons = np.arange(b["min_lon"], b["max_lon"] + MASK_STEP_DEG * 0.5, MASK_STEP_DEG)
    lats = np.arange(b["min_lat"], b["max_lat"] + MASK_STEP_DEG * 0.5, MASK_STEP_DEG)
    mask = np.empty((len(lats), len(lons)), dtype=bool)
    rows = 400
    for start in range(0, len(lats), rows):
        lat = lats[start : start + rows]
        lon_g, lat_g = np.meshgrid(lons, lat)
        mask[start : start + rows] = coastmask.land_at(
            land, extract, lon_g, lat_g, dem_elev=sample_srtm(grids, lon_g, lat_g), dem_land_m=DEM_SEA_M
        )
    bounds = {"min_lon": float(lons[0]), "min_lat": float(lats[0]), "max_lon": float(lons[-1]), "max_lat": float(lats[-1])}
    coastmask.write_mask(out, mask, bounds, MASK_STEP_DEG)
    log(f"land mask {mask.shape[1]} x {mask.shape[0]}  land {mask.mean() * 100:.1f}%")
    return coastmask.LandMask(out)


def coast_agreement(stored: np.ndarray, is_land: np.ndarray, landscape, frame, extract, spawns, log: Log,
                    natural: np.ndarray | None = None, tb_height: np.ndarray | None = None, options: dict | None = None) -> dict:
    """How well the stored terrain matches the OSM land/sea mask on the landscape grid.

    "offshore" is the approved gate (v1). "option_d" (GSE proposal) is always computed for
    information and decides the coast check only when terrain.coast_gate is "d"."""
    from tools.pipeline.check_coast import agreement, offshore_gate, option_d

    import shapely

    lon, lat = _vertex_lonlat(frame, landscape)
    inside = coastmask.land_at(shapely.box(-180, -90, 180, 90), extract, lon, lat)
    result = agreement(stored, is_land, inside=inside)
    result["offshore"] = offshore_gate(stored, is_land, landscape["spacing_x"], landscape["spacing_y"], inside=inside)
    wet = []
    for group in ("cars", "helicopters"):
        for item in spawns.get(group, []):
            if not _land_at_game(is_land, landscape, item["x_m"], item["y_m"]):
                wet.append(item["id"])
    player = spawns.get("player")
    if player and not _land_at_game(is_land, landscape, player["x_m"], player["y_m"]):
        wet.append(player["id"])
    result["spawns_over_sea"] = wet
    opt = options or terrain_options({})
    result["gate_mode"] = opt["coast_gate"]
    if natural is not None and tb_height is not None:
        result["option_d"] = option_d(stored, natural, is_land, tb_height, landscape["spacing_x"], landscape["spacing_y"],
                                      fringe_m=opt["open_sea_fringe_m"], inside=inside, offshore=result["offshore"])
        d = result["option_d"]
        reg = d["registration"]
        log(
            f"coast option D ({'GATE' if opt['coast_gate'] == 'd' else 'info only'}): stored offshore ok {d['stored_offshore_ok']}  "
            f"carve fringe {json.dumps(d['carve_fringe'])}  shift scan E/W best {reg['ew']['best_m']} m drop {reg['ew']['drop_8m']} "
            f"constrained {reg['ew']['constrained']}  N/S best {reg['ns']['best_m']} m drop {reg['ns']['drop_8m']} (report only)  "
            f"2-D best {reg['best_2d_m']}  ok {d['ok']}"
        )
    log(
        f"coast agreement: OSM sea below 0 {result['sea_below_0_pct']}%  <= -{SEABED_DROP_M:g} m {result['sea_below_seabed_pct']}%  "
        f"OSM land above 0 {result['land_above_0_pct']}%  spawns over sea {len(wet)}"
    )
    off = result["offshore"]
    log(
        f"coast gate: sea >= {off['offshore_min_m']:g} m from shore {off['offshore_below_seabed_pct']}% <= -{SEABED_DROP_M:g} m "
        f"(n {off['offshore_vertices']})  shore band {off['shore_band_below_seabed_pct']}% (n {off['shore_band_vertices']}, report only)  "
        f"fail direction R {off['fail_direction_R']}  opposite ratios {off['opposite_octant_ratio']}  ok {off['ok']}"
    )
    return result


def _vertex_lonlat(frame, landscape):
    xs = landscape["min_x"] + np.arange(landscape["verts_x"]) * landscape["spacing_x"]
    ys = landscape["min_y"] + np.arange(landscape["verts_y"]) * landscape["spacing_y"]
    return frame.game_m_to_lonlat(xs[None, :], ys[:, None])


def _landscape_pad_m(frame, landscape) -> float:
    """How far the landscape reaches past the region rectangle (the map margin, after rounding)."""
    e = frame.geographic_extent_m()
    return float(
        max(
            e["min_x_m"] - landscape["min_x"],
            landscape["max_x"] - e["max_x_m"],
            e["min_y_m"] - landscape["min_y"],
            landscape["max_y"] - e["max_y_m"],
            0.0,
        )
    )


OPEN_SEA_FRINGE_M = 2.0
COAST_GATE_MODES = ("v1", "d")


def terrain_options(config) -> dict:
    """Terrain/coast knobs from world.json "terrain" (all optional). The defaults are the approved
    behaviour; coast_gate "d" and channel_ramp_m > 0 are GSE proposals waiting on Sean."""
    opt = dict(config.get("terrain") or {})
    out = {
        "blend_m": float(opt.get("blend_m", terrain_tb.BLEND_M)),
        "offset_tile_m": float(opt.get("offset_tile_m", terrain_tb.OFFSET_TILE_M)),
        "feather_m": float(opt.get("feather_m", terrain_tb.FEATHER_M)),
        "feather_m_by_seam": {str(k): float(v) for k, v in (opt.get("feather_m_by_seam") or {}).items()},
        "open_sea_fringe_m": float(opt.get("open_sea_fringe_m", OPEN_SEA_FRINGE_M)),
        "channel_ramp_m": float(opt.get("channel_ramp_m", 0.0)),
        "coast_gate": str(opt.get("coast_gate", "v1")),
    }
    if out["coast_gate"] not in COAST_GATE_MODES:
        raise ValueError(f"terrain.coast_gate must be one of {COAST_GATE_MODES}, got {out['coast_gate']!r}")
    if out["channel_ramp_m"] < 0:
        raise ValueError("terrain.channel_ramp_m must be >= 0")
    return out


def _open_sea_grid(is_land: np.ndarray, landscape, fringe_m: float = OPEN_SEA_FRINGE_M) -> np.ndarray:
    """Sea vertices more than fringe_m metres from OSM land (the road carve may not raise them, and
    roads over them become decks)."""
    from scipy.ndimage import distance_transform_edt

    return distance_transform_edt(~is_land, sampling=(landscape["spacing_y"], landscape["spacing_x"])) > fringe_m


def _land_at_game(is_land: np.ndarray, landscape, x: float, y: float) -> bool:
    i = int(round((x - landscape["min_x"]) / landscape["spacing_x"]))
    j = int(round((y - landscape["min_y"]) / landscape["spacing_y"]))
    i = min(max(i, 0), is_land.shape[1] - 1)
    j = min(max(j, 0), is_land.shape[0] - 1)
    return bool(is_land[j, i])


def _draw_minimap(path: Path, height: np.ndarray, landscape, roads, places, is_land=None, waters=()) -> dict:
    from PIL import Image, ImageDraw

    ny, nx = height.shape
    aspect = (landscape["max_x"] - landscape["min_x"]) / max(landscape["max_y"] - landscape["min_y"], 1.0)
    if aspect >= 1.0:
        width, img_h = 2048, max(64, int(round(2048 / aspect)))
    else:
        img_h, width = 2048, max(64, int(round(2048 * aspect)))
    # North is the last row of the south-up height grid.
    sample_y = np.linspace(ny - 1, 0, img_h)
    sample_x = np.linspace(0, nx - 1, width)
    sy = np.clip(np.rint(sample_y).astype(np.int32), 0, ny - 1)
    sx = np.clip(np.rint(sample_x).astype(np.int32), 0, nx - 1)
    sampled = height[sy][:, sx]
    rgb = np.empty((img_h, width, 3), dtype=np.uint8)
    # The coastline mask, not the height, decides what is sea.
    sea = ~is_land[sy][:, sx] if is_land is not None else sampled < 0.25
    low = ~sea & (sampled < 40.0)
    mid = ~sea & (sampled >= 40.0) & (sampled < 220.0)
    high = ~sea & (sampled >= 220.0)
    rgb[sea] = (28, 78, 102)
    rgb[low] = (92, 110, 84)
    rgb[mid] = (70, 108, 72)
    rgb[high] = (150, 146, 138)
    image = Image.fromarray(rgb, mode="RGB")
    draw = ImageDraw.Draw(image)

    def to_px(x, y):
        u = (x - landscape["min_x"]) / (landscape["max_x"] - landscape["min_x"])
        v = (landscape["max_y"] - y) / (landscape["max_y"] - landscape["min_y"])
        return u * (width - 1), v * (img_h - 1)

    for water in waters:
        ring = [to_px(float(x), float(y)) for x, y in water["ring"]]
        if len(ring) >= 3:
            draw.polygon(ring, fill=(40, 96, 124))
    for road in roads:
        color = ROAD_DRAW.get(road["highway"], (140, 140, 140))
        center = road["center"]
        stride = 1 if len(center) < 80 else 2
        points = [to_px(center[i, 0], center[i, 1]) for i in range(0, len(center), stride)]
        if len(points) >= 2:
            draw.line(points, fill=color, width=1)
    for place in places:
        if place.get("kind") == "helipad":
            continue
        px, py = to_px(place["x_m"], place["y_m"])
        draw.ellipse((px - 3, py - 3, px + 3, py + 3), fill=(220, 70, 60))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, optimize=True)
    return {
        "file": path.name,
        "min_x_m": landscape["min_x"],
        "max_x_m": landscape["max_x"],
        "min_y_m": landscape["min_y"],
        "max_y_m": landscape["max_y"],
        "width_px": width,
        "height_px": img_h,
    }


def _write_previews(preview_dir: Path, frame, height, landscape, roads, coasts, places, log: Log) -> list[str]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    preview_dir.mkdir(parents=True, exist_ok=True)
    written = []
    region = frame.geographic_extent_m()

    shade = height[::3, ::3]
    fig, ax = plt.subplots(figsize=(9, 8))
    ax.imshow(
        shade,
        origin="lower",
        cmap="terrain",
        extent=[landscape["min_x"], landscape["max_x"], landscape["min_y"], landscape["max_y"]],
    )
    ax.add_patch(
        plt.Rectangle(
            (region["min_x_m"], region["min_y_m"]), region["width_m"], region["height_m"], fill=False, edgecolor="#cc3333", linewidth=0.8
        )
    )
    ax.set_title(f"Terrain, 1:1 HK1980 frame (game metres, +X east, +Y north; red = region {frame.region})")
    ax.set_aspect("equal")
    fig.tight_layout()
    path = preview_dir / "relief.png"
    fig.savefig(path, dpi=110)
    plt.close(fig)
    written.append(path.name)

    fig, ax = plt.subplots(figsize=(9, 8))
    for line in coasts[::2]:
        if len(line) < 2:
            continue
        gx, gy = frame.lonlat_to_game_m(line[:, 0], line[:, 1])
        ax.plot(gx, gy, color="#8eb4c8", linewidth=0.4)
    for road in roads[::2]:
        center = road["center"]
        ax.plot(center[::2, 0], center[::2, 1], color="#444444", linewidth=0.3)
    for place in places:
        if place.get("kind") == "helipad":
            continue
        ax.scatter([place["x_m"]], [place["y_m"]], s=8, c="#cc3333")
        ax.text(place["x_m"] + 80, place["y_m"] + 80, place["id"], fontsize=6)
    ax.set_aspect("equal")
    ax.set_title("Roads, coastline, districts")
    fig.tight_layout()
    path = preview_dir / "network.png"
    fig.savefig(path, dpi=110)
    plt.close(fig)
    written.append(path.name)
    log("previews " + ", ".join(written))
    return written


def _run_native_check(root: Path, out: Path, log: Log) -> dict:
    import os
    import shlex
    import tempfile

    scratch = tempfile.TemporaryDirectory(prefix="hk_frame_")
    binary = Path(scratch.name) / ("test_hk_frame.exe" if os.name == "nt" else "test_hk_frame")
    source = root / "tools" / "tests" / "test_hk_frame.cpp"
    # HK_CXX overrides the compiler, e.g. "python -m ziglang c++" where g++ is missing.
    compile_cmd = [
        *shlex.split(os.environ.get("HK_CXX", "g++")),
        "-std=c++20",
        "-O2",
        "-Wall",
        "-Wextra",
        "-I",
        str(root / "shared"),
        "-o",
        str(binary),
        str(source),
    ]
    try:
        golden = root / "tools" / "tests" / "fixtures" / "golden_hk80.csv"
        return _compile_and_run(compile_cmd, binary, [str(golden)], log)
    finally:
        scratch.cleanup()


def _compile_and_run(compile_cmd: list[str], binary: Path, args: list[str], log: Log) -> dict:
    try:
        compiled = subprocess.run(compile_cmd, capture_output=True, text=True)
    except FileNotFoundError:
        log(f"native frame check failed: compiler {compile_cmd[0]} is not installed (set HK_CXX)")
        return {"compiled": False, "ok": False, "stderr": f"{compile_cmd[0]} not found"}
    if compiled.returncode != 0:
        log("native frame compile failed\n" + compiled.stderr)
        return {"compiled": False, "ok": False, "stderr": compiled.stderr[-2000:]}
    ran = subprocess.run(
        [str(binary), *args],
        capture_output=True,
        text=True,
    )
    log(ran.stdout.strip())
    if ran.returncode != 0:
        log(ran.stderr.strip())
    return {"compiled": True, "ok": ran.returncode == 0, "stdout": ran.stdout.strip(), "stderr": ran.stderr.strip()}


def region_config(config: dict, frame, log: Log = print) -> dict:
    """The config with places cropped to the frame's region (the rest of Hong Kong is not built)."""
    inside = [p for p in config["places"] if bool(frame.contains_lonlat(p["lon"], p["lat"]))]
    dropped = len(config["places"]) - len(inside)
    log(
        f"frame {frame.crs} origin E {frame.origin_e:.1f} N {frame.origin_n:.1f}  region {frame.region} "
        f"places kept {len(inside)} dropped {dropped}"
    )
    return {**config, "places": inside}


SPAWN_PIN_MAX_M = 30.0


def frame_checks(frame, built: dict, config: dict, tol_m: float = 0.001, pin_max_m: float = SPAWN_PIN_MAX_M) -> dict:
    """1:1 frame sanity: region corners round-trip through lon/lat, the player and the start place's
    cars spawn inside the region within pin_max_m of the player_start pin, and the cars are on a road."""
    e = frame.geographic_extent_m()
    xs = np.array([e["min_x_m"], e["max_x_m"], e["min_x_m"], e["max_x_m"], 0.0])
    ys = np.array([e["min_y_m"], e["min_y_m"], e["max_y_m"], e["max_y_m"], 0.0])
    bx, by = frame.lonlat_to_game_m(*frame.game_m_to_lonlat(xs, ys))
    round_trip = float(max(np.abs(bx - xs).max(), np.abs(by - ys).max()))
    spawns = built.get("spawns") or {}
    player = spawns.get("player")
    player_inside = bool(player) and bool(frame.contains_game(player["x_m"], player["y_m"]))
    pin = next((p for p in config["places"] if p.get("player_start")), None)
    pin_xy = frame.lonlat_to_game_m(pin["lon"], pin["lat"]) if pin else None

    def from_pin(item) -> float | None:
        if not item or pin_xy is None:
            return None
        return round(float(math.hypot(item["x_m"] - pin_xy[0], item["y_m"] - pin_xy[1])), 2)

    player_m = from_pin(player)
    cars = [c for c in spawns.get("cars", []) if pin and c.get("place") == pin["id"]]
    cars_m = {c["id"]: from_pin(c) for c in cars}
    lanes = (built.get("road_heights") or {}).get("spawn_lanes") or {}
    cars_on_road = bool(cars) and lanes.get("unmeasured", 1) == 0 and lanes.get("body_off_ribbon", 1) == 0
    spawn_ok = (
        player_m is not None
        and player_m <= pin_max_m
        and bool(cars)
        and all(d is not None and d <= pin_max_m for d in cars_m.values())
        and cars_on_road
    )
    return {
        "region": frame.region,
        "region_extent_m": e,
        "corner_round_trip_m": round_trip,
        "player_inside_region": player_inside,
        "pin": pin["id"] if pin else None,
        "pin_max_m": pin_max_m,
        "player_from_pin_m": player_m,
        "cars_from_pin_m": cars_m,
        "cars_on_road": cars_on_road,
        "spawn_ok": spawn_ok,
        "ok": round_trip <= tol_m and player_inside and spawn_ok,
    }


def build_tb_terrain(frame, srtm_height: np.ndarray, is_land: np.ndarray, landscape: dict, log: Log, prepared: Path | None = None,
                     options: dict | None = None):
    """Open3Dhk TB inside the region's sheets, SRTM outside (terrain_tb.compose)."""
    opt = options or terrain_options({})
    prepared = Path(prepared) if prepared is not None else terrain_tb.prepared_dir()
    log(f"TB terrain from {prepared} sheets {', '.join(frame.sheets)}")
    started = time.perf_counter()
    tb = terrain_tb.build_tb(prepared, list(frame.sheets), (frame.origin_e, frame.origin_n), landscape, log,
                             feather_m=opt["feather_m"], feather_m_by_seam=opt["feather_m_by_seam"])
    height, info = terrain_tb.compose(srtm_height, is_land, tb, landscape, LAND_MIN_M, -SEABED_DROP_M,
                                      blend_m=opt["blend_m"], offset_tile_m=opt["offset_tile_m"], channel_ramp_m=opt["channel_ramp_m"])
    report = dict(tb["report"])
    report.update({k: v for k, v in info.items() if k not in ("untouched", "weight")})
    report["feather_m_by_seam"] = opt["feather_m_by_seam"]
    report["seam_proposal_info"] = {
        "note": (
            "GSE S1-S4, report only (not a gate). S3 is the float cross-seam step before the road carve "
            "and before quantisation, on cells where the sheets disagree by > 5 cm, using the row-k delta "
            "(TIN edge rows kept). Compared with max(0.15 m, both sheets' own k±4 roughness + 0.05 m). "
            "S1 (signed median of that delta) stays so a datum shift is visible."
        ),
        "seams": terrain_tb.seam_proposal_info(height, tb, landscape),
    }
    report["prepared_dir"] = str(prepared)
    report["seconds"] = round(time.perf_counter() - started, 1)
    log(
        f"TB terrain {report['tb_vertices']} vertices ({report['tb_pct_of_landscape']}%), SRTM land offset "
        f"{json.dumps(report['srtm_offset'])}, blend band slope {json.dumps(report['blend_band_slope'])}, seam gate ok={report['seam_gate']['ok']}"
    )
    log(f"channel ramp {opt['channel_ramp_m']:g} m (0 = hard cut); channel stats {json.dumps(report['channel'])}")
    for row in report["seam_proposal_info"]["seams"]:
        log(f"seam info (S1-S4, report only) {json.dumps(row)}")
    for row in report["seams"]:
        log(f"seam {row['pair']} source max {(row['source_delta'] or {}).get('max_m')} m feathered {row['cells_feathered']}")
    return height, {"report": report, "untouched": info["untouched"]}, tb


def surface_vs_tb(tb_source: np.ndarray, landscape: dict, xy: np.ndarray, z: np.ndarray) -> dict | None:
    """z minus the TB source at xy, only where TB exists."""
    xy = np.asarray(xy, dtype=np.float64).reshape(-1, 2)
    z = np.asarray(z, dtype=np.float64).reshape(-1)
    if not len(xy):
        return None
    ref = bilinear(np.where(np.isfinite(tb_source), tb_source, np.nan), xy[:, 0], xy[:, 1], landscape).astype(np.float64)
    d = z - ref
    d = d[np.isfinite(d)]
    if not len(d):
        return None
    a = np.abs(d)
    return {
        "n": int(len(d)),
        "median_abs_m": round(float(np.median(a)), 3),
        "p90_abs_m": round(float(np.percentile(a, 90)), 3),
        "max_abs_m": round(float(a.max()), 3),
        "median_signed_m": round(float(np.median(d)), 3),
    }


def write_tb_outputs(out: Path, tb: dict, tb_info: dict, natural: np.ndarray, height: np.ndarray, encoded: np.ndarray, landscape: dict, log: Log) -> dict:
    """terrain_tb.json plus the inputs of the decode-vs-source check, and the check itself:
    terrain.r16 decoded with the manifest encoding equals the TB source within half a step on
    every vertex the pipeline left as pure TB (not blended, feathered, clamped or carved)."""
    source = tb["height"].astype(np.float32)
    keep = tb_info["untouched"] & (height == natural)
    source.tofile(out / "terrain_tb_source.f32")
    keep.astype(np.uint8).tofile(out / "terrain_tb_untouched.u8")
    enc = r16_encoding(landscape["z_scale_cm"], landscape["z_offset_cm"])
    decoded = decode_r16(encoded, enc)
    err = np.abs(decoded[keep] - source[keep].astype(np.float64))
    half = enc["cm_per_height_unit"] / 200.0
    check = {
        "encoding": enc["name"],
        "vertices_checked": int(keep.sum()),
        "pct_of_tb": round(100.0 * float(keep.sum()) / max(1, int(np.isfinite(source).sum())), 2),
        "max_abs_err_m": round(float(err.max()), 5) if len(err) else None,
        "half_step_m": round(half, 6),
        "ok": bool(len(err) > 0 and float(err.max()) <= half + 1e-4),
    }
    tb_info["report"]["decode_vs_source"] = check
    (out / "terrain_tb.json").write_text(json.dumps(tb_info["report"], indent=2), encoding="utf-8")
    log(f"TB decode vs source {json.dumps(check)}")
    return check


def build_real(root: Path, config, frame, out: Path, log: Log) -> dict:
    raw = root / "data" / "raw" / "hong-kong-latest.osm.pbf"
    extracted = extract_osm(raw, log)
    extent = frame.geographic_extent_m()
    landscape = _landscape_shape(extent, config)
    bounds = (landscape["min_x"], landscape["min_y"], landscape["max_x"], landscape["max_y"])
    buildings = prepare_buildings(frame, extracted, bounds, log)
    grids = load_srtm(root / "data" / "raw")
    land, extract, coast_stats = build_land_mask(root, raw, extracted, grids, log)
    srtm_height, is_land = build_terrain(frame, grids, landscape, log, land, extract)
    options = terrain_options(config)
    log(f"terrain options {json.dumps(options)}")
    height, tb_info, tb = build_tb_terrain(frame, srtm_height, is_land, landscape, log, options=options)
    del srtm_height
    roads = prepare_roads(frame, extracted, height, landscape, log)
    roads = roadnet.merge_parallel(roads, log)
    graph_stats = road_graph.solve_design_profiles(roads, log)
    road_stats = {
        "graph": graph_stats,
        "design_junction_spread": road_graph.junction_spread(roads, "design"),
        "design_grade": road_graph.grade_stats(roads, "design"),
    }
    roads = roadnet.bridge_over_trenches(roads, log)
    open_sea = _open_sea_grid(is_land, landscape, options["open_sea_fringe_m"])

    def open_sea_at(xs, ys):
        i = np.clip(np.rint((np.asarray(xs) - landscape["min_x"]) / landscape["spacing_x"]).astype(np.int64), 0, open_sea.shape[1] - 1)
        j = np.clip(np.rint((np.asarray(ys) - landscape["min_y"]) / landscape["spacing_y"]).astype(np.int64), 0, open_sea.shape[0] - 1)
        return open_sea[j, i]

    roads = roadnet.deck_over_sea(roads, open_sea_at, log)
    natural = height
    height = roadnet.carve_terrain(height, roads, landscape, log, on_tb=np.isfinite(tb["height"]))
    # Road shoulders may build up a seawall fringe, but never raise open sea.
    height = np.where(open_sea, np.minimum(height, natural), height).astype(np.float32)
    # Everything placed on the ground samples what terrain.r16 will store,
    # with Unreal's landscape triangulation.
    stored = quantize_r16(height.astype(np.float64))
    # Anchor height minus the terrain the building will actually sit on. Pre-carve TB misses the road cut.
    base_rep = terrain_tb.building_base_report(tb["anchors"], stored, landscape)
    base_rep["sampled"] = "post-carve quantised terrain"
    tb_info["report"]["building_base_minus_terrain_m"] = base_rep

    def surface_at(xs, ys):
        return sample_ue(stored, landscape["min_x"], landscape["min_y"], landscape["spacing_x"], landscape["spacing_y"], xs, ys)

    road_stats["bridge_decks"] = roadnet.set_bridge_decks(roads, surface_at, log)
    junctions = streetscape.junction_nodes(roads)
    road_stats["junctions"] = streetscape.apply_marking_fade(roads, junctions)
    log(f"junctions {json.dumps(road_stats['junctions'])}")
    ribbons = []
    for road in roads:
        rib = roadnet.build_ribbon(road, surface_at)
        if rib is None:
            continue
        ribbons.append(rib)
        m = len(rib["verts"]) // len(road["xy"])
        centre = rib["verts"].reshape(len(road["xy"]), m, 3)
        mid = centre[:, m // 2, 2] if m % 2 else 0.5 * (centre[:, m // 2 - 1, 2] + centre[:, m // 2, 2])
        road["center"] = np.column_stack([road["xy"], mid])
        road["width"] = float(np.max(road["hl"] + road["hr"]))
    roads = [road for road in roads if "center" in road]
    road_stats["ribbon_junction_spread"] = road_graph.junction_spread(roads, "center", ("ground", "tunnel", "bridge"))
    road_stats["ribbon_junction_spread_ground"] = road_graph.junction_spread(roads, "center", ("ground",))
    road_stats["ribbon_grade_ground"] = road_graph.grade_stats(roads, "center")
    road_stats["bridge_clearance"] = roadnet.bridge_clearance_report(roads)
    log(f"road stats {json.dumps(road_stats)}")
    log(f"road ribbons {len(ribbons)}  triangles {sum(len(r['tris']) for r in ribbons)}")
    fills = streetscape.junction_fill_rings(roads, junctions)
    fill_mesh = streetscape.junction_fill_mesh(fills, surface_at)
    fill_rings = [fill["ring"] for fill in fills]
    discs = [(j["xy"], j["radius"] + streetscape.PAVEMENT_M) for j in junctions if j["ground"]]
    pave_mesh, pave_stats = streetscape.pavement_bands(
        roads, streetscape.Blockers(streetscape.ribbon_outlines(roads) + fill_rings, discs), surface_at
    )
    visuals = {
        "widths": streetscape.overlap_report(roads, junctions),
        "junction_fill": streetscape.junction_gap_report(roads, fills),
        "markings": streetscape.marking_report(roads),
        "pavement": pave_stats,
        "classes": {h: sum(1 for r in roads if r["highway"] == h) for h in ("residential", "living_street", "service", "unclassified")},
        "oneway_pieces": sum(1 for r in roads if r.get("oneway")),
    }
    log(f"visuals {json.dumps(visuals)}")
    buffers, tree = _road_buffers(roads, log)
    if fill_rings:
        import shapely

        buffers = buffers + [shapely.buffer(shapely.make_valid(shapely.polygons(ring)), 1.5) for ring in fill_rings]
        tree = shapely.STRtree(buffers)
    buildings = cut_buildings(buildings, buffers, tree, log)
    buildings = repair_rings(buildings, log)
    buildings = assign_building_z(buildings, surface_at, log)
    buildings = clip_under_bridges(buildings, roads, log)
    overlap = building_road_overlap(buildings, roads)
    log(f"building-road overlap {json.dumps(overlap)}")
    waters = prepare_water(frame, extracted, height, landscape, log)
    del buffers, tree
    walk_block = streetscape.Blockers(
        streetscape.ribbon_outlines(roads, pad=streetscape.PAVEMENT_M + 0.3) + fill_rings + [b["ring"] for b in buildings], discs
    )
    walk_mesh, walk_stats = streetscape.walkway_mesh(frame, extracted.get("walks", []), walk_block, surface_at, bounds=bounds)
    del walk_block
    visuals["walkways"] = walk_stats
    log(f"walkways {json.dumps(walk_stats)}")
    # Level crossings: the road ribbon (plus a little) and junction fills own the surface.
    rail_block = streetscape.Blockers(streetscape.ribbon_outlines(roads, pad=0.3) + fill_rings)
    rail_mesh, rail_stats = railnet.strips(frame, extracted.get("rails_ll", []), rail_block, surface_at, bounds)
    del rail_block
    visuals["rail"] = rail_stats
    log(f"rail {json.dumps(rail_stats)}")
    ground_areas = []
    landuse = extracted.get("landuse_ll", [])
    for (ground_class, _), ring in zip(landuse, _batch_project(frame, [ring for _, ring in landuse])):
        ground_areas.append((ground_class, ring))
    ground_grid, ground_rgb = ground.rasterise(out / ground.FILE_NAME, landscape, is_land, height, ground_areas, log)
    del ground_areas
    road_meshes = ribbons + [m for m in (fill_mesh, pave_mesh, walk_mesh) if m is not None]
    tile = float(config["tile_size_m"])
    grouped = defaultdict(list)
    for building in buildings:
        grouped[_tile_index(building["cx"], building["cy"], landscape, tile)].append(building)
    tile_dir = out / "tiles"
    if tile_dir.exists():
        shutil.rmtree(tile_dir)
    tile_dir.mkdir(parents=True, exist_ok=True)
    mesh_info = _write_tile_meshes(tile_dir, grouped, road_meshes, waters, landscape, tile, log, rails=[rail_mesh] if rail_mesh is not None else [])
    visuals["triangles"] = {
        "total": mesh_info["triangles"],
        "buildings": mesh_info["building_triangles"],
        "road_by_material": mesh_info["road_triangles_by_material"],
        "rail": mesh_info["rail_triangles"],
    }
    road_stats["visuals"] = visuals
    index = spawn_rules.SurfaceIndex(road_meshes, buildings, surface_at)
    spawns, landmarks, notes = spawn_rules.build_spawns(
        config, frame, roads, index, lambda x, y: _find_pad(x, y, stored, landscape), log
    )
    spawn_roads = spawn_rules.nearby_centerlines(roads, spawns)
    road_stats["spawn_lanes"] = {
        k: v for k, v in spawn_rules.spawn_lane_report(spawns, spawn_roads).items() if k != "detail"
    }
    log(f"spawn lanes {json.dumps(road_stats['spawn_lanes'])}")
    ground_centres = [road["center"] for road in roads if road.get("mode") == "ground" and "center" in road]
    centres = np.vstack(ground_centres) if ground_centres else np.zeros((0, 3))
    spawn_pts = [spawns["player"]] + list(spawns.get("cars", []))
    on_tb = {
        "ground_road_centre_minus_tb": surface_vs_tb(tb["height"], landscape, centres[:, :2], centres[:, 2]),
        "ground_road_centre_minus_tb_by_tb_edge_m": terrain_tb.road_vs_tb_bands(
            tb["height"], landscape, centres[:, :2], centres[:, 2]
        ),
        "spawn_minus_tb": surface_vs_tb(
            tb["height"], landscape, [[p["x_m"], p["y_m"]] for p in spawn_pts], [p["z_m"] for p in spawn_pts]
        ),
        "water_minus_tb": surface_vs_tb(
            tb["height"], landscape, [[w["ring"][:, 0].mean(), w["ring"][:, 1].mean()] for w in waters], [w["z"] for w in waters]
        ),
    }
    tb_info["report"]["on_tb"] = on_tb
    log(f"on TB {json.dumps(on_tb)}")
    minimap = _draw_minimap(out / "minimap.png", height, landscape, roads, landmarks["places"], is_land, waters)
    prop_assets = street_props.prepare_assets(root, out, log)
    prop_list, prop_stats = street_props.place(frame, extracted, roads, bounds, log)
    prop_files = street_props.write_tiles(tile_dir, prop_list, landscape, tile)
    tile_records = {(record["ix"], record["iy"]): record for record in mesh_info["tiles"]}
    for (ix, iy), relative in sorted(prop_files.items()):
        record = tile_records.get((ix, iy))
        if record is None:
            record = {"ix": ix, "iy": iy, "origin_x_m": landscape["min_x"] + ix * tile, "origin_y_m": landscape["min_y"] + iy * tile}
            mesh_info["tiles"].append(record)
        record["props"] = relative
    player = spawns["player"]
    tuen_mun = street_props.count_in_box(prop_list, (player["x_m"] - 3000.0, player["y_m"] - 3000.0, player["x_m"] + 3000.0, player["y_m"] + 3000.0))
    prop_summary = {"assets": prop_assets, "placed": prop_stats, "tiles": len(prop_files), "near_tuen_mun_spawn_6km_box": tuen_mun}
    log(f"props {json.dumps(prop_summary)}")
    names_doc = labels.build(
        roads,
        labels.place_points(frame, extracted.get("place_nodes", []), bounds),
        labels.district_areas(frame, extracted.get("districts_ll", [])),
        labels.landmark_points(frame, extracted.get("landmark_items", []), extracted.get("rivers_ll", []), bounds),
    )
    log(f"road names {json.dumps(labels.stats(names_doc))}")
    rail_lines = []
    for item in extracted.get("rails_ll", []):
        gx, gy = frame.lonlat_to_game_m(item["ll"][:, 0], item["ll"][:, 1])
        rail_lines.append((np.column_stack([gx, gy]), 3.0, (116, 92, 112)))
    local_map = minimap_tiles.draw_tiles(
        out / "minimap_tiles", landscape, is_land, height, roads, buildings, waters,
        ground_rgb=ground.sampler(ground_grid, ground_rgb), extra_lines=rail_lines, log=log,
    )
    del ground_rgb
    write_land_mask(out, frame, landscape, land, extract, grids, log)
    coast_stats.update(coast_agreement(stored, is_land, landscape, frame, extract, spawns, log,
                                       natural=natural, tb_height=tb["height"], options=options))
    coasts = extracted["coasts"]
    previews = _write_previews(out / "previews", frame, height, landscape, roads, coasts, landmarks["places"], log)
    r16_path = out / "terrain.r16"
    encoded = encode_height(height)
    encoded.tofile(r16_path)
    log(f"heightmap {encoded.shape[1]} x {encoded.shape[0]}  {r16_path.stat().st_size} bytes")
    tb_info["checks"] = write_tb_outputs(out, tb, tb_info, natural, height, encoded, landscape, log)
    return {
        "landscape": landscape,
        "extent": extent,
        "tiles": mesh_info["tiles"],
        "triangles": mesh_info["triangles"],
        "spawns": spawns,
        "spawn_roads": spawn_roads,
        "landmarks": landmarks,
        "minimap": minimap,
        "previews": previews,
        "coast": coast_stats,
        "terrain_tb": tb_info["report"],
        "road_heights": road_stats,
        "building_road_overlap": overlap,
        "road_names": names_doc,
        "minimap_tiles": local_map,
        "ground": ground_grid,
        "props": prop_summary,
        "notes": notes,
        "counts": {
            "osm_buildings": len(extracted["buildings_ll"]),
            "osm_roads": len(extracted["roads"]),
            "buildings": len(buildings),
            "roads": len(roads),
            "bridges": sum(1 for road in roads if road["mode"] == "bridge"),
            "tunnels_open_cut": sum(1 for road in roads if road["mode"] == "tunnel"),
            "water": len(waters),
            "tiles": len(mesh_info["tiles"]),
            "triangles": mesh_info["triangles"],
        },
    }


def write_outputs(out: Path, config, frame, built: dict, native: dict, started: float, log: Log) -> dict:
    (out / "spawns.json").write_text(json.dumps(built["spawns"], indent=2), encoding="utf-8")
    # Final ground centrelines near the spawns, for check_roads' spawn lane metric.
    (out / "spawn_roads.json").write_text(json.dumps(built.get("spawn_roads") or []), encoding="utf-8")
    (out / "landmarks.json").write_text(json.dumps(built["landmarks"], ensure_ascii=False, indent=2), encoding="utf-8")
    if built.get("road_names") is not None:
        (out / "road_names.json").write_text(json.dumps(built["road_names"], ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    landscape = built["landscape"]
    encoding = r16_encoding(landscape["z_scale_cm"], landscape["z_offset_cm"])
    extent = built["extent"]
    limitations = [
        "The map is 1:1 in the HK1980 Grid (EPSG:2326) minus a fixed origin, cropped to one region; places outside the region are not built.",
        "Tunnels, including cross-harbour tubes, are open cuts. The deck is the chord between the portals, clamped so it stays above the water plane. There is no bored tunnel and no tunnel roof.",
        "Building courtyards (OSM inner rings) are filled. building:part footprints may still overlap the parent footprint when the part is taller.",
        "Residential, living_street and service roads are drivable (service minus parking aisles, drive-throughs and emergency access). footway, pedestrian and steps are thin walk strips on the terrain, not in the road graph; path, sidewalk and crossing are skipped. There is no ferry; walk or fly between islands.",
        "Terrain inside the region's Open3Dhk sheets is the LandsD TERRAIN(TB) mesh at 1 m, used up to the sheet edge; sheet seams with a step over 5 cm are feathered locally (8 m each side, 12 m on 6-SW-6C|6-SW-6A). Outside the sheets, SRTM 1 arc-second plus a local TB-SRTM land offset smoothsteps out from the TB edge value over 90 m. Ground roads carve a 3 m shoulder on TB and a 16 m shoulder on that margin, and centreline samples stop one cell inside the landscape. Land and sea come from OSM natural=coastline inside the Geofabrik extract polygon (SRTM > 1.5 m outside it, i.e. Shenzhen); sea is a synthetic shelf from -2 m at the shore to about -10 m, not surveyed bathymetry. Low land is clamped to +0.6 m.",
        "Lane widths are real (1:1), floored at 3.0 m per lane; the ribbons and junction fills plus a margin are cut out of building footprints.",
        "HLOD meshes are not built by this script. The Unreal baker assigns an HLOD layer; generating proxies is a separate editor command.",
        "This environment did not launch Unreal Editor, so the bake, character, cars, helicopter and frame rate were not played.",
    ]
    manifest = {
        "version": 1,
        "units": "game metres; +X east, +Y north, +Z up; Unreal cm = (x, -y, z) * 100 because Unreal is left-handed",
        "axis_note": "glTF tiles are Y-up metres relative to the tile origin: ue_cm = (gltf.x, -gltf.z, gltf.y) * 100",
        "landscape": {
            "min_x_m": landscape["min_x"],
            "min_y_m": landscape["min_y"],
            "max_x_m": landscape["max_x"],
            "max_y_m": landscape["max_y"],
            "spacing_x_m": landscape["spacing_x"],
            "spacing_y_m": landscape["spacing_y"],
            "verts_x": landscape["verts_x"],
            "verts_y": landscape["verts_y"],
            "components_x": landscape["components_x"],
            "components_y": landscape["components_y"],
            "sections_per_component": landscape["sections_per_component"],
            "quads_per_section": landscape["quads_per_section"],
            "z_scale_cm": landscape["z_scale_cm"],
            "z_offset_cm": landscape["z_offset_cm"],
            "height_mid": encoding["height_mid"],
            "cm_per_height_unit": encoding["cm_per_height_unit"],
            "encoding": encoding,
            "heightmap": "terrain.r16",
            "sea_level_m": 0.0,
            "source": {
                "inside_sheets": "Open3Dhk TERRAIN(TB) (LandsD), sheets " + ", ".join(frame.sheets),
                "margin": "SRTM 1 arc-second plus a local TB - SRTM land offset, smoothstep-blended outward from the TB edge",
                "blend_m": built["terrain_tb"]["blend_m"],
                "blend_side": built["terrain_tb"].get("blend_side", "outside"),
                "feather_m": built["terrain_tb"]["feather_m"],
            },
        },
        "tile_size_m": float(config["tile_size_m"]),
        "minimap": built["minimap"],
        "tiles": built["tiles"],
        "spawns_file": "spawns.json",
        "landmarks_file": "landmarks.json",
        "road_names_file": "road_names.json",
        "minimap_tiles": built["minimap_tiles"],
        "ground_texture": built["ground"],
        "props": {"assets": built["props"]["assets"], "tiles": built["props"]["tiles"]},
        "frame": frame.manifest_block(),
    }
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    report = {
        "ok": True,
        "seconds": round(time.perf_counter() - started, 1),
        "extent": extent,
        "frame": frame.manifest_block(),
        "coast": built.get("coast"),
        "road_heights": built.get("road_heights"),
        "building_road_overlap": built.get("building_road_overlap"),
        "road_names": labels.stats(built["road_names"]) if built.get("road_names") else None,
        "ground_texture": {k: built["ground"][k] for k in ("file", "width_px", "height_px", "m_per_px_x", "m_per_px_y", "areas", "by_key", "bytes")},
        "minimap_tiles": {k: built["minimap_tiles"][k] for k in ("tiles", "nx", "ny", "px", "tile_m", "bytes")},
        "rail": built["road_heights"]["visuals"].get("rail"),
        "props": built["props"],
        "counts": built["counts"],
        "landscape": {
            "verts_x": landscape["verts_x"],
            "verts_y": landscape["verts_y"],
            "spacing_x_m": landscape["spacing_x"],
            "spacing_y_m": landscape["spacing_y"],
        },
        "native_frame": native,
        "spawn_notes": built["notes"],
        "previews": built["previews"],
        "data": {
            "osm": "data/raw/hong-kong-latest.osm.pbf from https://download.geofabrik.de/asia/china/hong-kong-latest.osm.pbf",
            "coastline": "OSM natural=coastline from the same extract; extract polygon data/config/hong-kong.poly from https://download.geofabrik.de/asia/china/hong-kong.poly",
            "dem": "SRTM N22E113 and N22E114 from https://elevation-tiles-prod.s3.amazonaws.com/skadi/N22/ (map margin only)",
            "terrain_tb": "Open3Dhk TERRAIN(TB), Lands Department, via tools/hkmap (see data/ATTRIBUTION.md)",
            "lands_dtm": "not downloaded; https://data.gov.hk/en-data/dataset/hk-landsd-openmap-5-digital-terrain-model",
        },
        "limitations": limitations,
    }
    frame_report = frame_checks(frame, built, config)
    report["frame_checks"] = frame_report
    frame_ok = bool(frame_report["ok"])
    native_ok = bool(native.get("ok"))
    content_ok = built["counts"]["roads"] > 0 and built["counts"]["buildings"] > 0 and built["counts"]["tiles"] > 0
    coast = built.get("coast") or {}
    # All-sea sea_below_seabed_pct stays in the report; the gate is the offshore one (check_coast.offshore_gate).
    gate = (coast.get("option_d") or {}) if coast.get("gate_mode") == "d" else (coast.get("offshore") or {})
    coast_ok = (
        bool(gate.get("ok"))
        and coast.get("land_above_0_pct", 0.0) >= 99.0
        and not coast.get("spawns_over_sea")
    )
    overlap_ok, overlap_warnings = overlap_checks(built.get("building_road_overlap") or {}, config)
    report["warnings"] = overlap_warnings
    for warning in overlap_warnings:
        log("WARNING " + warning)
    terrain = built.get("terrain_tb") or {}
    terrain_ok = bool((terrain.get("seam_gate") or {}).get("ok")) and bool((terrain.get("decode_vs_source") or {}).get("ok"))
    report["terrain_tb"] = terrain
    report["ok"] = bool(frame_ok and native_ok and content_ok and coast_ok and overlap_ok and terrain_ok)
    report["checks"] = {
        "frame": frame_ok,
        "native_frame": native_ok,
        "content": content_ok,
        "coast": coast_ok,
        "building_road_overlap": overlap_ok,
        "terrain_tb": terrain_ok,
    }
    (out / "logs" / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    log(
        f"report ok={report['ok']} region={frame.region} {extent['width_m']:.0f} x {extent['height_m']:.0f} m "
        f"tiles={built['counts']['tiles']} tris={built['counts']['triangles']}"
    )
    return report


def main(argv: list[str]) -> int:
    started = time.perf_counter()
    root = repo_root()
    out = root / "data" / "processed"
    if "--out" in argv:
        out = Path(argv[argv.index("--out") + 1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    log = Log(out / "logs" / "pipeline.log")
    try:
        if "--synthetic" in argv:
            log("synthetic mode is not the deliverable; real OSM is required for this run")
            return 2
        config_path = root / "data" / "config" / "world.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        frame = build_frame(config, root)
        # fail early if world.json "frame" and the r16 encoder disagree
        r16_encoding(config["frame"]["landscape_scale_z"], config["frame"]["landscape_z_offset_cm"])
        config = region_config(config, frame, log)
        built = build_real(root, config, frame, out, log)
        native = _run_native_check(root, out, log)
        report = write_outputs(out, config, frame, built, native, started, log)
        return 0 if report["ok"] else 1
    except Exception:
        log(traceback.format_exc())
        return 1
    finally:
        log.close()


if __name__ == "__main__":
    raise SystemExit(main([]))
