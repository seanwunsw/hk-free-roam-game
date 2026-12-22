# AGENTS.md

This repository is a fixed-layout Hong Kong free-roam prototype for Unreal Engine. The engine version is the `EngineAssociation` field in `UnrealProject/HKFreeRoam.uproject`. Do not hardcode that version anywhere else.

## Layout

- `tools/` — Python pipeline. `python tools/run_pipeline.py` from the repo root rebuilds `data/processed`. It needs the prepared Open3Dhk sheets from `tools\hkmap.bat build` (TB terrain).
- `tools/hkmap/` — 1:1 Open3Dhk map data: `tools\hkmap.bat doctor|fetch|extract|prepare|build|status|clean` downloads the LandsD sheets to `D:\HKData\raw` and prepares them in `E:\HKWork`. Pinned by `data/manifest/open3dhk.lock.json`; the data never enters git or LFS. See `data/README.md` and `data/ATTRIBUTION.md`; tests: `tools/tests/test_hkmap.py`.
- `data/config/world.json` — the only map config: `frame` (1:1 HK1980 origin, region, fixed landscape Z constants), landscape, places.
- `data/processed/` — pipeline output, mostly generated and gitignored (heightmap, glTF tiles, minimap, previews). Nothing in it is tracked. `manifest.json`, `spawns.json`, `spawn_roads.json`, `landmarks.json` and `road_names.json` are generated locally with the tiles. Run `python tools/run_pipeline.py` before baking on a fresh clone.
- `data/raw/` — downloaded OSM and SRTM. Gitignored. URLs are in `data/README.md`.
- `shared/hk_frame.h` — header-only HK1980 <-> WGS84 closed form (TM + Helmert EPSG:1825), doubles. Twin of `tools/hkframe/hk80.py`; both are checked against `tools/tests/fixtures/golden_hk80.csv` to 2 mm.
- `UnrealProject/` — runtime gameplay and the editor bake commandlet. Runtime code must not generate the map.

## Rules that are easy to break

