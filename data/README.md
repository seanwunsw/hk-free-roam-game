# 數據

`data/config/world.json` 係唯一一份比例設定。`data/processed` 係 pipeline 輸出，烘焙器讀呢度。`data/raw` 係下載嚟嘅原始檔，**唔入 git**。

## 已用來源

| 檔 | URL |
| --- | --- |
| OSM PBF | https://download.geofabrik.de/asia/china/hong-kong-latest.osm.pbf |
| 說明頁 | https://download.geofabrik.de/asia/china/hong-kong.html |
| SRTM N22E113 | https://elevation-tiles-prod.s3.amazonaws.com/skadi/N22/N22E113.hgt.gz |
| SRTM N22E114 | https://elevation-tiles-prod.s3.amazonaws.com/skadi/N22/N22E114.hgt.gz |

放到：

```text
data/raw/hong-kong-latest.osm.pbf
data/raw/N22E113.hgt.gz
data/raw/N22E114.hgt.gz
```

地圖 © OpenStreetMap contributors，以 ODbL 授權。region 嘅 Open3Dhk sheet 入面，地形係地政總署 Open3Dhk `TERRAIN(TB)`；外邊嘅邊界係 NASA/USGS SRTM，經 AWS elevation-tiles-prod 攞。見下面「1:1 屯門（hkmap）」。署名同授權見 `data/ATTRIBUTION.md`。

## 1:1 屯門（hkmap）

Open3Dhk 嘅 zip 好大（每格 0.5–2 GB），**唔入 git 亦唔入 LFS**。repo 只放：

- `data/manifest/regions/tuenmun-pilot.json`：試點 2×3 格（6-SW-1C、1D、6A、6B、6C、6D）。
- `data/manifest/open3dhk.lock.json`：每格嘅大小、ETag 同 SHA-256。下載後對唔上就停。

```bat
tools\hkmap.bat doctor
tools\hkmap.bat build
tools\hkmap.bat status
```

- zip 放 `D:\HKData\raw\open3dhk\GLTF\`，工作檔放 `E:\HKWork\open3dhk\`。改路徑用 repo 根目錄嘅 `hkmap.local.toml`（已 gitignore）或者 `HK_RAW_DIR`／`HK_WORK_DIR`。
- 已核對過嘅 zip 唔會再上網；斷咗會由 `.part` 續傳。
- `build` = `fetch` + `extract` + `prepare`。重跑會跳過做完嘅步驟。
- 改咗原點或者類別之後，要逐格 `tools\hkmap.bat clean --stage prepared --sheet 6-SW-1C --yes` 再 build。`clean` 只刪有 `.hkmap-owned` 標記嘅資料夾，唔會刪 zip。
- 要用 `git clone` 攞 repo，唔好用 GitHub 嘅「Download ZIP」：ZIP 入面嘅 `.bat` 未必係 CRLF 換行，LF 嘅話 cmd.exe 可能讀錯 `goto`。clone 會按 `.gitattributes` 轉做 CRLF。
- 第一次行會由 uv 下載 Python 3.12（大約 30 MB，放 `D:\HKData\uv\python`），要上網一次。程式本身 3.11+ 就得。
- 只會解壓設定咗嘅 class（6 張試點 sheet 大約 2.3 GB，唔係成個 zip 嘅 9.4 GB）。
- 政府 zip 入面真係冇嘅貼圖要列入 `data/manifest/open3dhk.known_issues.json`，用 1×1 灰色 PNG 頂住（`prepare --debug-missing` 用洋紅色，方便喺 UE 搵）。唔喺清單嘅缺圖會令 `prepare` 失敗。
- 同一時間只可以行一個 hkmap（`E:\HKWork\open3dhk\hkmap.lock`）。D: 或者 E: 唔見咗會即刻停，唔會寫任何嘢。
- 下載慢或者斷線會自動續傳；設定喺 `tools/hkmap/config.toml` 嘅 `[open3dhk.net]`。
- `hkmap.bat` 喺 Windows 上**未測試**。第一次請先行 `tools\hkmap.bat doctor` 同 `status`（只讀）。

## 重跑

要先跑完 `tools\hkmap.bat build`：pipeline 讀 `E:\HKWork\open3dhk\prepared\<sheet>\` 嘅 TB 地形（路徑跟 `hkmap.local.toml`／`HK_WORK_DIR`），冇就停。

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r tools/requirements.txt
python tools/run_pipeline.py
```

成功時 `data/processed/logs/report.json` 嘅 `ok` 係 true，並且會重寫高度圖、glTF、`spawns.json`、`landmarks.json`、`manifest.json`、`minimap.png` 同 `previews/`。

`python tools/run_pipeline.py --synthetic` 會 exit 2。呢個原型唔用合成地圖交貨。

座標：

```bat
python tools/hkframe/convert.py --lat 22.396457 --lon 113.977785
python tools/hkframe/convert.py --x-cm 0 --y-cm 0
```

## 輸出點樣讀

- `manifest.json`：Landscape 尺寸、tile 列表、小地圖邊界。
- `terrain.r16`：小端 uint16，第 0 行係南；`z_cm = 47750 + (v − 32768) × 212 / 128`（`manifest.landscape.encoding`）。
- `terrain_tb.json`：TB 地形報告（接縫、feather、混合、decode 對源）；`terrain_tb_source.f32`、`terrain_tb_untouched.u8` 係 decode 對源 test 用嘅。
- `tiles/*.glb`：glTF 2.0，Y-up 米，另加 HKGM chunk 俾 Unreal 烘焙器。
- `spawns.json`：玩家、車、停機坪。Z 係表面，烘焙器再加膠囊／車輪／機身偏移。
- `landmarks.json`：地區 id、中文名、熱鍵、經緯度同已經算好嘅遊戲 XY。

`data/processed` 入面全部係生成嘅，已經 gitignore，用上面條命令喺本機重生。**唔好提交** tile、`terrain.r16`、小地圖或者 previews。Git LFS 只用喺手作嘅 `*.vrm`、動畫同 props `*.glb`（約 21 MB），預算同守衛見 `docs/LFS_BUDGET.md`。
