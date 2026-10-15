#!/usr/bin/env bash
# 3D 地形 DEM：AWS Terrain Tiles (terrarium) → terrain.pmtiles（离线 3D 地图）。
# 用法:
#   ./scripts/build-terrain.sh --region chengdu        # 已有瓦片/直接打包
#   ./scripts/build-terrain.sh --region chengdu --download   # 瓦片缺失自动下载(~40MB)
#
# 依赖：pmtiles（pip 构建时，providess pmtiles-convert）+ 本模块下载 terrarium PNG。
set -euo pipefail

cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
REGION="chengdu"
EXTRA=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --region) REGION="${2:-}"; shift 2 ;;
    --data-root) EXTRA+=(--data-root "${2:-}"); shift 2 ;;
    --bbox) EXTRA+=(--bbox "${2:-}"); shift 2 ;;
    --min-zoom) EXTRA+=(--min-zoom "${2:-}"); shift 2 ;;
    --max-zoom) EXTRA+=(--max-zoom "${2:-}"); shift 2 ;;
    --out) EXTRA+=(--out "${2:-}"); shift 2 ;;
    --download) EXTRA+=(--download); shift ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [ ! -d backend/.pylibs ]; then
  echo "缺少 backend/.pylibs，先运行 ./scripts/install.sh。"
  exit 1
fi

echo "==> 安装构建时依赖（pyrosm + rasterio + numpy + pmtiles）"
"$PY" -m pip install --disable-pip-version-check --target backend/.pylibs -r backend/requirements-build.txt

echo "==> 打包 3D 地形"
( cd backend && PYTHONPATH=.:.pylibs "$PY" -m travel.terrain --region "$REGION" "${EXTRA[@]}" )

echo "完成。terrain.pmtiles 在 <数据根>/tiles/，路书/演示页开 2D/3D 开关即可看到山体。"