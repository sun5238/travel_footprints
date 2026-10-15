#!/usr/bin/env bash
# 切区域离线底图（M3 路书底图，§7 三产物之 2 · 多区域并集）：OSM PBF → pmtiles。
# 与 scripts/build-routing-pack.sh 共享同一份 PBF；后端「并集路由」按 bbox 服务。
#
# 两档产物（--root 指数据根，默认 backend/travel_data）：
#   --low      低档：省全域 z0–10 → <root>/regions/<province>_low.pmtiles（持久，登记 manifest）
#   （默认）   高档：0.5° 网格格 z11–16 → <root>/tmp/tiles_hi/<cell>.pmtiles（会话临时，不登记）
#
# 用法（先自取 OSM PBF extract，例如 Geofabrik / BBBike，免费无账号）：
#   ./scripts/build-tiles.sh --pbf /path/to/sichuan.osm.pbf --low           # 切省低档
#   ./scripts/build-tiles.sh --pbf /path/to/sichuan.osm.pbf --bbox 103.5,30.0,104.0,30.5  # 切某格高档
#
# 前置：外部二进制 tilemaker（非 Python 库，brew 无 formula）须手动编译：
#   brew install cmake boost lua shapelib
#   curl -L -o /tmp/tilemaker.tar.gz https://codeload.github.com/systemed/tilemaker/tar.gz/refs/heads/master
#   mkdir -p ~/src && tar -xzf /tmp/tilemaker.tar.gz -C ~/src
#   cd ~/src/tilemaker-master && mkdir build && cd build && cmake .. && make -j4
#   cp tilemaker /usr/local/bin/   # 或任何 PATH 目录
set -euo pipefail

cd "$(dirname "$0")/.."
REPO_ROOT="$PWD"
# 数据根：显式绝对路径（修旧脚本 cd backend 后相对 --out 落到 backend/tiles/ 的陈旧产物 bug）。
DATA_ROOT="${TRAVEL_DATA_ROOT:-$REPO_ROOT/backend/travel_data}"

PY="${PYTHON:-python3}"
PBF=""
PROFILE="cycling"
BBOX=""
MAXZOOM=""
LOW=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pbf) PBF="${2:-}"; shift 2 ;;
    --profile) PROFILE="${2:-}"; shift 2 ;;
    --bbox) BBOX="${2:-}"; shift 2 ;;
    --maxzoom) MAXZOOM="${2:-}"; shift 2 ;;
    --low) LOW=1; shift ;;
    --root) DATA_ROOT="${2:-}"; shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [[ -z "$PBF" ]]; then
  echo "需要 --pbf 指定 OSM PBF extract 路径。"
  echo "数据源（免费无账号）：Geofabrik download.geofabrik.de / BBBike extract.bbbike.org"
  exit 1
fi
if [[ ! -f "$PBF" ]]; then
  echo "PBF 文件不存在: $PBF"
  exit 1
fi
if ! command -v tilemaker >/dev/null 2>&1; then
  echo "缺外部二进制 tilemaker（非 Python 库，brew 无 formula）。"
  echo "编译步骤见本脚本顶部注释；或运行 sudo make install 后重试。"
  exit 1
fi

if [ ! -d backend/.pylibs ]; then
  echo "缺少 backend/.pylibs，先运行 ./scripts/install.sh。"
  exit 1
fi

ARGS=(--root "$DATA_ROOT" --pbf "$PBF" --profile "$PROFILE")
if [ "$LOW" = "1" ]; then ARGS+=(--low); fi
if [ -n "$BBOX" ]; then ARGS+=(--bbox "$BBOX"); fi
if [ -n "$MAXZOOM" ]; then ARGS+=(--maxzoom "$MAXZOOM"); fi

echo "==> 切区域底图 pmtiles（数据根: $DATA_ROOT）"
( cd backend && PYTHONPATH=.:.pylibs "$PY" -m travel.tilebuild "${ARGS[@]}" )

if [ "$LOW" = "1" ]; then
  echo "完成。低档（省 z0–10）落在 ${DATA_ROOT}/regions/，已登记 regions/index.json。"
else
  echo "完成。高档（0.5° 格 z11–16）落在 ${DATA_ROOT}/tmp/tiles_hi/（会话临时，退出即清）。"
fi