#!/usr/bin/env bash
# DEM raw 瓦片下载：AWS Terrain Tiles (terrarium) → <数据根>/tmp/terrain_zxy/。
# 前端「地形」(2D 山影) / 「3D」经后端 /api/dem 惰性代理读取；此目录为本地命中层，
# 同时供 slope.py（z13 采样）与 contours.py 复用。不再打包/放大（放大走前端运行期）。
# 用法:
#   ./scripts/build-terrain.sh --pbf <sichuan.osm.pbf>     # 按其 header bbox 下 raw（增量）
#   ./scripts/build-terrain.sh --bbox 30.4,103.8,30.9,104.3
#
# 依赖：仅本模块下载 terrarium PNG（无需 pmtiles/numpy）。
set -euo pipefail

cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
EXTRA=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pbf) PBF="${2:-}"; EXTRA+=(--pbf "${2:-}"); shift 2 ;;
    --data-root) EXTRA+=(--data-root "${2:-}"); shift 2 ;;
    --bbox) EXTRA+=(--bbox "${2:-}"); shift 2 ;;
    --min-zoom) EXTRA+=(--min-zoom "${2:-}"); shift 2 ;;
    --max-zoom) EXTRA+=(--max-zoom "${2:-}"); shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [ ! -d backend/.pylibs ]; then
  echo "缺少 backend/.pylibs，先运行 ./scripts/install.sh。"
  exit 1
fi

echo "==> 下载 raw DEM 瓦片"
( cd backend && PYTHONPATH=.:.pylibs "$PY" -m travel.terrain "${EXTRA[@]}" )

echo "完成。raw DEM 在 <数据根>/tmp/terrain_zxy/；前端开「地形」/「3D」即可看到山体。"