"""Pre-flight checks. Reads only; never writes or deletes."""

from __future__ import annotations

import ctypes
import shutil
import sys
from pathlib import Path


def free_ram_gb() -> float | None:
    if sys.platform == "win32":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return st.ullAvailPhys / 2**30
        return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 2**20
    except OSError:
        pass
    return None


def _existing_parent(p: Path) -> Path | None:
    for q in [p, *p.parents]:
        if q.exists():
            return q
    return None


def free_disk_gb(p: Path) -> float | None:
    q = _existing_parent(p)
    return shutil.disk_usage(q).free / 2**30 if q else None


def run(cfg) -> list[tuple[str, bool, str]]:
    lim = cfg.data["limits"]
    checks = []
    checks.append(("python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0]))
    for label, path, need in (("raw dir", cfg.raw_dir, lim["min_free_disk_gb_raw"]), ("work dir", cfg.work_dir, lim["min_free_disk_gb_work"])):
        free = free_disk_gb(path)
        checks.append((f"{label} {path} free >= {need} GB", free is not None and free >= need, "drive not found" if free is None else f"{free:.1f} GB free"))
    ram = free_ram_gb()
    checks.append((f"free RAM >= {lim['min_free_ram_gb']} GB", ram is not None and ram >= lim["min_free_ram_gb"], "unknown" if ram is None else f"{ram:.1f} GB"))
    checks.append((f"lock file {cfg.lock_path.relative_to(cfg.root)}", cfg.lock_path.exists(), ""))
    checks.append((f"UE root {cfg.ue_root} (needed only for the later import stage)", cfg.ue_root.exists() or None, ""))
    return checks


def preflight(cfg, need_raw: bool, need_work: bool) -> list[str]:
    """One-line problems that stop fetch/extract/prepare before they touch anything.

    Only a missing drive (e.g. D: not plugged in) is fatal here; low disk space is reported by
    `doctor` and by the OS error itself, so a no-op re-run on a nearly full disk still works.
    """
    problems = []
    for need, label, path, var in ((need_raw, "raw_dir", cfg.raw_dir, "HK_RAW_DIR"), (need_work, "work_dir", cfg.work_dir, "HK_WORK_DIR")):
        if not need:
            continue
        anchor = Path(path.anchor) if path.anchor else None
        if (anchor is not None and not anchor.exists()) or _existing_parent(path) is None:
            problems.append(
                f"{label} {path}: drive {path.anchor or path} not found; plug it in, or set {var} / hkmap.local.toml"
            )
    return problems
