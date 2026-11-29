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
R16_METRES_PER_UNIT = 0.04
# The encoder actually in use (sea level at R16_ZERO, Landscape ScaleZ 512 -> 4 cm per unit, actor z 0).
# world.json "frame" already carries the HK-wide 47750 cm / ScaleZ 212 the TB terrain PR switches to;
# that PR changes these constants, manifest.landscape.encoding and ImportLandscape's z in one commit.
R16_Z_SCALE_CM = 512
R16_Z_OFFSET_CM = 0.0


def r16_encoding(z_scale_cm: float) -> dict:
    """manifest.landscape.encoding: what terrain.r16 really uses. Fails if world.json's
    landscape_z_scale_cm disagrees with the encoder constants."""
    cm_per_unit = float(z_scale_cm) / 128.0
    if float(z_scale_cm) != float(R16_Z_SCALE_CM) or abs(cm_per_unit / 100.0 - R16_METRES_PER_UNIT) > 1e-12:
        raise ValueError(
            f"landscape_z_scale_cm {z_scale_cm} does not match the r16 encoder (ScaleZ {R16_Z_SCALE_CM}, {R16_METRES_PER_UNIT} m per unit)"
        )
    return {
        "name": f"sea{R16_ZERO}_scalez{R16_Z_SCALE_CM}",
        "height_mid": R16_ZERO,
        "z_scale_cm": float(z_scale_cm),
        "z_offset_cm": R16_Z_OFFSET_CM,
        "cm_per_height_unit": cm_per_unit,
        "formula": "z_cm = z_offset_cm + (r16 - height_mid) * z_scale_cm / 128",
    }


def decode_r16(raw: np.ndarray) -> np.ndarray:
    return (raw.astype(np.float64) - R16_ZERO) * R16_METRES_PER_UNIT


def quantize_r16(height: np.ndarray) -> np.ndarray:
    """Round heights to what terrain.r16 stores, so samples match the engine."""
    return np.clip(np.round(height / R16_METRES_PER_UNIT), -R16_ZERO, 65535 - R16_ZERO) * R16_METRES_PER_UNIT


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
