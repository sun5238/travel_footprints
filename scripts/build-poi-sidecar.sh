#!/usr/bin/env bash
# 构建 POI 侧车（风景 + 负面）：本地 OSM PBF → <数据根>/regions/<region>/poi.json
# 供骑行路线质量评分的「③风景与环境」使用。
#
# 用法:
#   ./scripts/build-poi-sidecar.sh --pbf /path/to/sichuan.osm.pbf --region chengdu
#   ./scripts/build-poi-sidecar.sh --pbf … --region chengdu --bbox 29.9,103.4,31.3,104.8
#
# pyrosm + geopandas 是构建时依赖，缺则自动装进 backend/.pylibs（与 build-routing-pack.sh 同姿势）。
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

PY="${PYTHON:-python3}"
PBF=""
REGION="chengdu"
BBOX=""
OUT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pbf) PBF="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    --bbox) BBOX="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

if [[ -z "$PBF" ]]; then
  echo "需要 --pbf 指定本地 OSM PBF extract 路径。"
  exit 1
fi
if [[ ! -f "$PBF" ]]; then
  echo "PBF 文件不存在: $PBF"; exit 1
fi
[[ "$PBF" = /* ]] || PBF="$ROOT/$PBF"
OUT="${OUT:-$ROOT/backend/travel_data/regions/${REGION}/poi.json}"
[[ "$OUT" = /* ]] || OUT="$ROOT/$OUT"

if [ ! -d backend/.pylibs ]; then
  echo "缺少 backend/.pylibs，先运行 ./scripts/install.sh。"; exit 1
fi

echo "==> 安装构建时依赖（pyrosm + geopandas）"
"$PY" -m pip install --disable-pip-version-check --target backend/.pylibs -r backend/requirements-build.txt

echo "==> 抽取 POI 侧车"
ARGS=(--pbf "$PBF" --out "$OUT")
if [ -n "$BBOX" ]; then ARGS+=(--bbox "$BBOX"); fi
( cd backend && PYTHONPATH=.:.pylibs "$PY" -m travel.poi_sidecar "${ARGS[@]}" )

echo "完成。侧车: $OUT"