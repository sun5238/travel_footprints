# 底图矢量瓦片：单成都快照 → 多区域 PMTiles 并集按需服务

## Context（为什么做）

现状：矢量底图是**一张构建时切死的成都快照** `tiles/region.pmtiles`（`tilemaker --bbox` 只切成都框 lon[103.4,104.8] lat[30.1,31.4]，z0–14）。PMTiles 按 Range 只返回已烘进的瓦片，**视口出框即无数据**（`tileserver.py:5` 自述「取不到=该区域无瓦片」）。省 PBF 只是料源，产物不是全省。用户移动 bbox 到成都外 → 底图空白。

目标：把底图从「单文件快照」改成「**多区域 PMTiles 并集 + 后端按 bbox 路由**」——新增区域 = 切它覆盖的网格格 → 登记 → 并集自动覆盖；超出并集时自动补切（本地 PBF 覆盖则**静默切片**、缺 PBF 才**提示下载**）。前端样式（OpenMapTiles 层）**不变**。

已确认决策（不再讨论）：
- **机制**：tilemaker 预切片 → 每区域一份 `.pmtiles`；后端 bbox 路由。**不引入 PostGIS/Martin**（本机仅 tilemaker 批处理，无 PostGIS/martin/osm2pgsql；且为未来 Android 离线复用同一套 PMTiles）。
- **范围**：仅矢量底图。DEM/terrain 本轮不动（`pmtiles:///tiles/terrain.pmtiles` 继续由 `/tiles` 静态挂载）。
  - **DEM 为何单列**：管线不同（AWS Terrarium 栅格 PNG，全球 z0–15 在线可取，非 PBF/切片）、无需 zoom 分档（连续高程，窄带 z10–13 + overzoom 即可）。最佳后续做法 = **后端按需代理 + 磁盘缓存** `/api/dem/{z}/{x}/{y}`（全球覆盖，顺带解决 DEM 出框空白），单独排期、不进本轮。
- **两档覆盖**：
  - **低档（常驻）**：每个已下 PBF 的省，一次性切 **全境 z0–10** → `regions/<province>_low.pmtiles`。体积小、常驻 → 拉远/漫游到处都有底图。
  - **高档（按需）**：**z11–16** 街道级细节，只切需要的那块。
- **高档切多大 / 粒度**：物理切片单元 = **0.5° 网格**（把需要的 bbox 向外吸附到格，切落在的格 ~55km）；**不按城市行政框切**。「城市」只用于**选取**：选城市时把其覆盖的格一次切齐（切到 `tmp/tiles_hi/`）。低档已兜 z0–10，故高档只需 z11–16。
- **持久性**：**低档持久**（`regions/*_low.pmtiles`，给全景/缩略图底图）；**高档临时**（`tmp/tiles_hi/`，规划放大时静默切，**退出即删、启动也清**），并设**会话内上限**（见「存档生命周期」）。不做用户侧配额/手动删除/pin。
- **预切片**：规划时**走廊分档预切**（沿途主体 z13、端点/途经点 z16，网格格单元）；漫游时按视口**移动方向**预切相邻 1–2 格（优先级队列，本地 PBF 覆盖、z≥11）。见「预切片」。
- **zoom 策略（封顶 z16，连续）**：高档封顶 **z16**（清晰优先）。**必须连续 z11–16**，不许跳档——MapLibre 只在 `source.maxzoom` **之上** overzoom，**中间空档会白屏**；且**不能「返回不同 zoom 的瓦片」**（MVT 是瓦片局部坐标，跨档返回会错位简化）。省空间**只靠空间离散**（只切去过的格/看过的深度），不靠跳档。若日后要更省，唯一正确杠杆是**全局降 maxzoom**（存到某级就停、之上客户端 overzoom），但那是全局开关、会牺牲清晰度——本轮不做。
- **触发**：漫游 `moveend`（去抖）或规划路线时检测出框 → 本地 PBF 覆盖则**静默自动补切**（无提示、无联网）；只有落到**所有本地 PBF 之外**才**留白 + 提示下载**（下载需用户确认，§9）。选城市走 `region_ensure`；均提供手动脚本。
- **在线 OSM 栅格**：**降为显式可选末位开关**（§7.5，默认关）。**不再作为出框自动兜底**（国内不可用）。出框时保持本地矢量源开着（未覆盖处 204 留白），不切在线。

## 架构

