# 架構

三步，中間冇第四步。

1. **Python**（`tools/run_pipeline.py`）讀 OSM、Open3Dhk TB 地形（`tools/hkmap prepare` 嘅輸出）同 SRTM，用 `data/config/world.json` 嘅 `frame`（1:1 HK1980）投影同裁切到 region，寫 `data/processed`。
2. **編輯器烘焙**（`UHKBakeWorldCommandlet`，`-run=HKBakeWorld`，或者 `UHKBakeLibrary::BakeWorld`）讀中間檔，一次過放 Landscape、道路、建築物、水、車、直升機同停機坪入 World Partition 關卡。
3. **Runtime** 只做玩法：行、上車、Chaos 車、直升機、HUD、傳送。唔會再生成地圖。

每次 Play 都載入同一張烘焙關卡，所以佈局固定。傳送只搬玩家，唔改關卡。

## 座標

1:1，冇扭曲。遊戲米 = HK1980 方格網（EPSG:2326）減原點：`x = E − origin_e`（東）、`y = N − origin_n`（北），Z 係 mPD。原點同 region 喺 `world.json` 嘅 `frame`：而家係 6-SW-1C/1D/6A/6B 交界角（E 815750 / N 828800），region `tuenmun-pilot`（`data/manifest/regions/tuenmun-pilot.json` 嘅 `bounds_hk80`，6 幅圖，1.5 × 1.8 km）。Pipeline 只砌 region 加 `map_margin_m` 範圍；region 外嘅 places 唔會出。

WGS84 ↔ HK1980 用閉式公式：WGS84 → ECEF → 反向 Helmert 7 參數（EPSG:1825，coordinate frame）→ Intl 1924 → 橫軸墨卡托。Python `tools/hkframe/hk80.py`、C++ `shared/hk_frame.h` 各一份，同 `tools/tests/fixtures/golden_hk80.csv`（固定 PROJ pipeline 生成，`tools/hkframe/make_golden.py`，要 pyproj，只係 dev 用）比，正反向 ≤ 2 mm、來回 ≤ 1 mm。CI 唔使 pyproj。

原點一定要用 double 減完先轉 float：HK1980 絕對值大約 8e5 m，float32 喺嗰度每格 6.25 cm。

遊戲 +X 東、+Y 北，米。Unreal 係左手座標厘米：X 東、Y 南、Z 向上，即係 `ue = (東, −北, 上) × 100`。所有轉換都經 `HKAxes.h`（C++）同 `game_m_to_unreal_cm`（Python）；直接將北放落 +Y 會令成個城市東西鏡像。

Landscape 高度常數係全港固定（`frame.landscape_z_offset_cm` 47750、`frame.landscape_scale_z` 212，每級 1.66 cm，−65 … 1020 mPD），唔會按 region 計，咁唔同 Landscape 同每次重新 bake 都用同一個量化。`terrain.r16` 用呢兩個常數編碼（`tools/pipeline/surface.py`），`ImportLandscape` 將 Landscape actor 放喺 z = 47750 cm、ScaleZ 212。

## 地圖內容

保留 motorway、trunk、primary、secondary、tertiary、unclassified 同佢哋嘅 link。residential、service、footway、path、steps 丟掉。

橋係抬高嘅橋面，兩端貼地形，唔會把地形挖上橋面。隧道，包括過海隧道，係明挖：路面係兩個洞口之間嘅弦，並且夾喺水面之上，所以過海段變成低矮嘅堤道，獅子山一類係路塹，冇隧道頂。短隧道當地面路。

地面路會把高度圖挖到路面；同一格有多條路時，低嗰條贏，避免高架把下面條街埋咗。建築物同道路重疊嘅部分會切走。

每個 250 米 tile：

- `b_*.glb` 建築物，一個 primitive 一棟，每棟一個 convex hull 碰撞（AABB 會遮住馬路）
- `r_*.glb` 道路條帶，UV.x 沿米數，UV.y 橫向 0–1，複雜碰撞、雙面
- `w_*.glb` 內陸水面

