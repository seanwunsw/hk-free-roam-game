#!/usr/bin/env python3
"""Keep generated data and large files out of git and Git LFS.

Standard library only. Three modes:

  python tools/check_repo_size.py --staged          # pre-commit hook: files in the index
  python tools/check_repo_size.py --range BASE      # CI: files changed in BASE...HEAD
  python tools/check_repo_size.py --tree [REV]      # whole tree of REV (default HEAD) + LFS budget

Rules (docs/LFS_BUDGET.md explains why):
  1. Generated or machine-local paths are never committed: data/raw/, data/processed/ (except the
     files in PROCESSED_ALLOW, now none), data/open3dhk/ (LandsD 3D data), UnrealProject/Content/
     (except Content/Python/), Binaries, Intermediate, Saved, DerivedDataCache, Plugins/VRM4U.
  2. A file that is not an LFS pointer may not exceed 1 MiB, except the paths in SIZE_ALLOW.
  3. LFS pointers are only allowed at the hand-made paths in LFS_PATHS (see .gitattributes).
  4. LFS budget for the whole tree: at most 20 files, 100 MiB in total, 32 MiB per file.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys

MIB = 1024 * 1024

# Generated files under data/processed/ that may be tracked. Empty since the 1:1 HK1980 frame
# replaced the warp LUT: the frame golden lives in tools/tests/fixtures/.
PROCESSED_ALLOW: frozenset[str] = frozenset()
BLOCKED_PREFIXES = (
    "data/raw/",
    "data/processed/",
    "data/open3dhk/",
    "UnrealProject/Content/",
    "UnrealProject/Binaries/",
    "UnrealProject/Intermediate/",
    "UnrealProject/Saved/",
    "UnrealProject/DerivedDataCache/",
    "UnrealProject/Plugins/VRM4U/",
)
BLOCKED_ALLOW_PREFIXES = ("UnrealProject/Content/Python/",)
SIZE_LIMIT = 1 * MIB
SIZE_ALLOW: dict[str, int] = {}
LFS_PATHS = (
    "data/characters/*.vrm",
    "data/characters/*/*.vrm",
    "data/characters/animations/*.glb",
    "data/props/*.glb",
    "data/props/*/*.glb",
)
LFS_MAX_FILES = 20
LFS_MAX_TOTAL = 100 * MIB
LFS_MAX_FILE = 32 * MIB
POINTER_RE = re.compile(rb"\Aversion https://git-lfs\.github\.com/spec/v1\noid sha256:[0-9a-f]{64}\nsize (\d+)\n")


class GitError(RuntimeError):
    pass


def git(*args: str) -> bytes:
    r = subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode:
        msg = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError(f"git {' '.join(args[:2])} failed: {msg[0] if msg else f'exit {r.returncode}'}")
    return r.stdout


def entries_staged() -> list[tuple[str, str]]:
    out = git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").decode("utf-8", "surrogateescape")
    return [(p, ":" + p) for p in out.split("\0") if p]


def entries_range(base: str) -> list[tuple[str, str]]:
    out = git("diff", "--name-only", "--diff-filter=ACMR", "-z", f"{base}...HEAD").decode("utf-8", "surrogateescape")
    return [(p, "HEAD:" + p) for p in out.split("\0") if p]


def entries_tree(rev: str) -> list[tuple[str, str]]:
    out = git("ls-tree", "-r", "--name-only", "-z", rev).decode("utf-8", "surrogateescape")
    return [(p, f"{rev}:{p}") for p in out.split("\0") if p]


def blob(spec: str) -> tuple[int, bytes]:
    size = int(git("cat-file", "-s", spec))
    head = git("cat-file", "blob", spec)[:300] if size <= 300 else b""
    return size, head


def lfs_allowed(path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, pat) for pat in LFS_PATHS)


def check(entries: list[tuple[str, str]], budget: bool) -> list[str]:
    errors: list[str] = []
    lfs_files = 0
    lfs_total = 0
    for path, spec in entries:
        if path.startswith(BLOCKED_PREFIXES) and not path.startswith(BLOCKED_ALLOW_PREFIXES) and path not in PROCESSED_ALLOW:
            errors.append(f"{path}: generated or machine-local path, never commit it (rebuild with tools/run_pipeline.py)")
            continue
        size, head = blob(spec)
        m = POINTER_RE.match(head)
        if m:
            psize = int(m.group(1))
            lfs_files += 1
            lfs_total += psize
            if not lfs_allowed(path):
                errors.append(f"{path}: LFS pointer outside the allow-listed hand-made paths (tools/check_repo_size.py LFS_PATHS)")
            if psize > LFS_MAX_FILE:
                errors.append(f"{path}: LFS object {psize / MIB:.1f} MiB is over the {LFS_MAX_FILE // MIB} MiB per-file limit")
        elif size > SIZE_ALLOW.get(path, SIZE_LIMIT):
            limit = SIZE_ALLOW.get(path, SIZE_LIMIT)
            errors.append(f"{path}: {size / MIB:.2f} MiB is over the {limit / MIB:.0f} MiB limit for a normal git file (is Git LFS installed?)")
    if budget:
        if lfs_files > LFS_MAX_FILES:
            errors.append(f"LFS budget: {lfs_files} files, limit {LFS_MAX_FILES}")
        if lfs_total > LFS_MAX_TOTAL:
            errors.append(f"LFS budget: {lfs_total / MIB:.1f} MiB in total, limit {LFS_MAX_TOTAL // MIB} MiB")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--staged", action="store_true")
    g.add_argument("--range", metavar="BASE")
    g.add_argument("--tree", nargs="?", const="HEAD", metavar="REV")
    args = ap.parse_args(argv)
    try:
        if args.staged:
            errors = check(entries_staged(), budget=False)
        elif args.range:
            errors = check(entries_range(args.range), budget=False) + check(entries_tree("HEAD"), budget=True)
        else:
            errors = check(entries_tree(args.tree), budget=True)
    except GitError as e:
        print(f"check_repo_size: {e}", file=sys.stderr)
        return 2
    for e in errors:
        print("check_repo_size:", e, file=sys.stderr)
    if errors:
        print("check_repo_size: FAILED. See docs/LFS_BUDGET.md.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