```
tilemaker (slice_pbf, bbox=minlon,minlat,maxlon,maxlat)
  ├─ 低档 省 z0–10（持久） ──> regions/<province>_low.pmtiles + regions/index.json
  └─ 高档 格 z11–16（临时） ──> tmp/tiles_hi/<cell>.pmtiles   （退出/启动即清）
TileRouter(低档 manifest + 扫 tmp/tiles_hi) ──> GET /api/tiles/{z}/{x}/{y} ──> MapLibre
```

## 文件级改动

### 新增 `backend/travel/tilemanifest.py`
单一职责，仿 `save_pack`/`load_pack` 的「读写分离」：
- `manifest_path(root)` → `root/"regions"/"index.json"`；`load_manifest(root)->list[dict]`（缺失/损坏返回 `[]`）；`upsert_region(root, entry)->Path`（读-改-写，`tmp`+`os.replace` 原子）；`remove_region(root, city_id)`。
- manifest（仅**持久低档**）`regions/index.json` v1：`{"version":1,"regions":[{id,label,path,bbox,minzoom,maxzoom,profile,pbf,pbf_mtime,built_at,size_bytes}]}`（`label`=省名）。`bbox` 用 **(s,w,n,e)** 口径（与 `RegionSpec.bbox`/`city_bbox` 一致），路由内部再转瓦片判断。**高档格不入 manifest**——临时放 `tmp/tiles_hi/`，路由器启动/刷新时**扫描目录 + 读 pmtiles header** 取 bounds/zoom。缓存键 `(bbox, profile, maxzoom, pbf_mtime)`。

### 改 `backend/travel/tileserver.py`
- **解析 header 边界/zoom**：`PmtilesReader.__init__` 补读偏移 96–127（`clustered`、`minzoom`/`maxzoom`、`min_lon_e7/min_lat_e7/max_lon_e7/max_lat_e7`），暴露 `bounds=(s,w,n,e)`；`clustered==1` 抛 `ValueError`（当前手写读取器假设非 clustered，tilemaker 3.2.0 输出即非 clustered，现有文件已验证）。新增模块级 `read_header(path)->dict` 只读头 127B（manifest 合成/测试用）。
- **mmap + 逐路径 LRU 缓存**：`__init__` 用 `mmap.mmap(fd,0,ACCESS_READ)` 替代 `read_bytes()`（大区域文件省 RSS），加 `close()`；把单一 `_default_reader` 换成 `get_reader(path)`（mtime 校验 + `OrderedDict` LRU，上限 8，`threading.Lock`）。
- **`TileRouter`**：`_maybe_reload()`（stat manifest+legacy mtime）、`archives()`（manifest + 合成 legacy `tiles/region.pmtiles`，按 bbox 面积升序）、`tile(z,x,y)`（`z/x/y` 越界→None；`tile_bounds(z,x,y)` 转 WGS84 框；候选=zoom 命中且框相交的存档，按面积升序 **逐个试、首个非空返回**，小框空则落到大框）、`coverage()`、`union_bounds()`。
- 保持旧签名：`router_for(root)`（按 root 缓存）、`read_tile(root,z,x,y)`、`read_coverage(root)`；`_selftest_center` 继续可用。新增 `tile_bounds`（Web-Mercator 反算）。

### 改 `backend/travel/tilebuild.py`
- `profile_maxzoom(profile)->int`（读 `tile_profiles/<profile>.json` 的 `settings.maxzoom`）。
- `region_bbox_to_tilemaker(bbox_swnE)->(minlon,minlat,maxlon,maxlat)`（唯一转换点，`slice_pbf` 保持 tilemaker 口径）。
- `slice_pbf` 原子化：先写 `out_path` 同目录临时文件名 → 校验非空 → `os.replace(tmp,out)`（路由绝不读到半成品）。
- `main()` 增 `--root <data_root>`、`--low`（低档：输出 `regions/<province>_low.pmtiles` + `tilemanifest.upsert_region`）与高档默认（输出 `tmp/tiles_hi/<cell>.pmtiles`，不登记 manifest）；保留 `--out`（纯手动）。