- The map is baked once. Cars, helicopters, helipads, roads and buildings are placed actors. Do not spawn the city at runtime.
- The map is 1:1: game metres = HK1980 Grid (EPSG:2326) minus `frame.origin_e/origin_n`. Subtract the origin in double before any float32 (HK1980 values are ~8e5 m; a float32 step there is 6.25 cm). There is no scale field and no warp.
- Tunnels are open cuts clamped above the water plane. Do not pretend they are bored tunnels.
- Building meshes are one glTF primitive per building. Collision is one convex hull per primitive (not an AABB, which covered streets), set after the final static-mesh build.
- Game data (manifest, spawns, landmarks, frame) is metres, +X east, +Y north. glTF is Y-up metres (X east, Y up, Z north). Unreal is left-handed centimetres: X east, Y **south**, Z up, so `ue = (east, -north, up) * 100`. Convert only through `HKAxes.h` (C++) or `game_m_to_unreal_cm` (Python); mapping north straight onto +Y mirrors the city. Fix winding per triangle; a global flip is wrong.
- Chaos labels `SpringRate` N/m but scales it by 100 internally, so the field holds N/m ÷ 100 (Chaos default is 250; our previous value was 600, and 45000 before that). Per-class values come from ride frequency: `SpringRate = (2π·RideHz)²·corner_kg / 100` in `HKHandling::WriteWheelDefaults`; keep `MaxRaise` at least the static sag plus 4 cm.
- Driving is data-driven: `data/config/vehicles.json` holds the three classes (FR, FF, AWD), the car-id → class map and every target range. `shared/hk_drive_assist.h` is the arcade assist on top of Chaos, shared by `AHKCar` and the offline model in `tools/drive_model` (a sanity check only; `HK.DriveTest` in UE is the real test). Change tuning in the JSON, not in C++, and run `python -m tools.drive_model.run` plus `tools/tests/test_drive_model.py`. Per-class wheel values live on the `UHKWheelFront_*`/`UHKWheelRear_*` CDOs. The two lot cars beside `TuenMun_0` are off by default; `HK.CarLot 1` (set before the anchor car loads, e.g. via -ExecCmds) enables them. See `docs/DRIVING_PLAN.md`.
- Landscape `Import` keys both height and layer maps with the same non-empty `FGuid`. Subsection size is 63 quads and there is 1 section per component. Do not assign `bCanHaveLayersContent`: the UE 5.7 `ALandscapeProxy` API no longer has that member, and edit layers are always present.
- Committed `DefaultEngine.ini` points at the engine template map so the editor opens before the bake. The bake rewrites the startup map to `/Game/Maps/HKWorld`.
- Do not `ConstructorHelpers`-load `/Game/HK/Vehicles/SK_HKCar`. The baker assigns it; `BeginPlay` has a `LoadObject` fallback. `AHKCar`'s Chaos movement component has `bAutoRegister` off: registering it reads the wheel bones, so `RegisterVehicleMovement()` registers it only once the mesh has its asset. Never set the mesh through the class default object. Drive or read the running vehicle only through `LiveMovement()` (null until registered).
- Parked helicopters disable gravity. Parked cars hold the handbrake. Neither should be simulated in a constructor.
- `data/raw` stays untracked and generated `data/processed` output is never committed, in git or LFS. Git LFS covers only hand-made binaries by explicit path (`data/characters/**/*.vrm`, `data/characters/animations/*.glb`, `data/props/**/*.glb`; see `.gitattributes`). `docs/characters/player-concept.jpg` is a small normal file. `tools/check_repo_size.py` enforces this; install the hook with `cp .githooks/pre-commit .git/hooks/pre-commit`. Budget: `docs/LFS_BUDGET.md`.
- The player is data-driven: `data/config/player.json` picks the model; `HKBakePlayer::Bake` writes `/Game/HK/Player/DA_PlayerAvatar`; the character loads it in `BeginPlay` and falls back to the cube. Do not hard-code a model path in C++ and do not commit `.uasset` files for it.
- No AnimBP. Locomotion is `UHKPlayerAnimInstance` and its proxy. Add a state by adding a clip to `player.json`, `UHKPlayerAvatar` and `BuildLayers`.
- Ground offsets come from the capsule (`AHKFreeRoamCharacter::GetGroundLift`). Do not reintroduce fixed 110/130 cm lifts.
- The placeholder model is isolated: its name may appear only in `data/config/player.json` (`placeholder_model`), `data/characters/placeholder/`, the marked block in `data/characters/CREDITS.md`, `data/characters/README.md` and `tools/characters/remove_placeholder.py`. `tools/tests/test_characters.py` enforces this. Elsewhere say "placeholder".
- VRM4U is an optional, gitignored project plugin fetched by `tools/get_vrm4u.ps1` (pinned tag and SHA-256). Code that needs it goes under `#if HK_WITH_VRM4U`.
- The VRM4U zip is per engine minor version (`VRM4U_<major>_<minor>_<date>.zip`). When `EngineAssociation` changes, switch `get_vrm4u.py` and `get_vrm4u.ps1` together and pin the hash from a real download (it must equal the GitHub release `digest`). `tools/tests/test_engine.py` checks the asset against `EngineAssociation` and the two scripts against each other.
- Building needs Visual Studio 2022 17.14+ or Visual Studio 2026, MSVC 14.38+ and Windows SDK 10.0.22621.0+ (UE 5.8 platform SDK table). Target.cs files use `BuildSettingsVersion.Latest` and `EngineIncludeOrderVersion.Latest`; keep them that way so a launcher engine never needs a unique build environment.
- `r.Substrate=False` in `DefaultEngine.ini` is deliberate. Every baked material is built in C++ on the legacy pins. Do not switch Substrate on in this branch; Substrate conversion of an asset is one-way.
- Clip retargeting uses UE 5.8 `UIKRetargetBatchOperation::RunBatchRetarget(FIKRetargetBatchOperationInputs)`. A missing or changed engine function in the player bake is an `Error` and makes `HKBakePlayer::Bake` return `Failed`, which stops `BakeWorld`. Do not downgrade these to warnings: a silent failure ships a chibi with no animations. Missing user data (no model, no clips file, no template match) stays a warning.
- Do not hard-code IK chain names in the bake except the Leg/Foot alignment. UE 5.8 biped templates split `LeftLeg`/`RightLeg` (thigh to ankle) from new `LeftFoot`/`RightFoot` (ball/toe); `AlignFootChains` folds Foot into Leg only when one rig has it and the other does not.

## What this environment cannot verify

There is no Unreal Editor or MSVC here. Do not claim the project was compiled or played. Say so in `docs/STATUS.md`. Python tests and the pipeline can be run:

```bash
python -m pytest tools/tests -q
python tools/run_pipeline.py
g++ -std=c++20 -O2 -Wall -Wextra -I shared -o /tmp/test_hk_frame tools/tests/test_hk_frame.cpp
/tmp/test_hk_frame tools/tests/fixtures/golden_hk80.csv
```
