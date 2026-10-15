#!/usr/bin/env bash
# 一键安装旅行足迹全部依赖（Linux / macOS）
# 用法: ./scripts/install.sh
set -euo pipefail

cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "缺少 $1，请先安装后重试。"
    exit 1
  fi
}

echo "==> 检查 Python"
require_cmd "$PY"
PY_VERSION="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
echo "    Python $PY_VERSION"
MAJOR="$(printf '%s' "$PY_VERSION" | cut -d. -f1)"
MINOR="$(printf '%s' "$PY_VERSION" | cut -d. -f2)"
if [ "$MAJOR" -lt 3 ] || { [ "$MAJOR" -eq 3 ] && [ "$MINOR" -lt 10 ]; }; then
  echo "    需要 Python 3.10+，当前是 ${PY_VERSION}。"
  echo "    macOS: brew install python@3.12"
  echo "    Ubuntu 20.04: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.12"
  echo "    装好后用 PYTHON=python3.12 ./scripts/install.sh 重新运行。"
  exit 1
fi

echo "==> 安装后端依赖到 .pylibs/"
# .pylibs 已存在且满足 requirements 时跳过，避免 pip --target 每次重写所有文件
# 想强制重装: FORCE=1 ./scripts/install.sh
if [ -z "${FORCE:-}" ] && [ -d .pylibs ] && "$PY" - <<'PYEOF' .pylibs backend/requirements.txt
import importlib.util, sys, pathlib, re, tomllib
site = pathlib.Path(sys.argv[1])
reqs = pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")

DIST_TO_IMPORT = {
    "pillow": "PIL",
    "python-multipart": "multipart",
    "pyyaml": "yaml",
}

def parse_reqs(text):
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)", line)
        if not m:
            continue
        dist = m.group(1).lower()
        yield DIST_TO_IMPORT.get(dist, dist.replace("-", "_"))

top = list(parse_reqs(reqs))
sys.path.insert(0, str(site))
missing = [n for n in top if importlib.util.find_spec(n) is None]
if missing:
    print("missing:", ", ".join(missing), file=sys.stderr)
    sys.exit(1)
PYEOF
then
  echo "    .pylibs 已满足 requirements.txt，跳过（FORCE=1 可强制重装）"
else
  "$PY" -m pip install --disable-pip-version-check --upgrade --upgrade-strategy only-if-needed --target .pylibs -r backend/requirements.txt
fi

if command -v ffmpeg >/dev/null 2>&1; then
  echo "==> ffmpeg 已安装（视频封面帧可用）"
else
  echo "==> 未检测到 ffmpeg（可选）：视频缩略图会跳过。"
  echo "    macOS: brew install ffmpeg    Linux: apt install ffmpeg"
fi

echo "==> 安装前端依赖"
require_cmd npm
cd frontend
npm install --no-audit --no-fund
mkdir -p vendor/maplibre
cp -f node_modules/vue/dist/vue.global.prod.js vendor/
cp -f node_modules/maplibre-gl/dist/maplibre-gl.mjs vendor/maplibre/
cp -f node_modules/maplibre-gl/dist/maplibre-gl-shared.mjs vendor/maplibre/
cp -f node_modules/maplibre-gl/dist/maplibre-gl-worker.mjs vendor/maplibre/
cp -f node_modules/maplibre-gl/dist/maplibre-gl.css vendor/maplibre/
cp -f node_modules/pmtiles/dist/pmtiles.js vendor/
cd ..

echo
echo "安装完成。启动："
echo "  ./scripts/run.sh"
echo "然后浏览器打开 http://127.0.0.1:8000"