### 改 `backend/travel/region_acquirers.py`
- 新增 `_ensure_vector_tiles(spec, data_root, pbf_path, progress)->(Path|None, str|None)`：`bbox=spec.bbox or city_bbox(...)`；命中年份/bbox/profile/maxzoom 匹配的临时格则直接用，否则 `slice_pbf` 到 `tmp/tiles_hi/<cell>.pmtiles`（高档，不登记 manifest；低档缺失则顺带切 `regions/<province>_low.pmtiles`）。**任何异常吞掉**（缺 tilemaker → `ValueError` 指引），返回 `(None, err)`，报告 `progress("底图切片不可用（缺 tilemaker？）", ...)`。
- `RegionProducts` 加 `tiles_error: str|None=None`。
- 重构 `GeofabrikPbfSource.ensure_region`（现 `pack.exists()` 早返回，`region_acquirers.py:119-122`）：pack 命中也要检查/补切瓦片；成功返回 `RegionProducts(source, pack_path=pack, tiles_path=<tmp/tiles_hi>|None, tiles_error=err)`。PBF 路径沿用现有缓存 `data_root/"pbf"/<geofabrik-url-path>`（料源复用，无二次下载）。
- `OverpassSource` 不变（`tiles_path=None`）。

### 改 `backend/travel/api.py` + `schemas.py`
- `GET /api/tiles/{z}/{x}/{y}`：改用 `router_for(root).tile(...)`；结构非法坐标→400；**未覆盖→204 No Content**（MapLibre 当空层，不再控制台报错）；命中→MVT `max-age=86400`。
- 新增 `GET /api/tiles/coverage` → `{"regions":[...], "bounds":[s,w,n,e]|None}`。
- `_region_job_worker` 完成后 job 加 `tiles_ready`、`tiles_error`（加字段，兼容前端既有 `pack_ready` 读取）；`GET /regions/ensure/{job_id}` 一并返回。
- **出框取数（漫游 / 规划）——静默优先**：原则：**本地 PBF 覆盖就静默补切（无提示、无联网）；只有超出所有本地 PBF 才提示下载；全程不自动切在线**。
  - `POST /api/tiles/plan` `{bbox:[s,w,n,e]|null}` → 只读规划：`{covered, pbf_present, covered_by_existing_pbf, pbf_url, est_bytes, cells:[...]}`（`GeofabrikIndex.resolve_extract_url` 按 bbox 中心解析最小 extract；`cells` = 吸附到的 0.5° 网格格列表）。
  - `POST /api/tiles/ensure` `{bbox, allow_download:bool}` → 后台任务（复用 `_REGION_JOBS`）：本地有 PBF → 切 `cells`（z11–16）+ 登记；缺 PBF 且 `allow_download=false` → 标 `needs_download`；`true` 才下载再切。**下载恒为用户主动**（§9）。
  - 顺序：
    1. **判定**：`moveend`（去抖）或规划路线时，视口/路线 bbox+buffer 是否在 `/api/tiles/coverage` 并集内；覆盖→不管。
    2. **本地 PBF 覆盖** → 计算网格格 → `ensure {allow_download:false}` **静默切**；前端轮询，切好底图自动出现，**不切开关、不提示**。
    3. **所有本地 PBF 之外** → 前端留白 + 提示「本地无该区域底图 · 下载」（展示 `plan` 的 `pbf_url`/`est_bytes`）；用户确认 → `ensure {allow_download:true}` 下载+切。
  - 去重：同 grid cell 已有 job 在跑则只订阅、一次只跑一个；同格内平移不重切。跨多 extract（跨省，MVP 后置）先按最大覆盖单个处理并提示。失败留白可重试，不影响路网包与规划。
  - `schemas.py` 增 `TilePlanIn`/`TileEnsureIn`。
- `GET /api/tiles/coverage`（只读）：列持久低档 + 当前会话临时高档（`kind/size_bytes`），供前端显示覆盖与占用；**无删除/清缓存/配额的手动端点**（清理自动，见下）。

### 改 `backend/travel/tile_profiles/cycling.json`
- `settings.maxzoom: 14 → 16`（`basezoom` 保持 14，tilemaker 对 z15/16 由 z14 几何 overzoom；`combine_below` 不动）。
- 逐层把 `maxzoom` 提到 16（`building/housenumber/poi/place/boundary/water*/waterway*/transportation*/landuse/landcover/park/aeroway/aerodrome_label/mountain_peak`）；`ocean/urban_areas/ice_shelf/glacier` 不动。
- 复核 `cycling.lua` 的硬编码 zoom 门槛（如 `MinZoom(14)`）在 z15/16 仍出层（测试切片验证 building/housenumber 出现在 z15）。
- 体积取舍：城市框 maxzoom16 可控；**大 bbox（走廊/省）默认回落 maxzoom 14**，除非显式传 `--maxzoom`，并把生效 maxzoom 记进 manifest。

