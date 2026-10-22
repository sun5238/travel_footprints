# ADR 0009: DEM 只走运行时惰性代理，不加"构建期"

- 状态：已采纳（2026-10）
- 范围：`backend/travel/dem.py`、`geocode.py`、`terrain.py`、`slope.py`

## 背景

AWS Terrarium 逐瓦片在线拉在跨太平洋链路上很慢（单 TCP 连接被掐 2~4KB/s，
每张 85KB 瓦片付出一次 6~21s TLS 握手）。实测过的替代瓦片源全部不成立：
MapLibre demotiles 只覆盖瑞士/英国；S3 Transfer Accelerate 桶未开启；
MapTiler/Mapbox/ArcGIS 要账号 key——全球、匿名、免 key 的 raster-DEM 瓦片
源只此一家。

曾评估"走廊级构建期"方案：同一 S3 桶的 skadi/SRTM 原料层（1°×1° 一帧
`.hgt.gz`，个位数大文件+本地渲染，原型已实现并测试通过）。**被否决**——
理由：本项目实际工作流是"运行时按需"的，OSM 只能按省粒度获取、无法与
走廊范围自动对齐，为 DEM 单独引入一个人工构建步骤价值不抵复杂度；且路
线爬升剖面已有点高程 API 兜底，不依赖走廊瓦片 DEM。

## 决策

1. **DEM 数据面维持现状**：不做任何构建期；`/api/dem` 惰性代理三层不变
   （本地走廊 raw ① → `tmp/dem_cache` LRU 512MB ② → 在线 ③→写回②）。
   看过的自动本地缓存（512MB 有界、跨重启），下次直接命中，零手动步骤。
2. **在线路径提速不加面**：`dem.prefetch` 改线程池 12 并发（实测跨链路
   聚合吞吐 ~10 倍，`DEM_PREFETCH_WORKERS` 可调）；`fetch_online` 加
   `--connect-timeout 8` 快速失败。运行时逐瓦片代理结构不动（单飞去重保持）。
3. **点高程主源换 open-meteo**（`geocode.fetch_elevations`）：匿名无 key、
   Cloudflare CDN 国内实测 ~2s（OpenTopoData ~7s 降为兜底），批量上限同
   100 点。路线爬升剖面不再依赖 DEM 瓦片，慢链路下也可用。
4. **raw 构建层已移除（2026-10 补）**：既然不再有任何构建期，`tmp/terrain_zxy`
   这层"走廊内 raw"就是死分支——只覆盖历史下过的走廊、对新区域永远为空，却让
   `slope.py`/剖面采样挂在上面静默失效。故删除：`dem.py` 的 raw 查找层、
   `terrain.py` 的下载 CLI、`scripts/build-terrain.sh`。**DEM 单源 = `dem_cache`
   LRU + 在线**，3D 山影/代理与剖面/坡度采样读**同一份** `dem_cache`（slope 按
   z11→z8 逐档回退取像素，缓存只存 z8-11）。
5. **保存快照闭环**：路书保存时用**本地缓存**（`allow_online=False`，绝不出网）算
   海拔剖面并落 `stats_json`——打开编辑器时已按走廊预热过同一份缓存，故保存通常命中；
   列表/详情直接读快照零请求。缓存无覆盖时，查看端点回落在线点高程，算完**写穿**回
   `stats_json`，之后永久秒出。

## 后果

- 链路高峰期走廊外浏览仍慢（并发缓解 + 平地占位兜底）——接受的风险。
- 若未来确需"去过哪儿就把哪儿的 3D 地形永久化"，skadi 大文件是备选方向
  （原型与往返/无缝测试已验证可行，见本次讨论；1° 帧粒度天然与 OSM 省
  级范围解耦，可挂到运行时后台自动抓帧而不引入手动步骤）。