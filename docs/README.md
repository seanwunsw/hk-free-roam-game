# 點樣開、build、烘焙、玩

引擎版本淨係睇 `UnrealProject/HKFreeRoam.uproject` 嘅 `EngineAssociation`。而家寫住 **5.8**，安裝要同呢個欄位一樣。

## 環境

- Unreal Engine，版本 = `EngineAssociation`
- Visual Studio 2022 **17.14 或以上**，或者 Visual Studio 2026；「Game development with C++」（MSVC 最低 14.38、Windows SDK 最低 10.0.22621.0）
- Git LFS

`data/processed` 嘅高度圖、道路同建築物 glTF 同小地圖係生成嘅，唔入 git；`data/raw` 都唔入 git。烘焙之前要先喺本機跑 `python tools/run_pipeline.py`（睇 `data/README.md`）。`data/processed` 入面冇嘢入 git。`manifest.json`、`spawns.json`、`spawn_roads.json`、`landmarks.json`、`road_names.json` 同 tiles 一齊喺本機生成。

## 步驟

1. 用 Git LFS clone 呢個 repo，再喺本機跑 `python tools/run_pipeline.py` 生成 `data/processed`。
   - 攞 VRM4U：跑 `powershell -ExecutionPolicy Bypass -File tools\get_vrm4u.ps1`，或者 editor 閂咗之後由舊 working copy 抄 `UnrealProject\Plugins\VRM4U`（`robocopy ... /E /XD Intermediate`）。佢 gitignored，clone 唔會有；冇咗角色會 T-pose（`ABP_Post_player` 運行時要用）。要喺第 3 步 build 之前做，`HK_WITH_VRM4U` 先會開。
   - 烘焙出嚟嘅 `Content\Maps\HKWorld*`、`Content\HK`、`Content\__ExternalActors__` 都唔入 git：跟第 4 步**重新烘焙**。唔好由舊 working copy 抄 1:1 之前（warp 版）嘅 Content。
2. 右鍵 `UnrealProject/HKFreeRoam.uproject` → Generate Visual Studio project files。
3. 打開 solution，**Development Editor**，build **HKFreeRoamEditor**。
4. 烘焙一次。把 `<UE>` 換成你安裝 `EngineAssociation` 嗰個引擎目錄：

```bat
"<UE>\Engine\Binaries\Win64\UnrealEditor-Cmd.exe" UnrealProject\HKFreeRoam.uproject -run=HKBakeWorld -unattended -AllowCommandletRendering -nosplash
```

5. 烘焙會建立 `/Game/Maps/HKWorld`，並把 `DefaultEngine.ini` 嘅 `GameDefaultMap` 同 `EditorStartupMap` 改去呢張圖。之前嗰兩行指向引擎模板，係為咗地圖未存在時編輯器都開到。
6. 打開專案，Play。玩家由中環附近開始。

玩家角色（模型、物料、動畫）同世界一齊烘焙。淨係換角色就喺第 4 步個命令加 `-PlayerOnly`。換 VRoid 模型、刪暫代角色：[data/characters/README.md](../data/characters/README.md)；正式角色設計同 VRoid 步驟：[characters/VROID.md](characters/VROID.md)。

另一個入口係 `UnrealProject/Content/Python/bake_hk_world.py`，佢呼叫 `unreal.HKBakeLibrary.bake_world()`，同 commandlet 係同一段 C++。

烘焙要為大約 2461 個 tile 建 Nanite mesh，喺 RTX 3060 上可能要幾十分鐘到幾個鐘。

## 玩法

步行：WASD、Shift 跑、Space 跳、滑鼠望。冇烘到角色模型時玩家係一個方塊，log 有 `Player: no baked avatar`。水面冇碰撞；角色低過海平面會游（bake 咗一個 bWaterVolume 嘅 physics volume，由 CharacterMovement 處理入水出水）。

F：450 cm 內最近嘅車，或者 700 cm 內最近嘅直升機。再按 F 喺載具右邊落車。鏡頭大約 0.6 秒 blend。

車係 Chaos 四驅，自動波，慢速踩煞會倒車，Space 係手煞。無人揸嘅車會拉手煞。

直升機：滑鼠週期變距、A D 偏航、E Q 總距、H 懸停輔助（預設開）。停喺停機坪時關掉重力，所以唔會自己跌落海。飛緊先至有推力同力矩。

M 開大地圖，北向上，撳地圖會傳送。Ctrl+1 到 Ctrl+0 去中環、灣仔、銅鑼灣、尖沙咀、油麻地、旺角、啟德、沙田、屯門、大嶼山。其他地方用控制台 `HK.Go <id>`。

F9 切換低／中畫質。中係引擎 scalability High：Nanite、software Lumen（Global Distance Field）、virtual shadow，並強制 `r.Lumen.HardwareRayTracing 0`。低係引擎 Low，唔會關 Nanite。詳見 [PERFORMANCE.md](PERFORMANCE.md)。

## 座標工具

```bat
python tools/hkframe/convert.py --lat 22.396457 --lon 113.977785
python tools/hkframe/convert.py --x-cm 0 --y-cm 0    # Unreal 厘米，北係 -Y
```

遊戲內 `HK.ToGame <lat> <lon>` 傳送，`HK.ToLatLon` 印出玩家經緯度。兩邊都用 `data/processed/manifest.json` 嘅 `frame` 原點同 `shared/hk_frame.h`。

## 重造中間檔

```bat
python -m venv .venv
.venv\Scripts\pip install -r tools\requirements.txt
python tools\run_pipeline.py
```

`--synthetic` 會直接失敗（exit 2），唔會當成功交付。

架構同未測試項目：`docs/ARCHITECTURE.md`、`docs/STATUS.md`。