### 改 `frontend/mapstyle.js`
- 只改 `region` 源：`tiles:["/api/tiles/{z}/{x}/{y}"]`（原 `pmtiles:///tiles/region.pmtiles/...`），`minzoom:0, maxzoom:16`。**层定义/`LOCAL_VECTOR_LAYERS`/glyphs 全不动**（schema 不变）。

### 改 `frontend/app.js`
- `pmtiles` 协议注册保留（`region.pmtiles` 等仍用它）。（**后续已改**：DEM 不再用 `pmtiles:///tiles/terrain.pmtiles`——改走后端 `GET /api/dem/{z}/{x}/{y}` 惰性代理 + 有界 LRU 缓存，见 DESIGN §7.6/§11。）
- 覆盖感知：`loadCoverage()` 拉 `/api/tiles/coverage`（缓存）；纯函数 `boundsOverlapUnion(mapBounds)` / `gridCellsOf(bounds)`。
- **路书地图** `ensureRbMap`（~1804）加去抖 `moveend`：视口出并集 且 `plan` 显示**本地 PBF 覆盖** → 静默 `POST /api/tiles/ensure {allow_download:false}`（切视口吸附到的 0.5° 格）；**保持本地矢量源开着，不切在线**；未覆盖处 204 留白。
- **出框提示（仅无本地 PBF 时）**：`plan.pbf_present=false` → 留白 + 「下载该区域」按钮（点后弹确认展示 `est_bytes`/`pbf_url`，确认再 `allow_download:true`）。
- **规划触发**：框外规划路线时算路线 bbox+buffer → 同上 `plan`→`ensure`。
- `ensureRegionForCity`（~279）展示新 job 字段（`tiles_ready`/`tiles_error`）；选城市时把该城覆盖的格一次切齐并打城市名标签。
- 首页地图维持默认在线（`app.js:603`）不动；在线仍是可选手动开关，非出框兜底。

### 改 `scripts/build-tiles.sh`
- 修路径 bug：脚本从 repo 根跑 `--out tiles/region.pmtiles`，子壳 `cd backend` 后落到 `backend/tiles/`（陈旧 52KB），而服务读 `backend/travel_data/tiles/`。改为显式 `DATA_ROOT="${TRAVEL_DATA_ROOT:-$PWD/backend/travel_data}"`，传**绝对** `--root`。
- 增 `--low`（低档：`$DATA_ROOT/regions/<province>_low.pmtiles`）与高档默认（`$DATA_ROOT/tmp/tiles_hi/<cell>.pmtiles`）；保留 `--bbox`/`--profile`；invoke 改为 `python -m travel.tilebuild --root "$DATA_ROOT" --pbf ... [--low] [--bbox ...]`。

### 文档
- `DESIGN.md` §7.2/§7.4（每区域存档 + manifest + tilemaker 运行期注意事项）、§11 已知缺陷（部分解决：多区域并存/出框降级）；`CONTEXT.md` OfflineMap 条目。

## 预切片（减少等待空白）

切片是分钟级，视口移入未切格前会短暂留白。两手减少（不能完全消除）：

- **规划 = 走廊分档预切（最强）**：路线确定前按**路线折线经过的 0.5° 网格格**切——**沿途主体 z11–13**（看清路线贴哪些路），**起终点/途经点小 buffer（几公里）切 z14–16**（精调处要细节）；z0–10 由常驻低档覆盖（跨到无低档的省先补该省低档）。单元与漫游同一套网格 → 可复用、不碎片；只取**折线经过的格**（格数 ∝ 路线长度，非外接矩形）。其余放大按需补切 z14–16（临时、受会话上限管）。对齐 DESIGN §7.3「端点高、沿途低」。
- **漫游 = 方向预切**：记录最近视口中心算**航向**；`moveend`（去抖 ~300–500ms）后取**航向方向相邻的 1–2 个网格格**作预切目标（仅本地 PBF 覆盖、z≥11、未切且不在队列）。后端用**优先级队列**：紧急（当前视口）优先、预切次之（单 worker 不饿死紧急）；**航向一变即撤销陈旧预切目标**。
- 产物同为高档临时 `tmp/tiles_hi/`，退出即清。
- **预期（诚实）**：预切只在缓速平移 / 停看再走 / 沿路线行进时奏效；**快速跳转（flyTo/搜索定位）追不上，仍会短暂留白**——是「减少」非「消除」。故目标要**少而准**（1–2 格），避免无谓切片占临时空间。

