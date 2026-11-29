"""hkmap command line. Run from the repo root: `tools\\hkmap.bat <command>` or `python -m tools.hkmap <command>`.

  doctor                        check Python, free disk on the raw/work drives, free RAM, lock file
  fetch    [--region R|--sheet S ...] [--dry-run] [--pin]
                                download the sheets (resumable, SHA-256 checked) to <raw_dir>/open3dhk
  extract  [--region R|--sheet S ...]   unzip the configured classes to <work_dir>/open3dhk/extract/<sheet>
  prepare  [--region R|--sheet S ...] [--debug-missing]
                                rebase to the game origin, filter classes -> <work_dir>/open3dhk/prepared
  build    [--region R|--sheet S ...]   fetch + extract + prepare
  status   [--region R|--sheet S ...]   what is done, from files and stamps (no network)
  clean    --stage extract|prepared --sheet S --yes
                                the only command that deletes, and only hkmap-owned work dirs (never the zips)

fetch, extract, prepare, build and clean take a single-instance lock (<work_dir>/open3dhk/hkmap.lock)
and stop at once if the raw or work drive is missing.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import zipfile
from pathlib import Path

from . import config as config_mod
from . import doctor, stamps
from .extract import OWNED, ExtractError, safe_extract
from .fetch import FetchError, Net, download, head, is_verified, load_lock, save_lock, url_for
from .fsutil import Busy, InstanceLock
from .prepare import PrepareError, load_known_issues, prepare_sheet

HERE = Path(__file__).resolve().parent
MAGENTA = "ff00ff"


def _sheets(cfg, a) -> list[str]:
    sheets = list(a.sheet or [])
    if a.region or not sheets:
        sheets += cfg.region_sheets(a.region or cfg.o3["default_region"])
    seen: dict[str, None] = {}
    for s in sheets:
        seen.setdefault(s, None)
    return list(seen)


def _key(fmt: str, sheet: str) -> str:
    return f"{fmt}/{sheet}"


def cmd_doctor(cfg, a, log) -> int:
    bad = 0
    for label, ok, detail in doctor.run(cfg):
        # ok is True, False, or None for a warning that does not fail the run
        log(f"{'ok  ' if ok else 'warn' if ok is None else 'FAIL'}  {label}  {detail}")
        bad += ok is False
    return 1 if bad else 0


def cmd_fetch(cfg, a, log) -> int:
    o3 = cfg.o3
    fmt = o3["format"]
    lock = load_lock(cfg.lock_path)
    net = Net.from_config(o3)
    errors = 0
    if a.dry_run or a.pin:
        total = 0
        for s in _sheets(cfg, a):
            try:
                h = head(url_for(o3["url_template"], fmt, s, o3["key"]), net, log, f"{s}.zip")
            except FetchError as e:
                log(f"ERROR {e}")
                errors += 1
                continue
            total += h["bytes"]
            old = lock["sheets"].get(_key(fmt, s), {})
            drift = old and (old.get("bytes") != h["bytes"] or old.get("etag") != h["etag"])
            log(f"{_key(fmt, s)}\t{h['bytes'] / 1e6:9.1f} MB\t{h['etag']}{'  CHANGED vs lock' if drift else ''}")
            errors += bool(drift)
            if a.pin and not old:
                lock["sheets"][_key(fmt, s)] = {**h, "sha256": None}
        log(f"total\t{total / 1e9:.2f} GB")
        if a.pin:
            save_lock(cfg.lock_path, lock)
        return 1 if errors else 0
    for s in _sheets(cfg, a):
        k = _key(fmt, s)
        try:
            entry = download(url_for(o3["url_template"], fmt, s, o3["key"]), cfg.zip_path(s), lock["sheets"].get(k, {}), net=net, log=log)
        except FetchError as e:
            log(f"ERROR {e}")
            errors += 1
            continue
        lock["sheets"][k] = entry
        save_lock(cfg.lock_path, lock)
    return 1 if errors else 0


def _extract_params(cfg, sheet: str) -> dict:
    entry = load_lock(cfg.lock_path)["sheets"].get(_key(cfg.o3["format"], sheet), {})
    return {"zip_sha256": entry.get("sha256"), "classes": list(cfg.o3["classes"])}


def cmd_extract(cfg, a, log) -> int:
    errors = 0
    lock = load_lock(cfg.lock_path)
    for s in _sheets(cfg, a):
        out = cfg.stage_dir("extract") / s
        params = _extract_params(cfg, s)
        stamp = cfg.stamp_path("extract", s)
        if out.exists() and stamps.matches(stamp, params):
            log(f"skip  extract {s}")
            continue
        if out.exists():
            log(f"ERROR {out} exists but its stamp does not match; run `hkmap clean --stage extract --sheet {s} --yes`")
            errors += 1
            continue
        zp = cfg.zip_path(s)
        try:
            ok = is_verified(zp, lock["sheets"].get(_key(cfg.o3["format"], s), {}))
        except FetchError as e:
            log(f"ERROR {e}")
            errors += 1
            continue
        if not ok:
            log(f"ERROR {zp} missing or not verified against the lock; run `hkmap fetch --sheet {s}`")
            errors += 1
            continue
        try:
            n = safe_extract(zp, out, cfg.o3["classes"])
        except (ExtractError, zipfile.BadZipFile, OSError) as e:
            log(f"ERROR extract {s}: {e}")
            errors += 1
            continue
        stamps.write(stamp, params, {"members": n})
        log(f"ok    extract {s} ({n} members)")
    return 1 if errors else 0


def cmd_prepare(cfg, a, log) -> int:
    errors = 0
    e0, n0 = cfg.origin
    classes = list(cfg.o3["classes"])
    rgb = MAGENTA if getattr(a, "debug_missing", False) else cfg.missing_rgb
    known = load_known_issues(cfg.known_issues_path)
    code = stamps.code_hash(HERE / "prepare.py", HERE / "extract.py")
    for s in _sheets(cfg, a):
        src = cfg.stage_dir("extract") / s
        out = cfg.stage_dir("prepared") / s
        extract_stamp = stamps.read(cfg.stamp_path("extract", s))
        if not src.exists() or not extract_stamp:
            log(f"ERROR {s} is not extracted; run `hkmap extract --sheet {s}`")
            errors += 1
            continue
        params = {
            "origin": [e0, n0],
            "classes": classes,
            "extract": extract_stamp.get("params"),
            "code": code,
            "missing_rgb": rgb,
            "known_missing": sorted([o, u] for sh, o, u in known if sh == s),
        }
        stamp = cfg.stamp_path("prepared", s)
        if out.exists() and stamps.matches(stamp, params):
            log(f"skip  prepare {s}")
            continue
        if out.exists():
            log(f"ERROR {out} was prepared with other settings; run `hkmap clean --stage prepared --sheet {s} --yes`")
            errors += 1
            continue
        try:
            summary = prepare_sheet(src, out, e0, n0, classes, known, rgb)
        except (PrepareError, OSError, ValueError) as e:
            log(f"ERROR prepare {s}: {e}")
            errors += 1
            continue
        stamps.write(stamp, params, {"summary": summary})
        log(
            f"ok    prepare {s}: {summary['objects']} objects, {summary['triangles']} tris, "
            f"URI fixes {summary['uri_case_fixed']} case + {summary['uri_ext_fixed']} extension, "
            f"missing images: {summary['missing_images']} ({summary['missing_images_known']} known)"
        )
        if summary["files_copied_not_linked"]:
            log(f"warn  {summary['files_copied_not_linked']} files were copied, not hard-linked (filesystem without hard links?)")
    return 1 if errors else 0


def cmd_build(cfg, a, log) -> int:
    for step in (cmd_fetch, cmd_extract, cmd_prepare):
        rc = step(cfg, a, log)
        if rc:
            return rc
    return 0


def cmd_status(cfg, a, log) -> int:
    lock = load_lock(cfg.lock_path)
    for s in _sheets(cfg, a):
        e = lock["sheets"].get(_key(cfg.o3["format"], s), {})
        zp = cfg.zip_path(s)
        z = "zip ok" if zp.exists() and zp.stat().st_size == e.get("bytes") else ("partial" if zp.with_name(zp.name + ".part").exists() else "no zip")
        ex = "extracted" if stamps.read(cfg.stamp_path("extract", s)) else "-"
        ps = stamps.read(cfg.stamp_path("prepared", s))
        pr = "-"
        if ps:
            sm = ps.get("summary", {})
            pr = f"prepared, missing images {sm.get('missing_images', '?')} ({sm.get('missing_images_known', '?')} known)"
        size = f"{e['bytes'] / 1e6:.0f} MB" if e.get("bytes") else "not pinned"
        log(f"{s}\t{size}\t{z}\t{ex}\t{pr}")
    return 0


def cmd_clean(cfg, a, log) -> int:
    if not a.yes:
        log("clean deletes files; add --yes to confirm")
        return 2
    if not a.sheet or len(a.sheet) != 1:
        log("clean takes exactly one --sheet")
        return 2
    s = a.sheet[0]
    target = cfg.stage_dir(a.stage) / s
    if target.exists():
        if not (target / OWNED).exists():
            log(f"ERROR {target} has no {OWNED} marker; not deleting")
            return 1
        shutil.rmtree(target)
        log(f"removed {target}")
    cfg.stamp_path(a.stage, s).unlink(missing_ok=True)
    return 0


COMMANDS = {
    "doctor": cmd_doctor,
    "fetch": cmd_fetch,
    "extract": cmd_extract,
    "prepare": cmd_prepare,
    "build": cmd_build,
    "status": cmd_status,
    "clean": cmd_clean,
}


# command -> (needs raw drive, needs work drive). The lock lives on the work drive.
MUTATING = {
    "fetch": (True, True),
    "extract": (True, True),
    "prepare": (False, True),
    "build": (True, True),
    "clean": (False, True),
}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hkmap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("--region")
    ap.add_argument("--sheet", action="append")
    ap.add_argument("--dry-run", action="store_true", help="fetch: HEAD only, report sizes and ETag drift")
    ap.add_argument("--pin", action="store_true", help="fetch: add unpinned sheets to the lock from HEAD")
    ap.add_argument("--stage", choices=("extract", "prepared"))
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--debug-missing", action="store_true", help="prepare: magenta placeholders for missing images")
    return ap


def main(argv=None, cfg=None, log=None) -> int:
    a = parser().parse_args(argv)
    cfg = cfg or config_mod.load()
    log = log or (lambda m: print(m, flush=True))
    if a.command == "clean" and not a.stage:
        log("clean needs --stage")
        return 2
    if a.command not in MUTATING:
        return COMMANDS[a.command](cfg, a, log)
    need_raw, need_work = MUTATING[a.command]
    problems = doctor.preflight(cfg, need_raw, need_work)
    for p in problems:
        log(f"ERROR {p}")
    if problems:
        return 2
    try:
        with InstanceLock(cfg.work_dir / "open3dhk" / "hkmap.lock"):
            return COMMANDS[a.command](cfg, a, log)
    except Busy as e:
        log(f"ERROR {e}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
