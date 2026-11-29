"""Generate golden_hk80.csv from a FIXED PROJ pipeline (not CRS lookup), so the file does not change
when pyproj picks another operation. Needs pyproj; the tests that read the CSV do not.
Rows: dir=fwd (lon,lat in -> E,N by PROJ) and dir=inv (E,N in -> lon,lat by PROJ inverse).

Dev only (pip install -r tools/requirements-dev.txt):
    python -m tools.hkframe.make_golden            # rewrites tools/tests/fixtures/golden_hk80.csv
"""
import os
import sys

import numpy as np
import pyproj
from pyproj import Transformer, database

PIPELINE = ("+proj=pipeline +step +proj=unitconvert +xy_in=deg +xy_out=rad +step +proj=push +v_3 "
            "+step +proj=cart +ellps=WGS84 +step +inv +proj=helmert +x=-162.619 +y=-276.959 +z=-161.764 "
            "+rx=-0.067753 +ry=2.243648 +rz=1.158828 +s=-1.094246 +convention=coordinate_frame "
            "+step +inv +proj=cart +ellps=intl +step +proj=pop +v_3 "
            "+step +proj=tmerc +lat_0=22.3121333333333 +lon_0=114.178555555556 +k=1 +x_0=836694.05 +y_0=819069.8 +ellps=intl")
E0, N0 = 815750.0, 828800.0
FIXED_LONLAT = {
    "TuenMun_0": (113.977785, 22.396457),
    # Far corners of Hong Kong, so the closed form is pinned well outside the pilot region.
    "TungPingChau": (114.4290, 22.5450),
    "PoToi": (114.2550, 22.1640),
    "LantauWest_FanLau": (113.8520, 22.2030),
}
# 2x3 pilot sheets 6-SW-1C/1D/6A/6B/6C/6D: corners on E 815000/815750/816500 x N 827600/828200/828800/829400
FIXED_EN = {"origin": (E0, N0)}
for e in (815000.0, 815750.0, 816500.0):
    for n in (827600.0, 828200.0, 828800.0, 829400.0):
        FIXED_EN.setdefault(f"corner_{int(e)}_{int(n)}", (e, n))


def main(path):
    t = Transformer.from_pipeline(PIPELINE)
    # sanity: same as the EPSG lookup today
    ref = Transformer.from_crs(4326, 2326, always_xy=True)
    lon, lat = np.meshgrid(np.linspace(113.80, 114.50, 24), np.linspace(22.10, 22.60, 24))
    lon, lat = lon.ravel(), lat.ravel()
    E, N = t.transform(lon, lat)
    Er, Nr = ref.transform(lon, lat)
    assert np.abs(E - Er).max() < 1e-6 and np.abs(N - Nr).max() < 1e-6, "fixed pipeline differs from EPSG:4326->2326"
    e_g, n_g = np.meshgrid(np.linspace(E.min(), E.max(), 24), np.linspace(N.min(), N.max(), 24))
    e_g, n_g = e_g.ravel(), n_g.ravel()
    lo_i, la_i = t.transform(e_g, n_g, direction="INVERSE")
    rows = []
    for a, b, c, d in zip(lon, lat, E, N):
        rows.append(("fwd", "grid", a, b, c, d))
    for name, (a, b) in FIXED_LONLAT.items():
        c, d = t.transform(a, b); rows.append(("fwd", name, a, b, c, d))
        rows.append(("inv", name, *t.transform(c, d, direction="INVERSE"), c, d))
    for c, d, a, b in zip(e_g, n_g, lo_i, la_i):
        rows.append(("inv", "grid", a, b, c, d))
    for name, (c, d) in FIXED_EN.items():
        a, b = t.transform(c, d, direction="INVERSE")
        rows.append(("inv", name, a, b, c, d)); rows.append(("fwd", name, a, b, *t.transform(a, b)))
    with open(path, "w", newline="\n") as f:
        f.write(f"# pyproj {pyproj.__version__}; PROJ {pyproj.proj_version_str}; EPSG db {database.get_database_metadata('EPSG.VERSION')}\n")
        f.write(f"# operation: EPSG:4326 -> EPSG:2326 via EPSG:1825 (HK1980 to WGS 84 (1)), fixed pipeline:\n# {PIPELINE}\n")
        f.write(f"# extent lon 113.80..114.50, lat 22.10..22.60; origin E0={E0} N0={N0}; rows {len(rows)}\n")
        f.write("dir,name,lon,lat,E,N\n")
        for r in rows:
            f.write(f"{r[0]},{r[1]},{r[2]:.10f},{r[3]:.10f},{r[4]:.4f},{r[5]:.4f}\n")
    print(path, len(rows), "rows", os.path.getsize(path), "bytes")


DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "fixtures", "golden_hk80.csv")

if __name__ == "__main__":
    main(os.path.normpath(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_OUT))