## 存档生命周期：低档持久 + 高档临时（退出即清）

规划时才需要放大看细节（产生大量格切片）；路书保存后只看粗略全景（缩略图级别）即可，几何另有 GPX 依据。故**不做缓存配额 / 手动管理 / pin**，只用「临时目录 + 退出清理」：

- **低档（省 z0–10）持久**：`regions/<province>_low.pmtiles` + `regions/index.json`。广域、体积小，提供任意位置的**全景/缩略图**底图（含已保存路书概览）。随 PBF 存在长期保留。
- **高档（z11–16 网格格）临时**：`tmp/tiles_hi/<cell>.pmtiles`。规划/放大时按需静默切；**不登记持久 manifest**——路由器扫描该目录 + 读 pmtiles header 取 bounds/zoom。
- **清理**：**程序退出（FastAPI lifespan shutdown）删 `tmp/tiles_hi/`**；**启动也清一次**（兜崩溃遗留）。高档产物不跨会话累积。
- **会话内上限**：`tmp/tiles_hi/` 设**软上限**（默认 **1GB**，可配）。每次切片后若超限 → 按**会话内 LRU**（内存记 last_used，懒刷）驱逐**非当前视口、非在途目标**的格至达标。当前视口格与队列目标**不驱逐**（防闪断）。→ 临时占用**全程有界**。
- **复原**：回访某区域 → 低档给全景；要细节再触发静默切（PBF 在、离线、分钟级）。
- **失效**：`pbf_mtime` 变（源更新）→ 低档重建；高档每次启动即清，无需失效逻辑。

## 测试
- 新增 `tests/backend/test_tilemanifest.py`：upsert 覆盖/追加、损坏 JSON→`[]`、原子写（tmp+replace）。
- 新增 `tests/backend/test_tileserver.py`：用 `pmtiles.writer.Writer`（已确认存在：`write_tile(tileid,data)`/`finalize(header,metadata)`）造**微 pmtiles fixture**（免 tilemaker）：header 边界/zoom 解析、`TileRouter` 不相交/城市-套-省重叠（小框优先、空则落到大框）、边界瓦片、`tile_bounds`、端点 200/204/400、`/api/tiles/coverage`、legacy-only 兼容。
- 扩 `tests/backend/test_region_acquirers.py`：monkeypatch `tilebuild._ensure_tilemaker`/`subprocess.run`，断言 `--bbox` 转换口径、输出落 `regions/<id>/region.pmtiles`、tmp+replace、manifest 写入；切片失败不影响 job（pack 仍 ok、`tiles_error` 有值）。
- 新增 `tests/backend/test_tiletemp.py`（临时生命周期）：高档切到 `tmp/tiles_hi/`；路由器扫描该目录 + header 取 bounds 命中；**启动与 shutdown 清空 `tmp/tiles_hi/`**（含崩溃遗留）；**会话上限超限 → 按会话内 LRU 驱逐非活动格、当前视口/在途目标不驱逐**；低档持久不受影响。
- 新增 `tests/backend/test_tileprefetch.py`（预切片）：航向 → 相邻格预测（纯函数）；优先级队列「紧急优先于预切」；同目标去重、航向变撤销陈旧预切。
- 前端：把航向→预测格、`boundsOverlapUnion` 提为纯函数放 `logic_routebook.js`，加 `node:test`。
- 前端：把 `boundsOverlapUnion` 提为纯函数放 `logic_routebook.js`，`tests/frontend/logic-routebook.test.js` 加 `node:test`。