glTF 係 Y-up 米（X 東、Y 上、Z 北）。檔尾 HKGM chunk 寫住 BIN 入面每個 primitive 嘅 byte offset，烘焙器唔靠 Interchange 嚟猜軸。轉去 Unreal 厘米時用 `(x, −z, y) × 100`，再按每個三角形嘅幾何法線決定要唔要交換索引。`terrain.r16` 第 0 行係南邊；烘焙時倒轉行次序，Landscape 放喺北邊界 `Y = −max_y × 100`。

Landscape：試點 2206×2521 頂點，間距正好 1 米，每 section 63 quad、每 component 1 section，即 35×40 components。`terrain.r16` 小端 uint16，第 0 行係南；`z_cm = 47750 + (v − 32768) × 212 / 128`，每單位 1.656 厘米。region 嘅 Open3Dhk sheet 入面係 TB 網格，用到幅邊；幅外面 90 m smoothstep 由 TB 邊嘅值去到 SRTM 加本地偏移（`tools/pipeline/terrain_tb.py`）。Landscape、海平面、水 physics volume、車同直升機唔空間卸載（車同直升機係 always loaded，唔會因為 cell 卸載而被刪走）；建築、路同停機坪先至卸載。無人嘅車腳下冇地面（路未載入）時會關重力，唔會跌到 KillZ。重新烘焙會先刪舊 `HKWorld.umap` 同 `__ExternalActors__`／`__ExternalObjects__/Maps/HKWorld`。Loading range 目標 250000 厘米（2.5 公里）。HLOD layer 係 Instancing，但 proxy mesh 要另外跑 World Partition HLOD builder，呢份烘焙唔生成。

## 玩法物件

全部由烘焙器放進行關，唔係開波先 spawn。

- 玩家：第三人稱膠囊，預設 chibi 尺寸（半徑 30、半高 60 厘米），行 500、跑 900、跳大約 520（厘米／秒）。屯門 PlayerStart（喺 `TuenMun_0` 架車隔籬）。外觀見下面「玩家角色」；冇烘到就係方塊。
- 車：`AWheeledVehiclePawn`，一個 Root bone 嘅盒形 skeletal mesh，四個輪用 `AdditionalOffset`。視覺輪係圓柱，跟前進速度轉。質量 1450 kg，彈簧 45000 N/m，四驅，自動波。
- 直升機：自訂力同一力矩。總距同懸停輔助決定沿機身向上嘅推力；週期變距同偏航係角加速度（`AddTorqueInRadians` 嘅 accel change），唔再乘質量。UE 入面繞本地 +X 嘅正力矩會令右邊升起，所以 roll 取負數，向右推就向右傾。懸停輔助關咗時總距 1.0 = 1.5 倍重量（大約 0.63 懸停），開咗時 = 1.85 倍。無人操時關重力，鎖喺停機坪上。停機坪：中環、啟德、尖沙咀、沙田、大嶼山。
- HUD：Canvas，唔係 UMG。速度 km/h、高度米、經緯度、小地圖、大地圖、FPS、串流狀態。

小地圖北向上：`u = (x - minx) / 寬`，`v = (maxy - y) / 高`，x、y 係遊戲米（由 Unreal 位置經 `HKAxes::UnrealToGame` 轉返）。像素比例跟地圖，唔係正方形。

## 玩家角色

設定只有一份：`data/config/player.json`。流程：

