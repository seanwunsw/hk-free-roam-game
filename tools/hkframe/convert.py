"""Convert between WGS84, HK1980 Grid and Unreal centimetres (the coordinates shown in the editor).

Examples (from the repository root):

    python tools/hkframe/convert.py --lat 22.396457 --lon 113.977785
    python tools/hkframe/convert.py --x-cm 0 --y-cm 0
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.hkframe.frame import load_frame  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Hong Kong lat/lon <-> HK1980 <-> Unreal centimetres (1:1)")
    parser.add_argument("--lat", type=float)
    parser.add_argument("--lon", type=float)
    parser.add_argument("--x-cm", type=float)
    parser.add_argument("--y-cm", type=float)
    parser.add_argument("--config", type=Path, default=None)
    args = parser.parse_args()
    frame = load_frame(args.config)
    print(f"frame: {frame.crs} origin E {frame.origin_e:.3f} N {frame.origin_n:.3f} region {frame.region}")
    print("axes: Unreal centimetres, +X east, +Y south (north is -Y); Z is mPD * 100")
    if args.lat is not None or args.lon is not None:
        if args.lat is None or args.lon is None:
            parser.error("--lat and --lon are required together")
        x_m, y_m = frame.lonlat_to_game_m(args.lon, args.lat)
        x_cm, y_cm = frame.lonlat_to_unreal_cm(args.lon, args.lat)
        print(
            f"lat {args.lat:.8f} lon {args.lon:.8f} -> HK1980 E {x_m + frame.origin_e:.3f} N {y_m + frame.origin_n:.3f}"
            f" -> x_cm {float(x_cm):.3f} y_cm {float(y_cm):.3f}"
        )
        return 0
    if args.x_cm is not None or args.y_cm is not None:
        if args.x_cm is None or args.y_cm is None:
            parser.error("--x-cm and --y-cm are required together")
        lon, lat = frame.unreal_cm_to_lonlat(args.x_cm, args.y_cm)
        print(f"x_cm {args.x_cm:.3f} y_cm {args.y_cm:.3f} -> lat {float(lat):.8f} lon {float(lon):.8f}")
        return 0
    parser.error("pass --lat/--lon or --x-cm/--y-cm")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
