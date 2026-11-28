# Large-file rules and LFS budget

This repository was recreated without the generated map data. The old repository, with its 2.59 GiB of LFS history, is the archive. Do not let the size creep back.

## Rules

1. **Generated data is never committed**, in git or LFS: `data/processed/` (tiles, `terrain.r16`, ground texture, land mask, minimap, previews, processed props, logs), `data/raw/`, `UnrealProject/Content/` (except `Content/Python/`), engine build output and `Plugins/VRM4U`. Rebuild with `python tools/run_pipeline.py`.
2. **Seven small runtime files in `data/processed/` stay tracked**: `warp_lut.bin`, `golden_warp.csv`, `manifest.json`, `spawns.json`, `spawn_roads.json`, `landmarks.json`, `road_names.json`. A local pipeline run rewrites them and the output can differ between machines (OSM extract date, library versions). Do not commit those changes unless the commit is about the map data.
3. **LFS is only for hand-made binaries**, listed by explicit path in `.gitattributes`: `data/characters/**/*.vrm`, `data/characters/animations/*.glb`, `data/props/**/*.glb`. Never add an extension rule.
4. **A normal git file is at most 1 MiB** (`road_names.json` may be 4 MiB).

## Budget

| Item | Limit | Now |
|---|---|---|
| LFS files in the tree | 20 | 4 |
| LFS bytes in the tree | 100 MiB | about 20 MiB (VRM 16.0, animations 2.4, props 1.8) |
| One LFS object | 32 MiB | 16 MiB |
| Account LFS storage (GitHub free) | 10 GiB | new repo about 0.02 GiB; the archived old repo still counts 2.59 GiB until it is deleted |
| Account LFS bandwidth per month (free) | 10 GiB | a default clone downloads about 20 MiB |

## Enforcement

`tools/check_repo_size.py` checks all of the above (standard library only).

- **Pre-commit hook:** `cp .githooks/pre-commit .git/hooks/pre-commit` (Git Bash on Windows works). Do not use `core.hooksPath`: it turns off the Git LFS hooks.
- **CI:** `.github/workflows/repo-size.yml` runs the guard on every pull request and push to `main`, and runs `tools/tests/test_check_repo_size.py`. The guard looks at the net diff of a PR, so a file added and then deleted in the same PR is not caught (the branch history still has it). The full `pytest tools/tests` suite is not in CI: it needs the pipeline Python packages and smudged LFS props.
- **By hand:** `python tools/check_repo_size.py --tree` (whole tree plus budget), `--staged`, or `--range origin/main`.
- Before a milestone tag, run `git lfs migrate info --everything` and confirm the totals above.
- Keep cloud agents on `GIT_LFS_SKIP_SMUDGE=1` so they do not use bandwidth.

The rewritten history no longer contains the hk-bake13 tiles. Commit `d1f36cb` still has the message `data: hk-bake13 tiles (v0.1.0 milestone)`, but that commit now holds only the small runtime files. The tiles themselves are in the archived repo's `v0.1.0` (`bfe94c4c`, originally `1160ce32`).
