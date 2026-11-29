# 數據來源同署名 / Data sources and attribution

條款喺 **2026-11-29** 讀過（英文版）。政府可以隨時改條款而唔通知，所以**每次發佈前要再睇一次**。
Terms read on **2026-11-29** (English text). The Government may revise them without notice, so **re-read them before every release**.

- CSDI Portal Terms and Conditions of Use: https://portal.csdi.gov.hk/csdi-webpage/doc/TNC
- DATA.GOV.HK Terms and Conditions: https://data.gov.hk/en/terms-and-conditions

> **Sean 要自己睇：** 兩份條款都有 **indemnity（彌償）條款**：如果有人因為我哋使用、複製或者發佈呢啲數據而向政府索償，我哋要賠返政府嘅費用同損失。呢度唔係法律意見，發佈遊戲之前請你自己讀一次原文。
> **For Sean to read himself:** both terms contain an **indemnity clause**: we must indemnify the Government and the relevant organisations against any claim, cost, loss or liability arising directly or indirectly from our use, reproduction or distribution of the data. This file is not legal advice; read the original terms before shipping.

## 條件摘要 / What the terms require

Both terms allow browsing, downloading, distributing and reproducing the data, for commercial and non-commercial use, free of charge, on condition that we:

1. comply with the terms;
2. **identify clearly the source** (CSDI Portal terms: "the Government and the CSDI Portal"; DATA.GOV.HK terms: the source, plus proper attribution to the Government, the relevant organisations and DATA.GOV.HK) and acknowledge the Government's (and the relevant organisations') intellectual property **in all copies, including digital copies**;
3. indemnify the Government (see above).

The data is provided "as is", with no warranty of accuracy.

**Per copy:** every game build or download that contains converted Open3Dhk meshes or textures, or terrain derived from the DTM, is a copy. Each one needs the credit text below on the in-game credits screen **and** in the release README.

## 數據 / Datasets

| Dataset | Provider and source | Used for | Terms | In git? |
| --- | --- | --- | --- | --- |
| 3D Visualisation Map, individualised models (Open3Dhk, glTF; e.g. sheet 6-SW-1C) | Lands Department, HKSAR Government. Source: **CSDI Portal** (downloaded from `download.map.gov.hk/api/3d-zip`) | 1:1 Tuen Mun buildings, infrastructure, water, terrain (TB) | CSDI Portal terms | **No**, neither git nor LFS. Only `data/manifest/open3dhk.lock.json` (sizes, SHA-256), `open3dhk.known_issues.json` and `regions/*.json` are committed |
| 5 m Digital Terrain Model (`Whole_HK_DTM_5m.zip`) | Lands Department, HKSAR Government. Source: **DATA.GOV.HK** (dataset `hk-landsd-openmap-5m-grid-dtm`) | Being evaluated against Open3Dhk TB; not used in a build yet | DATA.GOV.HK terms | **No** |
| OpenStreetMap (Geofabrik `hong-kong` extract, pinned copy) | © OpenStreetMap contributors | Roads, names | ODbL 1.0 | **No** |
| SRTM 1 arc-second | NASA / USGS, via AWS elevation-tiles-prod | Older scaled terrain | Public domain | **No** |

**Not yet checked:** shipping road data derived from OSM inside the game may make the game a "Produced Work" or include a "Derivative Database" under ODbL, with share-alike duties for the database part. Check this before the first release.

## 署名文字 / Credit text (credits screen and release README)

```text
Source: CSDI Portal, Lands Department, HKSAR Government
  (3D Visualisation Map – individualised models, Open3Dhk).
5 m Digital Terrain Model: Lands Department, HKSAR Government; source: DATA.GOV.HK.
Intellectual property rights in these data belong to the Government of the
Hong Kong Special Administrative Region and the relevant organisations.
Map data © OpenStreetMap contributors, ODbL 1.0.
SRTM: NASA / USGS.

資料來源：空間數據共享平台（CSDI Portal），香港特別行政區政府地政總署
  （三維可視化地圖 – 個體化模型，Open3Dhk）。
5 米數碼地形模型：香港特別行政區政府地政總署；來源：資料一線通（DATA.GOV.HK）。
上述數據之知識產權屬香港特別行政區政府及相關機構擁有。
地圖數據 © OpenStreetMap 貢獻者，ODbL 1.0。
SRTM：NASA / USGS。
```

Only list the DTM line in a build that actually contains DTM-derived terrain.
