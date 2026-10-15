#!/usr/bin/env bash
# 全路网林荫分（M5 spike）：WorldCover 10m 树冠 → 路网逐段林荫分 → 着色 GeoJSON + 统计。
# 用法:
#   ./scripts/build-treecover.sh --region chengdu               # 瓦片已存在
#   ./scripts/build-treecover.sh --region chengdu --download    # 瓦片缺失时自动下载(~104MB)
#
# rasterio+numpy 是构建时依赖，第一次运行自动装进 backend/.pylibs（与 pyrosm 同姿势）。
set -euo pipefail

cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
REGION="chengdu"
EXTRA=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --region) REGION="${2:-}"; shift 2 ;;
    --data-root) EXTRA+=(--data-root "${2:-}"); shift 2 ;;
    --out) EXTRA+=(--out "${2:-}"); shift 2 ;;
    --tile-path) EXTRA+=(--tile-path "${2:-}"); shift 2 ;;
    --step-m) EXTRA+=(--step-m "${2:-}"); shift 2 ;;
    --max-features) EXTRA+=(--max-features "${2:-}"); shift 2 ;;
    --download) EXTRA+=(--download); shift ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [ ! -d backend/.pylibs ]; then
  echo "缺少 backend/.pylibs，先运行 ./scripts/install.sh。"
  exit 1
fi

echo "==> 安装构建时依赖（pyrosm + rasterio + numpy）"
"$PY" -m pip install --disable-pip-version-check --target backend/.pylibs -r backend/requirements-build.txt

echo "==> 全路网林荫采样"
( cd backend && PYTHONPATH=.:.pylibs "$PY" -m travel.treecover --region "$REGION" "${EXTRA[@]}" )

echo "完成。着色 GeoJSON 在 <数据根>/tiles/shade.geojson（统计 shade.stats.json）。"
echo "起服务（./scripts/run.sh）后浏览器打开 /worldcover-demo.html 看整条走廊的林荫分布。"