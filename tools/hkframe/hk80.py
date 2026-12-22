"""HK1980 Grid <-> WGS84 lon/lat in closed form (numpy, float64). C++ twin: shared/hk_frame.h.

Same chain as PROJ EPSG:4326->2326: WGS84 geodetic -> ECEF -> inverse Helmert 7p (EPSG:1825,
coordinate frame) -> Intl 1924 geodetic -> Transverse Mercator (HK1980 Grid).
Checked against tools/tests/fixtures/golden_hk80.csv (PROJ, both directions) to <= 2 mm.
No pyproj at runtime: pyproj is only needed to regenerate the golden file (make_golden.py)."""
import numpy as np

AS = np.pi / (180.0 * 3600.0)
WGS84 = (6378137.0, 1 / 298.257223563)
INTL = (6378388.0, 1 / 297.0)
T = np.array([-162.619, -276.959, -161.764])
RX, RY, RZ = -0.067753 * AS, 2.243648 * AS, 1.158828 * AS  # coordinate_frame, as PROJ prints it
S = -1.094246e-6
LAT0 = np.radians(22 + 18 / 60 + 43.68 / 3600)
LON0 = np.radians(114 + 10 / 60 + 42.80 / 3600)
FE, FN, K0 = 836694.05, 819069.80, 1.0
# coordinate-frame rotation (small-angle matrix, as PROJ's default helmert)
R = np.array([[1.0, RZ, -RY], [-RZ, 1.0, RX], [RY, -RX, 1.0]])
RINV = np.linalg.inv(R)


def _geo_to_ecef(lon, lat, h, ell):
    a, f = ell; e2 = f * (2 - f)
    n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    return np.stack([(n + h) * np.cos(lat) * np.cos(lon), (n + h) * np.cos(lat) * np.sin(lon), (n * (1 - e2) + h) * np.sin(lat)])


def _ecef_to_geo(xyz, ell):
    a, f = ell; e2 = f * (2 - f)
    x, y, z = xyz
    lon = np.arctan2(y, x); p = np.hypot(x, y)
    lat = np.arctan2(z, p * (1 - e2))
    for _ in range(6):
        n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
        h = p / np.cos(lat) - n
        lat = np.arctan2(z, p * (1 - e2 * n / (n + h)))
    n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    return lon, lat, p / np.cos(lat) - n


def _meridian_arc(lat, ell):
    a, f = ell; e2 = f * (2 - f); e4, e6 = e2 * e2, e2 ** 3
    return a * ((1 - e2 / 4 - 3 * e4 / 64 - 5 * e6 / 256) * lat - (3 * e2 / 8 + 3 * e4 / 32 + 45 * e6 / 1024) * np.sin(2 * lat)
                + (15 * e4 / 256 + 45 * e6 / 1024) * np.sin(4 * lat) - (35 * e6 / 3072) * np.sin(6 * lat))


def _tm_forward(lon, lat, ell=INTL):
    a, f = ell; e2 = f * (2 - f); ep2 = e2 / (1 - e2)
    n = a / np.sqrt(1 - e2 * np.sin(lat) ** 2)
    t = np.tan(lat) ** 2; c = ep2 * np.cos(lat) ** 2; A = (lon - LON0) * np.cos(lat)
    m, m0 = _meridian_arc(lat, ell), _meridian_arc(LAT0, ell)
    x = K0 * n * (A + (1 - t + c) * A ** 3 / 6 + (5 - 18 * t + t * t + 72 * c - 58 * ep2) * A ** 5 / 120)
    y = K0 * (m - m0 + n * np.tan(lat) * (A * A / 2 + (5 - t + 9 * c + 4 * c * c) * A ** 4 / 24 + (61 - 58 * t + t * t + 600 * c - 330 * ep2) * A ** 6 / 720))
    return FE + x, FN + y


def _tm_inverse(E, N, ell=INTL):
    a, f = ell; e2 = f * (2 - f); ep2 = e2 / (1 - e2)
    m = _meridian_arc(LAT0, ell) + (N - FN) / K0
    mu = m / (a * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    e1 = (1 - np.sqrt(1 - e2)) / (1 + np.sqrt(1 - e2))
    p1 = mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * np.sin(2 * mu) + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * np.sin(4 * mu) \
        + (151 * e1 ** 3 / 96) * np.sin(6 * mu) + (1097 * e1 ** 4 / 512) * np.sin(8 * mu)
    n1 = a / np.sqrt(1 - e2 * np.sin(p1) ** 2); r1 = a * (1 - e2) / (1 - e2 * np.sin(p1) ** 2) ** 1.5
    t1 = np.tan(p1) ** 2; c1 = ep2 * np.cos(p1) ** 2; d = (E - FE) / (n1 * K0)
    lat = p1 - (n1 * np.tan(p1) / r1) * (d * d / 2 - (5 + 3 * t1 + 10 * c1 - 4 * c1 * c1 - 9 * ep2) * d ** 4 / 24
                                         + (61 + 90 * t1 + 298 * c1 + 45 * t1 * t1 - 252 * ep2 - 3 * c1 * c1) * d ** 6 / 720)
    lon = LON0 + (d - (1 + 2 * t1 + c1) * d ** 3 / 6 + (5 - 2 * c1 + 28 * t1 - 3 * c1 * c1 + 8 * ep2 + 24 * t1 * t1) * d ** 5 / 120) / np.cos(p1)
    return lon, lat


def lonlat_to_hk80(lon_deg, lat_deg):
    w = _geo_to_ecef(np.radians(lon_deg), np.radians(lat_deg), 0.0, WGS84)
    hk = RINV @ ((w.reshape(3, -1) - T[:, None]) / (1 + S))
    lon, lat, _ = _ecef_to_geo(hk, INTL)
    E, N = _tm_forward(lon, lat)
    return E.reshape(np.shape(lon_deg)), N.reshape(np.shape(lon_deg))


def hk80_to_lonlat(E, N):
    lon, lat = _tm_inverse(np.asarray(E, float), np.asarray(N, float))
    hk = _geo_to_ecef(lon, lat, 0.0, INTL).reshape(3, -1)
    w = (1 + S) * (R @ hk) + T[:, None]
    lo, la, _ = _ecef_to_geo(w, WGS84)
    return np.degrees(lo).reshape(np.shape(E)), np.degrees(la).reshape(np.shape(E))

