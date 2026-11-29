"""Sample the landscape height field the way Unreal triangulates it.

Unreal splits every landscape quad along the diagonal from vertex (x, y) to
(x + 1, y + 1) in landscape space. Landscape +Y points south (row 0 of the
height map is the north edge), so the diagonal runs NW -> SE. Our height grids
are stored with row 0 = south, so in (column i, row j) terms the diagonal joins
(i, j + 1) and (i + 1, j); a cell splits along u + v = 1.
"""

from __future__ import annotations

import numpy as np

R16_ZERO = 32768
# HK-wide fixed landscape height encoding (world.json "frame"; tools/hkframe/frame.py):
#   z_cm = R16_Z_OFFSET_CM + (r16 - R16_ZERO) * R16_Z_SCALE_CM / 128
# 47750 cm / ScaleZ 212 -> 1.65625 cm per unit over -65.2 .. 1020.2 mPD. Every landscape uses the
# same pair so neighbouring landscapes stitch; ImportLandscape puts the actor at z = R16_Z_OFFSET_CM.
R16_Z_SCALE_CM = 212.0
R16_Z_OFFSET_CM = 47750.0
R16_METRES_PER_UNIT = R16_Z_SCALE_CM / 128.0 / 100.0
R16_Z_OFFSET_M = R16_Z_OFFSET_CM / 100.0
ENCODING_NAME = "hk_z47750_scalez212"


def r16_encoding(z_scale_cm: float, z_offset_cm: float) -> dict:
    """manifest.landscape.encoding: what terrain.r16 really uses. Fails if world.json's frame
    (landscape_scale_z, landscape_z_offset_cm) disagrees with the encoder constants."""
    if float(z_scale_cm) != R16_Z_SCALE_CM or float(z_offset_cm) != R16_Z_OFFSET_CM:
        raise ValueError(
            f"landscape ScaleZ {z_scale_cm} / z offset {z_offset_cm} cm do not match the r16 encoder "
            f"(ScaleZ {R16_Z_SCALE_CM}, offset {R16_Z_OFFSET_CM} cm)"
        )
    return {
        "name": ENCODING_NAME,
        "height_mid": R16_ZERO,
        "z_scale_cm": R16_Z_SCALE_CM,
        "z_offset_cm": R16_Z_OFFSET_CM,
        "cm_per_height_unit": R16_Z_SCALE_CM / 128.0,
        "formula": "z_cm = z_offset_cm + (r16 - height_mid) * z_scale_cm / 128",
    }


def height_range_m() -> tuple[float, float]:
    return R16_Z_OFFSET_M - R16_ZERO * R16_METRES_PER_UNIT, R16_Z_OFFSET_M + (65535 - R16_ZERO) * R16_METRES_PER_UNIT


def encode_r16(height_m: np.ndarray) -> np.ndarray:
    """Heights in metres (mPD) to terrain.r16 units, clamped to the encodable range."""
    units = (np.asarray(height_m, dtype=np.float64) - R16_Z_OFFSET_M) / R16_METRES_PER_UNIT + float(R16_ZERO)
    return np.clip(np.rint(units), 0, 65535).astype("<u2")


def decode_r16(raw: np.ndarray, encoding: dict | None = None) -> np.ndarray:
    """terrain.r16 units to metres. With `encoding` (manifest.landscape.encoding) it decodes by the
    manifest's numbers, so a stale manifest decodes the way Unreal would import it."""
    if encoding is None:
        mid, scale, offset = R16_ZERO, R16_Z_SCALE_CM, R16_Z_OFFSET_CM
    else:
        mid, scale, offset = float(encoding["height_mid"]), float(encoding["z_scale_cm"]), float(encoding["z_offset_cm"])
    return (offset + (raw.astype(np.float64) - mid) * scale / 128.0) / 100.0


def quantize_r16(height: np.ndarray) -> np.ndarray:
    """Round heights to what terrain.r16 stores, so samples match the engine."""
    return decode_r16(encode_r16(height))


def sample_ue(height: np.ndarray, min_x: float, min_y: float, sx: float, sy: float, x, y) -> np.ndarray:
    """Height at world (x, y) on Unreal's triangulated landscape surface."""
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    ny, nx = height.shape
    fx = np.clip((x - min_x) / sx, 0.0, nx - 1.000001)
    fy = np.clip((y - min_y) / sy, 0.0, ny - 1.000001)
    i = np.floor(fx).astype(np.int64)
    j = np.floor(fy).astype(np.int64)
    u = fx - i
    v = fy - j
    z00 = height[j, i]
    z10 = height[j, i + 1]
    z01 = height[j + 1, i]
    z11 = height[j + 1, i + 1]
    lower = z00 + u * (z10 - z00) + v * (z01 - z00)
    upper = z11 + (1.0 - u) * (z01 - z11) + (1.0 - v) * (z10 - z11)
    return np.where(u + v <= 1.0, lower, upper)
