"""The large-file / generated-data guard."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import check_repo_size as guard  # noqa: E402

POINTER = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize %d\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(tmp_path: Path, files: dict[str, bytes | str]) -> Path:
    _git(tmp_path, "init", "-q")
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
    _git(tmp_path, "add", "-A")
    return tmp_path


def _run(repo: Path, monkeypatch, mode: list[str]) -> list[str]:
    monkeypatch.chdir(repo)
    if mode == ["--staged"]:
        return guard.check(guard.entries_staged(), budget=False)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
    return guard.check(guard.entries_tree("HEAD"), budget=True)


def test_small_files_and_hand_made_lfs_pass(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"tools/a.py": "x = 1\n", "data/characters/player.vrm": POINTER % (17 * 1024 * 1024), "tools/tests/fixtures/golden.csv": b"0" * 1000})
    assert _run(repo, monkeypatch, ["--staged"]) == []


def test_old_warp_lut_is_now_blocked(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"data/processed/warp_lut.bin": b"\0" * 1000})
    errors = _run(repo, monkeypatch, ["--staged"])
    assert len(errors) == 1 and "generated or machine-local" in errors[0]


def test_generated_tiles_are_blocked_even_when_small(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"data/processed/tiles/Central_0/ground.glb": b"x", "data/raw/a.pbf": b"x", "UnrealProject/Content/HK/a.uasset": b"x"})
    errors = _run(repo, monkeypatch, ["--staged"])
    assert len(errors) == 3 and all("generated or machine-local" in e for e in errors)


def test_unreal_python_scripts_are_not_blocked(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"UnrealProject/Content/Python/bake_hk_world.py": "pass\n"})
    assert _run(repo, monkeypatch, ["--staged"]) == []


def test_large_normal_file_is_blocked(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"docs/big.bin": b"\0" * (2 * 1024 * 1024)})
    errors = _run(repo, monkeypatch, ["--staged"])
    assert len(errors) == 1 and errors[0].startswith("docs/big.bin")


def test_untracked_runtime_json_is_blocked(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"data/processed/road_names.json": b"{}", "data/processed/spawns.json": b"{}"})
    errors = _run(repo, monkeypatch, ["--staged"])
    assert len(errors) == 2 and all("generated or machine-local" in e for e in errors)


def test_lfs_pointer_outside_allow_list_is_blocked(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"docs/render.png": POINTER % 5000})
    errors = _run(repo, monkeypatch, ["--staged"])
    assert len(errors) == 1 and "outside the allow-listed" in errors[0]


def test_lfs_budget_counts_files_and_bytes(tmp_path, monkeypatch):
    many = {f"data/props/p{i}/p{i}.glb": POINTER % 1000 for i in range(guard.LFS_MAX_FILES + 1)}
    errors = _run(_repo(tmp_path, many), monkeypatch, ["--tree"])
    assert any("LFS budget: 21 files" in e for e in errors)


def test_lfs_budget_total_and_per_file_limits(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {f"data/characters/m{i}.vrm": POINTER % (40 * 1024 * 1024) for i in range(3)})
    errors = _run(repo, monkeypatch, ["--tree"])
    assert sum("per-file limit" in e for e in errors) == 3
    assert any("in total" in e for e in errors)


def _gitattributes_lfs_patterns() -> list[str]:
    pats = []
    for line in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines():
        raw = line.split("#", 1)[0].strip()
        if not raw:
            continue
        parts = raw.split()
        if "filter=lfs" in parts:
            pats.append(parts[0])
    return pats


def test_lfs_paths_cover_every_gitattributes_lfs_pattern():
    # .gitattributes and LFS_PATHS are two copies of the same rule. Keep a
    # concrete path list here so a new LFS pattern without a matching LFS_PATHS
    # entry fails this test.
    pats = _gitattributes_lfs_patterns()
    samples = {
        "data/characters/**/*.vrm": [
            "data/characters/player.vrm",
            "data/characters/placeholder/x.vrm",
            "data/characters/a/b/c.vrm",
        ],
        "data/characters/animations/*.glb": [
            "data/characters/animations/UAL1_HK.glb",
        ],
        "data/props/**/*.glb": [
            "data/props/x.glb",
            "data/props/hk_traffic_light/hong_kong_traffic_light.glb",
        ],
    }
    assert pats == list(samples), f".gitattributes LFS patterns {pats} != {list(samples)}"
    for pat, paths in samples.items():
        for path in paths:
            assert guard.lfs_allowed(path), (pat, path)
    for path in (
        "docs/render.png",
        "data/processed/tiles/a.glb",
        "data/processed/props/hk_traffic_light.glb",
        "UnrealProject/Content/foo.uasset",
    ):
        assert not guard.lfs_allowed(path), path


def test_open3dhk_data_is_blocked_but_its_lock_and_regions_pass(tmp_path, monkeypatch):
    repo = _repo(
        tmp_path,
        {
            "data/open3dhk/GLTF/6-SW-6B.zip": b"PK",
            "data/open3dhk/extract/6-SW-6B/BUILDING/B1/B1.gltf": "{}",
            "data/manifest/open3dhk.lock.json": "{}\n",
            "data/manifest/regions/tuenmun-pilot.json": "{}\n",
        },
    )
    errors = _run(repo, monkeypatch, ["--staged"])
    assert len(errors) == 2 and all(e.startswith("data/open3dhk/") for e in errors)


def test_unknown_revision_is_a_one_line_error_not_a_traceback(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path, {"a.txt": "x"})
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
    monkeypatch.chdir(repo)
    assert guard.main(["--range", "no-such-rev"]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "no-such-rev" in err and "Traceback" not in err