1. **烘焙**（`HKBakePlayer::Bake`，`BakeWorld` 會叫；`-run=HKBakeWorld -PlayerOnly` 或 `UHKBakeLibrary::BakePlayer` 淨係做呢步）。先刪 `/Game/HK/Player`，再揀模型：`model` 存在就用；否則 `placeholder_model`；兩個都冇就停（log `Player: no model found`），遊戲用方塊，世界照烘。
2. **匯入**：`.vrm` 經 VRM4U `ImportVRMFileWithOptions`，C++ 開 `bGenerateRigIK`（唔係 UPROPERTY，Python 設唔到），攞佢生成嘅 `IK_<名>_Mannequin` 做 target IK rig。`.glb`／`.gltf`／`.fbx` 經 `UAssetImportTask`（glTF 行 Interchange）。VRM4U 係 optional project plugin，gitignored；`HKFreeRoamEditor.Build.cs` 見到 `Plugins/VRM4U/VRM4U.uplugin` 先 link，定義 `HK_WITH_VRM4U`。
3. **物料**（`"materials": "figure"`）：C++ 生成 `M_HKFigureSoft`（Subsurface、Masked、fresnel rim、頭髮 angel ring 用世界法線 Z）、`M_HKFigureEye`（高光、少少自發光）、`M_HKFigureOutline`（unlit、雙面、只留背面、沿法線推出，用 `SetOverlayMaterial`）。每個 slot 按 slot 名／原物料名分類（line／eye／hair／skin／其他當 cloth），由原物料嘅 texture parameter 揀 base colour 貼圖，冇就白色。冇 `.uasset` 入 git。
4. **動畫**：匯入 `data/characters/animations/UAL1_HK.glb`（CC0，LFS），code 建 `IK_UAL`（auto retarget definition）、target rig、`RTG_UAL_To_Player`（`AddDefaultOps`、fuzzy chain map、target auto-align），用 UE 5.8 嘅 `UIKRetargetBatchOperation::RunBatchRetarget(FIKRetargetBatchOperationInputs)` 複製出 `_HK` clip（5.8 刪咗 `DuplicateAndRetarget`）。IK Rig Editor 嗰幾個 call 用反射 call UFUNCTION，唔靠 DLL export；`RunBatchRetarget` 嘅輸入用真 C++ struct，按 struct 名同大小對過先填。5.8 嘅 biped 模板將 `LeftLeg`／`RightLeg` 拆做 Leg（去到腳眼）同新嘅 `LeftFoot`／`RightFoot`；如果得一邊 rig 有 Foot chain（例如 `IK_UAL` 有、VRM4U 嘅 `IK_*_Mannequin` 冇），烘焙會將佢併返入 Leg，兩邊先對得上。Chain map 會逐條 log（`chain X <- Y`），冇 source 嘅手腳 chain 會 warning。搵唔到 engine function、或者 batch 冇出到任何 `_HK` clip，係 **error**：`HKBakePlayer::Bake` 回 `Failed`，`BakeWorld` 同 `-PlayerOnly` 都會停，唔會靜靜雞出一隻冇動畫嘅公仔。
5. **Data asset**：`/Game/HK/Player/DA_PlayerAvatar`（`UHKPlayerAvatar`）：mesh、縮放（`target_height_cm` ÷ bounds 高度）、腳底 Z、yaw、描邊、11 段 clip、參考速度（180 cm 數值 × 身高/180）。
6. **Runtime**：`AHKFreeRoamCharacter::BeginPlay` 用 `LoadObject` 讀 data asset；冇就保留方塊同 warning。有就按身高設 capsule（半高 = 身高/2，半徑 = 身高×0.23）、mesh offset、鏡頭距離，set `UHKPlayerAnimInstance`。落車、傳送、PlayerStart 高度都由 capsule 計（`GetGroundLift` = 半高 + 20）。
7. **動畫 instance**：`UHKPlayerAnimInstance` 冇 AnimBP、冇 anim graph。Proxy `PreUpdate`（game thread）問 instance 攞最多 6 層 (clip, 時間, 權重)；`Evaluate` 抽 pose 再兩兩 `BlendTwoPosesTogether`。地面 idle→walk→jog→sprint 按速度分段線性、共用 phase；空中 jump start 再 fall loop；水中 swim idle／forward。

暫代角色只喺四個地方出現：`player.json` 嘅 `placeholder_model`、`data/characters/placeholder/`、`CREDITS.md` 一段 marker、`data/characters/README.md`。`tools/characters/remove_placeholder.py` 一次刪晒。

## 模組

- `HKFreeRoam`：runtime。Enhanced Input、Chaos Vehicles、JSON、ImageWrapper。
- `HKFreeRoamEditor`：commandlet、glTF 讀取、材質、Landscape、Nanite、World Partition、玩家角色烘焙（IKRig、IKRigEditor、AssetTools；VRM4U optional）。
- 插件：Enhanced Input、Chaos Vehicles、Python、Editor Scripting、Interchange、IK Rig；VRM4U（optional，`tools/get_vrm4u.ps1` 下載）。Interchange 開住，但烘焙主路徑係 HKGM，唔依賴 Interchange 嘅軸轉換。
