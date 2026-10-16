#!/usr/bin/env bash
# 2D 等高线：从 raw DEM 瓦片(tmp/terrain_zxy)提等高线 → contours.geojson（前端"地形"开关叠加）。
# 依赖 build-terrain.sh 先下 raw 瓦片。范围用 --pbf（其 header bbox）或 --bbox 指定：
#   ./scripts/build-contours.sh --pbf <sichuan.osm.pbf>
set -euo pipefail

cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
EXTRA=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pbf) PBF="${2:-}"; EXTRA+=(--pbf "${2:-}"); shift 2 ;;
    --data-root) EXTRA+=(--data-root "${2:-}"); shift 2 ;;
    --bbox) EXTRA+=(--bbox "${2:-}"); shift 2 ;;
    --levels) EXTRA+=(--levels "${2:-}"); shift 2 ;;
    --out) EXTRA+=(--out "${2:-}"); shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [ ! -d backend/.pylibs ]; then
  echo "缺少 backend/.pylibs，先运行 ./scripts/install.sh。"
  exit 1
fi

echo "==> 安装构建时依赖（含 matplotlib，提等高线用）"
"$PY" -m pip install --disable-pip-version-check --target backend/.pylibs -r backend/requirements-build.txt

echo "==> 提等高线"
( cd backend && PYTHONPATH=.:.pylibs "$PY" -m travel.contours "${EXTRA[@]}" )

echo "完成。contours.geojson 在 <数据根>/tiles/，前端「地形」开关叠加。"