## 风险/边界
- **碎片控制**：高档用**固定 0.5° 全局网格**，每格只切一次 → 碎片数 = 走过的不同格数（有界、确定性），与平移次数无关。**禁止**按未吸附的视口 bbox 切（每个新 bbox 都要新切、互相重叠 → 碎片爆炸）。嫌文件多则放大格（1°）或按 zoom 分档（z11–13 粗格 / z14–16 细格）。不用「合并」消碎片（pmtiles 不可追加，合并=重切）。
- **临时膨胀（有界）**：`tmp/tiles_hi/` 设会话内软上限（默认 1GB）；超限按会话内 LRU 驱逐**非活动**格（当前视口/在途目标不驱逐）。加退出/启动即清 → 临时占用**全程有界**。回访被驱逐的格需重新静默切（分钟级）。
- **预切空转**：预测错方向/目标未被访问 → 白切占临时空间。靠「少而准（1–2 格）+ 航向变即撤销 + 只切本地 PBF 覆盖的格」抑制；会话上限兼作兜底。
- 重叠存档（格套省低档 / 城市套省）：按面积升序 + 首个非空落到大框，**不拼接**。
- bbox 边界瓦片：header 实际边界可能比请求框略紧，靠 fall-through 覆盖。
- 空瓦片：tilemaker 省略空瓦片→`None`→204。
- 重切失效：`get_reader` 按 mtime 重开；`_maybe_reload` 每请求 stat manifest/legacy（廉价）；`os.replace` 防半成品。
- 重启 `Archive.region_id` 复位 "chengdu"：只影响路由 pack，不影响并集覆盖（manifest 是持久事实源）。
- 长走廊跨多格：逐格补切（本地 PBF 覆盖时静默）；中段未切到的短暂留白，切完自动衔接。
- 内存：mmap + LRU≤8 限 fd。
- tilemaker 缺：切片优雅失败、`tiles_error` 上报、UI 留白 + 提示（不自动联网）。
- `regions/` 不被静态挂载（只在 `/tiles` 挂 `root/"tiles"`），并集仅经 API 暴露。

## 实施顺序
1. `tilemanifest.py` + 测试。
2. `tileserver.py`（header 解析、mmap/LRU、`tile_bounds`、`TileRouter`、wrapper、`read_coverage`）+ 微 fixture 测试。
3. `tilebuild.py`（`profile_maxzoom`、bbox 转换、原子落盘、`--region/--root`）+ 测试。
4. `region_acquirers.py`（`_ensure_vector_tiles`、重构 Geofabrik 缓存、`tiles_error`）+ 测试。
5. `api.py`/`main.py`（204、`router_for`、`/api/tiles/coverage`、`/api/tiles/plan`、`/api/tiles/ensure`、job 字段、**lifespan 启动/退出清 `tmp/tiles_hi/`**）。
6. `tile_profiles/cycling.json` maxzoom16 落地 + 试切验证 z15 building。
7. `frontend/mapstyle.js` 源改造 + `app.js` 覆盖感知/补取。
8. `scripts/build-tiles.sh` 修路径 + `--region`。
9. 文档更新。

## 端到端验证
```bash
# 1a. 切低档（省 z0–10，持久）——用已缓存的省 PBF
cd backend && PYTHONPATH=.:.pylibs PYTHON=python3.12 python3.12 -m travel.tilebuild \
  --root travel_data --pbf "travel_data/pbf/asia/china/sichuan-261006.osm.pbf" --low --profile cycling
# 期望：travel_data/regions/<province>_low.pmtiles 落盘；regions/index.json 含该低档
# 1b. 高档（某格 z11–16，临时）——tmp+replace 原子落盘
python3.12 -m travel.tilebuild --root travel_data --pbf "travel_data/pbf/asia/china/sichuan-261006.osm.pbf" \
  --bbox 30.0,103.5,30.5,104.0 --profile cycling
# 期望：travel_data/tmp/tiles_hi/<cell>.pmtiles 落盘（不入 manifest）

# 2. 起服务（本机默认 python3 可能是 3.9，务必用 3.12）
PYTHON=python3.12 ./scripts/run.sh

# 3. 并集端点（成都中心 z14 瓦片）
curl -s -o /tmp/t.mvt -w '%{http_code} %{content_type}\n' http://127.0.0.1:8000/api/tiles/14/12928/6724   # 期望 200 + MVT
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/tiles/14/0/0                          # 期望 204（出覆盖）

# 4. 覆盖信息
curl -s http://127.0.0.1:8000/api/tiles/coverage    # 期望列出 chengdu 的 bbox 与 bounds

# 5. 浏览器：路书编辑器选成都 → OSM Carto 风格本地矢量由 /api/tiles/* 出图；
#    平移出成都 → 本地四川 PBF 覆盖 → 静默按 0.5° 格补切，底图自动衔接（无提示、不切在线）；
#    缩到 z16 → building 仍在（maxzoom 提档验证）；拉到低 zoom → 全省 z0–10 常驻档可见。

# 6. 测试
PYTHON=python3.12 ./scripts/test.sh all
```